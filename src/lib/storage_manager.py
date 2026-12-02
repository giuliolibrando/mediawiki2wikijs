"""Filesystem layout for the MediaWiki to Wiki.js migration tool.

An export directory looks like this::

    export_output/
    ├── export_manifest.json      index of every page and image
    ├── Main/
    │   └── Page Title.md         YAML front matter + content
    ├── Help/
    │   └── Another Page.md
    ├── images/                   one copy per MediaWiki file
    │   └── stud-internazionali.jpg
    ├── .checkpoint-export        resume state, per operation
    ├── .checkpoint-import
    ├── errors.csv
    └── export_report.json

Images live in a single top-level directory rather than one per namespace, so
a file used by pages in different namespaces is downloaded and uploaded once.
"""

import json
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Union

from ..models import WikiPage, ImageAsset, Checkpoint
from .frontmatter import dumps as frontmatter_dumps
from .slugify import sanitize_filename

IMAGES_DIRNAME = 'images'
LEGACY_CHECKPOINT = '.checkpoint'


class StorageManager:
    """Manages local storage for exported wiki content."""

    def __init__(self, base_dir: Union[str, Path]):
        """Initialise the storage manager.

        Args:
            base_dir: Export directory (created if missing)
        """
        self.base_dir = Path(base_dir).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    # ----------------------------------------------------------- directories

    def create_namespace_dir(self, namespace: str) -> Path:
        """Create and return the directory of a namespace."""
        namespace_dir = self.base_dir / sanitize_filename(namespace or 'Main')
        namespace_dir.mkdir(parents=True, exist_ok=True)
        return namespace_dir

    def create_images_dir(self, namespace: Optional[str] = None) -> Path:
        """Create and return the shared images directory.

        Args:
            namespace: Accepted and ignored; images are shared across
                namespaces so that each file is stored once.
        """
        images_dir = self.base_dir / IMAGES_DIRNAME
        images_dir.mkdir(parents=True, exist_ok=True)
        return images_dir

    def relative(self, path: Union[str, Path]) -> str:
        """Path relative to the export directory, with forward slashes."""
        try:
            return Path(path).resolve().relative_to(self.base_dir.resolve()).as_posix()
        except ValueError:
            return Path(path).as_posix()

    # ----------------------------------------------------------------- pages

    def page_path(self, page: WikiPage, namespace: Optional[str] = None) -> Path:
        """Target file of an exported page."""
        namespace_dir = self.create_namespace_dir(namespace or page.namespace)
        return namespace_dir / (sanitize_filename(page.title) + '.md')

    def save_page_markdown(
        self,
        page: WikiPage,
        namespace: Optional[str] = None,
        metadata: Optional[Dict] = None,
        file_path: Optional[Union[str, Path]] = None,
    ) -> str:
        """Write a page to disk, with YAML front matter.

        Args:
            page: Page to write
            namespace: Namespace directory (defaults to ``page.namespace``)
            metadata: Front matter. Built from the page when omitted.
            file_path: Where to write it, relative to the export directory.
                Derived from the title when omitted; an explicit value is how
                the caller avoids two titles claiming one file.

        Returns:
            The file path, relative to the export directory.
        """
        if file_path is None:
            file_path = self.page_path(page, namespace)
        else:
            file_path = Path(file_path)
            if not file_path.is_absolute():
                file_path = self.base_dir / file_path
            file_path.parent.mkdir(parents=True, exist_ok=True)

        if metadata is None:
            metadata = {
                'title': page.title,
                'namespace': page.namespace,
                'wikijs_path': page.path,
                'tags': list(page.categories or []),
                'source_id': page.id,
                'source_url': page.url,
                'revision_id': page.revision_id,
                'content_format': page.content_format,
            }

        file_path.write_text(
            frontmatter_dumps(metadata, page.content or ''),
            encoding='utf-8',
        )

        return self.relative(file_path)

    def list_pages(self, namespace: Optional[str] = None) -> List[Path]:
        """List the exported markdown files.

        Args:
            namespace: Restrict to one namespace directory

        Returns:
            Sorted list of markdown file paths, images excluded.
        """
        search_dir = self.base_dir / namespace if namespace else self.base_dir
        if not search_dir.exists():
            return []

        pages = [
            path for path in search_dir.rglob('*.md')
            if path.is_file()
            and IMAGES_DIRNAME not in path.relative_to(self.base_dir).parts
            and not path.name.startswith('.')
        ]
        return sorted(pages)

    # ---------------------------------------------------------------- images

    def image_path(self, filename: str) -> Path:
        """Target file of an exported image."""
        return self.create_images_dir() / filename

    def save_image(self, image: ImageAsset, namespace: Optional[str], content: bytes) -> str:
        """Write image bytes to the shared images directory.

        Returns:
            The absolute path of the written file.
        """
        filename = image.renamed_filename or image.original_filename
        file_path = self.image_path(filename)
        file_path.write_bytes(content)
        return str(file_path)

    def list_images(self, namespace: Optional[str] = None) -> List[Path]:
        """List every exported image, including legacy per-namespace layouts."""
        found: Dict[str, Path] = {}

        images_dir = self.base_dir / IMAGES_DIRNAME
        if images_dir.exists():
            for path in sorted(images_dir.glob('*')):
                if path.is_file() and not path.name.startswith('.') and path.suffix != '.part':
                    found[path.name] = path

        # Exports produced by older versions stored images per namespace.
        for path in sorted(self.base_dir.glob(f'*/{IMAGES_DIRNAME}/*')):
            if path.is_file() and not path.name.startswith('.') and path.suffix != '.part':
                found.setdefault(path.name, path)

        if namespace:
            legacy = self.base_dir / namespace / IMAGES_DIRNAME
            return [p for p in found.values() if p.parent in (images_dir, legacy)]

        return list(found.values())

    # ------------------------------------------------------------- metadata

    def load_export_metadata(self) -> Optional[Dict]:
        """Load ``export_metadata.json`` if present."""
        metadata_file = self.base_dir / 'export_metadata.json'
        if not metadata_file.exists():
            return None
        with open(metadata_file, 'r', encoding='utf-8') as fh:
            return json.load(fh)

    def save_export_metadata(self, metadata: Dict):
        """Write ``export_metadata.json``."""
        metadata_file = self.base_dir / 'export_metadata.json'
        with open(metadata_file, 'w', encoding='utf-8') as fh:
            json.dump(metadata, fh, indent=2, ensure_ascii=False)

    # ----------------------------------------------------------- checkpoints

    def checkpoint_path(self, operation: str = 'export') -> Path:
        """Checkpoint file for one operation.

        Export and import keep separate files: a single shared ``.checkpoint``
        made an import overwrite the export's resume state (and vice versa),
        which broke resuming as soon as both were run in the same directory.
        """
        return self.base_dir / f'.checkpoint-{operation}'

    def save_checkpoint(self, checkpoint: Checkpoint):
        """Write a checkpoint, named after its operation."""
        checkpoint.save(str(self.checkpoint_path(checkpoint.operation)))

    def load_checkpoint(self, operation: str = 'export') -> Optional[Checkpoint]:
        """Load the checkpoint of an operation, if any.

        Returns:
            The checkpoint, or None when there is none to resume from.
        """
        path = self.checkpoint_path(operation)

        if not path.exists():
            # Fall back to the single-file layout used by older versions.
            legacy = self.base_dir / LEGACY_CHECKPOINT
            if not legacy.exists():
                return None
            try:
                checkpoint = Checkpoint.load(str(legacy))
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                return None
            return checkpoint if checkpoint.operation == operation else None

        try:
            return Checkpoint.load(str(path))
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            return None

    def delete_checkpoint(self, operation: str = 'export'):
        """Remove the checkpoint of an operation."""
        self.checkpoint_path(operation).unlink(missing_ok=True)

        legacy = self.base_dir / LEGACY_CHECKPOINT
        if legacy.exists():
            try:
                if Checkpoint.load(str(legacy)).operation == operation:
                    legacy.unlink(missing_ok=True)
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                pass

    # ---------------------------------------------------------------- misc

    def get_base_path(self) -> Path:
        """The export directory."""
        return self.base_dir

    def clear_export(self):
        """Delete all exported content (destructive)."""
        if self.base_dir.exists():
            shutil.rmtree(self.base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _sanitize_filename(self, filename: str) -> str:
        """Filesystem-safe filename (kept for backwards compatibility)."""
        return sanitize_filename(filename)
