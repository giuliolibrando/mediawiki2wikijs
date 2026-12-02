#!/usr/bin/env python3
"""Export command-line interface for the MediaWiki to Wiki.js migration tool.

Exports pages, images and metadata from MediaWiki into a self-describing
export directory that ``import_wikijs.py`` can import repeatedly.

Each run updates ``export_manifest.json``, so a second export over the same
directory can skip the pages whose MediaWiki revision has not changed
(``--incremental``) and resume an interrupted run (``--resume``).
"""

import argparse
import sys
from datetime import datetime

from typing import Dict, List, Optional, Tuple

from src.lib.config import load_config
from src.lib.image_processor import ImageProcessor
from src.lib.link_traversal import LinkTraversal
from src.lib.logger import setup_logger, CSVErrorLogger
from src.lib.manifest import ExportManifest, ImageRecord, PageRecord
from src.lib.mediawiki_client import MediaWikiClient
from src.lib.slugify import wikijs_path
from src.lib.storage_manager import StorageManager
from src.lib.transform_runner import transform_export
from src.models import Checkpoint, ImageAsset, MigrationReport, WikiPage


def parse_arguments() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Export content from MediaWiki for migration to Wiki.js',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Export the Main namespace (settings from .env)
  uv run python export.py

  # Export several namespaces (0=Main, 10=Template, 14=Category)
  uv run python export.py --namespaces 0 10 14

  # Export from a starting page, following links two levels deep
  uv run python export.py --start-page "Pagina principale" --max-depth 2

  # See what would be exported, without writing anything
  uv run python export.py --dry-run

  # Re-export only the pages that changed since the last run
  uv run python export.py --incremental

  # Resume an interrupted export
  uv run python export.py --resume

  # Export into another directory, keeping the raw wikitext
  uv run python export.py --output ./export_wiki2 --no-transform
        """
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        '--namespaces', type=int, nargs='+',
        help='Namespace IDs to export (default: MEDIAWIKI_NAMESPACES, or 0=Main)'
    )
    mode_group.add_argument(
        '--start-page', type=str,
        help='Starting page for BFS link traversal'
    )

    parser.add_argument(
        '--max-depth', type=int, default=None,
        help='Maximum link depth for BFS traversal (-1 = unlimited)'
    )
    parser.add_argument(
        '--output', '-o', type=str,
        help='Export output directory (overrides EXPORT_DIR)'
    )
    parser.add_argument(
        '--env-file', type=str,
        help='Path to the .env file to load (default: ./.env)'
    )

    parser.add_argument(
        '--resume', action='store_true',
        help='Resume from the last export checkpoint'
    )
    parser.add_argument(
        '--incremental', action='store_true',
        help='Skip pages whose MediaWiki revision is unchanged since the last export'
    )
    parser.add_argument(
        '--checkpoint-frequency', type=int,
        help='Save a checkpoint every N pages (overrides CHECKPOINT_FREQUENCY)'
    )

    parser.add_argument(
        '--dry-run', action='store_true',
        help='Show what would be exported without writing any file'
    )
    parser.add_argument(
        '--skip-images', action='store_true',
        help='Do not download images'
    )
    parser.add_argument(
        '--limit', type=int,
        help='Export at most N pages'
    )

    transform_group = parser.add_mutually_exclusive_group()
    transform_group.add_argument(
        '--transform', action='store_true', default=None,
        help='Convert wikitext to Wiki.js markdown (default)'
    )
    transform_group.add_argument(
        '--no-transform', '--skip-transform', dest='no_transform', action='store_true',
        help='Keep the raw wikitext; run transform.py later'
    )

    parser.add_argument(
        '--log-level', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Logging level (overrides LOG_LEVEL)'
    )
    parser.add_argument(
        '--verbose', '-v', action='store_true',
        help='Shorthand for --log-level DEBUG'
    )

    return parser.parse_args()


def get_pages_to_export(
    client: MediaWikiClient,
    args: argparse.Namespace,
    default_namespaces: List[int],
    max_depth: int,
    logger,
) -> List[dict]:
    """Determine which pages to export.

    Returns:
        List of dicts with 'title' and 'depth' keys.
    """
    if args.start_page:
        logger.info(f"Using BFS traversal starting from: {args.start_page}")

        traversal = LinkTraversal(max_depth=max_depth)
        pages = traversal.get_pages_to_process(
            start_page=args.start_page,
            get_links_callback=client.get_page_links,
        )
        logger.info(f"BFS found {len(pages)} pages")
        return pages

    namespaces = args.namespaces or default_namespaces or [0]
    logger.info(f"Listing pages from namespaces: {namespaces}")

    pages_raw = client.list_all_pages(namespaces=namespaces, limit=args.limit)
    logger.info(f"Found {len(pages_raw)} pages")
    return [{'title': page['title'], 'depth': 0} for page in pages_raw]


def export_images_for_page(
    client: MediaWikiClient,
    storage: StorageManager,
    image_processor: ImageProcessor,
    manifest: ExportManifest,
    page_title: str,
    image_names: List[str],
    dry_run: bool,
    logger,
) -> Tuple[Dict[str, str], int]:
    """Download the images of one page, skipping files already on disk.

    Returns:
        Tuple of (mapping of original -> exported filename, failure count).
    """
    mapping: Dict[str, str] = {}
    failures = 0

    for name in image_names:
        asset: Optional[ImageAsset] = client.get_image_info(name, page_title=page_title)
        if not asset:
            failures += 1
            continue

        exported_name = image_processor.assign_filename(asset)
        mapping[asset.original_filename] = exported_name

        if dry_run:
            continue

        destination = storage.image_path(exported_name)
        known = manifest.images.get(asset.original_filename)

        # A file shared by several pages is downloaded once; a re-export only
        # re-downloads it when the size on the server changed.
        up_to_date = (
            destination.exists()
            and known is not None
            and known.status == 'downloaded'
            and (asset.size_bytes is None or destination.stat().st_size == asset.size_bytes)
        )

        if up_to_date:
            logger.debug(f"Image already exported: {exported_name}")
            asset.mark_downloaded(
                local_path=str(destination),
                size_bytes=destination.stat().st_size,
                content_type=asset.content_type or '',
            )
        elif not image_processor.download_image(asset, str(destination)):
            failures += 1

        manifest.put_image(ImageRecord(
            original_filename=asset.original_filename,
            exported_filename=exported_name,
            file=storage.relative(destination) if destination.exists() else '',
            source_url=asset.url,
            content_type=asset.content_type,
            size_bytes=asset.size_bytes,
            pages=[page_title],
            status=asset.download_status.value,
        ))

    return mapping, failures


def export_page(
    client: MediaWikiClient,
    storage: StorageManager,
    image_processor: ImageProcessor,
    manifest: ExportManifest,
    page_title: str,
    path_prefix: str,
    include_namespace: bool,
    skip_images: bool,
    dry_run: bool,
    logger,
) -> Optional[WikiPage]:
    """Export one page with its metadata and images.

    Returns:
        The exported page, or None on failure.
    """
    try:
        logger.debug(f"Fetching page: {page_title}")
        page = client.get_page_content(page_title)

        if not page:
            logger.warning(f"Page not found or unreadable: {page_title}")
            return None

        page.categories = client.get_page_categories(page_title)
        page.links = client.get_page_links(page_title)
        page.content_format = 'wikitext'
        page.path = wikijs_path(
            page.title,
            namespace=page.namespace,
            prefix=path_prefix,
            include_namespace=include_namespace,
        )

        image_names = [] if skip_images else client.get_page_images(page_title)
        page.images = list(image_names)

        logger.debug(
            f"{page_title}: {len(page.categories)} categories, "
            f"{len(page.links)} links, {len(image_names)} files"
        )

        if image_names:
            mapping, failures = export_images_for_page(
                client, storage, image_processor, manifest,
                page_title, image_names, dry_run, logger,
            )
            page.image_mapping = mapping
            if failures:
                logger.warning(f"{page_title}: {failures} file(s) could not be exported")

        # Claim a file and a path no other page uses: two MediaWiki titles can
        # reduce to the same ones, and whoever wrote second would win.
        preferred_file = storage.relative(storage.page_path(page, page.namespace))
        relative_file, page.path = manifest.reserve_page_slot(
            page.title, page.namespace, preferred_file, page.path,
        )
        if relative_file != preferred_file:
            logger.warning(
                f"'{page_title}' reduces to the same name as another page; "
                f"exporting it as {relative_file} -> /{page.path}"
            )

        if dry_run:
            logger.info(f"[DRY-RUN] Would export '{page_title}' to /{page.path}")
            return page

        storage.save_page_markdown(page, page.namespace, file_path=relative_file)
        page.source_file = relative_file
        logger.info(f"Exported '{page_title}' -> {relative_file}")

        manifest.put_page(PageRecord(
            title=page.title,
            namespace=page.namespace,
            source_id=page.id,
            source_url=page.url,
            revision_id=page.revision_id,
            file=relative_file,
            wikijs_path=page.path,
            tags=list(page.categories or []),
            links=list(page.links or []),
            images=sorted((page.image_mapping or {}).values()),
            content_format='wikitext',
            exported_at=datetime.now().isoformat(timespec='seconds'),
        ))

        return page

    except Exception as exc:
        logger.error(f"Error exporting page '{page_title}': {exc}")
        return None


def run_transform_phase(
    storage: StorageManager,
    manifest: ExportManifest,
    config,
    report: MigrationReport,
    error_logger: CSVErrorLogger,
    dry_run: bool,
    logger,
) -> Tuple[int, int]:
    """Convert every still-untransformed exported page to markdown.

    Returns:
        Tuple of (succeeded, failed).
    """
    logger.info("")
    logger.info("=" * 78)
    logger.info("TRANSFORMATION PHASE (wikitext -> Wiki.js markdown)")
    logger.info("=" * 78)

    succeeded, failed, _ = transform_export(
        storage=storage,
        manifest=manifest,
        config=config,
        logger=logger,
        report=report,
        error_logger=error_logger,
        dry_run=dry_run,
    )
    return succeeded, failed


def main():
    """Entry point."""
    args = parse_arguments()

    try:
        # The export never talks to Wiki.js, so its settings stay optional.
        config = load_config(args.env_file, require_wikijs=False)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.output:
        config.set_export_dir(args.output)
    if args.checkpoint_frequency:
        config.checkpoint_frequency = args.checkpoint_frequency
    if args.log_level:
        config.log_level = args.log_level
    elif args.verbose:
        config.log_level = 'DEBUG'

    max_depth = args.max_depth if args.max_depth is not None else config.max_link_depth
    do_transform = not args.no_transform

    logger = setup_logger('export', level=config.log_level)
    logger.info("=" * 78)
    logger.info("MediaWiki Export Tool")
    logger.info("=" * 78)
    logger.info(f"Source:      {config.mediawiki_url}")
    logger.info(f"Export dir:  {config.export_dir_path}")
    logger.info(f"Transform:   {'yes (wikitext -> markdown)' if do_transform else 'no (raw wikitext)'}")

    if args.dry_run:
        logger.info("DRY-RUN MODE: no file will be written")

    storage = StorageManager(config.export_dir_path)
    manifest = ExportManifest.load_or_new(config.export_dir_path)
    error_logger = CSVErrorLogger(config.export_dir_path / 'errors.csv')

    if manifest.pages:
        logger.info(f"Existing export found: {len(manifest.pages)} page(s) in the manifest")

    logger.info("Connecting to MediaWiki...")
    client = MediaWikiClient(
        url=config.mediawiki_url,
        username=config.mediawiki_username,
        password=config.mediawiki_password,
        verify_ssl=config.verify_ssl,
    )

    if not client.login():
        logger.error("Failed to connect to MediaWiki; see the errors above")
        sys.exit(1)

    image_processor = ImageProcessor(
        error_logger=error_logger,
        session=client.session,
        verify_ssl=config.verify_ssl,
        timeout=config.request_timeout,
    )
    # Keep the names already assigned by earlier runs stable.
    for record in manifest.images.values():
        if record.exported_filename:
            image_processor._assigned_names[record.exported_filename] = record.original_filename

    checkpoint: Optional[Checkpoint] = None
    if args.resume:
        checkpoint = storage.load_checkpoint('export')
        if checkpoint:
            logger.info(
                f"Resuming export: {checkpoint.pages_processed} page(s) already processed"
            )
        else:
            logger.warning("No export checkpoint found; starting a fresh export")
    if checkpoint is None:
        checkpoint = Checkpoint.create_new('export', config.to_dict())

    pages = get_pages_to_export(client, args, config.mediawiki_namespaces, max_depth, logger)

    if not pages:
        logger.warning("No pages found to export")
        sys.exit(0)

    if args.resume:
        before = len(pages)
        pages = [p for p in pages if not checkpoint.should_skip(p['title'])]
        if before - len(pages):
            logger.info(f"Skipping {before - len(pages)} page(s) already processed")

    if args.incremental:
        revisions = manifest.revision_index()
        before = len(pages)
        remaining = []
        for page_info in pages:
            known = revisions.get(page_info['title'])
            if known:
                current = client.get_page_revision_id(page_info['title'])
                if current and str(current) == str(known):
                    continue
            remaining.append(page_info)
        pages = remaining
        if before - len(pages):
            logger.info(f"Incremental: {before - len(pages)} page(s) unchanged, skipping")

    if args.limit and len(pages) > args.limit:
        pages = pages[:args.limit]
        logger.info(f"Limited to {args.limit} page(s)")

    report = MigrationReport(
        operation='export',
        start_time=datetime.now(),
        status='in_progress',
        pages_total=len(pages),
    )

    logger.info("")
    logger.info(f"Exporting {len(pages)} page(s)...")

    interrupted = False

    try:
        for index, page_info in enumerate(pages, start=1):
            page_title = page_info['title']
            logger.info(
                f"[{index}/{len(pages)}] {page_title} (depth={page_info.get('depth', 0)})"
            )

            page = export_page(
                client=client,
                storage=storage,
                image_processor=image_processor,
                manifest=manifest,
                page_title=page_title,
                path_prefix=config.wikijs_path_prefix,
                include_namespace=config.include_namespace_in_path,
                skip_images=args.skip_images,
                dry_run=args.dry_run,
                logger=logger,
            )

            if page:
                report.pages_succeeded += 1
                checkpoint.mark_page_processed(page_title)
            else:
                report.pages_failed += 1
                report.add_error('', page_title, 'export_failed', 'Failed to export page')
                error_logger.log_error('', page_title, 'export_failed', 'Failed to export page')

            if not args.dry_run and index % config.checkpoint_frequency == 0:
                storage.save_checkpoint(checkpoint)
                manifest.save()
                logger.debug(f"Checkpoint saved ({checkpoint.pages_processed} pages)")

    except KeyboardInterrupt:
        interrupted = True
        logger.warning("Export interrupted by the user")

    if not args.dry_run:
        storage.save_checkpoint(checkpoint)
        manifest.source = {
            'mediawiki_url': config.mediawiki_url,
            'namespaces': args.namespaces or config.mediawiki_namespaces,
            'start_page': args.start_page,
            'last_export': datetime.now().isoformat(timespec='seconds'),
        }
        # A record whose file is gone - a page renamed upstream, or one moved
        # off a name it used to clash on - would be imported as a missing file.
        for stale in manifest.prune_missing_pages():
            logger.info(f"Dropped '{stale.title}' from the manifest: {stale.file} is gone")
        manifest.save()

    if interrupted:
        logger.info("Checkpoint saved; re-run with --resume to continue")
        sys.exit(130)

    images = storage.list_images()
    report.images_total = len(images)
    report.images_succeeded = len(images)

    transform_failed = 0
    if do_transform and (report.pages_succeeded > 0 or any(
        r.content_format != 'markdown' for r in manifest.pages.values()
    )):
        try:
            _, transform_failed = run_transform_phase(
                storage, manifest, config, report, error_logger, args.dry_run, logger
            )
            if not args.dry_run:
                manifest.save()
        except RuntimeError as exc:
            # Pandoc missing: the export itself is still valid.
            logger.error(str(exc))
            logger.error("Pages were exported as raw wikitext; run transform.py once "
                         "Pandoc is installed.")
            transform_failed = len(manifest.pages)

    report.complete()

    if not args.dry_run and report.pages_failed == 0 and not transform_failed:
        storage.delete_checkpoint('export')
        logger.debug("Export complete, checkpoint removed")

    logger.info("")
    logger.info("=" * 78)
    logger.info("EXPORT SUMMARY")
    logger.info("=" * 78)
    logger.info(f"Pages exported:   {report.pages_succeeded}")
    logger.info(f"Pages failed:     {report.pages_failed}")
    logger.info(f"Images on disk:   {len(images)}")
    logger.info(f"Pages in export:  {len(manifest.pages)}")
    logger.info(f"Duration:         {report.duration_seconds():.1f}s")

    if report.errors:
        logger.warning(f"Errors: {len(report.errors)} (see {config.export_dir_path / 'errors.csv'})")

    if not args.dry_run:
        report_path = config.export_dir_path / 'export_report.json'
        report.to_json(report_path)
        logger.info(f"Report:           {report_path}")
        logger.info(f"Manifest:         {manifest.path}")

    logger.info("=" * 78)

    sys.exit(1 if report.pages_failed else 0)


if __name__ == '__main__':
    main()
