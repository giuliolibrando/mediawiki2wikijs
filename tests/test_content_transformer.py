"""Tests for the wikitext to Wiki.js markdown transformation."""

import time

import pytest

from src.lib.content_transformer import (
    INLINE_ATTR_RE,
    MD_LINK_RE,
    ContentTransformer,
    is_image_option,
)
from src.models import WikiPage

pandoc = pytest.importorskip('pypandoc')

try:
    pandoc.get_pandoc_version()
except (OSError, ImportError):                       # pragma: no cover
    pytest.skip('Pandoc is not installed', allow_module_level=True)


@pytest.fixture
def transformer():
    return ContentTransformer(asset_url_builder=lambda name: f'/mediawiki/{name}')


def make_page(content, title='Prova', namespace='Main'):
    return WikiPage(id='1', title=title, namespace=namespace, content=content)


# ------------------------------------------------------------- link rewriting

def test_wikilinks_become_markdown_links_to_resolved_paths(transformer):
    page = make_page('Vedi [[Settore Basi Dati]] e [[Help:Foo|la guida]].')

    assert transformer.transform_page(
        page,
        link_resolver={'Settore Basi Dati': 'settore-basi-dati',
                       'Help:Foo': 'help/foo'}.get,
    )

    assert '[Settore Basi Dati](/settore-basi-dati)' in page.content
    assert '[la guida](/help/foo)' in page.content


def test_namespaced_titles_are_not_mistaken_for_urls(transformer):
    """"Help:Foo" is a wiki title; only real schemes are external."""
    page = make_page('[[Help:Foo|guida]] e [https://example.com Esempio]')

    transformer.transform_page(page, link_resolver=lambda t: 'help/foo' if t == 'Help:Foo' else None)

    assert '(/help/foo)' in page.content
    assert '(https://example.com)' in page.content     # left alone


def test_unresolved_links_are_counted_and_still_rewritten(transformer):
    page = make_page('[[Pagina Mancante]]')

    transformer.transform_page(page, link_resolver=lambda title: None)

    assert '(/pagina-mancante)' in page.content
    assert transformer.unresolved_links == {'Pagina Mancante': 1}


def test_section_anchors_are_slugified(transformer):
    page = make_page('[[Pagina#Sezione Due|anchor]]')

    transformer.transform_page(page, link_resolver=lambda t: 'pagina')

    assert '(/pagina#sezione-due)' in page.content


# ------------------------------------------------------------ image rewriting

def test_images_point_at_the_uploaded_asset(transformer):
    page = make_page('[[File:Schermata 2024.png|thumb|300px|La didascalia]]')

    transformer.transform_page(page, image_mapping={'Schermata 2024.png': 'schermata-2024.png'})

    assert '![La didascalia](/mediawiki/schermata-2024.png)' in page.content


def test_localised_file_namespaces_are_recognised(transformer):
    """Pandoc only knows "File:"; "Immagine:" has to be normalised first."""
    page = make_page('[[Immagine:Logo.PNG]]')

    transformer.transform_page(page, image_mapping={'Logo.PNG': 'logo.png'})

    assert '/mediawiki/logo.png' in page.content
    assert 'Immagine:' not in page.content


def test_image_lookup_tolerates_underscores_and_case(transformer):
    page = make_page('[[File:Stud_internazionali.jpg]]')

    transformer.transform_page(
        page, image_mapping={'Stud internazionali.jpg': 'stud-internazionali.jpg'}
    )

    assert '/mediawiki/stud-internazionali.jpg' in page.content


def test_external_images_are_left_untouched(transformer):
    page = make_page('http://example.com/x.png diretto\n\n[https://example.com/a.png link]')

    transformer.transform_page(page, image_mapping={})

    assert 'example.com' in page.content


@pytest.mark.parametrize('token, expected', [
    ('thumb', True), ('300px', True), ('left', True), ('miniatura', True),
    ('alt=Qualcosa', True), ('La didascalia', False), ('', True),
])
def test_image_option_detection(token, expected):
    assert is_image_option(token) is expected


# --------------------------------------------------------- categories & tags

def test_categories_are_extracted_and_removed_from_the_body(transformer):
    page = make_page('Testo\n\n[[Category:Reti]]\n[[Categoria:Basi Dati]]')

    transformer.transform_page(page)

    assert page.categories == ['reti', 'basi-dati']
    assert 'Category' not in page.content and 'Categoria' not in page.content


def test_explicit_categories_take_precedence_over_inline_ones(transformer):
    page = make_page('x\n[[Category:Inline]]')
    page.categories = ['Dalla API']

    transformer.transform_page(page)

    assert page.categories == ['dalla-api']


def test_category_prefixes_are_stripped_from_tags(transformer):
    assert transformer.map_categories_to_tags(['Category:Reti', 'Basi Dati']) == \
        ['reti', 'basi-dati']


# ------------------------------------------------------------------- cleanup

