"""Tests for the Wiki.js 2.x and 3.x API clients.

The two majors expose different kinds of API - GraphQL on ``/graphql`` for
Wiki.js 2, REST below ``/_api`` for Wiki.js 3 - so these check two different
wire formats behind one interface. The HTTP layer is mocked, so they verify the
requests that are sent and the responses that are parsed without a server.
"""

import json

import pytest
import responses

from src.lib.wikijs_client import (
    V2_GRAPHQL_PATH,
    V3_API_PATH,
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
V3_GQL_URL = BASE + V3_GRAPHQL_PATH

SITE_ID = '11111111-2222-3333-4444-555555555555'
API = f"{BASE}{V3_API_PATH}"
SITES_URL = f"{API}/sites"
PAGES_URL = f"{API}/sites/{SITE_ID}/pages"
SEARCH_URL = f"{API}/sites/{SITE_ID}/pages/search"
SITE_URL = f"{API}/sites/{SITE_ID}"
ASSETS_URL = f"{API}/sites/{SITE_ID}/assets"

# What Wiki.js 3 answers a write made with an API key instead of a token.
NEEDS_TOKEN = {
    'ok': False,
    'error': 'UnauthorizedError',
    'statusCode': 401,
    'message': (
        'Saving a page requires a logged in user. API keys act for groups rather '
        'than for a user, so they cannot be used for this - use a personal access '
        'token instead.'
    ),
}


# What an administrative route answers a personal access token.
NEEDS_API_KEY = {
    'ok': False,
    'error': 'ForbiddenError',
    'statusCode': 403,
    'message': 'This endpoint cannot be used with a personal access token.',
}


def last_request_body():
    """The JSON body of the most recent mocked request."""
    return json.loads(responses.calls[-1].request.body)


def site(**overrides):
    """One entry of ``GET /_api/sites``."""
    return {
        'id': SITE_ID, 'hostname': 'wiki.example.com',
        'title': 'Main', 'isEnabled': True, **overrides,
    }


# ----------------------------------------------------------------- detection

@responses.activate
def test_detect_prefers_the_v3_rest_api():
    responses.get(SITES_URL, json=[site()])

    assert detect_api_version(BASE, 'key') == (3, V3_API_PATH)


@responses.activate
def test_detect_falls_back_to_v2_graphql_when_there_is_no_rest_api():
    # A Wiki.js 2 server has no /_api at all; Fastify's 404 shape is absent.
    responses.get(SITES_URL, json={'statusCode': 404, 'error': 'Not Found'}, status=404)
    responses.post(V2_URL, json={'data': {'pages': {'list': []}}})

    assert detect_api_version(BASE, 'key') == (2, V2_GRAPHQL_PATH)


@responses.activate
def test_detect_finds_a_prerelease_v3_graphql_server_as_v2_shape_fails():
    responses.get(SITES_URL, json={'statusCode': 404, 'error': 'Not Found'}, status=404)
    responses.post(V2_URL, json={'errors': [{'message': 'Cannot query field "pages"'}]})
    responses.post(V3_GQL_URL, json={'data': {'pages': {'list': []}}})

    assert detect_api_version(BASE, 'key') == (2, V3_GRAPHQL_PATH)


@responses.activate
def test_detect_reports_every_endpoint_it_tried():
    responses.get(SITES_URL, json={'statusCode': 404, 'error': 'Not Found'}, status=404)
    responses.post(V2_URL, json={'statusCode': 404}, status=404)
    responses.post(V3_GQL_URL, json={'statusCode': 404}, status=404)

    with pytest.raises(WikiJsError) as excinfo:
        detect_api_version(BASE, 'key')

    message = str(excinfo.value)
    assert V3_API_PATH in message
    assert V2_GRAPHQL_PATH in message


@responses.activate
def test_a_refused_credential_still_proves_the_rest_api_is_there():
    # Listing the sites is administrative: an API key gets 200 and a personal
    # access token 403. Only a 404 means there is no REST API to talk to.
    responses.get(SITES_URL, json={'message': 'Unauthorized'}, status=401)

    assert detect_api_version(BASE, 'key') == (3, V3_API_PATH)


@responses.activate
def test_a_personal_access_token_does_not_look_like_a_wrong_version():
    responses.get(SITES_URL, status=403, json=NEEDS_API_KEY)

    assert detect_api_version(BASE, 'token') == (3, V3_API_PATH)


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
def test_v3_connect_resolves_the_site_from_the_url_hostname():
    responses.get(f"{API}/sites/wiki.example.com", json=site())

    client = WikiJsClientV3(BASE, 'key')
    client.connect()

    assert client.site_id == SITE_ID
    assert client.site_title == 'Main'


@responses.activate
def test_v3_connect_honours_an_explicit_site_hostname():
    other = '99999999-2222-3333-4444-555555555555'
    responses.get(
        f"{API}/sites/wifi.example.com",
        json=site(id=other, hostname='wifi.example.com'),
    )

    client = WikiJsClientV3(BASE, 'key', site_hostname='wifi.example.com')
    client.connect()

    assert client.site_id == other


@responses.activate
def test_v3_connect_rejects_an_unknown_site_hostname():
    responses.get(f"{API}/sites/nope.example.com", status=404, json={'message': 'Not found'})

    client = WikiJsClientV3(BASE, 'key', site_hostname='nope.example.com')

    with pytest.raises(WikiJsError) as excinfo:
        client.connect()

    assert 'nope.example.com' in str(excinfo.value)
    assert 'WIKIJS_SITE_ID' in str(excinfo.value)


@responses.activate
def test_v3_connect_rejects_an_unknown_site_id():
    missing = '00000000-0000-0000-0000-000000000000'
    responses.get(f"{API}/sites/{missing}", status=404, json={'message': 'Not found'})

    with pytest.raises(WikiJsError) as excinfo:
        WikiJsClientV3(BASE, 'key', site_id=missing).connect()

    assert missing in str(excinfo.value)


@responses.activate
def test_v3_create_page_posts_to_the_site_route():
    responses.post(PAGES_URL, json={
        'ok': True, 'message': 'Page created successfully',
        'page': {'id': 'aaaaaaaa-0000-0000-0000-000000000000', 'path': 'foo', 'title': 'Foo'},
    })

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    result = client.create_page(
        content='# Foo', description='d', path='/foo/', title='Foo', tags=['a'],
    )

    assert responses.calls[-1].request.url.startswith(PAGES_URL)
    body = last_request_body()
    assert body['path'] == 'foo'                 # no surrounding slashes
    assert body['editor'] == 'markdown'
    assert body['locale'] == 'it'
    assert body['publishState'] == 'published'
    assert body['tags'] == ['a']
    assert result.succeeded
    assert result.page_id == 'aaaaaaaa-0000-0000-0000-000000000000'


@responses.activate
def test_v3_create_page_omits_tags_when_there_are_none():
    # Sending tags at all requires the write:tags permission, so an empty list
    # would make a tagless page fail for a token that only writes pages.
    responses.post(PAGES_URL, json={'ok': True, 'page': {'id': 'x', 'path': 'foo'}})

    WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
        content='c', description='d', path='foo', title='Foo', tags=[],
    )

    assert 'tags' not in last_request_body()


