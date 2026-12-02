"""Tests for the data models' validation and bookkeeping."""

import pytest

from src.models import Checkpoint, ImageAsset, MigrationReport, WikiPage


def test_a_page_does_not_need_a_url():
    """Pages rebuilt from an exported file have no MediaWiki URL."""
    page = WikiPage(id='1', title='Foo', namespace='Main', content='x')
    assert page.url == ''


def test_a_page_still_needs_a_title_and_content():
    with pytest.raises(ValueError):
        WikiPage(id='1', title='', namespace='Main', content='x')
    with pytest.raises(ValueError):
        WikiPage(id='1', title='Foo', namespace='Main', content=None)


def test_transformation_state_follows_the_content_format():
    page = WikiPage(id='1', title='Foo', namespace='Main', content='x')
    assert not page.is_transformed()
    page.content_format = 'markdown'
    assert page.is_transformed()


def test_an_image_may_have_no_page_reference_yet():
    """get_image_info builds the asset before the caller attaches the page."""
    asset = ImageAsset(original_filename='a.png', url='http://x/a.png')
    assert asset.page_references == []
    assert asset.is_pending()


def test_an_image_still_needs_a_filename_and_url():
    with pytest.raises(ValueError):
        ImageAsset(original_filename='', url='http://x/a.png')
    with pytest.raises(ValueError):
        ImageAsset(original_filename='a.png', url='')


def test_add_error_records_without_counting():
    """The caller owns pages_failed, so a failure is never counted twice."""
    report = MigrationReport(operation='export', start_time=__import__('datetime')
                             .datetime.now(), status='in_progress')

    report.add_error('1', 'Foo', 'export_failed', 'boom')

    assert len(report.errors) == 1
    assert report.pages_failed == 0


def test_checkpoint_round_trips(tmp_path):
    checkpoint = Checkpoint.create_new('export', {'a': 1})
    checkpoint.mark_page_processed('Pagina A')
    checkpoint.mark_page_processed('Pagina A')          # idempotent
    checkpoint.save(str(tmp_path / 'cp'))

    reloaded = Checkpoint.load(str(tmp_path / 'cp'))

    assert reloaded.completed_pages == {'Pagina A'}
    assert reloaded.pages_processed == 1
    assert reloaded.should_skip('Pagina A')
    assert not reloaded.should_skip('Pagina B')


def test_image_extension_detection():
    from src.lib.content_transformer import is_displayable_image

    assert is_displayable_image('a.PNG')
    assert is_displayable_image('a.jpeg')
    assert not is_displayable_image('a.pdf')
    assert not is_displayable_image('a.xlsx')
    assert not is_displayable_image('noextension')
