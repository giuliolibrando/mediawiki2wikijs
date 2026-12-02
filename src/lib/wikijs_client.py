"""Wiki.js API clients for the MediaWiki to Wiki.js migration tool.

Wiki.js 2 and Wiki.js 3 do not merely differ in their schema: they expose two
different *kinds* of API, so the version has to be settled before anything else.

===================  ==========================================  =========================================
Operation            Wiki.js 2.x (GraphQL on ``/graphql``)       Wiki.js 3.x (REST below ``/_api``)
===================  ==========================================  =========================================
create a page        ``pages { create(...) }``                   ``POST /sites/{siteId}/pages``
update a page        ``pages { update(id: Int!, ...) }``         ``PATCH /sites/{siteId}/pages/{pageId}``
move a page          part of ``update``                          ``PUT /sites/{siteId}/pages/{pageId}/path``
read a page          ``pages { singleByPath(path:, locale:) }``  ``GET /sites/{siteId}/pages/{idOrHash}``
list pages           ``pages { list { ... } }``                  ``GET /sites/{siteId}/pages``
mutation result      ``responseResult { succeeded errorCode }``  ``{ok, message, page}``
upload an asset      ``POST /u`` (multipart)                     ``POST /sites/{siteId}/assets`` (raw body)
asset folders        ``assets { folders(parentFolderId:) }``     implicit, created from ``folderPath``
serve an asset       ``/<folder>/<file>``                        ``/_files/<folder>/<file>``
page identifier      integer                                     UUID
credential           API key                                     **personal access token**
===================  ==========================================  =========================================

Wiki.js 3.7 dropped GraphQL altogether - the backend is Fastify, and the server
publishes its own OpenAPI document at ``/_api/json`` (Swagger UI at ``/_api``).
Writes additionally need a personal access token rather than an API key, because
a page save records an author and an API key acts for a group, which has none.

Both majors are implemented behind one interface so that ``import_wikijs.py``
does not care which server it talks to. Use :func:`create_wikijs_client`, with
``api_version="auto"`` to probe the server.
"""

import json
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from urllib.parse import quote

from .auth_manager import WikiJsAuthManager
from .logger import setup_logger

# Wiki.js 2 mounts GraphQL on /graphql (Express). Pre-release Wiki.js 3 builds
# ("vega") served a GraphQL API on /_graphql; the released 3.x has none.
V2_GRAPHQL_PATH = '/graphql'
V3_GRAPHQL_PATH = '/_graphql'

# Wiki.js 3 serves its REST API below /_api and its files below /_files.
V3_API_PATH = '/_api'
V3_FILES_PATH = '/_files'

# Wiki.js 3 answers a write made with an API key rather than a personal access
# token with this. It is a credential-*kind* error, not a permission error, and
# no amount of group permissions will fix it, so it gets its own message.
V3_NEEDS_USER_TOKEN = 'use a personal access token instead'

