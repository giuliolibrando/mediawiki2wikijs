"""Export manifest for the MediaWiki to Wiki.js migration tool.

The manifest is the index of an export directory. It records, for every page,
where it came from (MediaWiki id, revision, URL), where it was written
(relative markdown file) and where it should go (Wiki.js path, tags), plus the
global image mapping.

It is what makes the tool usable across repeated runs:

* export  - compares MediaWiki revision ids against the previous manifest to
            skip pages that did not change (``--incremental``)
* transform - knows which files are still raw wikitext
* import  - knows the target path, tags and uploaded assets of every page, and
            records the Wiki.js page id and content hash so that a second
            import only pushes what actually changed
"""

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MANIFEST_VERSION = "2.0"
MANIFEST_FILENAME = "export_manifest.json"


def content_hash(text: str) -> str:
    """Stable hash of page content, used to detect changes between runs."""
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()[:32]


@dataclass
class PageRecord:
    """One exported page."""

    title: str
    namespace: str = "Main"
    source_id: str = ""
    source_url: str = ""
    revision_id: Optional[str] = None
    file: str = ""                       # relative to the export directory
    wikijs_path: str = ""
    tags: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    images: List[str] = field(default_factory=list)
    content_format: str = "wikitext"     # "wikitext" | "markdown"
    exported_at: Optional[str] = None
    # Import bookkeeping (filled in by import_wikijs.py). One export can be
    # imported into several wikis - one Wiki.js site per MediaWiki section,
    # say - and each of them is at a different point: a page already updated
    # in one still has to be pushed to the other, and its page id differs
    # between them. So the bookkeeping is kept per target, keyed by
    # ``WikiJsClient.target_key``. The three flat fields below mirror the last
    # import and are what a manifest written by an older version has; they are
    # the fallback for a target with no entry of its own.
    imports: Dict[str, Dict[str, Optional[str]]] = field(default_factory=dict)
    wikijs_id: Optional[str] = None
    imported_hash: Optional[str] = None
    imported_at: Optional[str] = None

    def import_state(self, target: str) -> Dict[str, Optional[str]]:
        """What is known about this page in one target wiki.

        Returns:
            Dict with 'hash', 'id' and 'at'; the values are None when this
            page was never imported into that target.
        """
        state = self.imports.get(target)
        if state is not None:
            return state
        # A manifest from before per-target bookkeeping, or one target that
        # has always been the only one. Reusing the flat fields cannot make
        # the import skip a page it should push: a page missing from a target
        # is created regardless of any hash.
        return {'hash': self.imported_hash, 'id': self.wikijs_id, 'at': self.imported_at}

    def record_import(
        self,
        target: str,
        page_id: Optional[str],
        content_hash_: Optional[str],
        at: Optional[str] = None,
    ):
        """Record that this page is now in ``target`` with this content."""
        at = at or datetime.now().isoformat(timespec='seconds')
        state = self.imports.setdefault(target, {})
        state.update({'hash': content_hash_, 'id': page_id or state.get('id'), 'at': at})
        self.imported_hash = content_hash_
        self.wikijs_id = page_id or self.wikijs_id
        self.imported_at = at

    def forget_imports(self):
        """Drop what every target was last given, because the content changed."""
        self.imports = {}
        self.imported_hash = None

    def key(self) -> str:
        """Stable identity of this page across runs.

        The exported file path is used rather than the MediaWiki page id so
        that hand-added files and re-numbered wikis still resume correctly.
        """
        return self.file or f"{self.namespace}/{self.title}"


@dataclass
class ImageRecord:
    """One exported image/asset."""

    original_filename: str
    exported_filename: str = ""
    file: str = ""                       # relative to the export directory
    source_url: str = ""
    content_type: Optional[str] = None
    size_bytes: Optional[int] = None
    pages: List[str] = field(default_factory=list)
    status: str = "pending"
    # Import bookkeeping
    wikijs_path: Optional[str] = None
    uploaded_at: Optional[str] = None


