#!/usr/bin/env python3
"""Import command-line interface for the MediaWiki to Wiki.js migration tool.

Imports an export directory into Wiki.js. Works against both Wiki.js 2.x and
Wiki.js 3.x: the API version is probed on connect, or pinned with
``WIKIJS_API_VERSION``.

The import is designed to be run more than once over the same export:

* images are uploaded before the pages, so the links resolve immediately
* an existing page is updated only when its content actually changed
  (tracked in ``export_manifest.json``), unless ``--force`` is given
* ``--resume`` continues an interrupted run from its checkpoint

Part of an export can be imported on its own, which is how one MediaWiki
holding several sections is spread over several Wiki.js sites::

    # the "Settore Basi Dati" section into its own site
    import_wikijs.py --filter-linked-from "Settore Basi Dati" \
        --site-hostname basidati.wiki.example.it

    # the "Settore WiFi" section into another one
    import_wikijs.py --filter-linked-from "Settore WiFi" \
        --site-hostname wifi.wiki.example.it

See ``--help`` for the other selectors (by title, namespace, tag or path).
"""

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

from src.lib.config import load_config
from src.lib.frontmatter import loads as frontmatter_loads
from src.lib.logger import setup_logger, CSVErrorLogger
from src.lib.manifest import ExportManifest, ImageRecord, PageRecord, content_hash
from src.lib.selection import PageSelector, SelectionCriteria, add_selection_arguments
from src.lib.slugify import wikijs_path
from src.lib.storage_manager import StorageManager
from src.lib.transform_runner import bootstrap_manifest
from src.lib.wikijs_client import (
    BaseWikiJsClient,
    WikiJsAuthError,
    WikiJsError,
    create_wikijs_client,
)
from src.models import Checkpoint, MigrationReport, WikiPage


