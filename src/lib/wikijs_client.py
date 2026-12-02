"""Wiki.js GraphQL clients for the MediaWiki to Wiki.js migration tool.

Wiki.js 2.x and Wiki.js 3.x ("vega") expose incompatible GraphQL APIs:

===================  ==========================================  =========================================
Operation            Wiki.js 2.x                                 Wiki.js 3.x
===================  ==========================================  =========================================
create a page        ``pages { create(...) }``                   ``createPage(..., siteId:, publishState:)``
update a page        ``pages { update(id: Int!, ...) }``         ``updatePage(id: UUID!, patch: {...})``
read a page          ``pages { singleByPath(path:, locale:) }``  ``pageByPath(siteId:, path:)``
list pages           ``pages { list { ... } }``                  ``pages(limit:, locale:) { ... }``
mutation result      ``responseResult { succeeded errorCode }``  ``operation { succeeded slug message }``
upload an asset      REST ``POST /u`` (multipart)                ``uploadAssets(files: [Upload!]!)``
asset folders        ``assets { folders(parentFolderId:) }``     implicit, created from ``folderPath``
page identifier      integer                                     UUID
GraphQL endpoint     ``/graphql``                                ``/_graphql``
===================  ==========================================  =========================================

Both are implemented behind one interface so that ``import_wikijs.py`` does not
care which server it talks to. Use :func:`create_wikijs_client` to build the
right one, with ``api_version="auto"`` to probe the server.
"""

import json
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .auth_manager import WikiJsAuthManager
from .logger import setup_logger

# Wiki.js mounts its GraphQL API on different paths per major version:
# 2.x uses /graphql (Express), 3.x uses /_graphql (see server/core/servers.mjs).
V2_GRAPHQL_PATH = '/graphql'
V3_GRAPHQL_PATH = '/_graphql'

# Wiki.js 2.x numeric error codes (server/helpers/error.js)
V2_ERR_PAGE_DUPLICATE_CREATE = 6002
V2_ERR_PAGE_NOT_FOUND = 6003

# Error names/messages used by Wiki.js 3.x (server/models/pages.mjs)
DUPLICATE_MARKERS = (
    'ERR_PAGE_DUPLICATE_PATH',
    'ERR_PAGE_DUPLICATE_ALIAS',
    'PageDuplicateCreate',
    'already exists at the same path',
)
# The TLS warning is emitted once per process, not once per probe/client.
_INSECURE_WARNING_SHOWN = False

NOT_FOUND_MARKERS = (
    'ERR_PAGE_NOT_FOUND',
    'PageNotFound',
    'This page does not exist',
)


class WikiJsError(Exception):
    """Any failure while talking to the Wiki.js API."""


class WikiJsAuthError(WikiJsError):
    """The API key was rejected or lacks the required permissions."""


class WikiJsPageNotFound(WikiJsError):
    """The requested page does not exist (as opposed to a failed request)."""


@dataclass
class OperationResult:
    """Normalised result of a Wiki.js mutation, identical for v2 and v3."""

    succeeded: bool
    message: str = ''
    error_code: Any = None
    slug: str = ''
    page_id: Optional[str] = None
    path: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_duplicate(self) -> bool:
        """True when the page could not be created because it already exists."""
        if self.error_code == V2_ERR_PAGE_DUPLICATE_CREATE:
            return True
        haystack = f"{self.slug} {self.message}"
        return any(marker in haystack for marker in DUPLICATE_MARKERS)


def _looks_like_not_found(text: str) -> bool:
    return any(marker in (text or '') for marker in NOT_FOUND_MARKERS)