class ExportManifest:
    """Read/write access to ``export_manifest.json``."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)
        self.path = self.base_dir / MANIFEST_FILENAME
        self.version = MANIFEST_VERSION
        self.created_at: Optional[str] = None
        self.updated_at: Optional[str] = None
        self.source: Dict[str, Any] = {}
        self.pages: Dict[str, PageRecord] = {}
        self.images: Dict[str, ImageRecord] = {}
        # Slots handed out by reserve_page_slot(), so that two titles reducing
        # to one file name or one Wiki.js path cannot overwrite each other.
        self._claimed_files: Dict[str, str] = {}
        self._claimed_paths: Dict[str, str] = {}

    # ------------------------------------------------------------------ load

    @classmethod
    def load_or_new(cls, base_dir: Path) -> 'ExportManifest':
        """Load the manifest from disk, or return an empty one."""
        manifest = cls(base_dir)
        if manifest.path.exists():
            try:
                manifest._load()
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                # A corrupted manifest must not block a fresh run; it is an
                # index, not the source of truth for the content itself.
                manifest.pages = {}
                manifest.images = {}
                manifest._claimed_files = {}
                manifest._claimed_paths = {}
        return manifest

    def _load(self):
        with open(self.path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)

        self.version = data.get('version', MANIFEST_VERSION)
        self.created_at = data.get('created_at')
        self.updated_at = data.get('updated_at')
        self.source = data.get('source', {}) or {}

        known_page_fields = set(PageRecord.__dataclass_fields__)
        for raw in data.get('pages', []) or []:
            record = PageRecord(**{k: v for k, v in raw.items() if k in known_page_fields})
            self.pages[record.key()] = record

        known_image_fields = set(ImageRecord.__dataclass_fields__)
        for raw in data.get('images', []) or []:
            record = ImageRecord(**{k: v for k, v in raw.items() if k in known_image_fields})
            self.images[record.original_filename] = record

    # ------------------------------------------------------------------ save

    def save(self):
        """Write the manifest atomically."""
        now = datetime.now().isoformat(timespec='seconds')
        self.created_at = self.created_at or now
        self.updated_at = now

        data = {
            'version': MANIFEST_VERSION,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
            'source': self.source,
            'pages': [asdict(p) for p in sorted(self.pages.values(), key=lambda r: r.key())],
            'images': [asdict(i) for i in sorted(self.images.values(), key=lambda r: r.original_filename)],
        }

        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.json.tmp')
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        tmp.replace(self.path)

    # --------------------------------------------------------------- mutators

    def reserve_page_slot(
        self,
        title: str,
        namespace: str,
        relative_file: str,
        wikijs_path: str,
    ) -> Tuple[str, str]:
        """Claim a file name and a Wiki.js path for one page, free of clashes.

        Two MediaWiki titles can reduce to one file name and one Wiki.js path:
        MediaWiki only capitalises the first letter of a title, so
        "Problematiche Spot" and "Problematiche spot" are different pages
        there, while both want ``Problematiche Spot.md`` on a case-insensitive
        filesystem and ``/problematiche-spot`` in Wiki.js. Left alone, the
        second export overwrites the first page's file and the second import
        overwrites its page: the export silently loses a page.

        This hands the first claimant the plain name and every later one a
        numeric suffix, keeping the file name and the path in step so that a
        page's file still predicts where it lands. A page that already has a
        record keeps the slot it was given, so that re-exporting is stable.

        Args:
            title: MediaWiki page title
            namespace: MediaWiki namespace
            relative_file: Preferred file, relative to the export directory
            wikijs_path: Preferred Wiki.js path

        Returns:
            Tuple of (file, Wiki.js path), both free for this page to use.
        """
        owner = f"{namespace}\x00{title}"

        existing = self.page_by_title(title, namespace)
        if existing and existing.file and existing.wikijs_path:
            held_file = existing.file.casefold()
            held_path = existing.wikijs_path.strip('/').lower()
            # Only reuse the slot if nobody else holds it. A manifest written
            # before slots were deduplicated can record the same one twice, and
            # reusing it on sight would reproduce the clash it is meant to end.
            if self._claimed_files.get(held_file, owner) == owner and \
                    self._claimed_paths.get(held_path, owner) == owner:
                self._claimed_files[held_file] = owner
                self._claimed_paths[held_path] = owner
                return existing.file, existing.wikijs_path

        stem, dot, suffix = relative_file.rpartition('.')
        if not dot:
            stem, suffix = relative_file, ''
        base_path = wikijs_path.strip('/')

        candidate_file, candidate_path = relative_file, base_path
        attempt = 1
        while True:
            file_owner = self._claimed_files.get(candidate_file.casefold())
            path_owner = self._claimed_paths.get(candidate_path.lower())
            if file_owner in (None, owner) and path_owner in (None, owner):
                break
            attempt += 1
            candidate_file = f"{stem}-{attempt}.{suffix}" if suffix else f"{stem}-{attempt}"
            candidate_path = f"{base_path}-{attempt}"

        self._claimed_files[candidate_file.casefold()] = owner
        self._claimed_paths[candidate_path.lower()] = owner
        return candidate_file, candidate_path

    def put_page(self, record: PageRecord) -> PageRecord:
        """Insert or replace a page record, preserving import bookkeeping."""
        existing = self.pages.get(record.key())
        if existing:
            record.wikijs_id = record.wikijs_id or existing.wikijs_id
            record.imported_hash = record.imported_hash or existing.imported_hash
            record.imported_at = record.imported_at or existing.imported_at
            # Targets this record says nothing about keep what they had.
            for target, state in (existing.imports or {}).items():
                record.imports.setdefault(target, state)
        self.pages[record.key()] = record
        return record

    def put_image(self, record: ImageRecord) -> ImageRecord:
        """Insert or replace an image record, preserving import bookkeeping."""
        existing = self.images.get(record.original_filename)
        if existing:
            record.wikijs_path = record.wikijs_path or existing.wikijs_path
            record.uploaded_at = record.uploaded_at or existing.uploaded_at
            merged = list(dict.fromkeys(list(existing.pages) + list(record.pages)))
            record.pages = merged
        self.images[record.original_filename] = record
        return record

    def prune_missing_pages(self) -> List[PageRecord]:
        """Drop page records whose file is no longer in the export.

        A record outlives its file when a page is renamed in MediaWiki, or when
        a re-export moves one that used to clash onto a new name. The import
        walks the manifest, not the directory, so a dead record would be read
        as a page to import and fail on the missing file.

        Returns:
            The records that were removed.
        """
        removed = [
            record for record in self.pages.values()
            if not self._file_exists_exactly(record.file)
        ]
        for record in removed:
            del self.pages[record.key()]
        return removed

    def _file_exists_exactly(self, relative_file: str) -> bool:
        """Whether this exact file is in the export, matching case.

        ``Path.exists()`` is not enough: on a case-insensitive filesystem
        (macOS, Windows) it says yes for ``Problematiche spot.md`` when what is
        really there is ``Problematiche Spot.md`` - a different page. Checking
        the directory listing instead is what makes a stale record visible.
        """
        path = self.base_dir / relative_file
        try:
            return path.name in {entry.name for entry in path.parent.iterdir()}
        except OSError:
            return False

    def page_by_file(self, relative_file: str) -> Optional[PageRecord]:
        return self.pages.get(str(relative_file))

    def page_by_title(self, title: str, namespace: Optional[str] = None) -> Optional[PageRecord]:
        for record in self.pages.values():
            if record.title == title and (namespace is None or record.namespace == namespace):
                return record
        return None

    def image_mapping(self) -> Dict[str, str]:
        """Mapping of original image filename -> exported filename."""
        return {
            name: record.exported_filename or name
            for name, record in self.images.items()
            if record.exported_filename
        }

    def revision_index(self) -> Dict[str, Optional[str]]:
        """Mapping of page title -> last exported revision id."""
        return {record.title: record.revision_id for record in self.pages.values()}

    def __len__(self) -> int:
        return len(self.pages)