def parse_arguments() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Import a MediaWiki export into Wiki.js (2.x or 3.x)',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Import with the settings from .env
  uv run python import_wikijs.py

  # Import a specific export directory
  uv run python import_wikijs.py --source ./export_output

  # See what would happen, without touching Wiki.js
  uv run python import_wikijs.py --dry-run

  # Pin the API version instead of probing it
  uv run python import_wikijs.py --api-version 3

  # Re-import everything, overwriting the pages in Wiki.js
  uv run python import_wikijs.py --force

  # Resume an interrupted import
  uv run python import_wikijs.py --resume

  # Pages only / images only
  uv run python import_wikijs.py --skip-images
  uv run python import_wikijs.py --images-only

  # Import one section only, into the Wiki.js site served on that hostname
  uv run python import_wikijs.py \\
      --filter-linked-from "Settore Basi Dati" \\
      --site-hostname basidati.wiki.example.it

  # List what a selection covers, without importing it
  uv run python import_wikijs.py --filter-tag reti --list-selection
        """
    )

    parser.add_argument(
        '--source', type=str,
        help='Export directory to import (overrides EXPORT_DIR)'
    )
    parser.add_argument(
        '--env-file', type=str,
        help='Path to the .env file to load (default: ./.env)'
    )

    parser.add_argument(
        '--api-version', choices=['auto', '2', '3'],
        help='Wiki.js API version (overrides WIKIJS_API_VERSION)'
    )
    parser.add_argument(
        '--site-id', type=str,
        help='Wiki.js 3.x target site UUID (overrides WIKIJS_SITE_ID)'
    )
    parser.add_argument(
        '--site-hostname', type=str,
        help='Wiki.js 3.x target site, selected by hostname instead of UUID'
    )
    parser.add_argument(
        '--graphql-path', type=str,
        help='Wiki.js 2 GraphQL endpoint path (default: /graphql)'
    )
    parser.add_argument(
        '--api-path', type=str,
        help='Wiki.js 3 REST API base path (default: /_api)'
    )
    parser.add_argument(
        '--locale', type=str,
        help='Wiki.js locale for the imported pages (overrides WIKIJS_LOCALE)'
    )
    parser.add_argument(
        '--path-prefix', type=str,
        help='Prefix for every imported page path (overrides WIKIJS_PATH_PREFIX)'
    )
    parser.add_argument(
        '--asset-folder', type=str,
        help='Wiki.js asset folder for the images (overrides WIKIJS_ASSET_FOLDER)'
    )

    collision_group = parser.add_mutually_exclusive_group()
    collision_group.add_argument(
        '--skip-existing', action='store_true',
        help='Never touch a page that already exists in Wiki.js'
    )
    collision_group.add_argument(
        '--force', action='store_true',
        help='Update existing pages even when the content is unchanged'
    )

    parser.add_argument(
        '--resume', action='store_true',
        help='Resume from the last import checkpoint'
    )
    parser.add_argument(
        '--checkpoint-frequency', type=int,
        help='Save a checkpoint every N pages (overrides CHECKPOINT_FREQUENCY)'
    )

    parser.add_argument(
        '--dry-run', action='store_true',
        help='Show what would be imported without changing Wiki.js'
    )
    parser.add_argument(
        '--skip-render', action='store_true',
        help="Wiki.js 3: do not ask the server to build each page's HTML. "
             "Pages then show up blank until something re-saves them."
    )
    scope_group = parser.add_mutually_exclusive_group()
    scope_group.add_argument(
        '--skip-images', action='store_true',
        help='Import the pages only'
    )
    scope_group.add_argument(
        '--images-only', action='store_true',
        help='Upload the images only'
    )
    parser.add_argument(
        '--limit', type=int,
        help='Import at most N pages'
    )

    parser.add_argument(
        '--verbose', '-v', action='store_true',
        help='Shorthand for --log-level DEBUG'
    )
    parser.add_argument(
        '--log-level', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Logging level (overrides LOG_LEVEL)'
    )

    add_selection_arguments(parser)
    parser.add_argument(
        '--list-selection', action='store_true',
        help='Print the selected pages and exit, without contacting Wiki.js'
    )
    parser.add_argument(
        '--list-sites', action='store_true',
        help='Print the Wiki.js sites (id and hostname) and exit; use one of '
             'the ids with --site-id'
    )

    return parser.parse_args()


def build_asset_url_map(
    manifest: ExportManifest,
    client,
    asset_folder: str,
) -> Dict[str, str]:
    """Map each asset URL written at export time to the one this server serves.

    The export has no Wiki.js to ask, so the transform writes a neutral
    ``/<folder>/<file>``. Where the file really lives is a property of the
    target: Wiki.js 2 serves it at exactly that path, while Wiki.js 3 serves it
    below ``/_files``. The real name is taken from the manifest, because Wiki.js
    sanitises what it stores and an upload conflict can rename a file.

    Returns:
        Mapping of old URL -> new URL, holding only the ones that differ.
    """
    folder = (asset_folder or '').strip('/')
    mapping: Dict[str, str] = {}

    for record in manifest.images.values():
        name = record.exported_filename or record.original_filename
        if not name:
            continue
        written = '/' + '/'.join(part for part in (folder, name) if part)
        served = record.wikijs_path or client.asset_url(name, folder or None)
        if served and served != written:
            mapping[written] = served

    return mapping


def retarget_assets(content: str, url_map: Dict[str, str]) -> str:
    """Point a page's markdown links at the asset URLs this server serves."""
    if not url_map or not content:
        return content

    # Match the target of a markdown link or image, so that a bare mention of
    # the same text in prose or in a code block is left alone.
    pattern = re.compile(r'(\]\()\s*(<?)([^)\s<>]+)(>?)([^)]*)(\))')

    def replace(match: 're.Match[str]') -> str:
        open_paren, lt, target, gt, rest, close = match.groups()
        new_target = url_map.get(target)
        if new_target is None:
            return match.group(0)
        return f"{open_paren}{lt}{new_target}{gt}{rest}{close}"

    return pattern.sub(replace, content)


