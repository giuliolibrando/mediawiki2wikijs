"""Shared transformation phase for the MediaWiki to Wiki.js migration tool.

Both ``export.py`` (as its last phase) and ``transform.py`` (standalone, over
an export that already exists on disk) use the functions here, so a page is
converted exactly the same way either way.
"""

from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from ..models import MigrationReport, WikiPage
from .content_transformer import ContentTransformer
from .frontmatter import dumps as frontmatter_dumps, loads as frontmatter_loads
from .logger import CSVErrorLogger
from .manifest import ExportManifest, PageRecord
from .selection import extract_link_targets
from .slugify import sanitize_filename, wikijs_path
from .storage_manager import StorageManager


def bootstrap_manifest(
    storage: StorageManager,
    manifest: ExportManifest,
    config,
    logger,
) -> int:
    """Add the markdown files that the manifest does not know about yet.

    This makes an export directory produced by an older version of the tool -
    or one assembled by hand - usable by the transform and import phases.

    Returns:
        How many page records were added.
    """
    added = 0

    for file_path in storage.list_pages():
        relative = storage.relative(file_path)
        if manifest.page_by_file(relative):
            continue

        metadata, body = frontmatter_loads(file_path.read_text(encoding='utf-8'))
        content_format = str(metadata.get('content_format') or 'wikitext')

        namespace = str(
            metadata.get('namespace')
            or (file_path.parent.name if file_path.parent != storage.base_dir else 'Main')
        )
        title = str(metadata.get('title') or file_path.stem)

        manifest.put_page(PageRecord(
            title=title,
            namespace=namespace,
            source_id=str(metadata.get('source_id') or ''),
            source_url=str(metadata.get('source_url') or ''),
            revision_id=metadata.get('revision_id'),
            file=relative,
            wikijs_path=str(metadata.get('wikijs_path') or wikijs_path(
                title,
                namespace=namespace,
                prefix=config.wikijs_path_prefix,
                include_namespace=config.include_namespace_in_path,
            )),
            tags=list(metadata.get('tags') or []),
            # Recorded so that --filter-linked-from can walk the link graph
            # without re-reading every file.
            links=extract_link_targets(body, content_format),
            # Files with no recorded format are assumed to be raw wikitext:
            # transforming markdown twice is prevented by the front matter.
            content_format=content_format,
            exported_at=metadata.get('exported_at'),
        ))
        added += 1

    if added:
        logger.info(f"Indexed {added} page(s) that were not in the manifest")

    return added


def build_link_index(manifest: ExportManifest, config) -> Dict[str, str]:
    """Map every known MediaWiki title to its target Wiki.js path."""
    index: Dict[str, str] = {}

    for record in manifest.pages.values():
        target = record.wikijs_path or wikijs_path(
            record.title,
            namespace=record.namespace,
            prefix=config.wikijs_path_prefix,
            include_namespace=config.include_namespace_in_path,
        )
        index[record.title] = target
        index[record.title.replace('_', ' ')] = target
        # MediaWiki titles are case-insensitive on their first letter only.
        if record.title:
            index[record.title[0].upper() + record.title[1:]] = target
        # An export without front matter only knows the sanitized filename, so
        # "Chiavi ssh private/public" has to resolve through that spelling too.
        index.setdefault(sanitize_filename(record.title), target)

    return index


def make_transformer(
    manifest: ExportManifest,
    config,
    error_callback: Optional[Callable[[str, str, str], None]] = None,
) -> Tuple[ContentTransformer, Callable[[str], Optional[str]]]:
    """Build a transformer and the link resolver it should use.

    Returns:
        Tuple of (transformer, link resolver).
    """
    asset_folder = config.wikijs_asset_folder

    def asset_url(filename: str) -> str:
        return f"/{asset_folder}/{filename}" if asset_folder else f"/{filename}"

    transformer = ContentTransformer(
        error_callback=error_callback,
        path_prefix=config.wikijs_path_prefix,
        include_namespace=config.include_namespace_in_path,
        asset_url_builder=asset_url,
    )

    index = build_link_index(manifest, config)

    def resolve_link(title: str) -> Optional[str]:
        cleaned = (title or '').strip().replace('_', ' ')
        if not cleaned:
            return None
        return (
            index.get(title)
            or index.get(cleaned)
            or index.get(cleaned[0].upper() + cleaned[1:] if cleaned else cleaned)
            or index.get(sanitize_filename(cleaned))
        )

    return transformer, resolve_link


