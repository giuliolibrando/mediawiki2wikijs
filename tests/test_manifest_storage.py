"""Tests for the export manifest, the storage layout and resumability."""

import json

from src.lib.manifest import ExportManifest, ImageRecord, PageRecord, content_hash
from src.lib.storage_manager import StorageManager
from src.models import Checkpoint, WikiPage


# ------------------------------------------------------------------ manifest

def test_manifest_round_trips(export_dir):
    manifest = ExportManifest(export_dir)
    manifest.put_page(PageRecord(title='Foo', file='Main/Foo.md', wikijs_path='foo',
                                 tags=['a'], revision_id='12'))
    manifest.put_image(ImageRecord(original_filename='A B.png', exported_filename='a-b.png'))
    manifest.save()

    reloaded = ExportManifest.load_or_new(export_dir)

    assert len(reloaded.pages) == 1
    assert reloaded.pages['Main/Foo.md'].revision_id == '12'
    assert reloaded.image_mapping() == {'A B.png': 'a-b.png'}


def test_import_bookkeeping_survives_a_re_export(export_dir):
    """A second export must not forget what a previous import already pushed."""
    manifest = ExportManifest(export_dir)
    imported = PageRecord(title='Foo', file='Main/Foo.md', wikijs_id='42',
                          imported_hash='abc', imported_at='2026-01-01T00:00:00')
    manifest.put_page(imported)

    manifest.put_page(PageRecord(title='Foo', file='Main/Foo.md', revision_id='99'))

    record = manifest.pages['Main/Foo.md']
    assert record.revision_id == '99'          # fresh export data
    assert record.wikijs_id == '42'            # preserved import data
    assert record.imported_hash == 'abc'


def test_image_page_references_accumulate(export_dir):
    manifest = ExportManifest(export_dir)
    manifest.put_image(ImageRecord(original_filename='x.png', pages=['A']))
    manifest.put_image(ImageRecord(original_filename='x.png', pages=['B']))

    assert manifest.images['x.png'].pages == ['A', 'B']


def test_a_corrupt_manifest_does_not_block_a_run(export_dir):
    (export_dir / 'export_manifest.json').write_text('{not json', encoding='utf-8')

    manifest = ExportManifest.load_or_new(export_dir)

    assert manifest.pages == {}


def test_unknown_fields_in_a_manifest_are_ignored(export_dir):
    (export_dir / 'export_manifest.json').write_text(json.dumps({
        'version': '99',
        'pages': [{'title': 'Foo', 'file': 'Main/Foo.md', 'from_the_future': True}],
    }), encoding='utf-8')

    manifest = ExportManifest.load_or_new(export_dir)

    assert manifest.pages['Main/Foo.md'].title == 'Foo'


def test_content_hash_detects_changes():
    assert content_hash('a') == content_hash('a')
    assert content_hash('a') != content_hash('b')


def test_revision_index_maps_titles_to_revisions(export_dir):
    manifest = ExportManifest(export_dir)
    manifest.put_page(PageRecord(title='Foo', file='f.md', revision_id='7'))

    assert manifest.revision_index() == {'Foo': '7'}


# ------------------------------------------------------------------- storage

def test_pages_are_saved_with_front_matter_and_a_safe_filename(export_dir):
    storage = StorageManager(export_dir)
    page = WikiPage(id='1', title='Chiavi ssh private/public', namespace='Main',
                    content='# ciao', path='chiavi-ssh-private-public', categories=['db'])

    relative = storage.save_page_markdown(page)

    assert relative == 'Main/Chiavi ssh private-public.md'
    written = (export_dir / relative).read_text(encoding='utf-8')
    assert written.startswith('---')
    assert 'title: Chiavi ssh private/public' in written   # the real title is preserved
    assert '# ciao' in written


def test_list_pages_finds_nested_files_and_skips_images(export_dir):
    storage = StorageManager(export_dir)
    (export_dir / 'Main').mkdir()
    (export_dir / 'Main' / 'a.md').write_text('a', encoding='utf-8')
    (export_dir / 'Main' / 'sub').mkdir()
    (export_dir / 'Main' / 'sub' / 'b.md').write_text('b', encoding='utf-8')
    images = storage.create_images_dir()
    (images / 'notes.md').write_text('not a page', encoding='utf-8')

    found = {storage.relative(p) for p in storage.list_pages()}

    assert found == {'Main/a.md', 'Main/sub/b.md'}


def test_images_are_shared_across_namespaces(export_dir):
    storage = StorageManager(export_dir)
    assert storage.create_images_dir('Main') == storage.create_images_dir('Help')


