"""MediaWiki API client for MediaWiki to Wiki.js migration tool.

This module provides a wrapper around mwclient for MediaWiki API interactions,
including authentication, page listing, content retrieval, and image downloads.
"""

import mwclient
from typing import List, Dict, Optional, Any
from urllib.parse import urlparse

from ..models import WikiPage, ImageAsset, LinkReference, LinkType, DownloadStatus
from .auth_manager import MediaWikiAuthManager
from .logger import setup_logger


class MediaWikiClient:
    """Client for interacting with MediaWiki API.

    Wraps mwclient library with authentication management and
    support for MediaWiki 1.13.5+.
    """

    def __init__(self, url: str, username: str = '', password: str = '', timeout_seconds: int = 300, verify_ssl: bool = True):
        """Initialize MediaWiki client.

        Args:
            url: MediaWiki site URL (e.g., "https://wiki.example.com")
            username: Bot or admin username (optional, for private wikis)
            password: User password (optional, for private wikis)
            timeout_seconds: Authentication timeout threshold (default: 300 = 5 minutes)
            verify_ssl: Verify SSL certificates (default: True, set to False for self-signed certs)
        """
        self.url = url
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl
        self.auth_manager = MediaWikiAuthManager(timeout_seconds)
        self.site: Optional[mwclient.Site] = None
        self.logger = setup_logger(__name__)
        self.is_authenticated = False

        # Parse URL to get host and path
        parsed = urlparse(url)
        self.host = parsed.netloc
        self.path = parsed.path.rstrip('/') + '/'
        self.scheme = parsed.scheme

    def _build_connection_options(self):
        """Build the mwclient connection options and the optional TLS adapter.

        Returns:
            Tuple of (connection_options dict, HTTPAdapter or None).
        """
        connection_options = {}
        ssl_adapter = None

        if not self.verify_ssl:
            self.logger.warning("TLS certificate verification is DISABLED for MediaWiki")

            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

            import ssl
            from requests.adapters import HTTPAdapter

            class LegacySSLAdapter(HTTPAdapter):
                """Accepts the legacy TLS versions and ciphers of old servers."""

                def init_poolmanager(self, *args, **kwargs):
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                    context.set_ciphers('DEFAULT:@SECLEVEL=0')
                    kwargs['ssl_context'] = context
                    return super().init_poolmanager(*args, **kwargs)

            ssl_adapter = LegacySSLAdapter()
            connection_options['verify'] = False

        return connection_options, ssl_adapter

    def _mark_initialized_despite_version(self, exc):
        """Accept a MediaWiki older than mwclient's 1.16 floor.

        ``site_init`` populates the site info and the namespaces *before* it
        enforces the minimum version, so the connection is usable; only the
        version gate has to be bypassed.
        """
        self.logger.warning(f"MediaWiki version below mwclient's minimum: {exc}")
        self.logger.warning("Continuing anyway (legacy MediaWiki support)")
        self.site.initialized = True

    def login(self) -> bool:
        """Connect to the MediaWiki API, authenticating if credentials are set.

        On a read-protected wiki the API refuses every query - including the
        site info query - until the client has logged in, so the login request
        must come first. mwclient's ``Site.login()`` handles that case and runs
        ``site_init()`` itself once authenticated.

        Returns:
            True if the connection (and the login, when configured) succeeded.
        """
        try:
            self.logger.info(f"Connecting to MediaWiki at {self.url}")

            connection_options, ssl_adapter = self._build_connection_options()

            self.site = mwclient.Site(
                self.host,
                path=self.path,
                scheme=self.scheme,
                connection_options=connection_options or None,
                do_init=False,       # connect explicitly, after logging in
                force_login=False,
            )

            if ssl_adapter is not None:
                self.site.connection.mount('https://', ssl_adapter)

            if self.username and self.password:
                self.logger.info(f"Logging in as user: {self.username}")
                try:
                    # login() ends with site_init(), so no separate call is needed.
                    self.site.login(self.username, self.password)
                except mwclient.errors.MediaWikiVersionError as exc:
                    self._mark_initialized_despite_version(exc)

                self.auth_manager.store_session(self.site.connection.cookies)
                self.is_authenticated = True
                self.logger.info("Successfully authenticated with MediaWiki")
            else:
                self.logger.info("Connecting anonymously (no credentials provided)")
                try:
                    self.site.site_init()
                except mwclient.errors.MediaWikiVersionError as exc:
                    self._mark_initialized_despite_version(exc)
                except mwclient.errors.APIError as exc:
                    if str(getattr(exc, 'code', '')) in ('readapidenied', 'readdenied'):
                        self.logger.error(
                            "This wiki does not allow anonymous API access "
                            "(readapidenied). Set MEDIAWIKI_USERNAME and "
                            "MEDIAWIKI_PASSWORD in .env, or allow API reads on the "
                            "server with $wgGroupPermissions['*']['read'] = true;"
                        )
                        raise
                    raise
                self.is_authenticated = False

            if self.site.site:
                generator = self.site.site.get('generator', 'unknown')
                self.logger.info(f"Connected to {generator}")

            return True

        except mwclient.errors.LoginError as exc:
            self.logger.error(
                f"MediaWiki rejected the credentials for '{self.username}': {exc}"
            )
            self.auth_manager.clear_session()
            return False
        except Exception as exc:
            self.logger.error(f"Connection failed: {exc}")
            self.auth_manager.clear_session()
            return False

    @property
    def session(self):
        """The underlying :class:`requests.Session` used by mwclient.

        Image downloads reuse it so that they inherit the login cookies and the
        TLS settings (including the legacy-SSL adapter) of the API connection.
        """
        return getattr(self.site, 'connection', None) if self.site else None

    def ensure_authenticated(self):
        """Check authentication status and reconnect if needed.

        Raises:
            RuntimeError: If reconnection fails
        """
        if self.is_authenticated and self.auth_manager.is_timed_out():
            self.logger.warning("Authentication timeout detected, reconnecting...")
            if not self.login():
                raise RuntimeError("Failed to reconnect to MediaWiki")

        # Update last request time if authenticated
        if self.is_authenticated:
            self.auth_manager.mark_request()

    def list_all_pages(self, namespaces: Optional[List[int]] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Retrieve list of all pages from specified namespaces.

        Args:
            namespaces: List of namespace IDs to query (default: [0] for Main)
            limit: Maximum number of pages to retrieve (default: unlimited)

        Returns:
            List of page dictionaries with 'pageid', 'title', 'ns' fields
        """
        self.ensure_authenticated()

        if namespaces is None:
            namespaces = [0]  # Default to Main namespace

        self.logger.info(f"Listing pages from namespaces: {namespaces}")

        pages = []
        for ns in namespaces:
            self.logger.debug(f"Querying namespace {ns}")

            # Use allpages query
            for page in self.site.allpages(namespace=ns):
                pages.append({
                    'pageid': page.pageid,
                    'title': page.name,
                    'ns': ns
                })

                if limit and len(pages) >= limit:
                    break

            if limit and len(pages) >= limit:
                break

        self.logger.info(f"Found {len(pages)} pages")
        return pages

    def get_page_content(self, page_title: str) -> Optional[WikiPage]:
        """Fetch page content and metadata.

        Args:
            page_title: Page title to retrieve

        Returns:
            WikiPage object with content and metadata, or None if page not found
        """
        self.ensure_authenticated()

        try:
            page = self.site.pages[page_title]

            # Check if page exists (may not work on old MediaWiki versions)
            try:
                if not page.exists:
                    self.logger.warning(f"Page does not exist: {page_title}")
                    return None
            except (AttributeError, TypeError):
                # page.exists may not work on old MediaWiki - try to get text instead
                pass

            # Get page text (wikitext)
            text = page.text()

            # Get revision info. `max_items` replaces the deprecated `limit`,
            # which mwclient now warns about when combined with its chunk size.
            revisions = list(page.revisions(
                max_items=1, api_chunk_size=1, prop='timestamp|user|ids'
            ))
            if revisions:
                rev = revisions[0]
                created_at = rev.get('timestamp')
                author = rev.get('user')
                revision_id = str(rev.get('revid', ''))
            else:
                created_at = None
                author = None
                revision_id = None

            # Build page URL (self.url may or may not end with a slash)
            page_url = f"{self.url.rstrip('/')}/wiki/{page_title.replace(' ', '_')}"

            # Get namespace
            namespace = self._get_namespace_name(page.namespace)

            wiki_page = WikiPage(
                id=str(page.pageid),
                title=page_title,
                namespace=namespace,
                content=text or "",
                url=page_url,
                revision_id=revision_id,
                author=author,
                created_at=created_at
            )

            return wiki_page

        except Exception as e:
            self.logger.error(f"Error fetching page '{page_title}': {type(e).__name__}: {str(e)}")
            import traceback
            self.logger.debug(traceback.format_exc())
            return None

    def get_page_revision_id(self, page_title: str) -> Optional[str]:
        """Fetch only the latest revision id of a page.

        Used by an incremental export to decide whether a page changed, without
        downloading its content.

        Returns:
            The revision id as a string, or None if it cannot be determined.
        """
        self.ensure_authenticated()

        try:
            result = self.site.get(
                'query', titles=page_title, prop='revisions', rvprop='ids', rvlimit=1
            )
            for page in (result.get('query', {}).get('pages', {}) or {}).values():
                revisions = page.get('revisions') or []
                if revisions:
                    return str(revisions[0].get('revid', '')) or None
            return None

        except Exception as exc:
            self.logger.debug(f"Could not read the revision id of '{page_title}': {exc}")
            return None

    def get_page_links(self, page_title: str) -> List[str]:
        """Fetch internal links from a page.

        Args:
            page_title: Page title to get links from

        Returns:
            List of linked page titles
        """
        self.ensure_authenticated()

        try:
            page = self.site.pages[page_title]

            if not page.exists:
                return []

            # Get all links
            links = []
            for link in page.links():
                links.append(link.name)

            return links

        except Exception as e:
            self.logger.error(f"Error fetching links for '{page_title}': {e}")
            return []

    def get_page_categories(self, page_title: str) -> List[str]:
        """Fetch category memberships for a page.

        Args:
            page_title: Page title to get categories from

        Returns:
            List of category names (without "Category:" prefix)
        """
        self.ensure_authenticated()

        try:
            page = self.site.pages[page_title]

            if not page.exists:
                return []

            # Get categories
            categories = []
            for category in page.categories():
                # Remove "Category:" prefix
                cat_name = category.name
                if cat_name.startswith("Category:"):
                    cat_name = cat_name[9:]
                categories.append(cat_name)

            return categories

        except Exception as e:
            self.logger.error(f"Error fetching categories for '{page_title}': {e}")
            return []

    def get_page_images(self, page_title: str) -> List[str]:
        """Fetch the image names referenced by a page.

        Returns:
            Image names without the "File:" prefix.
        """
        self.ensure_authenticated()

        try:
            page = self.site.pages[page_title]

            images = []
            for image in page.images():
                name = image.name
                if ':' in name:
                    name = name.split(':', 1)[1]
                name = name.strip()
                if name and name not in images:
                    images.append(name)

            return images

        except Exception as exc:
            self.logger.error(f"Error fetching images for '{page_title}': {exc}")
            return []

    def get_image_info(self, image_filename: str, page_title: str = '') -> Optional[ImageAsset]:
        """Fetch an image's download URL and metadata.

        Args:
            image_filename: Image name, with or without the "File:" prefix
            page_title: Page that references the image (recorded on the asset)

        Returns:
            An :class:`ImageAsset`, or None if the image cannot be resolved.
        """
        self.ensure_authenticated()

        try:
            # mwclient's site.images[...] adds the "File:" prefix itself, so the
            # bare name must be passed in or the lookup becomes "File:File:...".
            name = image_filename.strip()
            if ':' in name:
                prefix, rest = name.split(':', 1)
                if prefix.lower() in ('file', 'image', 'immagine', 'datei', 'fichier', 'archivo'):
                    name = rest.strip()

            # MediaWiki treats "_" and " " as the same character in titles and
            # capitalises the first letter, so canonicalise before using the
            # name as an identity key (otherwise one file gets two exports).
            name = name.replace('_', ' ').strip()
            if name:
                name = name[0].upper() + name[1:]

            image = self.site.images[name]

            # `exists` triggers an API round-trip that some 1.1x wikis answer
            # oddly; a missing imageinfo is the reliable signal instead.
            try:
                image_info = image.imageinfo or {}
            except Exception as exc:
                self.logger.warning(f"No image info for 'File:{name}': {exc}")
                return None

            url = image_info.get('url', '')
            if not url:
                self.logger.warning(
                    f"Image has no download URL (deleted or remote?): File:{name}"
                )
                return None

            # Old MediaWiki returns a server-relative URL.
            if url.startswith('//'):
                url = f"{self.scheme}:{url}"
            elif url.startswith('/'):
                url = f"{self.scheme}://{self.host}{url}"

            return ImageAsset(
                original_filename=name,
                url=url,
                page_references=[page_title] if page_title else [],
                download_status=DownloadStatus.PENDING,
                content_type=image_info.get('mime', ''),
                size_bytes=image_info.get('size', 0) or None,
            )

        except Exception as exc:
            self.logger.error(f"Error fetching image info for '{image_filename}': {exc}")
            return None

    def _get_namespace_name(self, namespace_id: int) -> str:
        """Convert namespace ID to name.

        Args:
            namespace_id: Namespace numeric ID

        Returns:
            Namespace name (e.g., "Main", "User", "Help")
        """
        if namespace_id == 0:
            return "Main"

        namespace_map = {
            0: "Main",
            1: "Talk",
            2: "User",
            3: "User talk",
            4: "Project",
            5: "Project talk",
            6: "File",
            7: "File talk",
            8: "MediaWiki",
            9: "MediaWiki talk",
            10: "Template",
            11: "Template talk",
            12: "Help",
            13: "Help talk",
            14: "Category",
            15: "Category talk"
        }

        # Prefer the names the wiki itself reports (localised wikis differ).
        site_namespaces = getattr(self.site, 'namespaces', None) or {}
        name = site_namespaces.get(namespace_id)
        if name:
            return str(name)

        return namespace_map.get(namespace_id, f"Namespace{namespace_id}")
