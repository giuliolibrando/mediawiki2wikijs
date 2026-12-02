"""End-to-end tests over an export directory: transform, re-run, select, import.

These exercise the behaviour that matters for running the tool more than once
over the same export, with no MediaWiki and no Wiki.js involved.
"""

import pytest

from src.lib.frontmatter import dumps as frontmatter_dumps, loads as frontmatter_loads
from src.lib.manifest import ExportManifest, ImageRecord, content_hash
from src.lib.storage_manager import StorageManager
from src.lib.transform_runner import bootstrap_manifest, transform_export
from src.models import WikiPage

pandoc = pytest.importorskip('pypandoc')

try:
    pandoc.get_pandoc_version()
except (OSError, ImportError):                      # pragma: no cover
    pytest.skip('Pandoc is not installed', allow_module_level=True)


WIKITEXT_HUB = """'''Settore Basi Dati''' - indice del settore.

== Pagine ==
* [[Anagrafe Studenti]]
* [[Chiavi ssh private/public]]

[[Category:Basi Dati]]
"""

WIKITEXT_PAGE = """Dati degli studenti.

[[File:Stud internazionali.jpg|thumb|300px|Studenti internazionali]]

Torna a [[Settore Basi Dati]].
"""


@pytest.fixture
def legacy_export(export_dir):
    """An export with raw wikitext, no manifest and no front matter."""
    main = export_dir / 'Main'
    main.mkdir()
    (main / 'Settore Basi Dati.md').write_text(WIKITEXT_HUB, encoding='utf-8')
    (main / 'Anagrafe Studenti.md').write_text(WIKITEXT_PAGE, encoding='utf-8')
    (main / 'Chiavi ssh private-public.md').write_text('Chiavi.\n', encoding='utf-8')

    storage = StorageManager(export_dir)
    (storage.create_images_dir() / 'stud-internazionali.jpg').write_bytes(b'\xff\xd8jpeg')

    manifest = ExportManifest.load_or_new(export_dir)
    manifest.put_image(ImageRecord(original_filename='Stud internazionali.jpg',
                                   exported_filename='stud-internazionali.jpg',
                                   file='images/stud-internazionali.jpg',
                                   status='downloaded',
                                   pages=['Anagrafe Studenti']))
    return storage, manifest


def test_a_legacy_export_is_indexed_then_transformed(legacy_export, config, caplog):
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    added = bootstrap_manifest(storage, manifest, config, logger)
    assert added == 3

    succeeded, failed, _ = transform_export(storage, manifest, config, logger)
    assert (succeeded, failed) == (3, 0)

    hub = (storage.base_dir / 'Main' / 'Settore Basi Dati.md').read_text(encoding='utf-8')
    meta, body = frontmatter_loads(hub)

    # Internal links resolved against the other exported pages
    assert '[Anagrafe Studenti](/anagrafe-studenti)' in body
    # A title with a slash resolves through its sanitized filename
    assert '(/chiavi-ssh-private-public)' in body
    # Categories became tags and left the body
    assert meta['tags'] == ['basi-dati']
    assert 'Category' not in body
    assert meta['content_format'] == 'markdown'


def test_images_point_at_the_wikijs_asset_path(legacy_export, config):
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    bootstrap_manifest(storage, manifest, config, logger)
    transform_export(storage, manifest, config, logger)

    _, body = frontmatter_loads(
        (storage.base_dir / 'Main' / 'Anagrafe Studenti.md').read_text(encoding='utf-8')
    )

    assert '![Studenti internazionali](/mediawiki/stud-internazionali.jpg)' in body


def test_transforming_twice_is_a_no_op(legacy_export, config):
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    bootstrap_manifest(storage, manifest, config, logger)
    transform_export(storage, manifest, config, logger)
    first = (storage.base_dir / 'Main' / 'Settore Basi Dati.md').read_text(encoding='utf-8')

    succeeded, failed, skipped = transform_export(storage, manifest, config, logger)

    assert (succeeded, failed) == (0, 0)
    assert skipped == 3
    assert (storage.base_dir / 'Main' / 'Settore Basi Dati.md').read_text(
        encoding='utf-8') == first