def load_page_from_file(
    file_path: Path,
    storage: StorageManager,
    manifest: ExportManifest,
    path_prefix: str,
    include_namespace: bool,
    logger,
) -> Optional[WikiPage]:
    """Build a :class:`WikiPage` from an exported markdown file.

    Metadata is taken from the file's YAML front matter, falling back to the
    manifest and finally to the file name, so hand-written files and exports
    produced by older versions both import correctly.

    Returns:
        The page, or None if the file cannot be read.
    """
    try:
        relative = storage.relative(file_path)
        metadata, body = frontmatter_loads(file_path.read_text(encoding='utf-8'))
        record = manifest.page_by_file(relative)

        title = (
            metadata.get('title')
            or (record.title if record else None)
            or file_path.stem
        )
        namespace = (
            metadata.get('namespace')
            or (record.namespace if record else None)
            or (file_path.parent.name if file_path.parent != storage.base_dir else 'Main')
        )
        target_path = (
            metadata.get('wikijs_path')
            or (record.wikijs_path if record else None)
            or wikijs_path(
                title,
                namespace=namespace,
                prefix=path_prefix,
                include_namespace=include_namespace,
            )
        )

        tags = metadata.get('tags') or (record.tags if record else []) or []
        if isinstance(tags, str):
            tags = [tags]

        return WikiPage(
            id=relative,                      # stable across runs, unlike hash()
            title=str(title),
            namespace=str(namespace),
            content=body,
            url=str(metadata.get('source_url') or (record.source_url if record else '') or ''),
            categories=[str(tag) for tag in tags],
            path=str(target_path).strip('/'),
            content_format=str(metadata.get('content_format') or 'markdown'),
            source_file=relative,
            revision_id=metadata.get('revision_id'),
        )

    except OSError as exc:
        logger.error(f"Error reading '{file_path}': {exc}")
        return None


def import_page(
    client: BaseWikiJsClient,
    page: WikiPage,
    existing: Optional[Dict],
    force: bool,
    skip_existing: bool,
    dry_run: bool,
    record: Optional[PageRecord],
    locale: str,
    editor: str,
    logger,
    target_key: str = '',
) -> Tuple[bool, str, Optional[str]]:
    """Create or update one page in Wiki.js.

    Returns:
        Tuple of (success, status, wikijs page id). Status is one of
        'created', 'updated', 'skipped', 'unchanged', 'empty', 'dry-run' or
        'failed'.
    """
    description = f"Migrated from MediaWiki: {page.title}"
    new_hash = content_hash(page.content)

    # Wiki.js answers "A page cannot be empty" with HTTP 400, so a page that
    # is empty in MediaWiki - and some are - can never be imported. There is
    # nothing to push and nothing lost, so it is not a failure; pushing it
    # over an existing page would only empty that one.
    if not (page.content or '').strip():
        logger.info(f"Empty in MediaWiki, skipping: {page.title} (/{page.path})")
        return True, 'empty', str(existing.get('id')) if existing else None

    try:
        if existing:
            page_id = existing.get('id')

            if skip_existing:
                logger.info(f"Exists, skipping: {page.title} (/{page.path})")
                return True, 'skipped', str(page_id) if page_id else None

            # Unchanged since this target's last import: nothing to push.
            # The comparison is per target, because the same export can be
            # imported into several wikis, each at a different point.
            if (
                not force and record
                and record.import_state(target_key)['hash'] == new_hash
            ):
                logger.info(f"Unchanged, skipping: {page.title} (/{page.path})")
                return True, 'unchanged', str(page_id) if page_id else None

            if dry_run:
                logger.info(f"[DRY-RUN] Would update: {page.title} (/{page.path})")
                return True, 'dry-run', str(page_id) if page_id else None

            logger.info(f"Updating: {page.title} (/{page.path})")
            result = client.update_page(
                page_id=page_id,
                content=page.content,
                description=description,
                path=page.path,
                title=page.title,
                tags=page.categories or [],
                locale=locale,
                editor=editor,
            )

            if result.succeeded:
                return True, 'updated', result.page_id or (str(page_id) if page_id else None)

            logger.error(f"Failed to update '{page.title}': {result.message}")
            return False, 'failed', None

        if dry_run:
            logger.info(f"[DRY-RUN] Would create: {page.title} (/{page.path})")
            return True, 'dry-run', None

        logger.info(f"Creating: {page.title} (/{page.path})")
        result = client.create_page(
            content=page.content,
            description=description,
            path=page.path,
            title=page.title,
            tags=page.categories or [],
            locale=locale,
            editor=editor,
        )

        if result.succeeded:
            return True, 'created', result.page_id

        if result.is_duplicate:
            # Another page already occupies the path (different locale, casing,
            # or a page created outside this tool).
            logger.warning(
                f"Path /{page.path} is already taken in Wiki.js, skipping '{page.title}': "
                f"{result.message}"
            )
            return True, 'skipped', None

        logger.error(f"Failed to create '{page.title}': {result.message}")
        return False, 'failed', None

    except WikiJsAuthError:
        raise
    except WikiJsError as exc:
        logger.error(f"Error importing '{page.title}': {exc}")
        return False, 'failed', None


