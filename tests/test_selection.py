"""Tests for selecting part of an export (one MediaWiki section per Wiki.js site)."""

import re

import pytest

from src.lib.manifest import ExportManifest, ImageRecord, PageRecord
from src.lib.selection import (
    PageSelector,
    SelectionCriteria,
    extract_link_targets,
    read_title_list,
)


@pytest.fixture
def manifest(export_dir):
    """Two sections linked from their own hub page, plus one orphan."""
    manifest = ExportManifest(export_dir)

    pages = [
        # Settore Basi Dati
        PageRecord(title='Settore Basi Dati', file='Main/Settore Basi Dati.md',
                   wikijs_path='settore-basi-dati',
                   links=['Anagrafe Studenti', 'Cluster MySql'], tags=['db']),
        PageRecord(title='Anagrafe Studenti', file='Main/Anagrafe Studenti.md',
                   wikijs_path='anagrafe-studenti', links=['Utenti db'],
                   images=['stud-internazionali.jpg']),
        PageRecord(title='Cluster MySql', file='Main/Cluster MySql.md',
                   wikijs_path='cluster-mysql', links=[]),
        PageRecord(title='Utenti db', file='Main/Utenti db.md',
                   wikijs_path='utenti-db', links=[]),
        # Settore WiFi
        PageRecord(title='RETE WIFI', file='Main/RETE WIFI.md',
                   wikijs_path='rete-wifi', links=['SSID nascosto'], tags=['reti']),
        PageRecord(title='SSID nascosto', file='Main/SSID nascosto.md',
                   wikijs_path='ssid-nascosto', links=[], tags=['reti'],
                   images=['ssid.png']),
        # Neither section
        PageRecord(title='Pagina principale', file='Main/Pagina principale.md',
                   wikijs_path='pagina-principale',
                   links=['Settore Basi Dati', 'RETE WIFI']),
        PageRecord(title='Orfana', file='Help/Orfana.md', namespace='Help',
                   wikijs_path='orfana', links=[]),
    ]
    for page in pages:
        manifest.put_page(page)

    manifest.put_image(ImageRecord(original_filename='Stud internazionali.jpg',
                                   exported_filename='stud-internazionali.jpg',
                                   pages=['Anagrafe Studenti']))
    manifest.put_image(ImageRecord(original_filename='Ssid.png',
                                   exported_filename='ssid.png',
                                   pages=['SSID nascosto']))
    return manifest


def titles(records):
    return sorted(record.title for record in records)


# ----------------------------------------------------------- link extraction

def test_extract_wikitext_links():
    content = 'Vedi [[Settore Basi Dati]], [[Help:Foo|guida]] e [[Pagina#Sez|x]].'
    assert extract_link_targets(content) == ['Settore Basi Dati', 'Help:Foo', 'Pagina']


def test_file_and_category_links_are_not_pages():
    content = '[[File:Logo.png]] [[Category:Reti]] [[Pagina Vera]]'
    assert extract_link_targets(content) == ['Pagina Vera']


def test_extract_markdown_links_returns_paths():
    content = '[a](/settore-basi-dati) [b](https://example.com) ![i](/mediawiki/x.png)'
    assert extract_link_targets(content, 'markdown') == ['/settore-basi-dati']


# -------------------------------------------------------------- reachability

def test_section_is_selected_by_reachability_from_its_hub(manifest):
    selector = PageSelector(manifest)

    selected = selector.select(SelectionCriteria(linked_from=['Settore Basi Dati']))

    assert titles(selected) == ['Anagrafe Studenti', 'Cluster MySql',
                                'Settore Basi Dati', 'Utenti db']


def test_the_other_section_is_disjoint(manifest):
    selector = PageSelector(manifest)

    selected = selector.select(SelectionCriteria(linked_from=['RETE WIFI']))

    assert titles(selected) == ['RETE WIFI', 'SSID nascosto']


def test_depth_limits_how_far_links_are_followed(manifest):
    selector = PageSelector(manifest)

    depth1 = selector.select(SelectionCriteria(linked_from=['Settore Basi Dati'], link_depth=1))
    depth0 = selector.select(SelectionCriteria(linked_from=['Settore Basi Dati'], link_depth=0))

    assert titles(depth1) == ['Anagrafe Studenti', 'Cluster MySql', 'Settore Basi Dati']
    assert titles(depth0) == ['Settore Basi Dati']


def test_an_unknown_hub_selects_nothing(manifest):
    selector = PageSelector(manifest)
    assert selector.select(SelectionCriteria(linked_from=['Non Esiste'])) == []