@responses.activate
def test_v3_draft_pages_use_the_draft_publish_state():
    responses.post(PAGES_URL, json={'ok': True, 'page': {'id': 'x', 'path': 'foo'}})

    WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
        content='c', description='d', path='foo', title='Foo', is_published=False,
    )

    assert last_request_body()['publishState'] == 'draft'


@responses.activate
def test_v3_update_page_patches_by_uuid_without_moving_it():
    page_id = 'aaaaaaaa-0000-0000-0000-000000000000'
    responses.patch(f"{PAGES_URL}/{page_id}", json={
        'ok': True, 'page': {'id': page_id, 'path': 'foo', 'title': 'Foo'},
    })

    result = WikiJsClientV3(BASE, 'key', site_id=SITE_ID).update_page(
        page_id=page_id, content='c', description='d', path='foo', title='Foo',
    )

    assert responses.calls[-1].request.method == 'PATCH'
    body = last_request_body()
    # The page was found by this path; a move is PUT .../pages/{id}/path.
    assert 'path' not in body
    assert body['reasonForChange'] == 'MediaWiki migration'
    assert result.succeeded
    assert result.page_id == page_id


@responses.activate
def test_v3_create_page_reports_a_duplicate_path_rather_than_raising():
    responses.post(PAGES_URL, status=409, json={
        'ok': False, 'statusCode': 409, 'error': 'Conflict',
        'message': 'A page already exists at the same path.',
    })

    result = WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
        content='c', description='d', path='foo', title='Foo',
    )

    assert not result.succeeded
    assert result.is_duplicate