def test_list_images_also_finds_a_legacy_per_namespace_layout(export_dir):
    storage = StorageManager(export_dir)
    (storage.create_images_dir() / 'new.png').write_bytes(b'x')
    legacy = export_dir / 'Main' / 'images'
    legacy.mkdir(parents=True)
    (legacy / 'old.png').write_bytes(b'x')
    (storage.create_images_dir() / 'half.png.part').write_bytes(b'x')   # partial download

    names = {p.name for p in storage.list_images()}

    assert names == {'new.png', 'old.png'}


# --------------------------------------------------------------- checkpoints

def test_export_and_import_checkpoints_do_not_overwrite_each_other(export_dir):
    storage = StorageManager(export_dir)

    export_cp = Checkpoint.create_new('export', {})
    export_cp.mark_page_processed('Pagina A')
    import_cp = Checkpoint.create_new('import', {})
    import_cp.mark_page_processed('Main/Pagina B.md')

    storage.save_checkpoint(export_cp)
    storage.save_checkpoint(import_cp)

    assert storage.load_checkpoint('export').completed_pages == {'Pagina A'}
    assert storage.load_checkpoint('import').completed_pages == {'Main/Pagina B.md'}


def test_deleting_one_checkpoint_keeps_the_other(export_dir):
    storage = StorageManager(export_dir)
    storage.save_checkpoint(Checkpoint.create_new('export', {}))
    storage.save_checkpoint(Checkpoint.create_new('import', {}))

    storage.delete_checkpoint('export')

    assert storage.load_checkpoint('export') is None
    assert storage.load_checkpoint('import') is not None


def test_a_legacy_single_checkpoint_is_still_read(export_dir):
    storage = StorageManager(export_dir)
    legacy = Checkpoint.create_new('export', {})
    legacy.mark_page_processed('Vecchia')
    legacy.save(str(export_dir / '.checkpoint'))

    assert storage.load_checkpoint('export').completed_pages == {'Vecchia'}
    assert storage.load_checkpoint('import') is None     # it belongs to the export


def test_a_corrupt_checkpoint_is_ignored(export_dir):
    storage = StorageManager(export_dir)
    (export_dir / '.checkpoint-export').write_text('{broken', encoding='utf-8')

    assert storage.load_checkpoint('export') is None


# ------------------------------------------------- clashing titles and pruning

def _record(title, file, path, **kw):
    return PageRecord(
        title=title, namespace='Main', source_id='1', source_url='',
        revision_id='1', file=file, wikijs_path=path,
        content_format='markdown', **kw
    )


def test_two_titles_reducing_to_one_name_get_separate_slots(tmp_path):
    # MediaWiki capitalises only the first letter, so these are two pages
    # there, while both want one file and one Wiki.js path.
    manifest = ExportManifest.load_or_new(tmp_path)

    first = manifest.reserve_page_slot(
        'Problematiche Spot', 'Main', 'Main/Problematiche Spot.md', 'problematiche-spot',
    )
    second = manifest.reserve_page_slot(
        'Problematiche spot', 'Main', 'Main/Problematiche spot.md', 'problematiche-spot',
    )

    assert first == ('Main/Problematiche Spot.md', 'problematiche-spot')
    assert second == ('Main/Problematiche spot-2.md', 'problematiche-spot-2')
    # The file and the path stay in step, so a file still predicts the page.
    assert second[0].casefold() != first[0].casefold()
    assert second[1] != first[1]


def test_reserved_slots_survive_a_re_export(tmp_path):
    manifest = ExportManifest.load_or_new(tmp_path)
    for title in ('Alpha', 'alpha'):
        file, path = manifest.reserve_page_slot(title, 'Main', 'Main/Alpha.md', 'alpha')
        manifest.put_page(_record(title, file, path))
    manifest.save()

    reloaded = ExportManifest.load_or_new(tmp_path)
    # Reversing the order must not reshuffle which page owns which slot.
    assert reloaded.reserve_page_slot('alpha', 'Main', 'Main/Alpha.md', 'alpha') == (
        'Main/Alpha-2.md', 'alpha-2'
    )
    assert reloaded.reserve_page_slot('Alpha', 'Main', 'Main/Alpha.md', 'alpha') == (
        'Main/Alpha.md', 'alpha'
    )


