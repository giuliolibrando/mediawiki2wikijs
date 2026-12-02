"""Configuration management for the MediaWiki to Wiki.js migration tool.

Settings come from the environment (optionally seeded from a ``.env`` file).
Export only needs the MediaWiki settings and import only needs the Wiki.js
settings, so each entry point declares what it requires instead of failing on
values it will never use.
"""

import os
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

TRUTHY = ('true', '1', 'yes', 'y', 'on')


class Config:
    """Typed access to the migration tool's settings."""

    def __init__(
        self,
        env_file: Optional[str] = None,
        require_mediawiki: bool = True,
        require_wikijs: bool = True,
    ):
        """Load configuration.

        Args:
            env_file: Path to a ``.env`` file (defaults to ``.env`` in the cwd)
            require_mediawiki: Fail if the MediaWiki settings are missing
            require_wikijs: Fail if the Wiki.js settings are missing
        """
        if env_file:
            load_dotenv(env_file, override=False)
        else:
            load_dotenv()

        self.require_mediawiki = require_mediawiki
        self.require_wikijs = require_wikijs

        # --- MediaWiki (source) ---------------------------------------
        self.mediawiki_url = (
            self._get_required('MEDIAWIKI_URL') if require_mediawiki
            else self._get_optional('MEDIAWIKI_URL', '')
        )
        self.mediawiki_username = self._get_optional('MEDIAWIKI_USERNAME', '')
        self.mediawiki_password = self._get_optional('MEDIAWIKI_PASSWORD', '')
        self.mediawiki_namespaces = self._get_int_list('MEDIAWIKI_NAMESPACES', [0])

        # --- Wiki.js (target) -----------------------------------------
        self.wikijs_url = (
            self._get_required('WIKIJS_URL') if require_wikijs
            else self._get_optional('WIKIJS_URL', '')
        )
        self.wikijs_api_key = (
            self._get_required('WIKIJS_API_KEY') if require_wikijs
            else self._get_optional('WIKIJS_API_KEY', '')
        )
        # "auto" probes the server; "2" or "3" pins the API version.
        self.wikijs_api_version = self._get_optional('WIKIJS_API_VERSION', 'auto').strip().lower()
        # Wiki.js 3 only: the target site UUID (resolved from the hostname if empty).
        self.wikijs_site_id = self._get_optional('WIKIJS_SITE_ID', '').strip() or None
        # Wiki.js 2 GraphQL endpoint path; empty means the default, /graphql.
        self.wikijs_graphql_path = self._get_optional('WIKIJS_GRAPHQL_PATH', '').strip() or None
        # Wiki.js 3 serves REST below /_api; only an unusual mount needs this.
        self.wikijs_api_path = self._get_optional('WIKIJS_API_PATH', '').strip() or None
        self.wikijs_locale = self._get_optional('WIKIJS_LOCALE', 'en').strip() or 'en'
        # Optional path prefix for every imported page, e.g. "mediawiki".
        self.wikijs_path_prefix = self._get_optional('WIKIJS_PATH_PREFIX', '').strip('/')
        # Asset folder that images are uploaded into ("" = asset root).
        self.wikijs_asset_folder = self._get_optional('WIKIJS_ASSET_FOLDER', 'mediawiki').strip('/')
        self.wikijs_editor = self._get_optional('WIKIJS_EDITOR', 'markdown').strip() or 'markdown'
        # Keep the MediaWiki namespace as the first path segment (Main is never added).
        self.include_namespace_in_path = self._get_bool('INCLUDE_NAMESPACE_IN_PATH', False)

        # --- Shared ---------------------------------------------------
        self.export_dir = self._get_optional('EXPORT_DIR', './export_output')
        self.checkpoint_frequency = self._get_int('CHECKPOINT_FREQUENCY', 10)
        self.max_link_depth = self._get_int('MAX_LINK_DEPTH', -1)
        self.log_level = self._get_optional('LOG_LEVEL', 'INFO').strip().upper()
        self.verify_ssl = self._get_bool('VERIFY_SSL', True)
        self.request_timeout = self._get_int('REQUEST_TIMEOUT', 60)

        self.export_dir_path = Path(self.export_dir).expanduser()

    # ------------------------------------------------------------- getters

    def _get_required(self, key: str) -> str:
        value = os.getenv(key)
        if not value:
            raise ValueError(
                f"Required environment variable {key} is not set. "
                f"Copy .env.example to .env and fill it in."
            )
        return value.strip()

    def _get_optional(self, key: str, default: str) -> str:
        value = os.getenv(key)
        return default if value is None else value

    def _get_bool(self, key: str, default: bool) -> bool:
        raw = os.getenv(key)
        if raw is None or raw.strip() == '':
            return default
        return raw.strip().lower() in TRUTHY

    def _get_int(self, key: str, default: int) -> int:
        raw = os.getenv(key)
        if raw is None or raw.strip() == '':
            return default
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{key} must be an integer, got '{raw}'") from exc

    def _get_int_list(self, key: str, default: List[int]) -> List[int]:
        raw = os.getenv(key)
        if raw is None or raw.strip() == '':
            return list(default)
        try:
            return [int(part) for part in raw.replace(',', ' ').split()]
        except ValueError as exc:
            raise ValueError(
                f"{key} must be a list of namespace IDs (e.g. '0 10 14'), got '{raw}'"
            ) from exc

    # ------------------------------------------------------------ mutators

    def set_export_dir(self, path) -> Path:
        """Point the export directory at ``path``, keeping both views in sync."""
        self.export_dir = str(path)
        self.export_dir_path = Path(path).expanduser()
        return self.export_dir_path

    # ----------------------------------------------------------- validation

    def validate(self):
        """Validate the configuration.

        Raises:
            ValueError: if any value is invalid.
        """
        if self.require_mediawiki and not self.mediawiki_url.startswith(('http://', 'https://')):
            raise ValueError("MEDIAWIKI_URL must start with http:// or https://")
        if self.require_wikijs and not self.wikijs_url.startswith(('http://', 'https://')):
            raise ValueError("WIKIJS_URL must start with http:// or https://")

        if self.wikijs_api_version not in ('auto', '2', '3', 'v2', 'v3', '2.x', '3.x'):
            raise ValueError("WIKIJS_API_VERSION must be 'auto', '2' or '3'")

        if self.checkpoint_frequency < 1:
            raise ValueError("CHECKPOINT_FREQUENCY must be at least 1")
        if self.request_timeout < 1:
            raise ValueError("REQUEST_TIMEOUT must be at least 1")

        valid_levels = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
        if self.log_level not in valid_levels:
            raise ValueError(f"LOG_LEVEL must be one of {valid_levels}")

        if self.mediawiki_username and not self.mediawiki_password:
            raise ValueError(
                "MEDIAWIKI_USERNAME is set but MEDIAWIKI_PASSWORD is empty. "
                "Leave both empty for anonymous access to a public wiki."
            )

    def to_dict(self) -> dict:
        """Configuration snapshot for checkpoints and reports (no secrets)."""
        return {
            'mediawiki_url': self.mediawiki_url,
            'mediawiki_namespaces': self.mediawiki_namespaces,
            'wikijs_url': self.wikijs_url,
            'wikijs_api_version': self.wikijs_api_version,
            'wikijs_site_id': self.wikijs_site_id,
            'wikijs_graphql_path': self.wikijs_graphql_path,
            'wikijs_api_path': self.wikijs_api_path,
            'wikijs_locale': self.wikijs_locale,
            'wikijs_path_prefix': self.wikijs_path_prefix,
            'wikijs_asset_folder': self.wikijs_asset_folder,
            'include_namespace_in_path': self.include_namespace_in_path,
            'export_dir': self.export_dir,
            'checkpoint_frequency': self.checkpoint_frequency,
            'max_link_depth': self.max_link_depth,
            'log_level': self.log_level,
            'verify_ssl': self.verify_ssl,
            'request_timeout': self.request_timeout,
        }


def load_config(
    env_file: Optional[str] = None,
    require_mediawiki: bool = True,
    require_wikijs: bool = True,
) -> Config:
    """Load and validate the configuration.

    Args:
        env_file: Path to a ``.env`` file (optional)
        require_mediawiki: Fail if the MediaWiki settings are missing
        require_wikijs: Fail if the Wiki.js settings are missing

    Returns:
        A validated :class:`Config`.
    """
    config = Config(
        env_file,
        require_mediawiki=require_mediawiki,
        require_wikijs=require_wikijs,
    )
    config.validate()
    return config