def import_images(
    client: BaseWikiJsClient,
    storage: StorageManager,
    manifest: ExportManifest,
    asset_folder: str,
    force: bool,
    dry_run: bool,
    error_logger: CSVErrorLogger,
    logger,
    only: Optional[set] = None,
) -> Tuple[int, int, int]:
    """Upload the exported images to Wiki.js.

    Args:
        client: Connected Wiki.js client
        storage: Export directory
        manifest: Export manifest (updated in place)
        asset_folder: Target Wiki.js asset folder
        force: Re-upload files already marked as uploaded
        dry_run: Do not upload anything
        error_logger: CSV error log
        logger: Logger
        only: Exported filenames to upload; None uploads every image

    Returns:
        Tuple of (uploaded, skipped, failed).
    """
    logger.info("")
    logger.info("=" * 78)
    logger.info("IMAGES")
    logger.info("=" * 78)

    image_files = storage.list_images()

    if only is not None:
        before = len(image_files)
        image_files = [f for f in image_files if f.name in only]
        logger.info(
            f"Restricted to the {len(image_files)} image(s) used by the selected "
            f"pages (of {before})"
        )

    if not image_files:
        logger.info("No image to upload")
        return 0, 0, 0

    by_filename = {
        record.exported_filename: record
        for record in manifest.images.values()
        if record.exported_filename
    }

    logger.info(
        f"Uploading {len(image_files)} file(s) to "
        f"{'/' + asset_folder if asset_folder else 'the asset root'}"
    )

    uploaded = skipped = failed = 0

    # Extensions Wiki.js reserves for pages, collected for one clear hint.
    page_extension_clashes: set = set()

    for index, image_file in enumerate(sorted(image_files), start=1):
        record = by_filename.get(image_file.name)

        if record and record.uploaded_at and not force:
            logger.debug(f"[{index}/{len(image_files)}] Already uploaded: {image_file.name}")
            skipped += 1
            continue

        if dry_run:
            logger.info(f"[{index}/{len(image_files)}] [DRY-RUN] Would upload: {image_file.name}")
            skipped += 1
            continue

        logger.info(f"[{index}/{len(image_files)}] Uploading: {image_file.name}")

        try:
            result = client.upload_asset(str(image_file), folder=asset_folder or None)
        except WikiJsAuthError:
            raise
        except (WikiJsError, FileNotFoundError) as exc:
            logger.error(f"Upload failed for '{image_file.name}': {exc}")
            error_logger.log_image_error(str(image_file), 'upload_failed', str(exc))
            failed += 1
            continue

        if result.succeeded:
            uploaded += 1
            target = record or ImageRecord(
                original_filename=image_file.name,
                exported_filename=image_file.name,
                file=storage.relative(image_file),
            )
            target.wikijs_path = result.path or client.asset_url(image_file.name, asset_folder or None)
            target.uploaded_at = datetime.now().isoformat(timespec='seconds')
            manifest.put_image(target)
        else:
            logger.warning(f"Upload rejected for '{image_file.name}': {result.message}")
            error_logger.log_image_error(str(image_file), 'upload_failed', result.message)
            failed += 1
            if 'page extension' in (result.message or ''):
                page_extension_clashes.add(image_file.suffix.lstrip('.').lower())

    logger.info(f"Images: {uploaded} uploaded, {skipped} skipped, {failed} failed")

    if page_extension_clashes:
        extensions = ', '.join(sorted(page_extension_clashes))
        logger.warning(
            f"Wiki.js reserves {extensions} for pages on this site, so files with "
            f"those extensions cannot be attachments. Remove them from the site's "
            f"page extensions (Administration -> the site -> Page Extensions) and "
            f"re-run with --images-only, or leave those files out. The tool cannot "
            f"change this itself: a personal access token is refused on every "
            f"administrative route, whatever its scopes."
        )

    return uploaded, skipped, failed