def test_magic_words_and_pandoc_artefacts_are_removed(transformer):
    page = make_page("__TOC__\n\n'''Grassetto'''\n\n__NOTOC__")

    transformer.transform_page(page)

    assert '__TOC__' not in page.content
    assert '**Grassetto**' in page.content


def test_tables_survive_the_conversion(transformer):
    page = make_page('{| class="wikitable"\n! A !! B\n|-\n| 1 || 2\n|}')

    transformer.transform_page(page)

    assert '| A' in page.content and '| 1' in page.content
    assert '{.wikitable}' not in page.content


def test_templates_are_recorded_rather_than_silently_dropped(transformer):
    page = make_page('{{Nota|attenzione}} testo')

    transformer.transform_page(page)

    assert transformer.templates_seen == {'Nota': 1}


# ------------------------------------------------------------- idempotency

def test_a_transformed_page_is_not_transformed_again(transformer):
    page = make_page('[[Link]]')
    transformer.transform_page(page, link_resolver=lambda t: 'link')
    once = page.content

    assert transformer.transform_page(page, link_resolver=lambda t: 'link')
    assert page.content == once


# ------------------------------------------------------------------ robustness

def test_link_patterns_do_not_backtrack_exponentially():
    """An unterminated link must not hang the conversion."""
    evil = '[' + 'a\\' * 500 + ' never closed'

    for pattern in (MD_LINK_RE, INLINE_ATTR_RE):
        started = time.perf_counter()
        pattern.sub('', evil)
        assert time.perf_counter() - started < 1.0


def test_empty_content_converts_to_empty_markdown(transformer):
    page = make_page('')
    assert transformer.transform_page(page)


def test_pandoc_is_only_required_for_the_conversion_itself():
    """The slug and tag helpers must work without Pandoc being probed."""
    transformer = ContentTransformer()
    assert transformer._pandoc_version is None
    assert transformer.normalize_page_title('Pagina Di Prova') == 'pagina-di-prova'
    assert transformer.map_categories_to_tags(['Reti']) == ['reti']
    assert transformer._pandoc_version is None


# ------------------------------------------------- non-image attachments

def test_pdfs_and_documents_are_linked_not_embedded(transformer):
    """Wiki.js cannot render a PDF inline, and MediaWiki links it too."""
    page = make_page('Documentazione: [[File:Doc ANS.pdf|Ultima versione]]')

    transformer.transform_page(page, image_mapping={'Doc ANS.pdf': 'doc-ans.pdf'})

    assert '[Ultima versione](/mediawiki/doc-ans.pdf)' in page.content
    assert '![' not in page.content


def test_a_document_without_a_caption_is_linked_by_filename(transformer):
    page = make_page('[[File:Dati.xlsx]]')

    transformer.transform_page(page, image_mapping={'Dati.xlsx': 'dati.xlsx'})

    assert '[Dati.xlsx](/mediawiki/dati.xlsx)' in page.content


def test_real_images_are_still_embedded(transformer):
    page = make_page('[[File:Foto.JPG|thumb|La foto]]')

    transformer.transform_page(page, image_mapping={'Foto.JPG': 'foto.jpg'})

    assert '![La foto](/mediawiki/foto.jpg)' in page.content


# -------------------------------------------------------------- galleries

def test_gallery_entries_become_file_links():
    # Pandoc drops a <gallery>, taking every file it showed with it.
    transformer = ContentTransformer()
    out = transformer.expand_galleries(
        '<gallery widths=200px>\n'
        'Nota.pdf|Una nota\n'
        'photo.jpg\n'
        '</gallery>\n'
    )

    assert '[[File:Nota.pdf|Una nota]]' in out
    assert '[[File:photo.jpg]]' in out
    assert 'gallery' not in out


def test_gallery_keeps_a_namespace_the_entry_already_has():
    transformer = ContentTransformer()
    out = transformer.expand_galleries('<gallery>\nImmagine:Logo.png|C\n</gallery>')

    assert '[[Immagine:Logo.png|C]]' in out
    assert 'File:Immagine:' not in out


def test_gallery_ignores_blank_lines_and_a_leading_colon():
    transformer = ContentTransformer()
    out = transformer.expand_galleries('<gallery>\n\n  :Logo.png  \n\n</gallery>')

    assert out.strip() == '[[File:Logo.png]]'


def test_an_empty_gallery_leaves_nothing_behind():
    transformer = ContentTransformer()

    out = transformer.expand_galleries('a\n<gallery>\n</gallery>\nb')

    assert 'gallery' not in out
    assert out.split() == ['a', 'b']


def test_normalize_wikitext_expands_galleries_and_aliases_together():
    transformer = ContentTransformer()
    out = transformer.normalize_wikitext('<gallery>\nImmagine:Logo.png|C\n</gallery>')

    # The alias is canonicalised after the gallery is expanded.
    assert '[[File:Logo.png|C]]' in out


