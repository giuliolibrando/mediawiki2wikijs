"""YAML front matter support for exported markdown files.

Every exported page carries its own metadata (title, target Wiki.js path,
tags, source revision, ...) in a YAML front matter block. This makes an export
directory self-describing: it can be edited by hand, committed to git, and
imported repeatedly without consulting any other file.

The front matter is stripped again before the content is pushed to Wiki.js.
"""

from typing import Any, Dict, Tuple

import yaml

DELIMITER = '---'


def dumps(metadata: Dict[str, Any], content: str) -> str:
    """Render a markdown document with a YAML front matter header.

    Args:
        metadata: Metadata mapping to serialise
        content: Markdown body

    Returns:
        Full file content, front matter first.
    """
    clean = {k: v for k, v in (metadata or {}).items() if v is not None and v != []}

    header = yaml.safe_dump(
        clean,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=True,
    ).rstrip('\n')

    body = (content or '').lstrip('\n')
    return f"{DELIMITER}\n{header}\n{DELIMITER}\n\n{body}"


def loads(text: str) -> Tuple[Dict[str, Any], str]:
    """Split a markdown document into its front matter and its body.

    A document without front matter is returned unchanged with empty metadata,
    so this is safe to call on hand-written or legacy exports.

    Args:
        text: Full file content

    Returns:
        Tuple of (metadata dict, markdown body).
    """
    if not text:
        return {}, ''

    # Tolerate a UTF-8 BOM and leading blank lines.
    stripped = text.lstrip('﻿')

    if not stripped.startswith(DELIMITER):
        return {}, text

    lines = stripped.split('\n')
    if lines[0].strip() != DELIMITER:
        return {}, text

    # Find the closing delimiter.
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == DELIMITER:
            end = idx
            break

    if end is None:
        # Unterminated front matter: treat the whole file as body.
        return {}, text

    raw_header = '\n'.join(lines[1:end])
    body = '\n'.join(lines[end + 1:]).lstrip('\n')

    try:
        metadata = yaml.safe_load(raw_header) or {}
    except yaml.YAMLError:
        return {}, text

    if not isinstance(metadata, dict):
        return {}, text

    return metadata, body


def strip(text: str) -> str:
    """Return only the markdown body of a document."""
    return loads(text)[1]