def test_several_hubs_can_be_combined(manifest):
    selector = PageSelector(manifest)

    selected = selector.select(
        SelectionCriteria(linked_from=['Settore Basi Dati', 'RETE WIFI'])
    )

    assert len(selected) == 6


def test_reachability_is_matched_case_insensitively(manifest):
    selector = PageSelector(manifest)
    assert selector.select(SelectionCriteria(linked_from=['settore basi dati']))


def test_titles_with_slashes_match_their_sanitized_filename(export_dir):
    """A legacy export knows "A/B" only as "A-B"; the link must still resolve."""
    manifest = ExportManifest(export_dir)
    manifest.put_page(PageRecord(title='Hub', file='Main/Hub.md',
                                 links=['Chiavi ssh private/public']))
    manifest.put_page(PageRecord(title='Chiavi ssh private-public',
                                 file='Main/Chiavi ssh private-public.md'))

    selected = PageSelector(manifest).select(SelectionCriteria(linked_from=['Hub']))

    assert 'Chiavi ssh private-public' in titles(selected)


# ------------------------------------------------------------- other filters

def test_select_by_tag(manifest):
    selected = PageSelector(manifest).select(SelectionCriteria(tags=['reti']))
    assert titles(selected) == ['RETE WIFI', 'SSID nascosto']


def test_select_by_namespace(manifest):
    selected = PageSelector(manifest).select(SelectionCriteria(namespaces=['Help']))
    assert titles(selected) == ['Orfana']


def test_select_by_title_regex(manifest):
    selected = PageSelector(manifest).select(SelectionCriteria(title_patterns=[r'^SSID']))
    assert titles(selected) == ['SSID nascosto']


def test_select_by_path_prefix_matches_whole_segments(manifest):
    manifest.put_page(PageRecord(title='Sub', file='Main/Sub.md',
                                 wikijs_path='rete-wifi/sub'))
    manifest.put_page(PageRecord(title='Other', file='Main/Other.md',
                                 wikijs_path='rete-wifi-altro'))

    selected = PageSelector(manifest).select(SelectionCriteria(path_prefixes=['rete-wifi']))

    assert titles(selected) == ['RETE WIFI', 'Sub']       # not "rete-wifi-altro"


def test_filters_combine_with_or(manifest):
    selected = PageSelector(manifest).select(
        SelectionCriteria(tags=['reti'], namespaces=['Help'])
    )
    assert titles(selected) == ['Orfana', 'RETE WIFI', 'SSID nascosto']


def test_exclusions_are_applied_after_the_selection(manifest):
    selected = PageSelector(manifest).select(
        SelectionCriteria(linked_from=['RETE WIFI'], exclude_title_patterns=['^SSID'])
    )
    assert titles(selected) == ['RETE WIFI']


def test_exclusions_alone_filter_the_whole_export(manifest):
    selected = PageSelector(manifest).select(
        SelectionCriteria(exclude_title_patterns=['^Settore', '^RETE'])
    )
    assert 'Settore Basi Dati' not in titles(selected)
    assert 'Orfana' in titles(selected)


def test_no_criteria_selects_everything(manifest):
    assert SelectionCriteria().is_empty()
    assert len(PageSelector(manifest).select(SelectionCriteria())) == len(manifest.pages)


def test_an_invalid_regex_is_reported_to_the_caller(manifest):
    with pytest.raises(re.error):
        PageSelector(manifest).select(SelectionCriteria(title_patterns=['[unclosed']))


# -------------------------------------------------------------------- images

def test_only_the_images_of_the_selected_pages_are_returned(manifest):
    selector = PageSelector(manifest)
    selected = selector.select(SelectionCriteria(linked_from=['RETE WIFI']))

    assert selector.images_for(selected) == {'ssid.png'}


# ---------------------------------------------------------------- title list

def test_title_list_ignores_comments_and_blanks(tmp_path):
    path = tmp_path / 'titles.txt'
    path.write_text('# commento\n\nPrima Pagina\n  Seconda Pagina  \n', encoding='utf-8')

    assert read_title_list(path) == ['Prima Pagina', 'Seconda Pagina']


def test_describe_is_human_readable(manifest):
    criteria = SelectionCriteria(linked_from=['Settore Basi Dati'], link_depth=2)
    assert 'Settore Basi Dati' in criteria.describe()
    assert 'depth 2' in criteria.describe()
    assert SelectionCriteria().describe() == 'all exported pages'
