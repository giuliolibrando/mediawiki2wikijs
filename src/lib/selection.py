"""Page selection for the MediaWiki to Wiki.js migration tool.

One MediaWiki often holds several independent bodies of documentation (for
example one section per team), while the Wiki.js side is split into separate
sites, one per hostname. This module decides which of the exported pages take
part in a given import.

Pages can be selected by

* title, exactly or by regular expression;
* namespace;
* tag (i.e. MediaWiki category);
* target path prefix;
* reachability from one or more hub pages, following the wiki's own links.

Reachability works offline, on the links recorded in the export manifest, so
an export taken once can be imported into several Wiki.js sites by section.
"""

import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set

from .manifest import ExportManifest, PageRecord
from .slugify import sanitize_filename, slugify

# [[Target]], [[Target|Text]], [[Target#Anchor|Text]] in raw wikitext
WIKILINK_RE = re.compile(r'\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]')
# [text](/path) in transformed markdown
MDLINK_RE = re.compile(r'(?<!!)\[(?:[^\[\]\\]|\\.)*\]\(\s*<?(/[^)\s>]*)>?[^)]*\)')

# Namespaces whose links are not page references: files are embeds and
# `[[Category:X]]` declares membership rather than linking anywhere. Help and
# Template are ordinary content namespaces and are deliberately not listed.
NON_PAGE_PREFIXES = (
    'file:', 'image:', 'immagine:', 'datei:', 'fichier:', 'archivo:', 'media:',
    'category:', 'categoria:', 'kategorie:', 'catégorie:',
    'special:', 'speciale:', 'spezial:',
)


def extract_link_targets(content: str, content_format: str = 'wikitext') -> List[str]:
    """Extract the internal link targets of a page.

    Args:
        content: Page body
        content_format: ``"wikitext"`` or ``"markdown"``

    Returns:
        Wiki titles for wikitext, Wiki.js paths (leading "/") for markdown.
    """
    if not content:
        return []

    if content_format == 'markdown':
        targets = [match.group(1) for match in MDLINK_RE.finditer(content)]
    else:
        targets = [match.group(1).strip() for match in WIKILINK_RE.finditer(content)]

    seen: List[str] = []
    for target in targets:
        target = target.strip()
        if not target:
            continue
        if content_format != 'markdown' and target.lower().startswith(NON_PAGE_PREFIXES):
            continue
        if target not in seen:
            seen.append(target)

    return seen


