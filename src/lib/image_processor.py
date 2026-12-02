"""Image/asset handling for the MediaWiki to Wiki.js migration tool.

Images are downloaded through the same HTTP session that the MediaWiki API
client uses, so private wikis (login cookies) and internal servers with
self-signed certificates work without extra configuration.

Exported filenames are deterministic: the same MediaWiki image always maps to
the same exported filename, so an image shared by several pages is downloaded
once and every page can reference it.
"""

import os
from pathlib import Path
from typing import Dict, List, Optional

import requests

from ..models import ImageAsset, DownloadStatus
from .logger import setup_logger, CSVErrorLogger
from .slugify import sanitize_asset_filename, slugify


class ImageProcessor:
    """Downloads and names MediaWiki images for the export."""

    def __init__(
        self,
        error_logger: Optional[CSVErrorLogger] = None,
        session: Optional[requests.Session] = None,
        verify_ssl: bool = True,
        timeout: int = 60,
    ):
        """Initialise the processor.

        Args:
            error_logger: CSV error logger for recording failures
            session: HTTP session to reuse (the MediaWiki API session)
            verify_ssl: Verify TLS certificates when no session is supplied
            timeout: Download timeout in seconds
        """
        self.logger = setup_logger(__name__)
        self.error_logger = error_logger
        self.session = session or requests.Session()
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        # exported filename -> original filename, to detect name collisions
        self._assigned_names: Dict[str, str] = {}

    # -------------------------------------------------------------- download

    def download_image(self, image: ImageAsset, destination: str) -> bool:
        """Download one image to ``destination``.

        Args:
            image: Asset with the URL to download
            destination: Local file path

        Returns:
            True on success.
        """
        dest_path = Path(destination)

        try:
            self.logger.debug(f"Downloading {image.original_filename} from {image.url}")

            response = self.session.get(
                image.url,
                timeout=self.timeout,
                stream=True,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            content_type = (response.headers.get('Content-Type') or '').lower()
            if content_type.startswith('text/html'):
                # A login or error page rather than the file itself.
                raise requests.exceptions.RequestException(
                    "server returned an HTML page instead of the file "
                    "(the wiki may require authentication to read files)"
                )

            dest_path.parent.mkdir(parents=True, exist_ok=True)

            tmp_path = dest_path.with_name(dest_path.name + '.part')
            with open(tmp_path, 'wb') as fh:
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
            tmp_path.replace(dest_path)

            file_size = dest_path.stat().st_size
            if file_size == 0:
                dest_path.unlink(missing_ok=True)
                raise requests.exceptions.RequestException("downloaded file is empty")

            image.mark_downloaded(
                local_path=str(dest_path),
                size_bytes=file_size,
                content_type=response.headers.get('Content-Type', '') or image.content_type or '',
            )

            self.logger.debug(f"Downloaded {image.original_filename} ({file_size} bytes)")
            return True

        except requests.exceptions.Timeout:
            return self._fail(image, dest_path, 'download_timeout',
                              f"Download timed out after {self.timeout}s")
        except requests.exceptions.RequestException as exc:
            return self._fail(image, dest_path, 'download_failed', f"Network error: {exc}")
        except OSError as exc:
            return self._fail(image, dest_path, 'file_write_error', f"File write error: {exc}")

    def _fail(self, image: ImageAsset, dest_path: Path, error_type: str, message: str) -> bool:
        self.logger.error(f"Failed to download {image.original_filename}: {message}")
        image.mark_failed(message)

        # Never leave a half-written file behind for the next run to find.
        dest_path.with_name(dest_path.name + '.part').unlink(missing_ok=True)

        if self.error_logger:
            self.error_logger.log_image_error(image.url, error_type, message)
        return False

    # ---------------------------------------------------------------- naming

    def assign_filename(self, image: ImageAsset) -> str:
        """Assign a deterministic, URL-safe exported filename to an image.

        The name is derived from the original filename rather than from the
        referencing page, so the same image keeps one name no matter how many
        pages use it. Distinct originals that would collapse onto the same
        name get a numeric suffix.

        Returns:
            The exported filename (also stored on ``image.renamed_filename``).
        """
        if image.renamed_filename:
            return image.renamed_filename

        candidate = sanitize_asset_filename(image.original_filename)

        owner = self._assigned_names.get(candidate)
        if owner is not None and owner != image.original_filename:
            stem, ext = os.path.splitext(candidate)
            suffix = 2
            while True:
                candidate = f"{stem}-{suffix}{ext}"
                owner = self._assigned_names.get(candidate)
                if owner is None or owner == image.original_filename:
                    break
                suffix += 1

        self._assigned_names[candidate] = image.original_filename
        image.renamed_filename = candidate
        return candidate

    def rename_images(self, images: List[ImageAsset], page_slug: str = '') -> None:
        """Assign exported filenames to a list of images.

        Args:
            images: Assets to name
            page_slug: Unused; kept so existing callers keep working.
        """
        for image in images:
            self.assign_filename(image)

    def generate_page_slug(self, page_title: str) -> str:
        """URL-safe slug for a page title."""
        return slugify(page_title)
