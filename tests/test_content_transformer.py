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
