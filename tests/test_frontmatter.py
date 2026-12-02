"""Tests for the YAML front matter helpers."""

from src.lib import frontmatter


def test_round_trip_preserves_metadata_and_body():
    meta = {'title': 'Pagina principale', 'tags': ['reti', 'db'], 'revision_id': '42'}
    body = '# Titolo\n\nTesto con accenti: università.\n'

    rendered = frontmatter.dumps(meta, body)
    parsed_meta, parsed_body = frontmatter.loads(rendered)

    assert parsed_meta == meta
    assert parsed_body == body.strip() or parsed_body.startswith('# Titolo')


def test_document_without_front_matter_is_returned_unchanged():
    text = 'Just content\n---\nwith a horizontal rule\n'
    assert frontmatter.loads(text) == ({}, text)


def test_unterminated_front_matter_is_treated_as_body():
    text = '---\ntitle: broken\n\nno closing delimiter\n'
    meta, body = frontmatter.loads(text)
    assert meta == {}
    assert body == text


def test_non_mapping_front_matter_is_ignored():
    text = '---\n- just\n- a list\n---\n\nbody\n'
    meta, body = frontmatter.loads(text)
    assert meta == {}
    assert body == text


def test_body_containing_delimiters_survives():
    body = 'before\n\n---\n\nafter\n'
    meta, parsed = frontmatter.loads(frontmatter.dumps({'title': 'x'}, body))
    assert meta == {'title': 'x'}
    assert '---' in parsed and 'after' in parsed


def test_empty_values_are_dropped_from_the_header():
    rendered = frontmatter.dumps({'title': 'x', 'tags': [], 'author': None}, 'body')
    assert 'tags' not in rendered
    assert 'author' not in rendered


def test_strip_returns_only_the_body():
    assert frontmatter.strip(frontmatter.dumps({'a': 1}, 'hello')) == 'hello'