# The mirror image: an administrative route refusing a personal access token.
# The two credentials reach disjoint parts of the API - an API key may list the
# sites but not write a page, a token may write a page but not list the sites -
# so neither of these is a permission that can be granted.
V3_NEEDS_API_KEY = 'cannot be used with a personal access token'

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
    default_api_path: str = V3_API_PATH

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
        api_path: Optional[str] = None,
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
            graphql_path: Override the Wiki.js 2 GraphQL endpoint path
            api_path: Override the Wiki.js 3 REST API base path
            timeout_seconds: Inactivity threshold before the session is refreshed
        """
        self.url = url.rstrip('/')
        self.graphql_path = '/' + (graphql_path or self.default_graphql_path).lstrip('/')
        self.graphql_url = f"{self.url}{self.graphql_path}"
        self.api_path = '/' + (api_path or self.default_api_path).strip('/')
        self.api_url = f"{self.url}{self.api_path}"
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
                "Only Wiki.js 2 serves GraphQL; Wiki.js 3 has a REST API below "
                "/_api instead, so on a 3.x server this path is expected to 404 "
                "- set WIKIJS_API_VERSION=3, or leave it on auto to be probed."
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

    def _auth_hint(self, response: requests.Response) -> str:
        """Explain an HTTP 401/403 in terms of the credential that caused it."""
        body = ''
        try:
            body = str((response.json() or {}).get('message') or '')
        except ValueError:
            body = response.text[:300]

        if V3_NEEDS_API_KEY in body:
            return (
                f"Wiki.js refused the request (HTTP {response.status_code}): {body}\n"
                "This is an administrative route, which a personal access token "
                "cannot reach whatever its scopes. Set WIKIJS_SITE_ID to the site "
                "you are importing into so that the site does not have to be looked "
                "up, or use an API key (Administration -> API) for read-only work "
                "such as --list-sites."
            )

        if V3_NEEDS_USER_TOKEN in body:
            return (
                f"Wiki.js refused the write (HTTP {response.status_code}): {body}\n"
                "Wiki.js 3 records an author on every page and asset it saves, and an "
                "API key acts for a group, which has none. Put a PERSONAL ACCESS TOKEN "
                "in WIKIJS_API_KEY instead: in Wiki.js, enable them under "
                "Administration -> Authentication, then create one under your account "
                "(Account -> Personal Access Tokens) with the 'pages:write' and "
                "'assets:write' scopes."
            )

        return (
            f"Wiki.js rejected the credential (HTTP {response.status_code})"
            f"{': ' + body if body else ''}. Check WIKIJS_API_KEY and that it grants "
            "write access to pages and assets."
        )

    def rest(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        allow_status: Tuple[int, ...] = (),
    ) -> Any:
        """Call a Wiki.js 3 REST route below :attr:`api_path` and return its JSON.

        Args:
            method: HTTP method
            path: Route below the API base, e.g. ``/sites``
            json_body: Request body, sent as JSON
            params: Query string parameters
            allow_status: Error statuses to return as a parsed body instead of
                raising, so that a caller can act on them - a create answering
                409 for a page that already exists, say.

        Raises:
            WikiJsAuthError: on HTTP 401/403
            WikiJsPageNotFound: on HTTP 404 for a route that exists
            WikiJsError: on any other transport or API error
        """
        self.ensure_authenticated()

        url = f"{self.api_url}/{path.lstrip('/')}"

        try:
            response = self.session.request(
                method,
                url,
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise WikiJsError(f"Cannot reach Wiki.js at {url}: {exc}") from exc

        if response.status_code in (401, 403):
            raise WikiJsAuthError(self._auth_hint(response))

        if response.status_code >= 500:
            raise WikiJsError(
                f"Wiki.js returned HTTP {response.status_code} for {method} {path}: "
                f"{response.text[:300]}"
            )

        body: Any = None
        if response.content:
            try:
                body = response.json()
            except ValueError:
                if response.ok:
                    raise WikiJsError(
                        f"Wiki.js returned a non-JSON response (HTTP "
                        f"{response.status_code}) for {method} {path}: "
                        f"{response.text[:300]}"
                    )

        if response.ok or response.status_code in allow_status:
            return body

        message = ''
        if isinstance(body, dict):
            message = str(body.get('message') or body.get('error') or '')
        message = message or response.text[:300]

        if response.status_code == 404:
            # Distinguish "no such route" - the signal that this is not a
            # Wiki.js 3 server at all - from "no such page".
            if isinstance(body, dict) and body.get('error') == 'Not Found' and not body.get('ok'):
                raise WikiJsError(
                    f"No Wiki.js 3 REST API at {self.api_url} (HTTP 404 for "
                    f"{method} {path}). Wiki.js 2 has no REST API; set "
                    f"WIKIJS_API_VERSION=2 for a 2.x server."
                )
            raise WikiJsPageNotFound(message or f"{method} {path} -> 404")

        raise WikiJsError(f"Wiki.js returned HTTP {response.status_code} for {method} {path}: {message}")

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _guess_mime(path: Path) -> str:
        mime, _ = mimetypes.guess_type(path.name)
        return mime or 'application/octet-stream'

    # ------------------------------------------------------- common contract

    @property
    def target_key(self) -> str:
        """Stable name of the wiki this client writes to.

        The manifest records what each target was last given under this key,
        so that one export imported into several wikis tracks each of them
        separately. Call it after ``connect()``: a Wiki.js 3 site is only
        known once the site has been resolved.
        """
        return f"{self.api_version}:{self.url.rstrip('/')}"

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
    """Client for Wiki.js 3.x.

    Wiki.js 3.7 has no GraphQL API: the backend is Fastify and every operation
    is an HTTP route below ``/_api``, described by the OpenAPI document the
    server itself serves at ``/_api/json`` (Swagger UI at ``/_api``).

    Writing requires a **personal access token**, not an API key. Wiki.js
    answers a page or asset write made with an API key with HTTP 401 and
    "API keys act for groups rather than for a user": saving a page records an
    author, and a group has none. Create the token under the user's profile
    (Account → Personal Access Tokens, enabled in Administration →
    Authentication) with the ``pages:write`` and ``assets:write`` scopes, and
    put it in ``WIKIJS_API_KEY``.
    """

    api_version = 3
    default_api_path = V3_API_PATH

    # Resolved by connect(); declared here so that a client used without
    # connecting first fails on the missing site, not on a missing attribute.
    site_title: Optional[str] = None
    _page_index: Optional[Dict[str, Dict[str, Any]]] = None

    # ------------------------------------------------------------- discovery

    @property
    def target_key(self) -> str:
        """The site, not the server: one Wiki.js 3 server hosts several."""
        return f"3:site:{self.site_id}" if self.site_id else f"3:{self.url.rstrip('/')}"

    def connect(self) -> Dict[str, Any]:
        """Verify the credential and resolve the target site.

        The site is looked up by id or hostname through a route a personal
        access token may use. Listing every site is administrative and closed
        to a token, so it is only the last resort - and the one case that
        needs it, "no site was named and the URL's own hostname is not a
        site", is also the one where guessing is worst.
        """
        named_id, named_hostname = self.site_id, self.site_hostname
        wanted = named_id or named_hostname or self._url_host()

        # A hostname the user typed has to be the hostname that comes back:
        # an unknown one is answered with the server's catch-all site, not a
        # 404, so a typo would import into whichever wiki answers for '*'.
        site = self._fetch_site(
            wanted,
            strict_hostname=bool(named_hostname and not named_id),
        )
        if site is None and not (named_id or named_hostname):
            # Nothing was named and the URL's hostname is not a site of its
            # own - a single-site server reached by an alias, say. Fall back
            # to the listing, which an API key can still do.
            site = self._only_or_first_site()

        if site is None:
            raise WikiJsError(
                f"No Wiki.js site matches '{wanted}' on this server. Pass the site "
                f"id or its hostname (WIKIJS_SITE_ID / --site-id / --site-hostname); "
                f"the admin area lists them under Sites."
            )

        self.site_id = str(site['id'])
        self.site_hostname = site.get('hostname') or self.site_hostname
        self.site_title = site.get('title') or self.site_hostname
        self._page_index = None

        if site.get('hostname') == '*' and not (named_id or named_hostname):
            # The server answers for '*' when no site claims this hostname,
            # so the pages would land in the fallback wiki, which on a
            # multi-site server is rarely the one that was meant.
            self.logger.warning(
                f"No site claims '{self._url_host()}', so this is the server's "
                f"catch-all site, '{self.site_title}' [{self.site_id}]. Set "
                f"WIKIJS_SITE_ID (or --site-id / --site-hostname) to import "
                f"into a specific wiki."
            )

        self.logger.info(
            f"Connected to Wiki.js 3 (REST API at {self.api_path}) on {self.url}, "
            f"site '{self.site_title}' [{self.site_id}]"
        )
        return {'api_version': 3, 'site_id': self.site_id, 'site': site}

    def _url_host(self) -> str:
        return self.url.split('://', 1)[-1].split('/', 1)[0].split(':', 1)[0]

    def _fetch_site(
        self,
        id_or_hostname: str,
        strict_hostname: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """One site, by id or by the hostname it is served on.

        Unlike listing the sites, this route is open to a personal access
        token, which is what makes --site-hostname usable with the credential
        that can actually write.

        Args:
            id_or_hostname: Site id, or a hostname the server answers on.
            strict_hostname: Refuse a site that is not served on exactly this
                hostname. An unknown id is a 404, but an unknown *hostname*
                is answered with the site that serves ``*``, so without this
                a mistyped hostname resolves to the wrong wiki.

        Raises:
            WikiJsError: if ``strict_hostname`` and the hostname is not served.
        """
        if not id_or_hostname:
            return None
        try:
            site = self.rest('GET', f'/sites/{quote(str(id_or_hostname), safe="")}')
        except WikiJsPageNotFound:
            return None
        if not (isinstance(site, dict) and site.get('id')):
            return None

        served = str(site.get('hostname') or '')
        if strict_hostname and served.lower() != str(id_or_hostname).lower():
            raise WikiJsError(
                f"No Wiki.js site is served on '{id_or_hostname}'. The server "
                f"answered with its catch-all site instead: "
                f"'{site.get('title')}' on '{served}' [{site.get('id')}]. "
                f"Wiki.js answers an unknown hostname with the site that serves "
                f"'*', so check the spelling - or pass the site id "
                f"(WIKIJS_SITE_ID / --site-id), which is checked exactly."
            )
        return site

    def _only_or_first_site(self) -> Optional[Dict[str, Any]]:
        """The site to use when none was named and the URL does not name one."""
        try:
            sites = self.list_sites()
        except WikiJsAuthError as exc:
            if V3_NEEDS_API_KEY not in str(exc):
                raise
            raise WikiJsError(
                f"No Wiki.js site is served on '{self._url_host()}', and this "
                "credential is a personal access token, which cannot list the "
                "sites to pick one. Set WIKIJS_SITE_ID (or pass --site-id / "
                "--site-hostname) to say where the pages go; the admin area "
                "lists the sites under Sites."
            ) from exc

        if not sites:
            return None

        site = next((s for s in sites if s.get('isEnabled')), sites[0])
        if len(sites) > 1:
            self.logger.warning(
                f"This server hosts {len(sites)} sites and none is served on "
                f"'{self._url_host()}'; defaulting to '{site.get('hostname')}' "
                f"[{site.get('id')}]. Set WIKIJS_SITE_ID to choose."
            )
        return site

    def list_sites(self) -> List[Dict[str, Any]]:
        """List the sites hosted by this Wiki.js 3 server.

        A multi-site Wiki.js 3 serves each site on its own hostname, but the
        REST API answers on every one of them: the site a page goes to is
        chosen by the ``siteId`` in the route, never by the hostname in
        ``WIKIJS_URL``.
        """
        sites = self.rest('GET', '/sites')
        return sites if isinstance(sites, list) else []

    def _require_site(self) -> str:
        if not self.site_id:
            self.connect()
        return str(self.site_id)

    def _site_path(self, suffix: str) -> str:
        return f"/sites/{self._require_site()}{suffix}"

    # --------------------------------------------------------------- pages

    # Wiki.js caps a search page at 100 results.
    SEARCH_PAGE_SIZE = 100

    def list_pages(self, locale: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every page of the target site, in one normalised shape.

        This goes through the search route rather than
        ``GET /sites/{siteId}/pages``: that one is documented as "not
        implemented yet - always answers with an empty list", and an empty
        index would make every page look new, so a second import would try to
        create them all again. A search with no query is filtered only by what
        is passed, which here is the locale, and is paged 100 at a time.
        """
        wanted = (locale or self.locale or '').lower()
        params: Dict[str, Any] = {
            'limit': self.SEARCH_PAGE_SIZE,
            'orderBy': 'path',
            'orderByDirection': 'asc',
        }
        if wanted:
            params['locales'] = wanted

        result: List[Dict[str, Any]] = []
        offset = 0
        while True:
            payload = self.rest(
                'GET', self._site_path('/pages/search'), params={**params, 'offset': offset},
            )
            batch = (payload or {}).get('results') or []
            for page in batch:
                if page.get('id') is None:
                    continue
                result.append({
                    **page,
                    'id': str(page['id']),
                    'path': self._clean_path(page.get('path')),
                })

            total = (payload or {}).get('totalHits')
            offset += len(batch)
            if not batch or (isinstance(total, int) and offset >= total):
                break
            if offset > 100_000:          # a runaway pager must not loop forever
                self.logger.warning("Stopped listing pages after 100000 results")
                break

        self.logger.debug(f"Wiki.js reports {len(result)} existing pages for locale '{wanted}'")
        return result

    def _clean_path(self, path: Optional[str]) -> str:
        """Strip a leading locale segment, which some routes include."""
        clean = (path or '').strip('/')
        prefix = f"{(self.locale or '').lower()}/"
        if prefix != '/' and clean.lower().startswith(prefix):
            clean = clean[len(prefix):]
        return clean

    def get_page_by_path(self, path: str, locale: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Look a page up by path.

        Wiki.js 3 addresses a single page by UUID or by the hash of its path,
        not by the path itself, so this resolves the path through the site's
        page listing (cached for the life of the client).
        """
        if self._page_index is None:
            self._page_index = self.build_page_index(locale=locale)
        return self._page_index.get(path.strip('/').lower())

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
        body = {
            'path': path.strip('/'),
            'title': title,
            'editor': editor,
            'content': content,
            'description': description or f"Migrated from MediaWiki: {title}",
            'locale': locale or self.locale,
            'publishState': 'published' if is_published else 'draft',
            'isBrowsable': True,
            'isSearchable': True,
        }
        if tags:
            body['tags'] = list(tags)

        payload = self.rest(
            'POST', self._site_path('/pages'), json_body=body, allow_status=(409,)
        )
        return self._to_result(payload)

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
        # Every field of a PATCH is optional. `path` is left out: the page was
        # found by that path, and a page is moved with PUT .../pages/{id}/path.
        body: Dict[str, Any] = {
            'title': title,
            'content': content,
            'description': description or f"Migrated from MediaWiki: {title}",
            'editor': editor,
            'publishState': 'published' if is_published else 'draft',
            'reasonForChange': 'MediaWiki migration',
        }
        if tags:
            body['tags'] = list(tags)

        payload = self.rest(
            'PATCH', self._site_path(f'/pages/{page_id}'), json_body=body
        )
        result = self._to_result(payload)
        if result.page_id is None:
            result.page_id = str(page_id)
        return result

    @staticmethod
    def _to_result(payload: Any) -> OperationResult:
        """Normalise ``{ok, message, page}`` into an :class:`OperationResult`."""
        if not isinstance(payload, dict):
            return OperationResult(succeeded=False, message=f"Unexpected response: {payload!r}")

        page = payload.get('page') or {}
        return OperationResult(
            succeeded=bool(payload.get('ok')),
            message=payload.get('message') or '',
            error_code=payload.get('statusCode') or payload.get('error'),
            slug=str(payload.get('error') or ''),
            page_id=str(page['id']) if page.get('id') is not None else None,
            path=page.get('path'),
            raw=payload,
        )

    def request_render(self, page_id: Any) -> OperationResult:
        """Ask Wiki.js to build a page's HTML from its source.

        Wiki.js 3 stores a page twice: the source, and the HTML the browser is
        actually served. Its markdown pipeline lives in the frontend, so the
        editor renders a page as it saves it and posts both halves. A page
        written through the API has no editor behind it, so it arrives with an
        empty render and shows up blank however correct its source is.

        This queues the server's own renderer, which drives that same frontend
        pipeline in a headless browser, so the result matches what the editor
        would have produced. It needs the Puppeteer extension and answers 503
        without it; the queue is drained one page at a time, so the call
        returns before the render exists.
        """
        try:
            payload = self.rest('POST', self._site_path(f'/pages/{page_id}/render'))
        except WikiJsError as exc:
            return OperationResult(succeeded=False, message=str(exc))

        if not isinstance(payload, dict):
            return OperationResult(succeeded=True, page_id=str(page_id))

        return OperationResult(
            succeeded=bool(payload.get('ok', True)),
            message=payload.get('message') or '',
            page_id=str(page_id),
            raw=payload,
        )
    # ---------------------------------------------------------------- assets

    def upload_asset(self, file_path: str, folder: Optional[str] = None) -> OperationResult:
        """Upload one asset.

        The body is the file itself - raw bytes with the file's own
        ``Content-Type``, not a multipart form - and the target folder is given
        as ``folderPath``, which Wiki.js creates if it does not exist.

        Wiki.js sanitises the name it stores and, depending on the site's
        upload-conflict setting, may rename the file (``name-1.ext``) or
        overwrite an existing one. The returned :class:`OperationResult` carries
        the path built from the name the server reports, never from the one that
        was sent, so that page content links to the file that actually exists.
        """
        self.ensure_authenticated()

        path_obj = Path(file_path)
        if not path_obj.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        params = {'fileName': path_obj.name, 'locale': self.locale}
        folder_path = (folder or '').strip('/')
        if folder_path:
            params['folderPath'] = folder_path

        url = f"{self.api_url}{self._site_path('/assets')}"

        try:
            with open(path_obj, 'rb') as fh:
                response = self.session.post(
                    url,
                    params=params,
                    data=fh,
                    headers={'Content-Type': self._guess_mime(path_obj)},
                    timeout=max(self.timeout, 120),
                )
        except requests.exceptions.RequestException as exc:
            raise WikiJsError(f"Upload of '{path_obj.name}' failed: {exc}") from exc

        if response.status_code in (401, 403):
            raise WikiJsAuthError(self._auth_hint(response))

        try:
            body = response.json()
        except ValueError:
            return OperationResult(
                succeeded=False,
                message=f"HTTP {response.status_code}: {response.text[:300]}",
                error_code=response.status_code,
            )

        if not body.get('ok'):
            return OperationResult(
                succeeded=False,
                message=body.get('message') or f"HTTP {response.status_code}",
                error_code=body.get('statusCode') or response.status_code,
                slug=str(body.get('error') or ''),
                raw=body,
            )

        asset = body.get('asset') or {}
        stored_name = asset.get('fileName') or path_obj.name
        stored_folder = asset.get('folderPath')
        if stored_folder is None:
            stored_folder = folder_path

        return OperationResult(
            succeeded=True,
            message=body.get('message') or '',
            page_id=str(asset['id']) if asset.get('id') is not None else None,
            path=self.asset_url(stored_name, stored_folder),
            raw=body,
        )

    def asset_url(self, filename: str, folder: Optional[str] = None) -> str:
        """Public URL of an asset: Wiki.js 3 serves files below ``/_files``."""
        parts = [V3_FILES_PATH.strip('/')]
        if folder:
            parts.append(folder.strip('/'))
        parts.append(filename)
        return '/' + '/'.join(p for p in parts if p)


def detect_api_version(
    url: str,
    api_key: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> Tuple[int, str]:
    """Probe a Wiki.js server for its API version and the path that serves it.

    The two majors are told apart by the kind of API they expose, not by a
    version string: Wiki.js 3 answers ``GET /_api/sites`` from its Fastify REST
    API, while Wiki.js 2 has no REST API and answers a nested ``pages { list }``
    query on ``/graphql``. Wiki.js 3 is probed first, because a 2.x server
    answers its 404 for ``/_api/sites`` quickly and unambiguously.

    Returns:
        Tuple of (api version, API path) - ``/_api`` for v3, ``/graphql`` for v2.

    Raises:
        WikiJsAuthError: if the key is rejected by an endpoint that exists
        WikiJsError: if no endpoint answers either API shape
    """
    logger = setup_logger(__name__)
    failures = []

    probe3 = BaseWikiJsClient(url, api_key, verify_ssl=verify_ssl, timeout=timeout)
    probe_url = f"{probe3.api_url}/sites"
    try:
        response = probe3.session.get(probe_url, timeout=timeout)
    except requests.exceptions.RequestException as exc:
        failures.append(f"v3 at {V3_API_PATH}: cannot reach {probe_url}: {exc}")
    else:
        # What matters is that the route exists, not that this credential may
        # use it. Listing the sites is an administrative route: an API key gets
        # 200, a personal access token 403, and neither answer comes from a
        # server without a REST API - only a 404 does.
        if response.status_code != 404:
            logger.info(f"Detected the Wiki.js 3 REST API at {V3_API_PATH}")
            return 3, V3_API_PATH
        failures.append(f"v3 at {V3_API_PATH}: HTTP 404 for GET /sites")
        logger.debug("No Wiki.js 3 REST API: GET /_api/sites answered 404")

    for path in (V2_GRAPHQL_PATH, V3_GRAPHQL_PATH):
        probe2 = BaseWikiJsClient(
            url, api_key, verify_ssl=verify_ssl, timeout=timeout, graphql_path=path
        )
        try:
            probe2.graphql('query Probe2 { pages { list(limit: 1) { id } } }', operation_name='Probe2')
            logger.info(f"Detected the Wiki.js 2 GraphQL API at {path}")
            return 2, path
        except WikiJsAuthError:
            raise
        except WikiJsError as exc:
            failures.append(f"v2 at {path}: {exc}")
            logger.debug(f"Wiki.js 2 GraphQL probe failed at {path}: {exc}")

    raise WikiJsError(
        f"Could not determine the Wiki.js API version of {url}.\n  "
        + "\n  ".join(failures)
        + "\nSet WIKIJS_API_VERSION (2 or 3) explicitly if the API lives somewhere else."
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
    api_path: Optional[str] = None,
) -> BaseWikiJsClient:
    """Build the right client for a Wiki.js server.

    Args:
        url: Wiki.js base URL
        api_key: Wiki.js API key (v2) or personal access token (v3)
        api_version: "auto" (probe the server), "2" or "3"
        verify_ssl: Verify TLS certificates
        timeout: Per-request timeout in seconds
        locale: Default page locale
        site_id: Wiki.js 3.x site UUID (optional)
        site_hostname: Wiki.js 3.x site hostname, used when no UUID is given
        graphql_path: Override the Wiki.js 2 GraphQL endpoint path
        api_path: Override the Wiki.js 3 REST API base path

    Returns:
        A connected :class:`WikiJsClientV2` or :class:`WikiJsClientV3`.
    """
    version = str(api_version or 'auto').strip().lower()

    if version in ('auto', ''):
        resolved, _ = detect_api_version(url, api_key, verify_ssl=verify_ssl)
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
        graphql_path=graphql_path,
        api_path=api_path,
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
