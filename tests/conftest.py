"""pytest 公共夹具。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bili.config import (
    AppConfig,
    AuthConfig,
    StorageConfig,
)
from bili.db import MediaDatabase


@pytest.fixture
def tmp_storage(tmp_path: Path) -> Path:
    root = tmp_path / "storage"
    (root / "video").mkdir(parents=True)
    (root / "audio").mkdir(parents=True)
    return root


@pytest.fixture
def app_config(tmp_path: Path, tmp_storage: Path) -> AppConfig:
    creds = tmp_path / "cfg" / "credentials.json"
    return AppConfig(
        storage=StorageConfig(root=tmp_storage),
        auth=AuthConfig(mode="qr", credentials_file=str(creds)),
        config_path=tmp_path / "cfg" / "config.toml",
    )


@pytest.fixture
def db(app_config: AppConfig) -> MediaDatabase:
    database = MediaDatabase(app_config.db_path)
    yield database
    database.close()
