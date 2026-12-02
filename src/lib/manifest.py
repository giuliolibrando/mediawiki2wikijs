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
from typing import Any, Dict, List, Optional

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
    # Import bookkeeping (filled in by import_wikijs.py)
    wikijs_id: Optional[str] = None
    imported_hash: Optional[str] = None
    imported_at: Optional[str] = None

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

    def put_page(self, record: PageRecord) -> PageRecord:
        """Insert or replace a page record, preserving import bookkeeping."""
        existing = self.pages.get(record.key())
        if existing:
            record.wikijs_id = record.wikijs_id or existing.wikijs_id
            record.imported_hash = record.imported_hash or existing.imported_hash
            record.imported_at = record.imported_at or existing.imported_at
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
