#!/usr/bin/env python3
"""Transform an existing export from MediaWiki wikitext to Wiki.js markdown.

``export.py`` already transforms the pages it downloads. This script applies
the same transformation to an export directory that is already on disk, which
is useful to

* convert an export taken with ``--no-transform``;
* re-run the conversion after fixing a page by hand, or after exporting more
  pages so that more ``[[links]]`` can be resolved (``--force``);
* convert an export produced by an older version of the tool, which has no
  manifest and no front matter.

Only MediaWiki is unreachable here: the script works entirely offline, but it
does need Pandoc.
"""

import argparse
import sys
from datetime import datetime

from src.lib.config import load_config
from src.lib.logger import setup_logger, CSVErrorLogger
from src.lib.manifest import ExportManifest
from src.lib.storage_manager import StorageManager
from src.lib.transform_runner import bootstrap_manifest, transform_export
from src.models import MigrationReport


def parse_arguments() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Convert an existing MediaWiki export to Wiki.js markdown',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Transform everything that is still raw wikitext
  uv run python transform.py

  # Transform another export directory
  uv run python transform.py --source ./export_output

  # Preview the result without writing anything
  uv run python transform.py --dry-run

  # Re-transform every page, including the ones already converted
  uv run python transform.py --force

  # Try it on three pages first
  uv run python transform.py --limit 3
        """
    )

    parser.add_argument(
        '--source', type=str,
        help='Export directory to transform (overrides EXPORT_DIR)'
    )
    parser.add_argument(
        '--env-file', type=str,
        help='Path to the .env file to load (default: ./.env)'
    )
    parser.add_argument(
        '--path-prefix', type=str,
        help='Prefix for every generated Wiki.js path (overrides WIKIJS_PATH_PREFIX)'
    )
    parser.add_argument(
        '--asset-folder', type=str,
        help='Wiki.js asset folder used in the image links (overrides WIKIJS_ASSET_FOLDER)'
    )
    parser.add_argument(
        '--force', action='store_true',
        help='Re-transform pages that are already markdown'
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Show what would change without writing any file'
    )
    parser.add_argument(
        '--limit', type=int,
        help='Transform at most N pages'
    )
    parser.add_argument(
        '--verbose', '-v', action='store_true',
        help='Shorthand for --log-level DEBUG'
    )
    parser.add_argument(
        '--log-level', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Logging level (overrides LOG_LEVEL)'
    )

    return parser.parse_args()


def main():
    """Entry point."""
    args = parse_arguments()

    try:
        # Transforming is offline: neither MediaWiki nor Wiki.js is contacted.
        config = load_config(args.env_file, require_mediawiki=False, require_wikijs=False)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.source:
        config.set_export_dir(args.source)
    if args.path_prefix is not None:
        config.wikijs_path_prefix = args.path_prefix.strip('/')
    if args.asset_folder is not None:
        config.wikijs_asset_folder = args.asset_folder.strip('/')
    if args.log_level:
        config.log_level = args.log_level
    elif args.verbose:
        config.log_level = 'DEBUG'

    logger = setup_logger('transform', level=config.log_level)
    logger.info("=" * 78)
    logger.info("Content Transformation Tool (wikitext -> Wiki.js markdown)")
    logger.info("=" * 78)
    logger.info(f"Export dir:   {config.export_dir_path}")
    logger.info(f"Path prefix:  {config.wikijs_path_prefix or '(none)'}")
    logger.info(f"Asset folder: {config.wikijs_asset_folder or '(asset root)'}")

    if args.dry_run:
        logger.info("DRY-RUN MODE: no file will be written")

    if not config.export_dir_path.exists():
        logger.error(f"Export directory not found: {config.export_dir_path}")
        sys.exit(1)

    storage = StorageManager(config.export_dir_path)
    manifest = ExportManifest.load_or_new(config.export_dir_path)
    error_logger = CSVErrorLogger(config.export_dir_path / 'transform_errors.csv')

    if not storage.list_pages():
        logger.error(f"No markdown page found in {config.export_dir_path}")
        sys.exit(1)

    bootstrap_manifest(storage, manifest, config, logger)

    report = MigrationReport(
        operation='export',
        start_time=datetime.now(),
        status='in_progress',
        pages_total=len(manifest.pages),
    )

    try:
        succeeded, failed, skipped = transform_export(
            storage=storage,
            manifest=manifest,
            config=config,
            logger=logger,
            report=report,
            error_logger=error_logger,
            dry_run=args.dry_run,
            force=args.force,
            limit=args.limit,
        )
    except RuntimeError as exc:
        logger.error(str(exc))
        sys.exit(1)

    report.pages_succeeded = succeeded
    report.pages_failed = failed
    report.pages_skipped = skipped
    report.complete()

    if not args.dry_run:
        manifest.save()

    logger.info("")
    logger.info("=" * 78)
    logger.info("TRANSFORM SUMMARY")
    logger.info("=" * 78)
    logger.info(f"Pages transformed:    {succeeded}")
    logger.info(f"Pages failed:         {failed}")
    logger.info(f"Already markdown:     {skipped}")
    logger.info(f"Duration:             {report.duration_seconds():.1f}s")

    if report.errors:
        logger.warning(
            f"Errors: {len(report.errors)} "
            f"(see {config.export_dir_path / 'transform_errors.csv'})"
        )

    if not args.dry_run:
        logger.info(f"Manifest:             {manifest.path}")
        logger.info("Next step: uv run python import_wikijs.py --dry-run")

    logger.info("=" * 78)

    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
