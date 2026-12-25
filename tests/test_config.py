"""配置加载、优先级、校验与相对路径迁移测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bili.config import (
    AppConfig,
    StorageConfig,
    load_config,
    resolve_config_path,
    write_example_config,
)
from bili.models import ConfigError


def test_default_config_values() -> None:
    cfg = AppConfig()
    assert cfg.download.video.max_height == 720
    assert cfg.download.video.max_fps == 60
    assert cfg.download.video.max_bitrate_kbps == 0
    assert cfg.download.video.codec_preference == ("hevc", "avc", "av1")
    assert cfg.download.video.prefer_higher_bitrate is True
    assert cfg.download.video.container == "mp4"
    assert cfg.download.multipart_subdir_above == 2
    assert cfg.audio.output_format == "mp3"
    assert cfg.audio.mp3_quality == "vbr2"
    assert cfg.audio.transcode_workers == 2
    assert cfg.audio.loudnorm_enabled is True
    assert cfg.audio.loudnorm_i == -14.0
    assert cfg.audio.loudnorm_tp == -1.5
    assert cfg.audio.loudnorm_lra == 11.0
    assert cfg.tui.theme == ""


def test_config_path_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default_xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(default_xdg))
    monkeypatch.delenv("BILI_CONFIG", raising=False)
    assert resolve_config_path() == default_xdg / "bili" / "config.toml"

    env_cfg = tmp_path / "env.toml"
    monkeypatch.setenv("BILI_CONFIG", str(env_cfg))
    assert resolve_config_path() == env_cfg

    explicit = tmp_path / "explicit.toml"
    assert resolve_config_path(explicit) == explicit


def test_write_and_load_example_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    storage = tmp_path / "media"
    write_example_config(cfg_path, storage_root=storage)

    with pytest.raises(ConfigError):
        write_example_config(cfg_path, storage_root=storage)

    loaded = load_config(cfg_path)
    assert loaded.storage_root == storage.resolve()
    assert loaded.download.video.max_height == 720
    assert loaded.audio.loudnorm_i == -14.0


def test_relative_path_safety_and_migration(tmp_path: Path) -> None:
    root_a = tmp_path / "disk_a"
    root_b = tmp_path / "disk_b"
    cfg_a = AppConfig(storage=StorageConfig(root=root_a))
    cfg_b = AppConfig(storage=StorageConfig(root=root_b))

    video_a = root_a / "video" / "Ai" / "song.mp4"
    video_a.parent.mkdir(parents=True)
    video_a.write_bytes(b"mp4")

    rel = cfg_a.to_rel_path(video_a)
    assert rel == "video/Ai/song.mp4"

    # 模拟整盘迁移到 root_b
    video_b = root_b / "video" / "Ai" / "song.mp4"
    video_b.parent.mkdir(parents=True)
    video_b.write_bytes(b"mp4")
    assert cfg_b.resolve_rel_path(rel) == video_b.resolve()
    assert cfg_b.resolve_rel_path(rel).exists()

    with pytest.raises(ConfigError):
        cfg_a.resolve_rel_path("/etc/passwd")
    with pytest.raises(ConfigError):
        cfg_a.resolve_rel_path("../outside.mp4")
    with pytest.raises(ConfigError):
        cfg_a.to_rel_path(tmp_path / "other" / "file.mp4")


def test_invalid_config_raises(tmp_path: Path) -> None:
    cfg_path = tmp_path / "bad.toml"
    cfg_path.write_text('[audio]\noutput_format = "wav"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(cfg_path)

    bad_mp = tmp_path / "bad_mp.toml"
    bad_mp.write_text("[download]\nmultipart_subdir_above = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_mp)

    bad_workers = tmp_path / "bad_workers.toml"
    bad_workers.write_text("[audio]\ntranscode_workers = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_workers)

    ok_mp = tmp_path / "ok_mp.toml"
    ok_mp.write_text(
        "[download]\nmultipart_subdir_above = 1\n"
        "[audio]\ntranscode_workers = 4\n"
        '[audio.rename]\nrules = ["book_title"]\n'
        '[tui]\ntheme = "nord"\n',
        encoding="utf-8",
    )
    loaded_mp = load_config(ok_mp)
    assert loaded_mp.download.multipart_subdir_above == 1
    assert loaded_mp.audio.transcode_workers == 4
    assert loaded_mp.tui.theme == "nord"