def main():
    """Entry point."""
    args = parse_arguments()

    try:
        # The import never talks to MediaWiki, so its settings stay optional.
        config = load_config(args.env_file, require_mediawiki=False)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.source:
        config.set_export_dir(args.source)
    if args.checkpoint_frequency:
        config.checkpoint_frequency = args.checkpoint_frequency
    if args.api_version:
        config.wikijs_api_version = args.api_version
    if args.site_id:
        config.wikijs_site_id = args.site_id
    if args.graphql_path:
        config.wikijs_graphql_path = args.graphql_path
    if args.api_path:
        config.wikijs_api_path = args.api_path
    if args.locale:
        config.wikijs_locale = args.locale
    if args.path_prefix is not None:
        config.wikijs_path_prefix = args.path_prefix.strip('/')
    if args.asset_folder is not None:
        config.wikijs_asset_folder = args.asset_folder.strip('/')
    if args.log_level:
        config.log_level = args.log_level
    elif args.verbose:
        config.log_level = 'DEBUG'

    logger = setup_logger('import', level=config.log_level)
    logger.info("=" * 78)
    logger.info("Wiki.js Import Tool")
    logger.info("=" * 78)
    logger.info(f"Target:      {config.wikijs_url}")
    logger.info(f"Export dir:  {config.export_dir_path}")
    logger.info(f"Locale:      {config.wikijs_locale}")

    if args.dry_run:
        logger.info("DRY-RUN MODE: Wiki.js will not be modified")

    if not config.export_dir_path.exists():
        logger.error(f"Export directory not found: {config.export_dir_path}")
        logger.error("Run export.py first, or pass --source.")
        sys.exit(1)

    storage = StorageManager(config.export_dir_path)
    manifest = ExportManifest.load_or_new(config.export_dir_path)
    error_logger = CSVErrorLogger(config.export_dir_path / 'import_errors.csv')

    page_files = storage.list_pages()
    if not page_files and not args.images_only:
        logger.error(f"No markdown page found in {config.export_dir_path}")
        sys.exit(1)

    if not manifest.pages and page_files:
        logger.warning(
            "No export_manifest.json in this directory: page metadata will be read "
            "from the files' front matter (or guessed from their names), and "
            "unchanged-page detection is unavailable for this run."
        )

    # Index any file the manifest does not know about, so that selection and
    # unchanged-detection work on exports made by older versions too.
    if page_files:
        bootstrap_manifest(storage, manifest, config, logger)

    # --- page selection (one MediaWiki section -> one Wiki.js site) ---------
    criteria = SelectionCriteria.from_args(args)
    selector = PageSelector(manifest, storage)
    selected_images: Optional[set] = None

    if not criteria.is_empty() or criteria.exclude_title_patterns:
        logger.info(f"Selection: {criteria.describe()}")

        try:
            selected_records = selector.select(criteria)
        except re.error as exc:
            logger.error(f"Invalid regular expression in a filter: {exc}")
            sys.exit(2)
        except FileNotFoundError as exc:
            logger.error(f"Filter list file not found: {exc}")
            sys.exit(2)

        if not selected_records:
            logger.error(
                "The selection matched no page. Check the filters against the "
                "titles in export_manifest.json, or run with --list-selection."
            )
            sys.exit(1)

        selected_files = {record.file for record in selected_records}
        before = len(page_files)
        page_files = [f for f in page_files if storage.relative(f) in selected_files]
        selected_images = selector.images_for(selected_records)

        logger.info(
            f"Selected {len(page_files)} of {before} page(s) and "
            f"{len(selected_images)} image(s)"
        )

        if args.list_selection:
            logger.info("")
            for record in selected_records:
                logger.info(f"  {record.title}  ->  /{record.wikijs_path}")
            logger.info("")
            logger.info(f"{len(selected_records)} page(s) selected; nothing was imported.")
            sys.exit(0)

    elif args.list_selection:
        logger.info("No filter given: every exported page would be imported")
        for record in sorted(manifest.pages.values(), key=lambda r: r.key()):
            logger.info(f"  {record.title}  ->  /{record.wikijs_path}")
        logger.info(f"{len(manifest.pages)} page(s) in the export; nothing was imported.")
        sys.exit(0)

    selected_relative = {storage.relative(f) for f in page_files}
    untransformed = [
        record for record in manifest.pages.values()
        if record.content_format == 'wikitext' and record.file in selected_relative
    ]
    if untransformed:
        logger.warning(
            f"{len(untransformed)} page(s) are still raw wikitext. Run "
            f"'uv run python transform.py' first, or they will be imported as-is."
        )

    logger.info("Connecting to Wiki.js...")
    try:
        client = create_wikijs_client(
            url=config.wikijs_url,
            api_key=config.wikijs_api_key,
            api_version=config.wikijs_api_version,
            verify_ssl=config.verify_ssl,
            timeout=config.request_timeout,
            locale=config.wikijs_locale,
            site_id=config.wikijs_site_id,
            site_hostname=args.site_hostname,
            graphql_path=config.wikijs_graphql_path,
            api_path=config.wikijs_api_path,
        )
    except WikiJsAuthError as exc:
        logger.error(str(exc))
        sys.exit(1)
    except (WikiJsError, ValueError) as exc:
        logger.error(f"Cannot connect to Wiki.js: {exc}")
        sys.exit(1)

    endpoint = client.api_path if client.api_version >= 3 else client.graphql_path
    logger.info(f"Wiki.js API: v{client.api_version} at {endpoint}")

    if args.list_sites:
        try:
            sites = client.list_sites()
        except WikiJsError as exc:
            logger.error(f"Could not list the sites: {exc}")
            sys.exit(1)

        logger.info("")
        logger.info(f"{len(sites)} site(s) on this server:")
        for site in sites:
            marker = ' <- default target' if str(site.get('id')) == str(
                getattr(client, 'site_id', None)
            ) else ''
            state = '' if site.get('isEnabled', True) else ' [disabled]'
            logger.info(
                f"  {site.get('hostname')}  id={site.get('id')}  "
                f"\"{site.get('title')}\"{state}{marker}"
            )
        logger.info("")
        logger.info("Pass --site-id <id> (or --site-hostname <hostname>) to choose "
                    "where the pages go. Nothing was imported.")
        sys.exit(0)

    checkpoint: Optional[Checkpoint] = None
    if args.resume:
        checkpoint = storage.load_checkpoint('import')
        if checkpoint:
            logger.info(
                f"Resuming import: {checkpoint.pages_processed} page(s) already processed"
            )
        else:
            logger.warning("No import checkpoint found; starting a fresh import")
    if checkpoint is None:
        checkpoint = Checkpoint.create_new('import', config.to_dict())

    images_uploaded = images_skipped = images_failed = 0

    # Images go first so that the pages' links resolve as soon as they appear.
    if not args.skip_images:
        try:
            images_uploaded, images_skipped, images_failed = import_images(
                client, storage, manifest, config.wikijs_asset_folder,
                args.force, args.dry_run, error_logger, logger,
                only=selected_images,
            )
        except WikiJsAuthError as exc:
            logger.error(str(exc))
            sys.exit(1)
        if not args.dry_run:
            manifest.save()

    renders_queued = 0

    pages_created = pages_updated = pages_skipped = pages_unchanged = pages_failed = 0
    pages_empty = 0
    report = MigrationReport(
        operation='import',
        start_time=datetime.now(),
        status='in_progress',
        pages_total=0,
    )

    if not args.images_only:
        if args.resume:
            before = len(page_files)
            page_files = [
                f for f in page_files if not checkpoint.should_skip(storage.relative(f))
            ]
            if before - len(page_files):
                logger.info(f"Skipping {before - len(page_files)} page(s) already processed")

        if args.limit and len(page_files) > args.limit:
            page_files = page_files[:args.limit]
            logger.info(f"Limited to {args.limit} page(s)")

        report.pages_total = len(page_files)

        logger.info("")
        logger.info("=" * 78)
        logger.info("PAGES")
        logger.info("=" * 78)

        # One bulk listing instead of a query per page: faster, and it cannot
        # mistake a failed request for a missing page.
        try:
            existing_pages = client.build_page_index(locale=config.wikijs_locale)
            logger.info(f"Wiki.js already holds {len(existing_pages)} page(s)")
        except WikiJsAuthError as exc:
            logger.error(str(exc))
            sys.exit(1)
        except WikiJsError as exc:
            logger.warning(f"Could not list the existing pages ({exc}); falling back to "
                           "a lookup per page")
            existing_pages = None

        # Where the images actually ended up, which only the target knows.
        # Which wiki this run writes to, for the manifest's per-target
        # bookkeeping. Known only now: a Wiki.js 3 site is resolved by
        # connect(), and --site-hostname does not name it directly.
        target_key = client.target_key

        asset_url_map = build_asset_url_map(manifest, client, config.wikijs_asset_folder)
        if asset_url_map:
            logger.info(
                f"Rewriting {len(asset_url_map)} asset URL(s) to the form this "
                f"server serves (e.g. {next(iter(asset_url_map.items()))[0]} -> "
                f"{next(iter(asset_url_map.items()))[1]})"
            )

        logger.info(f"Importing {len(page_files)} page(s)...")

        # Wiki.js 3 serves a stored render, not the source, and only its editor
        # produces one; a page written through the API arrives blank without
        # this. Wiki.js 2 renders on read, so it needs nothing.
        wants_render = client.api_version >= 3 and not args.skip_render and not args.dry_run
        renders_queued = 0
        render_unavailable = False

        interrupted = False

        try:
            for index, page_file in enumerate(page_files, start=1):
                logger.info(f"[{index}/{len(page_files)}] {page_file.name}")

                page = load_page_from_file(
                    page_file, storage, manifest,
                    config.wikijs_path_prefix, config.include_namespace_in_path, logger,
                )

                if not page:
                    pages_failed += 1
                    report.add_error('', str(page_file), 'load_failed',
                                     'Could not read the exported file')
                    error_logger.log_error('', str(page_file), 'load_failed',
                                           'Could not read the exported file')
                    continue

                # Before the hash is taken, so that a re-run of an unchanged
                # page still compares equal.
                page.content = retarget_assets(page.content, asset_url_map)

                record = manifest.page_by_file(page.source_file or '')

                if existing_pages is not None:
                    existing = existing_pages.get(page.path.strip('/').lower())
                else:
                    existing = client.get_page_by_path(page.path, locale=config.wikijs_locale)

                success, status, wikijs_id = import_page(
                    client=client,
                    page=page,
                    existing=existing,
                    force=args.force,
                    skip_existing=args.skip_existing,
                    dry_run=args.dry_run,
                    record=record,
                    locale=config.wikijs_locale,
                    editor=config.wikijs_editor,
                    logger=logger,
                    target_key=target_key,
                )

                if success:
                    if status == 'created':
                        pages_created += 1
                    elif status == 'updated':
                        pages_updated += 1
                    elif status == 'unchanged':
                        pages_unchanged += 1
                    elif status == 'skipped':
                        pages_skipped += 1
                    elif status == 'empty':
                        pages_empty += 1

                    checkpoint.mark_page_processed(page.id)

                    if not args.dry_run and status in ('created', 'updated'):
                        target = record or PageRecord(
                            title=page.title,
                            namespace=page.namespace,
                            file=page.source_file or storage.relative(page_file),
                            wikijs_path=page.path,
                            tags=list(page.categories or []),
                            content_format=page.content_format,
                        )
                        target.record_import(
                            target_key, wikijs_id, content_hash(page.content),
                            datetime.now().isoformat(timespec='seconds'),
                        )
                        manifest.put_page(target)

                        page_id = wikijs_id or target.import_state(target_key)['id']
                        if wants_render and page_id and not render_unavailable:
                            outcome = client.request_render(page_id)
                            if outcome.succeeded:
                                renders_queued += 1
                            else:
                                # One notice, not one per page: whatever stops
                                # the renderer stops it for all of them.
                                render_unavailable = True
                                logger.warning(
                                    f"Wiki.js could not be asked to render "
                                    f"'{page.title}': {outcome.message}. Pages will "
                                    f"look blank until each is opened and saved. "
                                    f"The server renders with the Puppeteer "
                                    f"extension; without it there is nothing to "
                                    f"build the HTML with."
                                )
                else:
                    pages_failed += 1
                    report.add_error(str(page.id), page.title, 'import_failed',
                                     f'Import failed (status: {status})')
                    error_logger.log_error(str(page.id), page.title, 'import_failed',
                                           f'Import failed (status: {status})')

                if not args.dry_run and index % config.checkpoint_frequency == 0:
                    storage.save_checkpoint(checkpoint)
                    manifest.save()
                    logger.debug(f"Checkpoint saved ({checkpoint.pages_processed} pages)")

        except KeyboardInterrupt:
            interrupted = True
            logger.warning("Import interrupted by the user")
        except WikiJsAuthError as exc:
            logger.error(str(exc))
            interrupted = True

        if not args.dry_run:
            storage.save_checkpoint(checkpoint)
            manifest.save()

        if interrupted:
            logger.info("Checkpoint saved; re-run with --resume to continue")
            sys.exit(130)

    report.pages_succeeded = pages_created + pages_updated
    report.pages_skipped = pages_skipped + pages_unchanged + pages_empty
    report.pages_failed = pages_failed
    report.images_total = images_uploaded + images_skipped + images_failed
    report.images_succeeded = images_uploaded
    report.images_failed = images_failed
    report.complete()

    if not args.dry_run and pages_failed == 0 and images_failed == 0:
        storage.delete_checkpoint('import')
        logger.debug("Import complete, checkpoint removed")

    logger.info("")
    logger.info("=" * 78)
    logger.info("IMPORT SUMMARY")
    logger.info("=" * 78)
    logger.info(f"Wiki.js API:      v{client.api_version}")
    logger.info(f"Pages created:    {pages_created}")
    logger.info(f"Pages updated:    {pages_updated}")
    logger.info(f"Pages unchanged:  {pages_unchanged}")
    if pages_empty:
        logger.info(f"Pages empty:      {pages_empty} (empty in MediaWiki)")
    logger.info(f"Pages skipped:    {pages_skipped}")
    logger.info(f"Pages failed:     {pages_failed}")
    if renders_queued:
        logger.info(f"Renders queued:   {renders_queued}")

    if not args.skip_images:
        logger.info(f"Images uploaded:  {images_uploaded}")
        logger.info(f"Images skipped:   {images_skipped}")
        logger.info(f"Images failed:    {images_failed}")

    logger.info(f"Duration:         {report.duration_seconds():.1f}s")

    if report.errors:
        logger.warning(
            f"Errors: {len(report.errors)} "
            f"(see {config.export_dir_path / 'import_errors.csv'})"
        )

    if not args.dry_run:
        report_path = config.export_dir_path / 'import_report.json'
        report.to_json(report_path)
        logger.info(f"Report:           {report_path}")

    logger.info("=" * 78)

    sys.exit(1 if (pages_failed or images_failed) else 0)


if __name__ == '__main__':
    main()
