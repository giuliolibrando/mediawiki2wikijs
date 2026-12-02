"""Content transformation from MediaWiki wikitext to Wiki.js markdown.

The transformation runs in four steps:

1. Pandoc converts wikitext to markdown.
2. Pandoc artefacts that Wiki.js renders badly are cleaned up.
3. ``[[Internal links]]`` are rewritten to the target Wiki.js paths.
4. Image references are rewritten to the uploaded asset URLs.

Pandoc is only required for step 1, and is therefore probed lazily: the import
side can use the link/slug helpers of this module without Pandoc installed.
"""

import re
from pathlib import Path
from typing import Callable, Dict, List, Optional

from ..models import WikiPage
from .logger import setup_logger
from .slugify import slugify, wikijs_path

# [[Target]] / [[Target|Text]] / [[Target#Section|Text]]
WIKILINK_RE = re.compile(r'\[\[([^\]|#]+)(#[^\]|]*)?(?:\|([^\]]*))?\]\]')
# [[Category:Name]] / [[Categoria:Name]] (localised wikis keep their own prefix)
CATEGORY_RE = re.compile(
    r'\[\[\s*(?:Category|Categoria|Kategorie|Catégorie|Categoría)\s*:\s*([^\]|]+)(?:\|[^\]]*)?\]\]',
    re.IGNORECASE,
)
# [[File:Name.png|thumb|200px|Caption]] and the Image:/Media: aliases
FILE_RE = re.compile(
    r'\[\[\s*(?:File|Image|Immagine|Datei|Fichier|Archivo|Media)\s*:\s*([^\]|]+)((?:\|[^\]]*)*)\]\]',
    re.IGNORECASE,
)
MAGIC_WORD_RE = re.compile(r'__(?:TOC|NOTOC|FORCETOC|NOEDITSECTION|NEWSECTIONLINK|NOGALLERY)__')
TEMPLATE_RE = re.compile(r'\{\{([^}|]+)(?:\|[^}]*)?\}\}')

# Pandoc markdown output: [text](target "title") and ![alt](src "title")
MD_LINK_RE = re.compile(r'(?<!!)\[((?:[^\[\]\\]|\\.)*)\]\(\s*<?([^()<>\s]*)>?(?:\s+"((?:[^"\\]|\\.)*)")?\s*\)')
MD_IMAGE_RE = re.compile(r'!\[((?:[^\[\]\\]|\\.)*)\]\(\s*<?([^()<>\s]*)>?(?:\s+"((?:[^"\\]|\\.)*)")?\s*\)')
# An orphan caption paragraph that Pandoc leaves under a captionless image
ORPHAN_CAPTION_RE = re.compile(
    r'(?m)^!\[\]\(([^)\s]+)\s+"((?:[^"\\]|\\.)*)"\)\s*\n\n(?P<caption>[^\n]+)\n',
)
# Link targets that are URLs/anchors/absolute paths, i.e. not wiki page titles.
# A bare "Help:Foo" is a namespaced wiki title, not a URL, so only the real URL
# schemes are listed here.
URL_SCHEMES = (
    'http', 'https', 'ftp', 'ftps', 'mailto', 'tel', 'data', 'file',
    'irc', 'ircs', 'news', 'nntp', 'sftp', 'ssh', 'svn', 'git', 'magnet',
)
EXTERNAL_TARGET_RE = re.compile(
    r'^(?:(?:' + '|'.join(URL_SCHEMES) + r'):|//|/|#|\.{1,2}/)',
    re.IGNORECASE,
)

# Localised aliases of the File namespace, normalised before Pandoc runs so
# that Pandoc recognises them as images rather than as ordinary links.
FILE_ALIAS_RE = re.compile(
    r'\[\[\s*(?:Image|Immagine|Datei|Bild|Fichier|Archivo|Imagen|Arquivo|Fitxer)\s*:',
    re.IGNORECASE,
)

