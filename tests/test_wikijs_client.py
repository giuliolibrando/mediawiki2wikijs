"""Tests for the Wiki.js 2.x and 3.x GraphQL clients.

The HTTP layer is mocked, so these verify the queries that are sent and the
responses that are parsed without needing a Wiki.js server.
"""

import json

import pytest
import responses

from src.lib.wikijs_client import (
    V2_GRAPHQL_PATH,
    V3_GRAPHQL_PATH,
    OperationResult,
    WikiJsAuthError,
    WikiJsClientV2,
    WikiJsClientV3,
    WikiJsError,
    create_wikijs_client,
    detect_api_version,
)

BASE = 'https://wiki.example.com'
V2_URL = BASE + V2_GRAPHQL_PATH
V3_URL = BASE + V3_GRAPHQL_PATH

SITE_ID = '11111111-2222-3333-4444-555555555555'


def last_request_body():
    """The JSON body of the most recent mocked request."""
    return json.loads(responses.calls[-1].request.body)


# ----------------------------------------------------------------- detection

@responses.activate
def test_detect_prefers_v3_on_its_own_endpoint():
    responses.post(V3_URL, json={'data': {'sites': [{'id': SITE_ID, 'hostname': 'x'}]}})

    assert detect_api_version(BASE, 'key') == (3, V3_GRAPHQL_PATH)


@responses.activate
def test_detect_falls_back_to_v2():
    responses.post(V3_URL, json={'statusCode': 404}, status=404)
    responses.post(V2_URL, json={'data': {'pages': {'list': []}}})

    assert detect_api_version(BASE, 'key') == (2, V2_GRAPHQL_PATH)


@responses.activate
def test_detect_finds_v3_served_on_the_legacy_path():
    responses.post(V3_URL, json={'statusCode': 404}, status=404)
    responses.post(
        V2_URL,
        json={'errors': [{'message': 'Cannot query field "pages"'}]},
    )
    # The third attempt is v3 on /graphql.
    responses.post(V2_URL, json={'data': {'sites': [{'id': SITE_ID, 'hostname': 'x'}]}})

    assert detect_api_version(BASE, 'key') == (3, V2_GRAPHQL_PATH)


@responses.activate
def test_detect_reports_a_404_on_every_endpoint():
    responses.post(V3_URL, json={'statusCode': 404}, status=404)
    responses.post(V2_URL, json={'statusCode': 404}, status=404)

    with pytest.raises(WikiJsError) as excinfo:
        detect_api_version(BASE, 'key')

    message = str(excinfo.value)
    assert 'No GraphQL endpoint' in message
    assert 'forwards POST requests' in message


@responses.activate
def test_a_rejected_api_key_is_not_mistaken_for_a_wrong_version():
    responses.post(V3_URL, json={'message': 'Unauthorized'}, status=401)

    with pytest.raises(WikiJsAuthError):
        detect_api_version(BASE, 'key')


# ------------------------------------------------------------------ Wiki.js 2

@responses.activate
def test_v2_create_page_sends_the_nested_mutation():
    responses.post(V2_URL, json={'data': {'pages': {'create': {
        'responseResult': {'succeeded': True, 'errorCode': 0, 'slug': 'ok', 'message': 'ok'},
        'page': {'id': 7, 'path': 'foo', 'title': 'Foo'},
    }}}})

    client = WikiJsClientV2(BASE, 'key', locale='it')
    result = client.create_page(
        content='# Foo', description='d', path='/foo/', title='Foo', tags=['a'],
    )

    body = last_request_body()
    assert 'pages {' in body['query'] and 'create(' in body['query']
    assert body['variables']['path'] == 'foo'          # leading slash stripped
    assert body['variables']['locale'] == 'it'
    assert body['variables']['tags'] == ['a']
    assert result.succeeded and result.page_id == '7'


@responses.activate
def test_v2_duplicate_path_is_recognised_by_error_code():
    responses.post(V2_URL, json={'data': {'pages': {'create': {
        'responseResult': {'succeeded': False, 'errorCode': 6002,
                           'slug': 'PageDuplicateCreate', 'message': 'exists'},
        'page': None,
    }}}})

    result = WikiJsClientV2(BASE, 'key').create_page(
        content='x', description='d', path='foo', title='Foo'
    )

    assert not result.succeeded
    assert result.is_duplicate


@responses.activate
def test_v2_update_page_sends_an_integer_id():
    responses.post(V2_URL, json={'data': {'pages': {'update': {
        'responseResult': {'succeeded': True, 'errorCode': 0, 'slug': 'ok', 'message': ''},
        'page': {'id': 7, 'path': 'foo', 'title': 'Foo'},
    }}}})

    WikiJsClientV2(BASE, 'key').update_page(
        page_id='7', content='x', description='d', path='foo', title='Foo'
    )

    assert last_request_body()['variables']['id'] == 7