@dataclass
class SelectionCriteria:
    """What to include in an import (empty means "everything")."""

    titles: List[str] = field(default_factory=list)
    title_patterns: List[str] = field(default_factory=list)
    namespaces: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    path_prefixes: List[str] = field(default_factory=list)
    linked_from: List[str] = field(default_factory=list)
    link_depth: int = -1
    exclude_title_patterns: List[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        """True when nothing is restricted and every page is selected."""
        return not any([
            self.titles, self.title_patterns, self.namespaces, self.tags,
            self.path_prefixes, self.linked_from,
        ])

    @classmethod
    def from_args(cls, args) -> 'SelectionCriteria':
        """Build the criteria from parsed command-line arguments."""
        titles = list(args.filter_title or [])

        for list_file in (args.filter_list or []):
            titles.extend(read_title_list(list_file))

        return cls(
            titles=titles,
            title_patterns=list(args.filter_title_regex or []),
            namespaces=list(args.filter_namespace or []),
            tags=list(args.filter_tag or []),
            path_prefixes=[p.strip('/') for p in (args.filter_path or []) if p.strip('/')],
            linked_from=list(args.filter_linked_from or []),
            link_depth=args.filter_depth if args.filter_depth is not None else -1,
            exclude_title_patterns=list(args.exclude_title_regex or []),
        )

    def describe(self) -> str:
        """One-line, human-readable summary of the criteria."""
        if self.is_empty() and not self.exclude_title_patterns:
            return 'all exported pages'

        parts = []
        if self.linked_from:
            depth = 'unlimited' if self.link_depth < 0 else str(self.link_depth)
            parts.append(f"reachable from {', '.join(self.linked_from)} (depth {depth})")
        if self.titles:
            parts.append(f"{len(self.titles)} explicit title(s)")
        if self.title_patterns:
            parts.append(f"title matching {', '.join(self.title_patterns)}")
        if self.namespaces:
            parts.append(f"namespace in {', '.join(self.namespaces)}")
        if self.tags:
            parts.append(f"tagged {', '.join(self.tags)}")
        if self.path_prefixes:
            parts.append(f"path under {', '.join(self.path_prefixes)}")
        if self.exclude_title_patterns:
            parts.append(f"excluding {', '.join(self.exclude_title_patterns)}")

        return '; '.join(parts)


def read_title_list(path) -> List[str]:
    """Read page titles from a text file, one per line.

    Blank lines and ``#`` comments are ignored.

    Raises:
        FileNotFoundError: if the file does not exist.
    """
    lines = Path(path).read_text(encoding='utf-8').splitlines()
    return [
        line.strip() for line in lines
        if line.strip() and not line.strip().startswith('#')
    ]


class PageSelector:
    """Applies :class:`SelectionCriteria` to the pages of an export."""

    def __init__(self, manifest: ExportManifest, storage=None):
        """Initialise the selector.

        Args:
            manifest: Export manifest holding the page records
            storage: Optional storage manager, used to read page bodies when
                the manifest has no recorded links.
        """
        self.manifest = manifest
        self.storage = storage
        self._link_graph: Optional[Dict[str, Set[str]]] = None

    # ------------------------------------------------------------ link graph

    def _title_aliases(self, title: str) -> Iterable[str]:
        """The spellings under which a title may be referenced.

        Includes the sanitized filename form: an export made before titles were
        stored in front matter derives the title from the file name, so
        "Chiavi ssh private/public" is only known as "Chiavi ssh private-public"
        and would otherwise never match the link that points at it.
        """
        cleaned = (title or '').strip().replace('_', ' ')
        if not cleaned:
            return []
        return {
            cleaned,
            cleaned.lower(),
            cleaned[0].upper() + cleaned[1:],
            sanitize_filename(cleaned),
        }

    def build_link_graph(self) -> Dict[str, Set[str]]:
        """Build the page link graph, keyed by lowercase title.

        Links come from the manifest; when a record has none (an export made
        before links were recorded), they are read back out of the page file.
        """
        if self._link_graph is not None:
            return self._link_graph

        # title (lowercase) -> canonical title
        titles: Dict[str, str] = {}
        # wikijs path -> canonical title, to resolve links in transformed pages
        paths: Dict[str, str] = {}

        for record in self.manifest.pages.values():
            for alias in self._title_aliases(record.title):
                titles[alias.lower()] = record.title
            if record.wikijs_path:
                paths[record.wikijs_path.strip('/').lower()] = record.title

        graph: Dict[str, Set[str]] = {
            record.title.lower(): set() for record in self.manifest.pages.values()
        }

        for record in self.manifest.pages.values():
            raw_links = list(record.links or [])

            if not raw_links and self.storage is not None:
                raw_links = self._links_from_file(record)

            for target in raw_links:
                resolved = None
                if target.startswith('/'):
                    resolved = paths.get(target.strip('/').lower())
                    if resolved is None:
                        # A path with no page behind it may still name a title.
                        resolved = titles.get(
                            target.strip('/').replace('-', ' ').lower()
                        )
                else:
                    cleaned = target.strip().replace('_', ' ')
                    resolved = (
                        titles.get(cleaned.lower())
                        # A legacy export knows the page only under its
                        # sanitized filename, so try that spelling as well.
                        or titles.get(sanitize_filename(cleaned).lower())
                    )

                if resolved:
                    graph.setdefault(record.title.lower(), set()).add(resolved.lower())

        self._link_graph = graph
        return graph

    def _links_from_file(self, record: PageRecord) -> List[str]:
        """Read the link targets of a page straight from its exported file."""
        try:
            from .frontmatter import loads as frontmatter_loads

            file_path = self.storage.base_dir / record.file
            if not file_path.exists():
                return []
            _, body = frontmatter_loads(file_path.read_text(encoding='utf-8'))
            return extract_link_targets(body, record.content_format or 'wikitext')
        except OSError:
            return []

    def reachable_from(self, roots: Sequence[str], max_depth: int = -1) -> Set[str]:
        """Titles reachable from ``roots`` by following the wiki's links.

        Args:
            roots: Hub page titles (matched case-insensitively)
            max_depth: Link hops to follow (-1 = unlimited, 0 = the roots only)

        Returns:
            Lowercase titles of the reachable pages, roots included.
        """
        graph = self.build_link_graph()

        known = {record.title.lower(): record.title for record in self.manifest.pages.values()}

        queue: deque = deque()
        visited: Set[str] = set()

        for root in roots:
            key = (root or '').strip().replace('_', ' ').lower()
            if key in known:
                queue.append((key, 0))
                visited.add(key)

        while queue:
            title_key, depth = queue.popleft()
            if max_depth >= 0 and depth >= max_depth:
                continue
            for neighbour in graph.get(title_key, ()):  # already lowercase
                if neighbour not in visited and neighbour in known:
                    visited.add(neighbour)
                    queue.append((neighbour, depth + 1))

        return visited

    # -------------------------------------------------------------- matching

    def select(self, criteria: SelectionCriteria) -> List[PageRecord]:
        """Return the page records matching ``criteria``.

        Positive criteria are combined with OR (a page matching any of them is
        selected); exclusions are applied afterwards.

        Raises:
            re.error: if a supplied regular expression is invalid.
        """
        records = list(self.manifest.pages.values())

        if criteria.is_empty():
            selected = records
        else:
            wanted_titles = {
                t.strip().replace('_', ' ').lower()
                for t in criteria.titles if t.strip()
            }
            patterns = [re.compile(p, re.IGNORECASE) for p in criteria.title_patterns]
            namespaces = {n.strip().lower() for n in criteria.namespaces if n.strip()}
            tags = {slugify(t) for t in criteria.tags if t.strip()}
            prefixes = [p.lower() for p in criteria.path_prefixes]

            reachable: Set[str] = set()
            if criteria.linked_from:
                reachable = self.reachable_from(criteria.linked_from, criteria.link_depth)

            selected = []
            for record in records:
                title_key = record.title.replace('_', ' ').lower()
                path_key = (record.wikijs_path or '').strip('/').lower()

                matched = (
                    title_key in wanted_titles
                    or any(pattern.search(record.title) for pattern in patterns)
                    or (record.namespace or '').lower() in namespaces
                    or bool(tags & {slugify(t) for t in (record.tags or [])})
                    or any(path_key == p or path_key.startswith(p + '/') for p in prefixes)
                    or title_key in reachable
                )

                if matched:
                    selected.append(record)

        if criteria.exclude_title_patterns:
            excludes = [
                re.compile(p, re.IGNORECASE) for p in criteria.exclude_title_patterns
            ]
            selected = [
                record for record in selected
                if not any(pattern.search(record.title) for pattern in excludes)
            ]

        return sorted(selected, key=lambda record: record.key())

    def images_for(self, records: Sequence[PageRecord]) -> Set[str]:
        """Exported image filenames referenced by the given pages.

        Lets an import upload only the assets its selected pages need.
        """
        wanted: Set[str] = set()
        titles = {record.title for record in records}

        for record in records:
            wanted.update(record.images or [])

        # Fall back to the image records' own back-references.
        for image in self.manifest.images.values():
            if image.exported_filename and titles & set(image.pages or []):
                wanted.add(image.exported_filename)

        return wanted


def add_selection_arguments(parser):
    """Register the page selection options on an argument parser."""
    group = parser.add_argument_group(
        'page selection',
        'Restrict the import to part of the export, for instance to load one '
        'MediaWiki section into one Wiki.js site. Options combine with OR; '
        'without any of them every exported page is imported.',
    )
    group.add_argument(
        '--filter-linked-from', action='append', metavar='TITLE',
        help='Only pages reachable from this hub page by following wiki links '
             '(repeatable)'
    )
    group.add_argument(
        '--filter-depth', type=int, metavar='N',
        help='Link hops to follow for --filter-linked-from (-1 = unlimited, default)'
    )
    group.add_argument(
        '--filter-title', action='append', metavar='TITLE',
        help='Only this exact page title (repeatable)'
    )
    group.add_argument(
        '--filter-title-regex', action='append', metavar='REGEX',
        help='Only pages whose title matches this regular expression (repeatable)'
    )
    group.add_argument(
        '--filter-namespace', action='append', metavar='NAME',
        help='Only pages of this namespace, e.g. Main or Help (repeatable)'
    )
    group.add_argument(
        '--filter-tag', action='append', metavar='TAG',
        help='Only pages carrying this tag / MediaWiki category (repeatable)'
    )
    group.add_argument(
        '--filter-path', action='append', metavar='PREFIX',
        help='Only pages whose Wiki.js path starts with this prefix (repeatable)'
    )
    group.add_argument(
        '--filter-list', action='append', metavar='FILE',
        help='Only the page titles listed in this file, one per line (repeatable)'
    )
    group.add_argument(
        '--exclude-title-regex', action='append', metavar='REGEX',
        help='Drop pages whose title matches this regular expression (repeatable)'
    )
    return group