def transform_export(
    storage: StorageManager,
    manifest: ExportManifest,
    config,
    logger,
    report: Optional[MigrationReport] = None,
    error_logger: Optional[CSVErrorLogger] = None,
    dry_run: bool = False,
    force: bool = False,
    limit: Optional[int] = None,
) -> Tuple[int, int, int]:
    """Transform the exported pages into Wiki.js markdown, in place.

    Args:
        storage: Export directory
        manifest: Export manifest (updated in place, not saved)
        config: Loaded configuration
        logger: Logger
        report: Optional report to record errors in
        error_logger: Optional CSV error log
        dry_run: Do not write any file
        force: Re-transform pages already marked as markdown
        limit: Transform at most N pages

    Returns:
        Tuple of (succeeded, failed, skipped).

    Raises:
        RuntimeError: if Pandoc is not installed.
    """
    def on_error(page_title: str, error_type: str, message: str):
        if report is not None:
            report.add_error('', page_title, error_type, message)
        if error_logger is not None:
            error_logger.log_error('', page_title, error_type, message)

    transformer, resolve_link = make_transformer(manifest, config, on_error)
    image_mapping = manifest.image_mapping()

    # A page is transformed from its wikitext, and the export keeps only the
    # result: once a page is markdown its wikitext is gone. Running the
    # wikitext converter over markdown does not redo the conversion, it
    # corrupts the page a little more each time - links and images lost one
    # pass after another - so --force cannot reach those pages. Re-exporting
    # is what re-transforms them, because that fetches the wikitext again.
    already_markdown = [
        record for record in manifest.pages.values()
        if record.content_format == 'markdown'
    ]

    candidates: List[PageRecord] = sorted(
        (
            record for record in manifest.pages.values()
            if record.content_format != 'markdown'
        ),
        key=lambda record: record.key(),
    )

    if force and already_markdown:
        logger.warning(
            f"{len(already_markdown)} page(s) are already markdown and were left "
            f"alone: their wikitext is not in the export, so there is nothing to "
            f"transform again. To re-apply the transformation after changing it, "
            f"re-run the export, which fetches the wikitext from MediaWiki again."
        )

    skipped = len(manifest.pages) - len(candidates)

    if limit and len(candidates) > limit:
        candidates = candidates[:limit]

    if not candidates:
        logger.info("Every exported page is already markdown; nothing to transform")
        return 0, 0, skipped

    logger.info(f"Transforming {len(candidates)} page(s)")
    if image_mapping:
        logger.info(f"Rewriting references to {len(image_mapping)} image(s)")

    succeeded = failed = 0

    for index, record in enumerate(candidates, start=1):
        file_path = storage.base_dir / record.file

        if not file_path.exists():
            logger.warning(f"[{index}/{len(candidates)}] File missing: {record.file}")
            on_error(record.title, 'file_missing', f"{record.file} is in the manifest "
                                                   "but not on disk")
            failed += 1
            continue

        metadata, body = frontmatter_loads(file_path.read_text(encoding='utf-8'))

        page = WikiPage(
            id=record.source_id or record.key(),
            title=record.title,
            namespace=record.namespace,
            content=body,
            url=record.source_url or '',
            categories=list(record.tags or []),
            path=record.wikijs_path,
            content_format='wikitext',
        )

        logger.info(f"[{index}/{len(candidates)}] {record.title}")

        # Capture the link targets as titles, before Pandoc turns them into paths.
        wikitext_links = extract_link_targets(body, 'wikitext')
        if wikitext_links:
            record.links = wikitext_links

        if not transformer.transform_page(page, image_mapping, resolve_link):
            failed += 1
            continue

        record.tags = list(page.categories or [])
        record.wikijs_path = page.path or record.wikijs_path
        record.content_format = 'markdown'
        # The content changed, so a previous import's hash no longer applies.
        record.imported_hash = None

        if not dry_run:
            metadata.update({
                'title': page.title,
                'namespace': page.namespace,
                'wikijs_path': record.wikijs_path,
                'tags': record.tags,
                'content_format': 'markdown',
                'transformed_at': datetime.now().isoformat(timespec='seconds'),
            })
            file_path.write_text(
                frontmatter_dumps(metadata, page.content),
                encoding='utf-8',
            )

        succeeded += 1

    report_warnings(transformer, logger)

    logger.info(f"Transformation complete: {succeeded} succeeded, {failed} failed")
    return succeeded, failed, skipped


def report_warnings(transformer: ContentTransformer, logger):
    """Log the links that could not be resolved and the unexpanded templates."""
    if transformer.unresolved_links:
        top = sorted(transformer.unresolved_links.items(), key=lambda kv: -kv[1])[:10]
        logger.warning(
            f"{len(transformer.unresolved_links)} link target(s) are not part of this "
            "export; their links point at the computed path and may 404. "
            "Most frequent: " + ', '.join(f"{t} ({n}x)" for t, n in top)
        )

    if transformer.templates_seen:
        names = sorted(transformer.templates_seen)
        logger.warning(
            f"{len(names)} MediaWiki template(s) could not be expanded by Pandoc and "
            "were left in the text: " + ', '.join(names[:10])
            + (' ...' if len(names) > 10 else '')
        )