@responses.activate
def test_v2_page_index_is_keyed_by_lowercase_path():
    responses.post(V2_URL, json={'data': {'pages': {'list': [
        {'id': 1, 'path': 'Foo/Bar', 'title': 'Foo Bar', 'locale': 'en'},
        {'id': 2, 'path': 'baz', 'title': 'Baz', 'locale': 'en'},
    ]}}})

    index = WikiJsClientV2(BASE, 'key').build_page_index()

    assert set(index) == {'foo/bar', 'baz'}
    assert index['foo/bar']['id'] == 1


@responses.activate
def test_v2_missing_page_returns_none_rather_than_raising():
    responses.post(V2_URL, json={'errors': [{'message': 'ERR_PAGE_NOT_FOUND'}]})

    assert WikiJsClientV2(BASE, 'key').get_page_by_path('nope') is None


@responses.activate
def test_v2_upload_sends_the_folder_metadata_field_and_accepts_plain_ok():
    # The /u endpoint rejects an upload without the mediaUpload JSON field and
    # answers with the plain text "ok", not JSON.
    responses.post(V2_URL, json={'data': {'assets': {'folders': [
        {'id': 3, 'slug': 'mediawiki', 'name': 'mediawiki'},
    ]}}})
    responses.post(BASE + '/u', body='ok', status=200)

    client = WikiJsClientV2(BASE, 'key')
    result = client.upload_asset(__file__, folder='mediawiki')

    upload = responses.calls[-1].request
    assert b'name="mediaUpload"' in upload.body
    assert b'"folderId": 3' in upload.body
    assert result.succeeded


@responses.activate
def test_v2_upload_creates_a_missing_folder():
    responses.post(V2_URL, json={'data': {'assets': {'folders': []}}})       # lookup
    responses.post(V2_URL, json={'data': {'assets': {'createFolder': {
        'responseResult': {'succeeded': True, 'errorCode': 0, 'slug': 'ok', 'message': ''},
    }}}})                                                                   # create
    responses.post(V2_URL, json={'data': {'assets': {'folders': [
        {'id': 9, 'slug': 'images', 'name': 'images'},
    ]}}})                                                                   # re-read
    responses.post(BASE + '/u', body='ok')

    assert WikiJsClientV2(BASE, 'key').ensure_asset_folder('images') == 9


# ------------------------------------------------------------------ Wiki.js 3

@responses.activate
def test_v3_connect_resolves_the_site_from_the_hostname():
    responses.post(V3_URL, json={'data': {'sites': [
        {'id': 'other', 'hostname': 'other.example.com', 'title': 'Other', 'isEnabled': True},
        {'id': SITE_ID, 'hostname': 'wiki.example.com', 'title': 'Main', 'isEnabled': True},
    ]}})

    client = WikiJsClientV3(BASE, 'key')
    info = client.connect()

    assert info['site_id'] == SITE_ID
    assert client.site_id == SITE_ID


@responses.activate
def test_v3_connect_honours_an_explicit_site_hostname():
    responses.post(V3_URL, json={'data': {'sites': [
        {'id': 'basi', 'hostname': 'basidati.example.com', 'title': 'Basi', 'isEnabled': True},
        {'id': 'wifi', 'hostname': 'wifi.example.com', 'title': 'WiFi', 'isEnabled': True},
    ]}})

    client = WikiJsClientV3(BASE, 'key', site_hostname='wifi.example.com')
    client.connect()

    assert client.site_id == 'wifi'


@responses.activate
def test_v3_connect_rejects_an_unknown_site_hostname():
    responses.post(V3_URL, json={'data': {'sites': [
        {'id': 'basi', 'hostname': 'basidati.example.com', 'title': 'Basi', 'isEnabled': True},
    ]}})

    client = WikiJsClientV3(BASE, 'key', site_hostname='nope.example.com')

    with pytest.raises(WikiJsError) as excinfo:
        client.connect()

    assert 'nope.example.com' in str(excinfo.value)
    assert 'basidati.example.com' in str(excinfo.value)   # the alternatives are listed


@responses.activate
def test_v3_create_page_uses_root_mutation_site_id_and_publish_state():
    responses.post(V3_URL, json={'data': {'createPage': {
        'operation': {'succeeded': True, 'slug': 'ok', 'message': 'created'},
        'page': {'id': 'page-uuid', 'path': 'foo', 'title': 'Foo'},
    }}})

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    result = client.create_page(
        content='# Foo', description='d', path='foo', title='Foo', tags=['a'],
    )

    body = last_request_body()
    assert 'createPage(' in body['query']
    assert 'pages {' not in body['query']                # not the v2 shape
    assert 'errorCode' not in body['query']              # v3 Operation has none
    assert body['variables']['siteId'] == SITE_ID
    assert body['variables']['publishState'] == 'published'
    assert body['variables']['locale'] == 'it'
    assert result.succeeded and result.page_id == 'page-uuid'