@responses.activate
def test_v3_page_index_is_keyed_by_lowercase_path_and_filtered_by_locale():
    # The locale filter is applied by the server, through `locales`.
    responses.get(SEARCH_URL, json={
        'results': [{'id': 'a', 'path': 'Foo/Bar', 'title': 'Foo', 'locale': 'it'}],
        'totalHits': 1,
    })

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    index = client.build_page_index()

    assert 'locales=it' in responses.calls[-1].request.url
    assert set(index) == {'foo/bar'}
    assert index['foo/bar']['id'] == 'a'


@responses.activate
def test_v3_get_page_by_path_resolves_through_one_listing():
    responses.get(SEARCH_URL, json={
        'results': [{'id': 'a', 'path': 'foo', 'title': 'Foo', 'locale': 'it'}],
        'totalHits': 1,
    })

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')

    assert client.get_page_by_path('/foo/')['id'] == 'a'
    assert client.get_page_by_path('missing') is None
    # Cached: a lookup per page would be one request per page.
    assert len(responses.calls) == 1


@responses.activate
def test_v3_page_listing_strips_a_leading_locale_segment():
    responses.get(SEARCH_URL, json={
        'results': [{'id': 'a', 'path': 'it/foo', 'title': 'Foo', 'locale': 'it'}],
        'totalHits': 1,
    })

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')

    assert client.get_page_by_path('foo')['id'] == 'a'


@responses.activate
def test_v3_upload_sends_the_raw_file_as_the_body(tmp_path):
    responses.post(ASSETS_URL, json={
        'ok': True, 'message': 'Asset uploaded successfully.',
        'asset': {
            'id': 'bbbbbbbb-0000-0000-0000-000000000000',
            'fileName': 'logo.png', 'folderPath': 'mediawiki',
        },
    })
    source = tmp_path / 'logo.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nbytes')

    client = WikiJsClientV3(BASE, 'key', site_id=SITE_ID, locale='it')
    result = client.upload_asset(str(source), folder='mediawiki')

    request = responses.calls[-1].request
    # The body is the file itself, not a multipart form.
    assert request.body.read() if hasattr(request.body, 'read') else request.body
    assert request.headers['Content-Type'] == 'image/png'
    assert 'fileName=logo.png' in request.url
    assert 'folderPath=mediawiki' in request.url
    assert result.succeeded
    assert result.path == '/_files/mediawiki/logo.png'


@responses.activate
def test_v3_upload_links_to_the_name_the_server_stored(tmp_path):
    # Wiki.js sanitises the name, and an upload conflict may rename the file.
    responses.post(ASSETS_URL, json={
        'ok': True,
        'asset': {'id': 'x', 'fileName': 'logo-1.png', 'folderPath': 'mediawiki'},
    })
    source = tmp_path / 'Logo Grande.PNG'
    source.write_bytes(b'bytes')

    result = WikiJsClientV3(BASE, 'key', site_id=SITE_ID).upload_asset(
        str(source), folder='mediawiki',
    )

    assert result.path == '/_files/mediawiki/logo-1.png'