# ------------------------------------------------------- the Media namespace

def test_media_links_point_at_the_file_not_a_page():
    # [[Media:x]] links to the file; Pandoc keeps the prefix in the target, and
    # the page-link resolution would otherwise make it /media-x-pdf.
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.resolve_media_links('[Nota](Media:note.pdf)')

    assert out == '[Nota](/mediawiki/note.pdf)'


def test_media_links_use_the_exported_filename():
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    # Pandoc writes the target with underscores, as MediaWiki stores it; the
    # lookup has to find the name the export used all the same.
    out = transformer.resolve_media_links(
        '[Nota](Media:Nota_29452.pdf)', {'Nota 29452.pdf': 'nota-29452.pdf'},
    )

    assert out == '[Nota](/mediawiki/nota-29452.pdf)'


def test_a_media_label_wrapped_over_two_lines_is_still_replaced():
    # Pandoc wraps a long label, so the link text can hold a newline.
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.resolve_media_links(
        '[Media:Relazione Riunione\nStranieri_FINALE.pdf]'
        '(Media:Relazione_Riunione_Stranieri_FINALE.pdf)'
    )

    assert out == '[Relazione_Riunione_Stranieri_FINALE.pdf]' \
                  '(/mediawiki/Relazione_Riunione_Stranieri_FINALE.pdf)'


def test_an_uncaptioned_media_link_is_labelled_with_the_file_name():
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.resolve_media_links('[Media:note.pdf](Media:note.pdf)')

    assert out == '[note.pdf](/mediawiki/note.pdf)'


def test_media_resolution_leaves_page_links_alone():
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')
    content = '[Page](Some Page)\n[Other](/already/absolute)\n'

    assert transformer.resolve_media_links(content) == content


def test_an_image_pandoc_made_of_a_media_link_becomes_a_link():
    # Media: never embeds. Pandoc still writes an image for one nested in a
    # File: caption, and that image is wrong however it got there.
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.resolve_media_links('![alt](Media:photo.jpg)')

    assert out == '[alt](/mediawiki/photo.jpg)'


def test_a_plain_link_naming_an_exported_file_points_at_the_asset():
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.update_image_references(
        '[disegno](www.uniroma1.it.jpg)', {'www.uniroma1.it.jpg': 'www-uniroma1-it.jpg'},
    )

    assert out == '[disegno](/mediawiki/www-uniroma1-it.jpg)'


def test_a_plain_link_to_an_unknown_target_is_left_alone():
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')
    content = '[a page](/some-page)\n[external](https://example.com/x.jpg)\n'

    assert transformer.update_image_references(content, {}) == content


def test_a_media_image_stays_a_link_rather_than_becoming_an_embed():
    # That is the whole difference between File: and Media:.
    transformer = ContentTransformer(asset_url_builder=lambda n: f'/mediawiki/{n}')

    out = transformer.resolve_media_links('[Foto](Media:photo.jpg)')

    assert out.startswith('[')
    assert not out.startswith('![')


# -------------------------------------------------- space-indented pre blocks

def test_space_indented_lines_become_a_code_block():
    # Pandoc otherwise makes a paragraph of inline code spans out of these,
    # joined by hard breaks and with every space turned into a non-breaking
    # one - a wall of wrapped text where the wiki had a neat box.
    transformer = ContentTransformer()

    out = transformer.wrap_preformatted_blocks(' DELETE FROM x;\n commit;\n')

    assert out == ('<syntaxhighlight lang="text">\n'
                   'DELETE FROM x;\ncommit;\n</syntaxhighlight>\n')


def test_a_blank_line_ends_a_preformatted_block():
    transformer = ContentTransformer()

    out = transformer.wrap_preformatted_blocks(' one\n\n two\n')

    # Two blocks, and fenced so that they stay two: written as indented code,
    # a blank line between them would not separate them.
    assert out.count('<syntaxhighlight') == 2


def test_preformatted_keeps_indentation_beyond_the_first_space():
    # MediaWiki eats exactly one space; the rest is the block's own layout.
    transformer = ContentTransformer()

    out = transformer.wrap_preformatted_blocks(' def f():\n     return 1\n')

    assert '\ndef f():\n    return 1\n' in out


def test_an_existing_verbatim_region_is_left_alone():
    transformer = ContentTransformer()
    source = '<nowiki>\n indented inside nowiki\n</nowiki>\n'

    assert transformer.wrap_preformatted_blocks(source) == source


def test_preformatted_survives_the_whole_pipeline_without_nbsp(transformer):

    page = WikiPage(
        id='1', title='T', namespace='Main',
        content='Intro\n\n SELECT a, b FROM t;\n COMMIT;\n',
    )

    transformer.transform_page(page)

    assert '\xa0' not in page.content           # no non-breaking spaces
    assert '`SELECT' not in page.content        # not an inline code span
    assert '```' in page.content
    assert 'SELECT a, b FROM t;' in page.content