def test_force_leaves_an_already_transformed_page_exactly_as_it_was(legacy_export, config):
    """--force must not re-run the converter over markdown.

    A page is converted from its wikitext and the export keeps only the
    result, so a page already in markdown has nothing left to convert. Running
    the wikitext converter over it again does not redo the conversion, it
    strips a few more links and images on every pass - which is how a real
    export came out with fewer references than the run before.
    """
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    bootstrap_manifest(storage, manifest, config, logger)
    transform_export(storage, manifest, config, logger)

    path = storage.base_dir / 'Main' / 'Settore Basi Dati.md'
    before = path.read_text(encoding='utf-8')

    record = manifest.page_by_file('Main/Settore Basi Dati.md')
    record.imported_hash = 'already-imported'

    succeeded, failed, skipped = transform_export(
        storage, manifest, config, logger, force=True,
    )

    assert (succeeded, failed) == (0, 0)
    assert skipped >= 1
    assert path.read_text(encoding='utf-8') == before
    # Nothing was rewritten, so what was imported still stands.
    assert record.imported_hash == 'already-imported'


def test_unchanged_pages_are_detectable_between_imports(legacy_export, config):
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    bootstrap_manifest(storage, manifest, config, logger)
    transform_export(storage, manifest, config, logger)

    path = storage.base_dir / 'Main' / 'Anagrafe Studenti.md'
    _, body = frontmatter_loads(path.read_text(encoding='utf-8'))
    record = manifest.page_by_file('Main/Anagrafe Studenti.md')

    # Simulate a first import.
    record.imported_hash = content_hash(body)

    # Nothing changed on disk: the hash still matches.
    _, body_again = frontmatter_loads(path.read_text(encoding='utf-8'))
    assert content_hash(body_again) == record.imported_hash

    # Editing the page makes it differ again.
    meta, body_again = frontmatter_loads(path.read_text(encoding='utf-8'))
    path.write_text(frontmatter_dumps(meta, body_again + '\nAggiunta.\n'), encoding='utf-8')
    _, edited = frontmatter_loads(path.read_text(encoding='utf-8'))
    assert content_hash(edited) != record.imported_hash


def test_hand_edited_front_matter_wins_over_the_derived_values(legacy_export, config):
    storage, manifest = legacy_export
    import logging
    logger = logging.getLogger('test')

    path = storage.base_dir / 'Main' / 'Anagrafe Studenti.md'
    path.write_text(
        frontmatter_dumps(
            {'title': 'Anagrafe degli Studenti', 'wikijs_path': 'db/anagrafe',
             'tags': ['scelto-a-mano'], 'content_format': 'wikitext'},
            WIKITEXT_PAGE,
        ),
        encoding='utf-8',
    )

    bootstrap_manifest(storage, manifest, config, logger)
    record = manifest.page_by_file('Main/Anagrafe Studenti.md')

    assert record.title == 'Anagrafe degli Studenti'
    assert record.wikijs_path == 'db/anagrafe'
    assert record.tags == ['scelto-a-mano']


def test_a_path_prefix_is_applied_to_every_generated_link(legacy_export, config):
    storage, manifest = legacy_export
    config.wikijs_path_prefix = 'mediawiki'
    import logging
    logger = logging.getLogger('test')

    bootstrap_manifest(storage, manifest, config, logger)
    transform_export(storage, manifest, config, logger)

    _, body = frontmatter_loads(
        (storage.base_dir / 'Main' / 'Settore Basi Dati.md').read_text(encoding='utf-8')
    )

    assert '(/mediawiki/anagrafe-studenti)' in body


# ------------------------------------------------- asset URLs at import time

def test_retarget_assets_rewrites_only_link_targets():
    from import_wikijs import retarget_assets

    url_map = {'/mediawiki/logo.png': '/_files/mediawiki/logo.png'}
    content = (
        '![](/mediawiki/logo.png)\n'
        '[doc](/mediawiki/logo.png "title")\n'
        'The path /mediawiki/logo.png in prose stays as it is.\n'
        '`/mediawiki/logo.png`\n'
        '[other](/mediawiki/other.png)\n'
    )

    out = retarget_assets(content, url_map)

    assert '![](/_files/mediawiki/logo.png)' in out
    assert '[doc](/_files/mediawiki/logo.png "title")' in out
    assert 'The path /mediawiki/logo.png in prose stays' in out
    assert '`/mediawiki/logo.png`' in out
    assert '[other](/mediawiki/other.png)' in out      # unknown target untouched