@responses.activate
def test_v3_upload_with_an_api_key_explains_that_a_token_is_needed(tmp_path):
    responses.post(ASSETS_URL, status=401, json=NEEDS_TOKEN)
    source = tmp_path / 'logo.png'
    source.write_bytes(b'bytes')

    with pytest.raises(WikiJsAuthError) as excinfo:
        WikiJsClientV3(BASE, 'key', site_id=SITE_ID).upload_asset(str(source))

    message = str(excinfo.value)
    assert 'PERSONAL ACCESS TOKEN' in message
    assert 'assets:write' in message


@responses.activate
def test_v3_create_page_with_an_api_key_explains_that_a_token_is_needed():
    responses.post(PAGES_URL, status=401, json=NEEDS_TOKEN)

    with pytest.raises(WikiJsAuthError) as excinfo:
        WikiJsClientV3(BASE, 'key', site_id=SITE_ID).create_page(
            content='c', description='d', path='foo', title='Foo',
        )

    message = str(excinfo.value)
    assert 'PERSONAL ACCESS TOKEN' in message
    assert 'pages:write' in message


@responses.activate
def test_v3_rest_404_says_the_server_is_not_a_v3_server():
    # Fastify's own "no such route" shape, which a 2.x server answers with.
    responses.get(
        f"{API}/sites/wiki.example.com",
        status=404,
        json={'statusCode': 404, 'error': 'Not Found'},
    )

    with pytest.raises(WikiJsError) as excinfo:
        WikiJsClientV3(BASE, 'key').connect()

    assert 'WIKIJS_API_VERSION=2' in str(excinfo.value)


@responses.activate
def test_v3_connect_refuses_the_catch_all_site_for_a_named_hostname():
    """An unknown hostname is answered with the site serving '*', not a 404."""
    responses.get(
        f"{API}/sites/wifi.example.com",
        json=site(hostname='*', title='Generic'),
    )

    client = WikiJsClientV3(BASE, 'key', site_hostname='wifi.example.com')

    with pytest.raises(WikiJsError) as excinfo:
        client.connect()

    message = str(excinfo.value)
    assert 'wifi.example.com' in message
    assert 'catch-all' in message
    assert client.site_id is None


@responses.activate
def test_v3_connect_accepts_the_catch_all_site_for_the_url_hostname():
    """Nothing was named, so whatever the server serves there is the site."""
    responses.get(f"{API}/sites/wiki.example.com", json=site(hostname='*'))

    client = WikiJsClientV3(BASE, 'key')
    client.connect()

    assert client.site_id == SITE_ID


def test_v3_asset_urls_are_served_below_files():
    client = WikiJsClientV3(BASE, 'key', locale='it')

    assert client.asset_url('logo.png', 'mediawiki') == '/_files/mediawiki/logo.png'
    assert client.asset_url('logo.png') == '/_files/logo.png'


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
    responses.get(SITES_URL, json=[site()])
    responses.get(f"{API}/sites/wiki.example.com", json=site())

    client = create_wikijs_client(BASE, 'key', api_version='auto')

    assert isinstance(client, WikiJsClientV3)
    assert client.site_id == SITE_ID


@responses.activate
def test_factory_selects_the_site_by_id():
    other = '99999999-2222-3333-4444-555555555555'
    responses.get(f"{API}/sites/{other}", json=site(id=other, hostname='wifi.example.com'))

    client = create_wikijs_client(BASE, 'key', api_version='3', site_id=other)

    assert client.site_id == other


def test_factory_rejects_an_unknown_version():
    with pytest.raises(ValueError):
        create_wikijs_client(BASE, 'key', api_version='4')


def test_duplicate_detection_ignores_unrelated_failures():
    assert not OperationResult(succeeded=False, message='ERR_PAGE_TITLE_MISSING').is_duplicate


# ------------------------------------- Wiki.js 3 with a personal access token

