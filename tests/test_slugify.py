"""Tests for the slug and filename helpers."""

import pytest

from src.lib.slugify import (
    sanitize_asset_filename,
    sanitize_filename,
    slugify,
    slugify_path,
    wikijs_path,
)


@pytest.mark.parametrize('source, expected', [
    ('Settore Basi Dati', 'settore-basi-dati'),
    ('Università Sapienza', 'universita-sapienza'),      # accents transliterated
    ('Peròwhat?!', 'perowhat'),
    ('  spaced  out  ', 'spaced-out'),
    ('Già---fatto', 'gia-fatto'),                        # no repeated hyphens
    ('', 'page'),
    ('???', 'page'),                                     # fallback when empty
    ('Straße', 'strasse'),
])
def test_slugify(source, expected):
    assert slugify(source) == expected


def test_slugify_is_truncated_without_trailing_hyphen():
    assert slugify('a ' * 300, max_length=20) == 'a-a-a-a-a-a-a-a-a-a'


def test_slugify_path_keeps_separators():
    assert slugify_path('Help:Advanced Topics/Sub Page') == 'help-advanced-topics/sub-page'
    assert slugify_path('a//b') == 'a/b'


@pytest.mark.parametrize('title, namespace, kwargs, expected', [
    ('Pagina principale', 'Main', {}, 'pagina-principale'),
    # the namespace prefix in the title is not duplicated into the slug
    ('Help:Foo', 'Help', {'include_namespace': True}, 'help/foo'),
    ('Help:Foo', 'Help', {}, 'foo'),
    ('Foo', 'Main', {'prefix': 'mediawiki'}, 'mediawiki/foo'),
    # Main is never added as a segment
    ('Foo', 'Main', {'include_namespace': True}, 'foo'),
    ('Foo/Bar', 'Main', {}, 'foo/bar'),
])
def test_wikijs_path(title, namespace, kwargs, expected):
    assert wikijs_path(title, namespace=namespace, **kwargs) == expected


def test_sanitize_filename_keeps_readability():
    assert sanitize_filename('Chiavi ssh private/public') == 'Chiavi ssh private-public'
    assert sanitize_filename('a:b*c?d"e<f>g|h') == 'a-b-c-d-e-f-g-h'
    assert sanitize_filename('') == 'untitled'


def test_sanitize_asset_filename_is_url_safe_and_keeps_extension():
    assert sanitize_asset_filename('Schermata 2024 alle 10.33.PNG') == \
        'schermata-2024-alle-10-33.png'
    assert sanitize_asset_filename('Stud_internazionali.jpg') == 'stud-internazionali.jpg'