def test_retarget_assets_is_a_no_op_without_a_map():
    from import_wikijs import retarget_assets

    assert retarget_assets('![](/mediawiki/x.png)', {}) == '![](/mediawiki/x.png)'


def test_asset_url_map_prefers_the_name_the_server_stored(tmp_path):
    from import_wikijs import build_asset_url_map
    from src.lib.manifest import ExportManifest, ImageRecord
    from src.lib.wikijs_client import WikiJsClientV3

    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_image(ImageRecord(
        original_filename='Logo.PNG', exported_filename='logo.png',
        file='images/logo.png', source_url='', status='downloaded',
        wikijs_path='/_files/mediawiki/logo-1.png',       # renamed on upload
    ))
    manifest.put_image(ImageRecord(
        original_filename='Other.PNG', exported_filename='other.png',
        file='images/other.png', source_url='', status='downloaded',
    ))

    client = WikiJsClientV3('https://wiki.example.com', 'token')
    url_map = build_asset_url_map(manifest, client, 'mediawiki')

    # The stored name wins over the one that was sent.
    assert url_map['/mediawiki/logo.png'] == '/_files/mediawiki/logo-1.png'
    # Not uploaded yet: fall back to where this server would serve it.
    assert url_map['/mediawiki/other.png'] == '/_files/mediawiki/other.png'


def test_asset_url_map_is_empty_for_wikijs_2(tmp_path):
    # Wiki.js 2 serves an asset at exactly the path the export wrote.
    from import_wikijs import build_asset_url_map
    from src.lib.manifest import ExportManifest, ImageRecord
    from src.lib.wikijs_client import WikiJsClientV2

    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_image(ImageRecord(
        original_filename='Logo.PNG', exported_filename='logo.png',
        file='images/logo.png', source_url='', status='downloaded',
    ))

    client = WikiJsClientV2('https://wiki.example.com', 'key')

    assert build_asset_url_map(manifest, client, 'mediawiki') == {}


def test_force_reports_markdown_pages_as_skipped(tmp_path):
    """The guard is reported, not silent, so a re-export is the obvious next step."""
    from src.lib.manifest import ExportManifest, PageRecord
    from src.lib.storage_manager import StorageManager
    from src.lib.transform_runner import transform_export

    storage = StorageManager(tmp_path)
    (tmp_path / 'Main').mkdir(exist_ok=True)
    page_file = tmp_path / 'Main' / 'Done.md'
    original = '# Already markdown\n\n![](/mediawiki/x.png)\n'
    page_file.write_text(original, encoding='utf-8')

    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_page(PageRecord(
        title='Done', namespace='Main', source_id='1', source_url='', revision_id='1',
        file='Main/Done.md', wikijs_path='done', content_format='markdown',
    ))

    class _Config:
        wikijs_asset_folder = 'mediawiki'
        wikijs_path_prefix = ''
        include_namespace_in_path = False

    import logging
    succeeded, failed, skipped = transform_export(
        storage, manifest, _Config(), logging.getLogger('t'), force=True,
    )

    assert (succeeded, failed, skipped) == (0, 0, 1)
    assert page_file.read_text(encoding='utf-8') == original


def test_a_page_that_is_empty_in_mediawiki_is_not_a_failed_import():
    """Wiki.js refuses an empty page, and there is nothing to import anyway."""
    import logging
    from import_wikijs import import_page

    class RefusingClient:
        def create_page(self, **kwargs):
            raise AssertionError('should not have tried to create an empty page')

        def update_page(self, **kwargs):
            raise AssertionError('should not have emptied an existing page')

    page = WikiPage(id='1', title='Visualizza Insegnamenti', namespace='Main',
                    content='   \n\n', path='visualizza-insegnamenti')

    for existing in (None, {'id': '7'}):
        success, status, page_id = import_page(
            client=RefusingClient(), page=page, existing=existing, force=True,
            skip_existing=False, dry_run=False, record=None, locale='en',
            editor='markdown', logger=logging.getLogger('test'),
        )
        assert (success, status) == (True, 'empty')
        assert page_id == (None if existing is None else '7')