@responses.activate
def test_v3_draft_pages_use_the_draft_publish_state():
    responses.post(V3_URL, json={'data': {'createPage': {
        'operation': {'succeeded': True, 'slug': 'ok', 'message': ''}, 'page': None,
    }}})

    WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
        content='x', description='d', path='foo', title='Foo', is_published=False
    )

    assert last_request_body()['variables']['publishState'] == 'draft'


@responses.activate
def test_v3_update_page_sends_a_patch_object_with_a_uuid():
    responses.post(V3_URL, json={'data': {'updatePage': {
        'operation': {'succeeded': True, 'slug': 'ok', 'message': ''},
        'page': {'id': 'page-uuid', 'path': 'foo', 'title': 'Foo'},
    }}})

    WikiJsClientV3(BASE, 'key', site_id=SITE_ID).update_page(
        page_id='page-uuid', content='x', description='d', path='foo',
        title='Foo', tags=['t'],
    )

    body = last_request_body()
    assert 'updatePage(' in body['query'] and 'patch:' in body['query']
    assert body['variables']['id'] == 'page-uuid'
    assert body['variables']['patch']['title'] == 'Foo'
    assert body['variables']['patch']['tags'] == ['t']
    # Wiki.js 3 does not move a page through updatePage.
    assert 'path' not in body['variables']['patch']


@responses.activate
def test_v3_duplicate_path_is_recognised_from_the_message():
    responses.post(V3_URL, json={'data': {'createPage': {
        'operation': {'succeeded': False, 'slug': 'Error',
                      'message': 'ERR_PAGE_DUPLICATE_PATH'},
        'page': None,
    }}})

    result = WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
        content='x', description='d', path='foo', title='Foo'
    )

    assert not result.succeeded and result.is_duplicate


@responses.activate
def test_v3_get_page_by_path_prefixes_the_locale():
    responses.post(V3_URL, json={'data': {'pageByPath': {
        'id': 'uuid', 'path': 'foo', 'title': 'Foo', 'content': 'x',
    }}})

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    page = client.get_page_by_path('foo')

    assert last_request_body()['variables']['path'] == 'it/foo'
    assert page['id'] == 'uuid'


@responses.activate
def test_v3_upload_uses_the_graphql_multipart_specification():
    responses.post(V3_URL, json={'data': {'uploadAssets': {
        'operation': {'succeeded': True, 'slug': 'ok', 'message': 'uploaded'},
    }}})

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    result = client.upload_asset(__file__, folder='mediawiki')

    request = responses.calls[-1].request
    assert request.headers['Content-Type'].startswith('multipart/form-data')
    assert b'name="operations"' in request.body
    assert b'variables.files.0' in request.body          # the map entry
    assert b'name="0"' in request.body                   # the file part
    assert result.succeeded
    assert result.path == '/it/mediawiki/test_wikijs_client.py'


@responses.activate
def test_v3_asset_urls_include_the_locale():
    client = WikiJsClientV3(BASE, 'key', locale='it')
    assert client.asset_url('Foo Bar.PNG', 'mediawiki') == '/it/mediawiki/foo_bar.png'


def test_v2_asset_urls_have_no_locale_segment():
    client = WikiJsClientV2(BASE, 'key', locale='it')
    assert client.asset_url('Foo Bar.PNG', 'mediawiki') == '/mediawiki/foo_bar.png'


# -------------------------------------------------------------------- factory

@responses.activate
def test_factory_pins_the_version_without_probing():
    responses.post(V2_URL, json={'data': {'system': {'info': {
        'currentVersion': '2.5.300', 'dbType': 'postgres',
    }}}})

    client = create_wikijs_client(BASE, 'key', api_version='2')

    assert isinstance(client, WikiJsClientV2)
    assert client.graphql_path == V2_GRAPHQL_PATH


@responses.activate
def test_factory_autodetects_and_connects_v3():
    responses.post(V3_URL, json={'data': {'sites': [
        {'id': SITE_ID, 'hostname': 'wiki.example.com', 'title': 'Main', 'isEnabled': True},
    ]}})

    client = create_wikijs_client(BASE, 'key', api_version='auto')

    assert isinstance(client, WikiJsClientV3)
    assert client.site_id == SITE_ID


def test_factory_rejects_an_unknown_version():
    with pytest.raises(ValueError):
        create_wikijs_client(BASE, 'key', api_version='4')


def test_duplicate_detection_ignores_unrelated_failures():
    assert not OperationResult(succeeded=False, message='ERR_PAGE_TITLE_MISSING').is_duplicate
