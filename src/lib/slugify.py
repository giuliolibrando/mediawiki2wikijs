"""Slug and filename helpers for the MediaWiki to Wiki.js migration tool.

These helpers are intentionally dependency-free (no Pandoc, no network) so that
both the export and the import side can build identical Wiki.js paths without
pulling in the content transformer.
"""

import re
import unicodedata
from typing import Optional

# Characters that are not safe in a filesystem path on any supported platform.
_UNSAFE_FILENAME_CHARS = r'[\\/:*?"<>|\x00-\x1f]'

MAX_SLUG_LENGTH = 200
MAX_FILENAME_LENGTH = 180


def _transliterate(text: str) -> str:
    """Fold accented characters down to their ASCII equivalent.

    "Università Sapienza" -> "Universita Sapienza" instead of "Universit- Sapienza".
    """
    # Normalise to decomposed form, then drop the combining marks.
    decomposed = unicodedata.normalize('NFKD', text)
    folded = ''.join(c for c in decomposed if not unicodedata.combining(c))

    # A few characters have no decomposition but a well-known ASCII spelling.
    replacements = {
        'ß': 'ss', 'æ': 'ae', 'Æ': 'AE', 'œ': 'oe', 'Œ': 'OE',
        'ø': 'o', 'Ø': 'O', 'đ': 'd', 'Đ': 'D', 'ł': 'l', 'Ł': 'L',
        'þ': 'th', 'Þ': 'TH', 'ð': 'd', 'Ð': 'D',
    }
    for src, dst in replacements.items():
        folded = folded.replace(src, dst)

    return folded


def slugify(text: str, max_length: int = MAX_SLUG_LENGTH, fallback: str = 'page') -> str:
    """Build a single URL-safe slug segment from arbitrary text.

    Args:
        text: Source text (page title, category name, ...)
        max_length: Maximum length of the resulting slug
        fallback: Value returned when the slug would be empty

    Returns:
        Lowercase, hyphen-separated, ASCII-only slug without a leading or
        trailing hyphen.
    """
    if not text:
        return fallback

    slug = _transliterate(str(text)).lower()

    # Anything that is not a letter, a digit or a hyphen becomes a separator.
    slug = re.sub(r'[^a-z0-9]+', '-', slug)
    slug = re.sub(r'-{2,}', '-', slug).strip('-')

    if len(slug) > max_length:
        slug = slug[:max_length].rstrip('-')

    return slug or fallback


def slugify_path(path: str, max_length: int = MAX_SLUG_LENGTH) -> str:
    """Slugify a multi-segment path, preserving the "/" separators.

    "Help:Advanced Topics/Sub Page" -> "help-advanced-topics/sub-page"
    """
    if not path:
        return ''

    segments = [slugify(seg, max_length=max_length, fallback='') for seg in str(path).split('/')]
    return '/'.join(seg for seg in segments if seg)


def wikijs_path(
    title: str,
    namespace: Optional[str] = None,
    prefix: Optional[str] = None,
    include_namespace: bool = False,
) -> str:
    """Build the target Wiki.js path for a MediaWiki page title.

    MediaWiki titles may contain a namespace prefix ("Help:Foo") and
    subpage separators ("Foo/Bar"); both are mapped onto Wiki.js path
    segments.

    Args:
        title: MediaWiki page title
        namespace: Namespace name of the page (e.g. "Main", "Help")
        prefix: Optional path prefix applied to every page (e.g. "mediawiki")
        include_namespace: Prepend the namespace as a path segment. The
            "Main" namespace is never prepended.

    Returns:
        Wiki.js path without a leading slash (e.g. "help/advanced-topics").
    """
    raw_title = str(title or '')

    # Strip a leading "Namespace:" from the title; it is represented by the
    # namespace segment instead (and would otherwise be flattened into the slug).
    if ':' in raw_title:
        head, tail = raw_title.split(':', 1)
        if namespace and head.strip().lower() == namespace.strip().lower():
            raw_title = tail

    segments = []

    if prefix:
        segments.append(slugify_path(prefix))

    if include_namespace and namespace and namespace.lower() not in ('main', ''):
        segments.append(slugify(namespace))

    title_path = slugify_path(raw_title)
    if title_path:
        segments.append(title_path)

    path = '/'.join(seg for seg in segments if seg)
    return path or 'page'


def sanitize_filename(filename: str, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """Make a filename safe for the local filesystem, preserving readability.

    Unlike :func:`slugify` this keeps spaces, case and the extension, because
    exported markdown files are meant to be browsed and edited by humans.
    """
    name = re.sub(_UNSAFE_FILENAME_CHARS, '-', str(filename or ''))
    name = name.replace('\n', ' ').replace('\t', ' ')
    name = re.sub(r'\s{2,}', ' ', name).strip(' .')
    name = re.sub(r'-{2,}', '-', name)

    if len(name) > max_length:
        name = name[:max_length].rstrip(' .-')

    return name or 'untitled'


def sanitize_asset_filename(filename: str, max_length: int = 120) -> str:
    """Build a deterministic, URL-safe filename for an uploaded asset.

    Wiki.js lowercases and sanitizes asset filenames server-side, so the name
    produced here matches what the asset will actually be served as.
    """
    import os

    stem, ext = os.path.splitext(str(filename or ''))
    ext = re.sub(r'[^A-Za-z0-9.]', '', ext).lower()

    slug = slugify(stem, max_length=max_length, fallback='asset')
    return f"{slug}{ext}"