class BaseWikiJsClient:
    """Shared transport, authentication and error handling."""

    api_version: int = 0
    default_graphql_path: str = V2_GRAPHQL_PATH

    def __init__(
        self,
        url: str,
        api_key: str,
        verify_ssl: bool = True,
        timeout: int = 60,
        locale: str = 'en',
        site_id: Optional[str] = None,
        site_hostname: Optional[str] = None,
        graphql_path: Optional[str] = None,
        timeout_seconds: int = 300,
    ):
        """Initialise the client.

        Args:
            url: Wiki.js base URL (e.g. "https://wiki.example.com")
            api_key: Wiki.js API key
            verify_ssl: Verify TLS certificates (False for self-signed certs)
            timeout: Per-request timeout in seconds
            locale: Default page locale
            site_id: Wiki.js 3.x site UUID (resolved automatically if omitted)
            site_hostname: Wiki.js 3.x site hostname, an alternative to
                ``site_id`` for a multi-site server
            graphql_path: Override the GraphQL endpoint path (defaults to the
                one of this client's API version)
            timeout_seconds: Inactivity threshold before the session is refreshed
        """
        self.url = url.rstrip('/')
        self.graphql_path = '/' + (graphql_path or self.default_graphql_path).lstrip('/')
        self.graphql_url = f"{self.url}{self.graphql_path}"
        self.api_key = api_key
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.locale = locale or 'en'
        self.site_id = site_id
        self.site_hostname = site_hostname
        self.logger = setup_logger(__name__)

        if not self.verify_ssl:
            global _INSECURE_WARNING_SHOWN

            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

            if not _INSECURE_WARNING_SHOWN:
                self.logger.warning("TLS certificate verification is DISABLED for Wiki.js")
                _INSECURE_WARNING_SHOWN = True

        self.auth_manager = WikiJsAuthManager(timeout_seconds)
        self.auth_manager.store_api_key(api_key)

        self.session = requests.Session()
        self.session.verify = verify_ssl
        self.session.headers.update({
            **self.auth_manager.get_auth_header(),
            'Accept': 'application/json',
            # Apollo Server 4 (Wiki.js 3) rejects multipart requests that do not
            # opt out of CSRF protection; harmless on Wiki.js 2.
            'Apollo-Require-Preflight': 'true',
        })

    # ------------------------------------------------------------- transport

    def ensure_authenticated(self):
        """Refresh the HTTP session if it has been idle for too long."""
        if self.auth_manager.is_timed_out():
            self.logger.debug("Wiki.js session idle, refreshing connection")
            self.session.close()
            self.session = requests.Session()
            self.session.verify = self.verify_ssl
            self.session.headers.update({
                **self.auth_manager.get_auth_header(),
                'Accept': 'application/json',
                'Apollo-Require-Preflight': 'true',
            })
            self.auth_manager.mark_authenticated()

        self.auth_manager.mark_request()

    def graphql(
        self,
        query: str,
        variables: Optional[Dict[str, Any]] = None,
        operation_name: str = 'Operation',
    ) -> Dict[str, Any]:
        """Execute a GraphQL query and return its ``data`` payload.

        Raises:
            WikiJsAuthError: on HTTP 401/403
            WikiJsPageNotFound: when the only GraphQL error is "page not found"
            WikiJsError: on any other transport or GraphQL error
        """
        self.ensure_authenticated()

        payload = {'query': query, 'variables': variables or {}}

        try:
            response = self.session.post(
                self.graphql_url,
                json=payload,
                timeout=self.timeout,
                headers={'x-apollo-operation-name': operation_name},
            )
        except requests.exceptions.RequestException as exc:
            raise WikiJsError(f"Cannot reach Wiki.js at {self.graphql_url}: {exc}") from exc

        if response.status_code in (401, 403):
            raise WikiJsAuthError(
                f"Wiki.js rejected the API key (HTTP {response.status_code}). "
                "Check WIKIJS_API_KEY and that the key's group has write:pages "
                "and write:assets permissions."
            )

        if response.status_code == 404:
            raise WikiJsError(
                f"No GraphQL endpoint at {self.graphql_url} (HTTP 404). "
                "Wiki.js 2 serves GraphQL on /graphql and Wiki.js 3 on /_graphql; "
                "if both are 404, check that the instance is running and that any "
                "reverse proxy in front of it forwards POST requests to it."
            )

        if response.status_code >= 500:
            raise WikiJsError(
                f"Wiki.js returned HTTP {response.status_code} for {operation_name}: "
                f"{response.text[:300]}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise WikiJsError(
                f"Wiki.js returned a non-JSON response (HTTP {response.status_code}) "
                f"for {operation_name}: {response.text[:300]}"
            ) from exc

        if body.get('errors'):
            messages = [str(err.get('message', err)) for err in body['errors']]
            joined = '; '.join(messages)
            if all(_looks_like_not_found(m) for m in messages):
                raise WikiJsPageNotFound(joined)
            if 'ERR_FORBIDDEN' in joined or 'Unauthorized' in joined:
                raise WikiJsAuthError(f"Wiki.js denied the request: {joined}")
            raise WikiJsError(f"GraphQL error in {operation_name}: {joined}")

        data = body.get('data')
        if data is None:
            raise WikiJsError(f"Wiki.js returned no data for {operation_name}")

        return data

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _guess_mime(path: Path) -> str:
        mime, _ = mimetypes.guess_type(path.name)
        return mime or 'application/octet-stream'

    # ------------------------------------------------------- common contract

    def connect(self) -> Dict[str, Any]:
        """Verify connectivity and resolve server-side defaults."""
        raise NotImplementedError

    def list_pages(self, locale: Optional[str] = None) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def get_page_by_path(self, path: str, locale: Optional[str] = None) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def create_page(self, **kwargs) -> OperationResult:
        raise NotImplementedError

    def update_page(self, page_id: Any, **kwargs) -> OperationResult:
        raise NotImplementedError

    def upload_asset(self, file_path: str, folder: Optional[str] = None) -> OperationResult:
        raise NotImplementedError

    def asset_url(self, filename: str, folder: Optional[str] = None) -> str:
        """Public URL path of an uploaded asset, as Wiki.js will serve it."""
        name = filename.lower().replace(' ', '_')
        if folder:
            return f"/{folder.strip('/')}/{name}"
        return f"/{name}"

    def build_page_index(self, locale: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Index every existing page by lowercase path.

        A single bulk query replaces one lookup per page, and - unlike a
        per-page query - it cannot confuse "page missing" with "request failed".
        """
        index: Dict[str, Dict[str, Any]] = {}
        for page in self.list_pages(locale=locale):
            path = (page.get('path') or '').strip('/').lower()
            if path:
                index[path] = page
        return index


class WikiJsClientV2(BaseWikiJsClient):
    """Client for Wiki.js 2.x."""

    api_version = 2
    default_graphql_path = V2_GRAPHQL_PATH

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # folder path -> folder id, so a bulk upload resolves each folder once.
        self._folder_id_cache: Dict[str, Any] = {}

    def connect(self) -> Dict[str, Any]:
        """Check the API key against a cheap authenticated query."""
        data = self.graphql(
            'query SystemInfo { system { info { currentVersion dbType } } }',
            operation_name='SystemInfo',
        )
        info = (data.get('system') or {}).get('info') or {}
        self.logger.info(
            f"Connected to Wiki.js {info.get('currentVersion', '2.x')} (API v2) at {self.url}"
        )
        return {'api_version': 2, 'version': info.get('currentVersion')}

    def list_pages(self, locale: Optional[str] = None) -> List[Dict[str, Any]]:
        data = self.graphql(
            """
            query ListPages {
              pages {
                list(orderBy: PATH) {
                  id
                  path
                  title
                  locale
                }
              }
            }
            """,
            operation_name='ListPages',
        )
        pages = (data.get('pages') or {}).get('list') or []
        if locale:
            pages = [p for p in pages if (p.get('locale') or locale) == locale]
        self.logger.debug(f"Wiki.js reports {len(pages)} existing pages")
        return pages

    def get_page_by_path(self, path: str, locale: Optional[str] = None) -> Optional[Dict[str, Any]]:
        try:
            data = self.graphql(
                """
                query GetPage($path: String!, $locale: String!) {
                  pages {
                    singleByPath(path: $path, locale: $locale) {
                      id
                      path
                      title
                      content
                    }
                  }
                }
                """,
                {'path': path.strip('/'), 'locale': locale or self.locale},
                operation_name='GetPage',
            )
            return (data.get('pages') or {}).get('singleByPath')
        except WikiJsPageNotFound:
            return None

    def create_page(
        self,
        content: str,
        description: str,
        path: str,
        title: str,
        tags: Optional[List[str]] = None,
        is_published: bool = True,
        is_private: bool = False,
        locale: Optional[str] = None,
        editor: str = 'markdown',
        **_ignored,
    ) -> OperationResult:
        data = self.graphql(
            """
            mutation CreatePage(
              $content: String!, $description: String!, $editor: String!,
              $isPublished: Boolean!, $isPrivate: Boolean!, $locale: String!,
              $path: String!, $tags: [String]!, $title: String!
            ) {
              pages {
                create(
                  content: $content, description: $description, editor: $editor,
                  isPublished: $isPublished, isPrivate: $isPrivate, locale: $locale,
                  path: $path, tags: $tags, title: $title
                ) {
                  responseResult { succeeded errorCode slug message }
                  page { id path title }
                }
              }
            }
            """,
            {
                'content': content,
                'description': description or f"Migrated from MediaWiki: {title}",
                'editor': editor,
                'isPublished': is_published,
                'isPrivate': is_private,
                'locale': locale or self.locale,
                'path': path.strip('/'),
                'tags': tags or [],
                'title': title,
            },
            operation_name='CreatePage',
        )
        return self._to_result((data.get('pages') or {}).get('create') or {})

    def update_page(
        self,
        page_id: Any,
        content: str,
        description: str,
        path: str,
        title: str,
        tags: Optional[List[str]] = None,
        is_published: bool = True,
        is_private: bool = False,
        locale: Optional[str] = None,
        editor: str = 'markdown',
        **_ignored,
    ) -> OperationResult:
        data = self.graphql(
            """
            mutation UpdatePage(
              $id: Int!, $content: String!, $description: String!, $editor: String!,
              $isPublished: Boolean!, $isPrivate: Boolean!, $locale: String!,
              $path: String!, $tags: [String]!, $title: String!
            ) {
              pages {
                update(
                  id: $id, content: $content, description: $description, editor: $editor,
                  isPublished: $isPublished, isPrivate: $isPrivate, locale: $locale,
                  path: $path, tags: $tags, title: $title
                ) {
                  responseResult { succeeded errorCode slug message }
                  page { id path title }
                }
              }
            }
            """,
            {
                'id': int(page_id),
                'content': content,
                'description': description or f"Migrated from MediaWiki: {title}",
                'editor': editor,
                'isPublished': is_published,
                'isPrivate': is_private,
                'locale': locale or self.locale,
                'path': path.strip('/'),
                'tags': tags or [],
                'title': title,
            },
            operation_name='UpdatePage',
        )
        return self._to_result((data.get('pages') or {}).get('update') or {})

    @staticmethod
    def _to_result(payload: Dict[str, Any]) -> OperationResult:
        response = payload.get('responseResult') or {}
        page = payload.get('page') or {}
        return OperationResult(
            succeeded=bool(response.get('succeeded')),
            message=response.get('message') or '',
            error_code=response.get('errorCode'),
            slug=response.get('slug') or '',
            page_id=str(page['id']) if page.get('id') is not None else None,
            path=page.get('path'),
            raw=payload,
        )

    # ---------------------------------------------------------------- assets

    def list_sites(self) -> List[Dict[str, Any]]:
        """Wiki.js 2 is single-site; reported as one entry for symmetry."""
        host = self.url.split('://', 1)[-1].split('/', 1)[0]
        return [{'id': None, 'hostname': host, 'title': 'Wiki.js 2 (single site)',
                 'isEnabled': True}]

    def get_asset_folders(self, parent_folder_id: int = 0) -> List[Dict[str, Any]]:
        """List asset folders below ``parent_folder_id`` (0 = root)."""
        data = self.graphql(
            """
            query AssetFolders($parentFolderId: Int!) {
              assets { folders(parentFolderId: $parentFolderId) { id slug name } }
            }
            """,
            {'parentFolderId': parent_folder_id},
            operation_name='AssetFolders',
        )
        return (data.get('assets') or {}).get('folders') or []

    def ensure_asset_folder(self, folder: Optional[str]) -> Optional[int]:
        """Resolve (creating if needed) a possibly nested asset folder path.

        Returns:
            The folder id, or None for the asset root.
        """
        if not folder:
            return None

        parent_id = 0
        for segment in [s for s in folder.strip('/').split('/') if s]:
            existing = next(
                (f for f in self.get_asset_folders(parent_id) if f.get('slug') == segment),
                None,
            )
            if existing:
                parent_id = int(existing['id'])
                continue

            self.graphql(
                """
                mutation CreateFolder($parentFolderId: Int!, $slug: String!, $name: String) {
                  assets {
                    createFolder(parentFolderId: $parentFolderId, slug: $slug, name: $name) {
                      responseResult { succeeded errorCode slug message }
                    }
                  }
                }
                """,
                {'parentFolderId': parent_id, 'slug': segment, 'name': segment},
                operation_name='CreateFolder',
            )
            created = next(
                (f for f in self.get_asset_folders(parent_id) if f.get('slug') == segment),
                None,
            )
            if not created:
                raise WikiJsError(f"Could not create Wiki.js asset folder '{segment}'")
            parent_id = int(created['id'])

        return parent_id or None

    def upload_asset(self, file_path: str, folder: Optional[str] = None) -> OperationResult:
        """Upload one asset through the Wiki.js 2.x ``POST /u`` endpoint.

        The endpoint requires a ``mediaUpload`` *form field* carrying JSON
        folder metadata alongside the ``mediaUpload`` *file* part, and answers
        with the plain text ``ok`` rather than JSON.
        """
        self.ensure_authenticated()

        path_obj = Path(file_path)
        if not path_obj.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        folder_id = self._folder_id_cache.get(folder or '', '__miss__')
        if folder_id == '__miss__':
            folder_id = self.ensure_asset_folder(folder)
            self._folder_id_cache[folder or ''] = folder_id

        with open(path_obj, 'rb') as fh:
            try:
                response = self.session.post(
                    f"{self.url}/u",
                    data={'mediaUpload': json.dumps({'folderId': folder_id or 0})},
                    files={'mediaUpload': (path_obj.name, fh, self._guess_mime(path_obj))},
                    timeout=max(self.timeout, 120),
                )
            except requests.exceptions.RequestException as exc:
                raise WikiJsError(f"Upload of '{path_obj.name}' failed: {exc}") from exc

        if response.status_code in (401, 403):
            raise WikiJsAuthError(
                f"Wiki.js refused the upload of '{path_obj.name}' (HTTP {response.status_code}). "
                "The API key's group needs the write:assets permission."
            )

        body = response.text.strip()
        if response.ok and body.lower().startswith('ok'):
            return OperationResult(succeeded=True, message='uploaded',
                                   path=self.asset_url(path_obj.name, folder))

        message = body[:300] or f"HTTP {response.status_code}"
        try:
            message = response.json().get('message', message)
        except ValueError:
            pass
        return OperationResult(succeeded=False, message=message, error_code=response.status_code)


class WikiJsClientV3(BaseWikiJsClient):
    """Client for Wiki.js 3.x ("vega")."""

    api_version = 3
    default_graphql_path = V3_GRAPHQL_PATH

    def connect(self) -> Dict[str, Any]:
        """Verify the API key and resolve the target site UUID."""
        data = self.graphql(
            'query Sites { sites { id hostname title isEnabled } }',
            operation_name='Sites',
        )
        sites = data.get('sites') or []
        if not sites:
            raise WikiJsError("Wiki.js 3 reported no sites; cannot determine the target site.")

        def known_sites() -> str:
            return ', '.join(f"{s.get('hostname')} [{s.get('id')}]" for s in sites)

        if self.site_id:
            site = next((s for s in sites if str(s.get('id')) == str(self.site_id)), None)
            if not site:
                raise WikiJsError(
                    f"Site id '{self.site_id}' does not exist on this server. "
                    f"Available sites: {known_sites()}"
                )
        elif self.site_hostname:
            wanted = self.site_hostname.strip().lower()
            site = next(
                (s for s in sites if (s.get('hostname') or '').lower() == wanted), None
            )
            if not site:
                raise WikiJsError(
                    f"No Wiki.js site is served on hostname '{self.site_hostname}'. "
                    f"Available sites: {known_sites()}"
                )
            self.site_id = str(site['id'])
        else:
            # Fall back to the site matching the URL the client was given.
            host = self.url.split('://', 1)[-1].split('/', 1)[0].split(':', 1)[0]
            site = next(
                (s for s in sites if (s.get('hostname') or '').lower() == host.lower()), None
            )
            if not site:
                site = next((s for s in sites if s.get('isEnabled')), sites[0])
            self.site_id = str(site['id'])
            if len(sites) > 1:
                self.logger.warning(
                    f"This Wiki.js 3 server hosts {len(sites)} sites and none matches "
                    f"'{host}'; using '{site.get('hostname')}' [{self.site_id}]. "
                    f"Pass --site-hostname or --site-id to choose. Sites: {known_sites()}"
                )

        self.site_hostname = site.get('hostname')
        self.logger.info(
            f"Connected to Wiki.js 3 (API v3) at {self.url}, "
            f"site '{site.get('title') or self.site_hostname}' [{self.site_id}]"
        )
        return {'api_version': 3, 'site_id': self.site_id, 'site': site}

    def list_sites(self) -> List[Dict[str, Any]]:
        """List the sites hosted by this Wiki.js 3 server.

        A multi-site Wiki.js 3 serves each site on its own hostname, but the
        GraphQL API lives on the main instance only; the site a page goes to is
        chosen with ``siteId``, not by changing the URL.
        """
        data = self.graphql(
            'query Sites { sites { id hostname title isEnabled } }',
            operation_name='Sites',
        )
        return data.get('sites') or []

    def _require_site(self) -> str:
        if not self.site_id:
            self.connect()
        return str(self.site_id)

    def list_pages(self, locale: Optional[str] = None) -> List[Dict[str, Any]]:
        data = self.graphql(
            """
            query ListPages($locale: String) {
              pages(locale: $locale, orderBy: PATH, orderByDirection: ASC) {
                id
                path
                title
                locale
              }
            }
            """,
            {'locale': locale or self.locale},
            operation_name='ListPages',
        )
        pages = data.get('pages') or []
        self.logger.debug(f"Wiki.js reports {len(pages)} existing pages")
        return [{**p, 'id': str(p['id'])} for p in pages if p.get('id') is not None]

    def get_page_by_path(self, path: str, locale: Optional[str] = None) -> Optional[Dict[str, Any]]:
        site_id = self._require_site()
        full_path = f"{locale or self.locale}/{path.strip('/')}"
        try:
            data = self.graphql(
                """
                query GetPage($siteId: UUID!, $path: String!) {
                  pageByPath(siteId: $siteId, path: $path) {
                    id
                    path
                    title
                    content
                  }
                }
                """,
                {'siteId': site_id, 'path': full_path},
                operation_name='GetPage',
            )
            page = data.get('pageByPath')
            return {**page, 'id': str(page['id'])} if page else None
        except WikiJsPageNotFound:
            return None

    def create_page(
        self,
        content: str,
        description: str,
        path: str,
        title: str,
        tags: Optional[List[str]] = None,
        is_published: bool = True,
        locale: Optional[str] = None,
        editor: str = 'markdown',
        **_ignored,
    ) -> OperationResult:
        data = self.graphql(
            """
            mutation CreatePage(
              $content: String!, $description: String!, $editor: String!,
              $locale: String!, $path: String!, $publishState: PagePublishState!,
              $siteId: UUID!, $tags: [String!], $title: String!
            ) {
              createPage(
                content: $content, description: $description, editor: $editor,
                isBrowsable: true, isSearchable: true,
                locale: $locale, path: $path, publishState: $publishState,
                siteId: $siteId, tags: $tags, title: $title
              ) {
                operation { succeeded slug message }
                page { id path title }
              }
            }
            """,
            {
                'content': content,
                'description': description or f"Migrated from MediaWiki: {title}",
                'editor': editor,
                'locale': locale or self.locale,
                'path': path.strip('/'),
                'publishState': 'published' if is_published else 'draft',
                'siteId': self._require_site(),
                'tags': tags or [],
                'title': title,
            },
            operation_name='CreatePage',
        )
        return self._to_result(data.get('createPage') or {})

    def update_page(
        self,
        page_id: Any,
        content: str,
        description: str,
        path: str,
        title: str,
        tags: Optional[List[str]] = None,
        is_published: bool = True,
        locale: Optional[str] = None,
        editor: str = 'markdown',
        **_ignored,
    ) -> OperationResult:
        # Wiki.js 3 takes a patch object and does not move pages on update;
        # `path` is therefore not part of the patch (see movePage for that).
        patch: Dict[str, Any] = {
            'content': content,
            'description': description or f"Migrated from MediaWiki: {title}",
            'title': title,
            'publishState': 'published' if is_published else 'draft',
            'tags': tags or [],
            'reasonForChange': 'MediaWiki migration',
        }
        data = self.graphql(
            """
            mutation UpdatePage($id: UUID!, $patch: PageUpdateInput!) {
              updatePage(id: $id, patch: $patch) {
                operation { succeeded slug message }
                page { id path title }
              }
            }
            """,
            {'id': str(page_id), 'patch': patch},
            operation_name='UpdatePage',
        )
        return self._to_result(data.get('updatePage') or {})

    @staticmethod
    def _to_result(payload: Dict[str, Any]) -> OperationResult:
        operation = payload.get('operation') or {}
        page = payload.get('page') or {}
        return OperationResult(
            succeeded=bool(operation.get('succeeded')),
            message=operation.get('message') or '',
            # Wiki.js 3's Operation type exposes no numeric errorCode.
            error_code=None,
            slug=operation.get('slug') or '',
            page_id=str(page['id']) if page.get('id') is not None else None,
            path=page.get('path'),
            raw=payload,
        )

    # ---------------------------------------------------------------- assets

    def upload_asset(self, file_path: str, folder: Optional[str] = None) -> OperationResult:
        """Upload one asset with the GraphQL multipart request specification.

        Wiki.js 3 creates the target folder on the fly when ``folderPath`` is
        given together with ``locale`` and ``siteId``.
        """
        self.ensure_authenticated()

        path_obj = Path(file_path)
        if not path_obj.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        query = """
            mutation UploadAssets(
              $folderPath: String, $locale: String, $siteId: UUID, $files: [Upload!]!
            ) {
              uploadAssets(folderPath: $folderPath, locale: $locale, siteId: $siteId, files: $files) {
                operation { succeeded slug message }
              }
            }
        """
        variables: Dict[str, Any] = {
            'folderPath': (folder or '').strip('/') or None,
            'locale': self.locale,
            'siteId': self._require_site(),
            'files': [None],
        }

        from requests_toolbelt.multipart.encoder import MultipartEncoder

        with open(path_obj, 'rb') as fh:
            encoder = MultipartEncoder(
                fields={
                    'operations': json.dumps({'query': query, 'variables': variables}),
                    'map': json.dumps({'0': ['variables.files.0']}),
                    '0': (path_obj.name, fh, self._guess_mime(path_obj)),
                }
            )
            try:
                response = self.session.post(
                    self.graphql_url,
                    data=encoder,
                    headers={
                        'Content-Type': encoder.content_type,
                        'x-apollo-operation-name': 'UploadAssets',
                    },
                    timeout=max(self.timeout, 120),
                )
            except requests.exceptions.RequestException as exc:
                raise WikiJsError(f"Upload of '{path_obj.name}' failed: {exc}") from exc

        if response.status_code in (401, 403):
            raise WikiJsAuthError(
                f"Wiki.js refused the upload of '{path_obj.name}' (HTTP {response.status_code}). "
                "The API key's group needs the write:assets permission."
            )

        try:
            body = response.json()
        except ValueError:
            return OperationResult(
                succeeded=False,
                message=f"HTTP {response.status_code}: {response.text[:300]}",
                error_code=response.status_code,
            )

        if body.get('errors'):
            messages = '; '.join(str(e.get('message', e)) for e in body['errors'])
            return OperationResult(succeeded=False, message=messages)

        operation = (((body.get('data') or {}).get('uploadAssets')) or {}).get('operation') or {}
        return OperationResult(
            succeeded=bool(operation.get('succeeded')),
            message=operation.get('message') or '',
            slug=operation.get('slug') or '',
            path=self.asset_url(path_obj.name, folder),
            raw=body,
        )

    def asset_url(self, filename: str, folder: Optional[str] = None) -> str:
        """Wiki.js 3 serves assets below the locale segment."""
        name = filename.lower().replace(' ', '_')
        parts = [self.locale]
        if folder:
            parts.append(folder.strip('/'))
        parts.append(name)
        return '/' + '/'.join(p for p in parts if p)


def detect_api_version(
    url: str,
    api_key: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> Tuple[int, str]:
    """Probe a Wiki.js server for its API version and GraphQL endpoint.

    Wiki.js 3 exposes a root-level ``sites`` query on ``/_graphql``, while
    Wiki.js 2 nests everything under ``pages``/``system`` on ``/graphql``. Both
    paths are tried for both shapes, because early Wiki.js 3 builds still used
    ``/graphql``.

    Returns:
        Tuple of (api version, GraphQL path).

    Raises:
        WikiJsAuthError: if the API key is rejected
        WikiJsError: if no endpoint answers either API shape
    """
    logger = setup_logger(__name__)

    attempts = [
        (3, V3_GRAPHQL_PATH, 'query Probe3 { sites { id hostname } }', 'Probe3'),
        (2, V2_GRAPHQL_PATH, 'query Probe2 { pages { list(limit: 1) { id } } }', 'Probe2'),
        (3, V2_GRAPHQL_PATH, 'query Probe3 { sites { id hostname } }', 'Probe3'),
        (2, V3_GRAPHQL_PATH, 'query Probe2 { pages { list(limit: 1) { id } } }', 'Probe2'),
    ]

    failures = []

    for version, path, query, operation in attempts:
        probe = BaseWikiJsClient(
            url, api_key, verify_ssl=verify_ssl, timeout=timeout, graphql_path=path
        )
        try:
            probe.graphql(query, operation_name=operation)
            logger.info(f"Detected Wiki.js {version}.x GraphQL API at {path}")
            return version, path
        except WikiJsAuthError:
            # The endpoint exists and answered; the key is the problem.
            raise
        except WikiJsError as exc:
            failures.append(f"v{version} at {path}: {exc}")
            logger.debug(f"Probe failed for v{version} at {path}: {exc}")

    raise WikiJsError(
        f"Could not determine the Wiki.js API version of {url}.\n  "
        + "\n  ".join(failures)
        + "\nSet WIKIJS_API_VERSION (2 or 3) and WIKIJS_GRAPHQL_PATH explicitly if "
          "the API lives somewhere else."
    )


def create_wikijs_client(
    url: str,
    api_key: str,
    api_version: str = 'auto',
    verify_ssl: bool = True,
    timeout: int = 60,
    locale: str = 'en',
    site_id: Optional[str] = None,
    site_hostname: Optional[str] = None,
    graphql_path: Optional[str] = None,
) -> BaseWikiJsClient:
    """Build the right client for a Wiki.js server.

    Args:
        url: Wiki.js base URL
        api_key: Wiki.js API key
        api_version: "auto" (probe the server), "2" or "3"
        verify_ssl: Verify TLS certificates
        timeout: Per-request timeout in seconds
        locale: Default page locale
        site_id: Wiki.js 3.x site UUID (optional)
        site_hostname: Wiki.js 3.x site hostname, used when no UUID is given
        graphql_path: Override the GraphQL endpoint path

    Returns:
        A connected :class:`WikiJsClientV2` or :class:`WikiJsClientV3`.
    """
    version = str(api_version or 'auto').strip().lower()
    resolved_path = graphql_path

    if version in ('auto', ''):
        resolved, detected_path = detect_api_version(url, api_key, verify_ssl=verify_ssl)
        resolved_path = graphql_path or detected_path
    elif version in ('2', '2.x', 'v2'):
        resolved = 2
    elif version in ('3', '3.x', 'v3'):
        resolved = 3
    else:
        raise ValueError(f"Unsupported WIKIJS_API_VERSION '{api_version}' (use auto, 2 or 3)")

    client_cls = WikiJsClientV3 if resolved == 3 else WikiJsClientV2
    client = client_cls(
        url=url,
        api_key=api_key,
        verify_ssl=verify_ssl,
        timeout=timeout,
        locale=locale,
        site_id=site_id,
        site_hostname=site_hostname,
        graphql_path=resolved_path,
    )

    if resolved == 2 and (site_id or site_hostname):
        client.logger.warning(
            "Wiki.js 2 has no multi-site support; the site selection is ignored. "
            "Point WIKIJS_URL at the right instance instead."
        )

    client.connect()
    return client


# Backwards-compatible alias: older scripts imported WikiJsClient directly.
WikiJsClient = WikiJsClientV2