def test_a_manifest_written_before_dedup_is_repaired(tmp_path):
    # Both records hold the same slot, as a pre-0.11 export left them.
    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_page(_record('Alpha', 'Main/Alpha.md', 'alpha'))
    manifest.put_page(_record('alpha', 'Main/alpha.md', 'alpha'))
    manifest.save()

    reloaded = ExportManifest.load_or_new(tmp_path)
    first = reloaded.reserve_page_slot('Alpha', 'Main', 'Main/Alpha.md', 'alpha')
    second = reloaded.reserve_page_slot('alpha', 'Main', 'Main/alpha.md', 'alpha')

    assert first[1] != second[1]


def test_prune_drops_records_whose_file_is_gone(tmp_path):
    (tmp_path / 'Main').mkdir()
    (tmp_path / 'Main' / 'Kept.md').write_text('x', encoding='utf-8')

    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_page(_record('Kept', 'Main/Kept.md', 'kept'))
    manifest.put_page(_record('Gone', 'Main/Gone.md', 'gone'))

    removed = manifest.prune_missing_pages()

    assert [r.title for r in removed] == ['Gone']
    assert set(manifest.pages) == {'Main/Kept.md'}


def test_prune_is_case_exact_on_a_case_insensitive_filesystem(tmp_path):
    # Path.exists() answers yes for "kept.md" when "Kept.md" is what is there,
    # which would keep a record pointing at another page's file.
    (tmp_path / 'Main').mkdir()
    (tmp_path / 'Main' / 'Kept.md').write_text('x', encoding='utf-8')

    manifest = ExportManifest.load_or_new(tmp_path)
    manifest.put_page(_record('Kept', 'Main/Kept.md', 'kept'))
    manifest.put_page(_record('kept', 'Main/kept.md', 'kept-2'))

    removed = manifest.prune_missing_pages()

    assert [r.title for r in removed] == ['kept']


# ------------------------------------------- per-target import bookkeeping

class _AnyTime:
    """Matches the timestamp record_import() stamps for itself."""

    def __eq__(self, other):
        return isinstance(other, str) and other.startswith('20')


ANY_TIME = _AnyTime()

def test_each_target_tracks_what_it_was_given_separately():
    """One export, two Wiki.js sites: pushing to one is not pushing to both."""
    record = PageRecord(title='SSID nascosto', file='Main/SSID nascosto.md')
    db, wifi = '3:site:aaa', '3:site:bbb'

    record.record_import(db, page_id='11', content_hash_='v1')

    assert record.import_state(db) == {'hash': 'v1', 'id': '11', 'at': ANY_TIME}
    # Never imported there, so nothing is held back from the other site.
    assert record.import_state(wifi)['hash'] == 'v1'  # falls back to the flat field
    assert record.imports.get(wifi) is None

    record.record_import(wifi, page_id='22', content_hash_='v1')
    record.record_import(db, page_id='11', content_hash_='v2')

    # The second site still holds v1, and keeps its own page id.
    assert record.import_state(wifi)['hash'] == 'v1'
    assert record.import_state(wifi)['id'] == '22'
    assert record.import_state(db) == {'hash': 'v2', 'id': '11', 'at': ANY_TIME}


def test_a_changed_page_is_pending_again_for_every_target():
    record = PageRecord(title='Foo', file='Main/Foo.md')
    record.record_import('3:site:aaa', '11', 'v1')
    record.record_import('3:site:bbb', '22', 'v1')

    record.forget_imports()

    assert record.import_state('3:site:aaa')['hash'] is None
    assert record.import_state('3:site:bbb')['hash'] is None


def test_the_per_target_bookkeeping_survives_a_save_and_reload(tmp_path):
    manifest = ExportManifest(tmp_path)
    record = PageRecord(title='Foo', file='Main/Foo.md')
    record.record_import('3:site:aaa', '11', 'v1')
    manifest.put_page(record)
    manifest.save()

    reloaded = ExportManifest.load_or_new(tmp_path)
    state = reloaded.page_by_file('Main/Foo.md').import_state('3:site:aaa')

    assert (state['hash'], state['id']) == ('v1', '11')


def test_put_page_keeps_the_targets_a_fresh_record_says_nothing_about(tmp_path):
    manifest = ExportManifest(tmp_path)
    old = PageRecord(title='Foo', file='Main/Foo.md')
    old.record_import('3:site:aaa', '11', 'v1')
    manifest.put_page(old)

    # A re-export builds the record from scratch, with no import history.
    manifest.put_page(PageRecord(title='Foo', file='Main/Foo.md'))

    assert manifest.page_by_file('Main/Foo.md').import_state('3:site:aaa')['id'] == '11'