# A MediaWiki gallery is a block of file names, one per line, with an optional
# caption after a pipe. Pandoc has no idea what the tag means and drops it, so
# every file shown that way would be lost: in a real export this silently took
# out images and attachments that pages did reference.
GALLERY_RE = re.compile(r'<gallery\b[^>]*>(.*?)</gallery>', re.IGNORECASE | re.DOTALL)

# Regions whose contents are literal and must not be reinterpreted.
VERBATIM_RE = re.compile(
    r'<(pre|nowiki|source|syntaxhighlight|code|math)\b[^>]*>.*?</\1\s*>',
    re.IGNORECASE | re.DOTALL,
)

# MediaWiki's Media: namespace links straight to a file rather than to the
# file's description page, and Pandoc keeps the prefix in the link target:
# [[Media:note.pdf|Note]] comes out as [Note](Media:note.pdf). Left alone it
# would be resolved as an ordinary page link, to a page that does not exist.
# The leading "!" is matched and thrown away on purpose: Media: never embeds,
# so an image Pandoc produced for one - which it does for a Media: link nested
# in a File: caption - is wrong whatever it looks like.
MEDIA_LINK_RE = re.compile(
    r'!?\[([^\]]*)\]\(\s*(?:media|medium)\s*:\s*([^)\s"]+)(\s+"[^"]*")?\s*\)',
    re.IGNORECASE,
)

# Pandoc markdown artefacts
EMPTY_SPAN_RE = re.compile(r'\[\]\{[^}]*\}')
ATTR_BLOCK_RE = re.compile(r'(?m)^\s*\{[.:#][^}]*\}\s*$')
INLINE_ATTR_RE = re.compile(r'\s*\{\s*(?:\.[-\w]+|#[-\w]+|[-\w]+="[^"]*")(?:\s+(?:\.[-\w]+|#[-\w]+|[-\w]+="[^"]*"))*\s*\}')
FENCED_DIV_RE = re.compile(r'(?m)^:::+.*$')
HTML_COMMENT_SEP_RE = re.compile(r'(?m)^<!-- -->\s*$')
# Image sizing hints that MediaWiki allows but that are not image captions
IMAGE_OPTION_WORDS = {
    'thumb', 'thumbnail', 'frame', 'framed', 'frameless', 'border',
    'left', 'right', 'center', 'centre', 'none',
    'top', 'middle', 'bottom', 'baseline', 'text-top', 'text-bottom',
    'sub', 'super', 'upright', 'link', 'alt', 'page', 'class', 'lang',
    'miniatura', 'destra', 'sinistra', 'centro', 'senzacornice',
}


# Extensions Wiki.js renders inline; anything else (PDF, XLSX, DOCX, ...) is
# linked instead, the way MediaWiki renders a non-image [[File:...]].
IMAGE_EXTENSIONS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.bmp', '.tif', '.tiff',
    '.ico', '.avif',
})


def is_displayable_image(filename: str) -> bool:
    """True when Wiki.js can render this file inline."""
    return Path(str(filename or '')).suffix.lower() in IMAGE_EXTENSIONS


def is_image_option(token: str) -> bool:
    """True when a ``[[File:...|token]]`` token is a layout hint, not a caption."""
    token = token.strip().lower()
    if not token:
        return True
    if re.fullmatch(r'\d+\s*x?\s*\d*\s*px', token.replace(' ', '')):
        return True
    base = token.split('=', 1)[0].strip()
    return base in IMAGE_OPTION_WORDS


