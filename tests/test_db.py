"""SQLite 索引层 CRUD、音视频状态独立、相对路径与弹幕进度测试。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from bili.config import AppConfig, StorageConfig
from bili.db import MediaDatabase
from bili.models import DanmakuEvent


def test_schema_and_metadata_upsert(db: MediaDatabase) -> None:
    assert db.get_schema_version() == "1"
    db.upsert_metadata(
        bvid="BV1xx411c7mD",
        page=1,
        cid=12345,
        title="测试曲",
        uploader="测试UP",
        source_fav_id="1001",
        source_fav_name="Ai",
    )
    item = db.get_item("BV1xx411c7mD", 1)
    assert item is not None
    assert item.title == "测试曲"
    assert item.cid == 12345
    assert item.video_status == "none"
    assert item.audio_status == "none"


def test_video_and_audio_statuses_are_independent(db: MediaDatabase) -> None:
    db.update_audio_status("BV1testAudio", 1, "downloaded", "audio/Ai/a.mp3", "mp3")
    item = db.get_item("BV1testAudio", 1)
    assert item is not None
    assert item.audio_status == "downloaded"
    assert item.video_status == "none"

    db.update_video_status("BV1testAudio", 1, "downloaded", "video/Ai/a.mp4")
    item2 = db.get_item("BV1testAudio", 1)
    assert item2 is not None
    assert item2.video_status == "downloaded"
    assert item2.audio_status == "downloaded"
    assert item2.video_rel_path == "video/Ai/a.mp4"
    assert item2.audio_rel_path == "audio/Ai/a.mp3"


def test_rejects_absolute_path_in_db(db: MediaDatabase) -> None:
    with pytest.raises(ValueError):
        db.update_video_status("BV1abs", 1, "downloaded", "/abs/path.mp4")
    with pytest.raises(ValueError):
        db.update_audio_status("BV1abs", 1, "extracted", "/abs/path.mp3", "mp3")


def test_storage_root_migration_keeps_db_valid(tmp_path: Path) -> None:
    root_a = tmp_path / "disk_a"
    root_b = tmp_path / "disk_b"
    cfg_a = AppConfig(storage=StorageConfig(root=root_a))
    cfg_a.ensure_storage_dirs()

    sample_video = cfg_a.video_path / "demo.mp4"
    sample_video.write_bytes(b"video-data")

    with MediaDatabase(cfg_a.db_path) as db_a:
        db_a.update_video_status("BV1move", 1, "downloaded", cfg_a.to_rel_path(sample_video))

    shutil.copytree(root_a, root_b)
    cfg_b = AppConfig(storage=StorageConfig(root=root_b))
    with MediaDatabase(cfg_b.db_path) as db_b:
        item = db_b.get_item("BV1move", 1)
        assert item is not None
        assert item.video_rel_path == "video/demo.mp4"
        assert cfg_b.resolve_rel_path(item.video_rel_path).exists()


def test_query_export_and_stats(db: MediaDatabase) -> None:
    db.upsert_metadata(
        bvid="BV1a",
        title="你好世界",
        uploader="小明",
        source_fav_id="1",
        source_fav_name="VC",
    )
    db.update_video_status("BV1a", 1, "downloaded", "video/VC/hello.mp4")
    db.upsert_metadata(
        bvid="BV1b",
        title="第二首",
        uploader="小红",
        source_fav_id="2",
        source_fav_name="Ai",
    )
    db.update_video_status("BV1b", 1, "invalid")

    assert len(db.query_items(keyword="你好")) == 1
    assert len(db.query_items(uploader="小红")) == 1
    assert len(db.query_items(fav="VC")) == 1
    assert len(db.query_items(missing_audio=True)) == 1

    lines = db.export_downloaded_lines()
    assert len(lines) == 1
    assert "BV1a" in lines[0]

    st = db.stats()
    assert st["total"] == 2
    assert st["video_done"] == 1
    assert st["invalid"] == 1


def test_danmaku_history_dedup_and_progress(db: MediaDatabase) -> None:
    ev1 = DanmakuEvent(
        dmid=101, progress_ms=3000, mode=1, font_size=25, color=16777215, ctime=1, content="A"
    )
    ev2 = DanmakuEvent(
        dmid=102, progress_ms=1000, mode=1, font_size=25, color=16777215, ctime=2, content="B"
    )
    ev1_dup = DanmakuEvent(
        dmid=101, progress_ms=3000, mode=1, font_size=25, color=16777215, ctime=1, content="A-dup"
    )

    db.save_danmaku_history_batch(999, "2024-01-01", [ev1, ev2])
    db.save_danmaku_history_batch(999, "2024-01-02", [ev1_dup])

    assert db.get_fetched_danmaku_dates(999) == {"2024-01-01", "2024-01-02"}
    events = db.get_danmaku_events(999)
    assert [e.dmid for e in events] == [102, 101]
    assert events[1].content == "A"