@responses.activate
def test_v3_connect_resolves_a_site_without_ever_listing_them():
    """A token may read one site but not list them, so look the one up."""
    responses.get(SITE_URL, json=site())

    client = WikiJsClientV3(BASE, 'token', site_id=SITE_ID)
    client.connect()

    assert client.site_id == SITE_ID
    assert [c.request.url for c in responses.calls] == [SITE_URL]


@responses.activate
def test_v3_connect_without_a_site_falls_back_and_explains_the_token():
    # The URL's hostname is not a site, and listing them is closed to a token.
    responses.get(f"{API}/sites/wiki.example.com", status=404, json={'message': 'x'})
    responses.get(SITES_URL, status=403, json=NEEDS_API_KEY)

    with pytest.raises(WikiJsError) as excinfo:
        WikiJsClientV3(BASE, 'token').connect()

    assert 'WIKIJS_SITE_ID' in str(excinfo.value)


@responses.activate
def test_v3_connect_falls_back_to_the_listing_when_nothing_was_named():
    responses.get(f"{API}/sites/wiki.example.com", status=404, json={'message': 'x'})
    responses.get(SITES_URL, json=[site(hostname='elsewhere.example.com')])

    client = WikiJsClientV3(BASE, 'key')
    client.connect()

    assert client.site_id == SITE_ID


@responses.activate
def test_an_admin_route_refusing_a_token_is_not_reported_as_a_permission():
    responses.get(SITES_URL, status=403, json=NEEDS_API_KEY)

    with pytest.raises(WikiJsAuthError) as excinfo:
        WikiJsClientV3(BASE, 'token').list_sites()

    message = str(excinfo.value)
    assert 'administrative route' in message
    assert 'WIKIJS_SITE_ID' in message


@responses.activate
def test_v3_page_listing_pages_through_every_result():
    # "List all pages" is documented as not implemented and always answers an
    # empty list, so the index comes from search - which caps a page at 100.
    first = [{'id': str(n), 'path': f'p{n:03}', 'locale': 'en'} for n in range(100)]
    second = [{'id': '100', 'path': 'p100', 'locale': 'en'}]
    responses.get(SEARCH_URL, json={'results': first, 'totalHits': 101})
    responses.get(SEARCH_URL, json={'results': second, 'totalHits': 101})

    pages = WikiJsClientV3(BASE, 'key', site_id=SITE_ID).list_pages()

    assert len(pages) == 101
    assert 'offset=100' in responses.calls[-1].request.url


@responses.activate
def test_v3_page_listing_stops_on_a_short_page():
    responses.get(SEARCH_URL, json={'results': [{'id': 'a', 'path': 'a'}], 'totalHits': 1})

    assert len(WikiJsClientV3(BASE, 'key', site_id=SITE_ID).list_pages()) == 1
    assert len(responses.calls) == 1


@responses.activate
def test_v3_request_render_queues_the_page():
    page_id = 'aaaaaaaa-0000-0000-0000-000000000000'
    responses.post(
        f"{PAGES_URL}/{page_id}/render",
        status=202,
        json={'ok': True, 'message': 'Page queued for rendering.'},
    )

    result = WikiJsClientV3(BASE, 'token', site_id=SITE_ID).request_render(page_id)

    assert result.succeeded
    assert result.page_id == page_id
    assert responses.calls[-1].request.method == 'POST'


@responses.activate
def test_v3_request_render_reports_a_missing_renderer_instead_of_raising():
    # Without the Puppeteer extension there is nothing to build the HTML with.
    page_id = 'aaaaaaaa-0000-0000-0000-000000000000'
    responses.post(
        f"{PAGES_URL}/{page_id}/render",
        status=503,
        json={'ok': False, 'statusCode': 503, 'message': 'Puppeteer is not installed.'},
    )

    result = WikiJsClientV3(BASE, 'token', site_id=SITE_ID).request_render(page_id)

    assert not result.succeeded
    assert 'Puppeteer' in result.message