class ContentTransformer:
    """Transforms MediaWiki content into Wiki.js compatible markdown."""

    def __init__(
        self,
        error_callback: Optional[Callable[[str, str, str], None]] = None,
        path_prefix: str = '',
        include_namespace: bool = False,
        asset_url_builder: Optional[Callable[[str], str]] = None,
        markdown_flavor: str = 'gfm-raw_html',
    ):
        """Initialise the transformer.

        Args:
            error_callback: Called as ``(page_title, error_type, message)``
            path_prefix: Prefix applied to every generated Wiki.js path
            include_namespace: Keep the namespace as a leading path segment
            asset_url_builder: Maps an exported image filename to its Wiki.js
                asset URL. Defaults to ``/<filename>``.
            markdown_flavor: Pandoc output format. The default disables raw
                HTML so that wiki links and images come out as real markdown
                (with ``gfm`` Pandoc emits ``<a class="wikilink">`` instead,
                which no amount of link rewriting can reach).
        """
        self.logger = setup_logger(__name__)
        self.error_callback = error_callback
        self.path_prefix = (path_prefix or '').strip('/')
        self.include_namespace = include_namespace
        self.asset_url_builder = asset_url_builder or (lambda name: f"/{name}")
        self.markdown_flavor = markdown_flavor
        self._pandoc_version: Optional[str] = None
        # Titles seen in [[links]] that were not part of the export.
        self.unresolved_links: Dict[str, int] = {}
        self.templates_seen: Dict[str, int] = {}

    # --------------------------------------------------------------- pandoc

    def ensure_pandoc(self) -> str:
        """Check that Pandoc is available, once per transformer.

        Raises:
            RuntimeError: if Pandoc is not installed.
        """
        if self._pandoc_version:
            return self._pandoc_version

        try:
            import pypandoc
            self._pandoc_version = str(pypandoc.get_pandoc_version())
        except (OSError, ImportError) as exc:
            raise RuntimeError(
                "Pandoc is required to convert wikitext to markdown but was not found. "
                "Install it from https://pandoc.org/installing.html "
                "(macOS: 'brew install pandoc', Debian/Ubuntu: 'apt-get install pandoc'), "
                "or run the export with --no-transform to keep the raw wikitext."
            ) from exc

        self.logger.debug(f"Using Pandoc {self._pandoc_version}")
        return self._pandoc_version

    def convert_wikitext_to_markdown(self, wikitext: str, page_title: str = "") -> Optional[str]:
        """Convert MediaWiki wikitext to markdown with Pandoc.

        Args:
            wikitext: MediaWiki source
            page_title: Page title, for error reporting

        Returns:
            Markdown, or None if the conversion failed.
        """
        if not wikitext or not wikitext.strip():
            return ""

        self.ensure_pandoc()

        import pypandoc

        try:
            return pypandoc.convert_text(
                wikitext,
                self.markdown_flavor,
                format='mediawiki',
                extra_args=['--wrap=none'],
            )
        except Exception as exc:                       # pypandoc raises bare RuntimeError
            message = f"Pandoc conversion failed: {exc}"
            self.logger.error(f"Failed to convert page '{page_title}': {message}")
            if self.error_callback:
                self.error_callback(page_title, 'pandoc_conversion_failed', message)
            return None

    # -------------------------------------------------------------- cleanup

    def cleanup_markdown(self, content: str) -> str:
        """Remove Pandoc artefacts that Wiki.js would render literally."""
        if not content:
            return ''

        content = EMPTY_SPAN_RE.sub('', content)
        content = ATTR_BLOCK_RE.sub('', content)
        content = FENCED_DIV_RE.sub('', content)
        content = HTML_COMMENT_SEP_RE.sub('', content)
        content = MAGIC_WORD_RE.sub('', content)

        # Table/heading attribute blocks left inline, e.g. "| Header {.wikitable}"
        content = INLINE_ATTR_RE.sub('', content)

        # Collapse the runs of blank lines the removals leave behind.
        content = re.sub(r'\n{3,}', '\n\n', content)
        # Trailing whitespace on every line.
        content = re.sub(r'[ \t]+$', '', content, flags=re.MULTILINE)

        return content.strip() + '\n'

    # ---------------------------------------------------------- extractions

    def normalize_wikitext(self, wikitext: str) -> str:
        """Normalise wikitext before handing it to Pandoc.

        Pandoc only recognises the canonical English ``File:`` namespace, so a
        localised wiki's ``[[Immagine:Logo.png]]`` would otherwise be converted
        into a broken page link instead of an image. Galleries are rewritten
        here too, for the same reason: into the file links Pandoc does
        understand, rather than being dropped with everything they showed.
        """
        text = self.wrap_preformatted_blocks(wikitext or '')
        return FILE_ALIAS_RE.sub('[[File:', self.expand_galleries(text))

    @staticmethod
    def wrap_preformatted_blocks(wikitext: str) -> str:
        """Turn space-indented blocks into the ``<pre>`` they stand for.

        A MediaWiki line beginning with a space is preformatted - how most
        wikis hold a shell session or a block of SQL. Pandoc's reader does not
        make a code block of it: it produces a paragraph of inline code spans
        joined by hard line breaks, with every space inside them replaced by a
        non-breaking space. Rendered, that is a wall of wrapped, run-together
        text where the wiki had a neat box, and it is unreadable for anything
        as wide as a SQL statement.

        Wrapping each run in ``<pre>`` first gives Pandoc something it does
        read as a code block. Regions that are already literal are left alone,
        so a ``<pre>`` or ``<nowiki>`` holding indented lines is untouched.
        """
        if not wikitext:
            return ''

        def convert(segment: str) -> str:
            out: List[str] = []
            run: List[str] = []

            def flush():
                if run:
                    # MediaWiki eats exactly one leading space; the rest is
                    # the block's own indentation and has to survive.
                    body = '\n'.join(line[1:] for line in run)
                    # syntaxhighlight rather than pre: Pandoc writes it as a
                    # fenced block, and two fenced blocks stay two. Written as
                    # indented blocks instead, a blank line between them does
                    # not separate them and the wiki's two boxes become one.
                    # "text" because the language is not known - it asks for
                    # no highlighting rather than guessing wrong.
                    out.append(
                        f'<syntaxhighlight lang="text">\n{body}\n</syntaxhighlight>'
                    )
                    run.clear()

            for line in segment.split('\n'):
                if line.startswith(' '):
                    run.append(line)
                else:
                    flush()
                    out.append(line)

            flush()
            return '\n'.join(out)

        # Walk the text, converting only outside the verbatim regions.
        pieces = []
        last = 0
        for match in VERBATIM_RE.finditer(wikitext):
            pieces.append(convert(wikitext[last:match.start()]))
            pieces.append(match.group(0))
            last = match.end()
        pieces.append(convert(wikitext[last:]))

        return ''.join(pieces)

    @staticmethod
    def expand_galleries(wikitext: str) -> str:
        """Turn each ``<gallery>`` into the file links it stands for.

        A gallery lists one file per line, ``Name.ext|optional caption``, with
        no ``[[...]]`` around it and often without the ``File:`` prefix. Pandoc
        passes the tag through as raw HTML and the files inside it never become
        links, so they are rewritten as ordinary ``[[File:...]]`` links and
        then follow the same path as every other file on the page - embedded
        when they are images, linked when they are not.
        """
        def expand(match: 're.Match[str]') -> str:
            links = []
            for line in match.group(1).splitlines():
                entry = line.strip()
                if not entry or entry.startswith('<'):
                    continue

                name, _, caption = entry.partition('|')
                name = name.strip().lstrip(':')
                if not name:
                    continue

                # A gallery entry may already name its namespace.
                if not re.match(r'(?i)^(file|image|immagine|imagen|fichier|datei|media)\s*:', name):
                    name = f'File:{name}'

                # A caption may hold anything, brackets included - a real
                # export had "Nota al ticket [2017...]" - and those would close
                # the [[...]] early and leave broken markup behind.
                caption = caption.strip().replace('[', '(').replace(']', ')')
                links.append(f'[[{name}|{caption}]]' if caption else f'[[{name}]]')

            return '\n\n' + '\n\n'.join(links) + '\n\n' if links else '\n'

        return GALLERY_RE.sub(expand, wikitext)

    def extract_categories(self, wikitext: str) -> List[str]:
        """Read ``[[Category:...]]`` markers straight out of the wikitext.

        This lets categories survive even when a page is transformed offline
        from an existing export, without querying the MediaWiki API again.
        """
        seen: List[str] = []
        for match in CATEGORY_RE.finditer(wikitext or ''):
            name = match.group(1).strip()
            if name and name not in seen:
                seen.append(name)
        return seen

    def extract_templates(self, wikitext: str) -> List[str]:
        """List the templates used by a page (they are not expanded)."""
        names = []
        for match in TEMPLATE_RE.finditer(wikitext or ''):
            name = match.group(1).strip()
            if name and not name.startswith('#') and name not in names:
                names.append(name)
        return names

    def strip_categories(self, content: str) -> str:
        """Remove category markers; they become Wiki.js tags instead."""
        return CATEGORY_RE.sub('', content or '')

    # ----------------------------------------------------------------- links

    def normalize_page_title(self, title: str, namespace: Optional[str] = None) -> str:
        """Build the Wiki.js path for a MediaWiki page title."""
        return wikijs_path(
            title,
            namespace=namespace,
            prefix=self.path_prefix,
            include_namespace=self.include_namespace,
        )

    def transform_internal_links(
        self,
        content: str,
        link_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> str:
        """Rewrite ``[[Page]]`` links to Wiki.js markdown links.

        Args:
            content: Markdown (or wikitext) content
            link_resolver: Maps a MediaWiki title to a Wiki.js path. Returning
                None means "not part of this export"; the link is still
                rewritten to its computed path and counted as unresolved.

        Returns:
            Content with ``[text](/path)`` links.
        """
        def replace(match: re.Match) -> str:
            target = (match.group(1) or '').strip()
            anchor = (match.group(2) or '').strip()
            label = match.group(3)

            if not target:
                return match.group(0)

            # An empty pipe ("[[Foo|]]") means "use the title as the label".
            text = (label or '').strip() or target

            resolved = link_resolver(target) if link_resolver else None
            if resolved is None:
                self.unresolved_links[target] = self.unresolved_links.get(target, 0) + 1
                resolved = self.normalize_page_title(target)

            fragment = ''
            if anchor and anchor != '#':
                fragment = '#' + slugify(anchor.lstrip('#'), fallback='')

            return f"[{text}](/{resolved.lstrip('/')}{fragment})"

        return WIKILINK_RE.sub(replace, content or '')

    # ---------------------------------------------------------------- images

    def resolve_media_links(
        self,
        content: str,
        image_mapping: Optional[Dict[str, str]] = None,
    ) -> str:
        """Point ``Media:`` links at the file itself.

        Unlike ``File:``, the ``Media:`` namespace links to a file rather than
        embedding it or opening its description page - that is the whole
        difference between the two - so an image reached this way stays a link.

        This runs before the page-link resolution, which would otherwise take
        ``Media:note.pdf`` for the title of a page and turn it into
        ``/media-note-pdf``, a page that does not exist.
        """
        mapping = image_mapping or {}

        def exported_name(original: str) -> str:
            name = original.strip().replace('_', ' ')
            for candidate in (original.strip(), name, Path(original).name, Path(name).name):
                if candidate in mapping:
                    return mapping[candidate]
            lowered = {k.lower(): v for k, v in mapping.items()}
            return (
                lowered.get(name.lower())
                or lowered.get(Path(name).name.lower())
                or Path(original).name
            )

        def replace(match: re.Match) -> str:
            label, original = match.group(1).strip(), match.group(2).strip()
            # Without a caption Pandoc labels the link with the whole target,
            # prefix and all; the file's name reads better than "Media:x.pdf".
            if not label or label.lower().lstrip(':').startswith(('media:', 'medium:', 'file:')):
                label = Path(original).name
            target = self.asset_url_builder(exported_name(original))
            return f"[{label}]({target})"

        return MEDIA_LINK_RE.sub(replace, content or '')

    def update_image_references(
        self,
        content: str,
        image_mapping: Optional[Dict[str, str]] = None,
    ) -> str:
        """Rewrite image references to the uploaded Wiki.js asset URLs.

        Handles both leftover MediaWiki syntax (``[[File:Logo.png|thumb]]``)
        and the markdown images Pandoc produced (``![](Logo.png)``).

        Args:
            content: Markdown content
            image_mapping: original MediaWiki filename -> exported filename
        """
        mapping = image_mapping or {}

        def lookup(original: str) -> Optional[str]:
            name = original.strip().replace('_', ' ')
            for candidate in (original.strip(), name, Path(original).name, Path(name).name):
                if candidate in mapping:
                    return mapping[candidate]
            # Case-insensitive fallback: MediaWiki uppercases the first letter.
            lowered = {k.lower(): v for k, v in mapping.items()}
            return lowered.get(name.lower()) or lowered.get(Path(name).name.lower())

        def render(target: str, label: str, original: str) -> str:
            """Embed an image, but link any other kind of attachment."""
            if is_displayable_image(original) or is_displayable_image(target):
                return f"![{label}]({self.asset_url_builder(target)})"
            return f"[{label or Path(original).name}]({self.asset_url_builder(target)})"

        def replace_mediawiki(match: re.Match) -> str:
            original = match.group(1).strip()
            options = [o for o in (match.group(2) or '').split('|') if o.strip()]
            captions = [o.strip() for o in options if not is_image_option(o)]
            alt = captions[-1] if captions else Path(original).stem

            exported = lookup(original)
            if not exported:
                # Not exported (missing or skipped): keep a readable reference.
                return render(Path(original).name, alt, original)
            return render(exported, alt, original)

        content = FILE_RE.sub(replace_mediawiki, content or '')

        def replace_markdown(match: re.Match) -> str:
            alt, target = match.group(1), match.group(2).strip()

            # Leave external images and already-absolute asset URLs alone.
            if target.startswith(('http://', 'https://', '//', 'data:')):
                return match.group(0)

            raw_name = target.split('#')[0].split('?')[0]
            exported = lookup(raw_name) or lookup(Path(raw_name).name)
            if not exported:
                if target.startswith('/'):
                    return match.group(0)
                exported = Path(raw_name).name

            return render(exported, alt, raw_name)

        content = re.sub(
            r'!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)', replace_markdown, content
        )

        def replace_file_link(match: re.Match) -> str:
            """Point a plain link at an exported file when it names one.

            Pandoc writes a link rather than an image wherever an image cannot
            carry what the wikitext put in it - a File: whose caption holds a
            link, say - and the target is then a bare file name that nothing
            else resolves. Page links have already been made absolute by this
            point, so a relative target naming a known file is a file.
            """
            label, target = match.group(1), match.group(2).strip()
            if target.startswith(('http://', 'https://', '//', 'data:', '/', '#', 'mailto:')):
                return match.group(0)

            raw_name = target.split('#')[0].split('?')[0]
            exported = lookup(raw_name) or lookup(Path(raw_name).name)
            if not exported:
                return match.group(0)

            return f"[{label}]({self.asset_url_builder(exported)})"

        return re.sub(
            r'(?<!\!)\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)',
            replace_file_link,
            content,
        )

    def fix_pandoc_links(self, content: str) -> str:
        """Tidy the markdown Pandoc produces for wiki links and images.

        * ``[text](target "text")`` -> ``[text](target)`` (redundant title)
        * ``![](img.png "Caption")`` followed by a bare ``Caption`` paragraph
          -> ``![Caption](img.png)``
        """
        if not content:
            return ''

        def merge_caption(match: re.Match) -> str:
            src, title, caption = match.group(1), match.group(2), match.group('caption')
            if caption.strip() == title.strip():
                return f'![{caption.strip()}]({src})\n'
            return match.group(0)

        content = ORPHAN_CAPTION_RE.sub(merge_caption, content)

        def drop_redundant_title(match: re.Match) -> str:
            text, target, title = match.group(1), match.group(2), match.group(3)
            if title is not None and title.strip() == text.strip():
                return f'[{text}]({target})'
            return match.group(0)

        return MD_LINK_RE.sub(drop_redundant_title, content)

    def resolve_wiki_targets(
        self,
        content: str,
        link_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> str:
        """Rewrite markdown links that still point at MediaWiki page titles.

        Pandoc turns ``[[Settore Basi Dati]]`` into ``[Settore Basi
        Dati](Settore_Basi_Dati)``: a relative target that is a wiki title, not
        a Wiki.js path. Those are resolved here; real URLs, anchors and
        absolute paths are left untouched.
        """
        def replace(match: re.Match) -> str:
            text, target, title = match.group(1), match.group(2), match.group(3)

            if not target or EXTERNAL_TARGET_RE.match(target):
                return match.group(0)

            raw_target, _, fragment = target.partition('#')
            wiki_title = raw_target.replace('_', ' ').strip()
            if not wiki_title:
                return match.group(0)

            resolved = link_resolver(wiki_title) if link_resolver else None
            if resolved is None:
                self.unresolved_links[wiki_title] = self.unresolved_links.get(wiki_title, 0) + 1
                resolved = self.normalize_page_title(wiki_title)

            anchor = '#' + slugify(fragment, fallback='') if fragment else ''
            suffix = f' "{title}"' if title else ''
            return f'[{text}](/{resolved.lstrip("/")}{anchor}{suffix})'

        return MD_LINK_RE.sub(replace, content or '')

    # ------------------------------------------------------------------ tags

    def map_categories_to_tags(self, categories: List[str]) -> List[str]:
        """Convert MediaWiki categories into Wiki.js tags."""
        tags: List[str] = []
        for category in categories or []:
            name = str(category)
            if ':' in name:
                name = name.split(':', 1)[1]
            tag = slugify(name, fallback='')
            if tag and tag not in tags:
                tags.append(tag)
        return tags

    # ------------------------------------------------------------ whole page

    def transform_page(
        self,
        page: WikiPage,
        image_mapping: Optional[Dict[str, str]] = None,
        link_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> bool:
        """Transform one page in place, from wikitext to Wiki.js markdown.

        A page whose ``content_format`` is already ``"markdown"`` is left
        untouched, so re-running a transform over an export is safe.

        Args:
            page: Page to transform (modified in place)
            image_mapping: original image filename -> exported filename
            link_resolver: Maps a MediaWiki title to a Wiki.js path

        Returns:
            True on success.
        """
        try:
            if page.content_format == 'markdown':
                self.logger.debug(f"Page already transformed, skipping: {page.title}")
                return True

            wikitext = page.content or ''

            # Categories and templates are read before Pandoc touches them.
            categories = page.categories or self.extract_categories(wikitext)
            for name in self.extract_templates(wikitext):
                self.templates_seen[name] = self.templates_seen.get(name, 0) + 1

            markdown = self.convert_wikitext_to_markdown(
                self.normalize_wikitext(self.strip_categories(wikitext)), page.title
            )
            if markdown is None:
                return False

            markdown = self.cleanup_markdown(markdown)
            markdown = self.fix_pandoc_links(markdown)
            # Any [[...]] Pandoc left behind (inside nowiki, code blocks, ...).
            markdown = self.resolve_media_links(markdown, image_mapping)
            markdown = self.transform_internal_links(markdown, link_resolver)
            markdown = self.resolve_wiki_targets(markdown, link_resolver)
            markdown = self.update_image_references(markdown, image_mapping)

            page.content = markdown
            page.content_format = 'markdown'
            page.categories = self.map_categories_to_tags(categories)
            page.path = page.path or self.normalize_page_title(page.title, page.namespace)

            self.logger.debug(f"Transformed page: {page.title}")
            return True

        except RuntimeError:
            # Missing Pandoc is fatal for the whole run, not just this page.
            raise
        except Exception as exc:
            message = f"Transformation failed: {exc}"
            self.logger.error(f"Failed to transform page '{page.title}': {message}")
            if self.error_callback:
                self.error_callback(page.title, 'transformation_failed', message)
            return False

    def transform_batch(
        self,
        pages: List[WikiPage],
        image_mapping: Optional[Dict[str, str]] = None,
        link_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> tuple:
        """Transform several pages.

        Returns:
            Tuple of (success_count, failure_count).
        """
        succeeded = failed = 0
        for page in pages:
            if self.transform_page(page, image_mapping, link_resolver):
                succeeded += 1
            else:
                failed += 1

        self.logger.info(f"Transformed {succeeded} pages, {failed} failed")
        return succeeded, failed
