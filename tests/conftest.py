"""Shared pytest fixtures for the migration tool's tests."""

import sys
from pathlib import Path

import pytest

# Make the project importable without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeConfig:
    """Minimal stand-in for :class:`src.lib.config.Config`."""

    def __init__(self, **overrides):
        self.wikijs_path_prefix = ''
        self.include_namespace_in_path = False
        self.wikijs_asset_folder = 'mediawiki'
        self.wikijs_locale = 'en'
        self.wikijs_editor = 'markdown'
        for key, value in overrides.items():
            setattr(self, key, value)


@pytest.fixture
def config():
    """A default configuration object."""
    return FakeConfig()


@pytest.fixture
def export_dir(tmp_path):
    """An empty export directory."""
    path = tmp_path / 'export'
    path.mkdir()
    return path
