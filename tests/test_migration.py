"""三层防重与存量迁移测试：真实 legacy/downfav.list 160 条幂等导入与存量对账认领。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bili.audio import read_audio_bvid, write_audio_tags
from bili.config import AppConfig, StorageConfig
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.migration import (
    apply_claim_plan,
    apply_relink_plan,
    export_library,
    import_downfav,
    mark_ignored,
    plan_claim_existing,
    plan_relink_paths,
    sanitize_legacy_title,
)
from bili.models import AuthStatus, BiliError, FavoriteFolder


class _FakeAuth:
    def ensure_valid_auth(self, *, require_mid: bool = False) -> AuthStatus:
        return AuthStatus(logged_in=True, mode="qr", mid="123", username="大王")

    def get_ytdlp_cookie_options(self) -> dict[str, Any]:
        return {}


class _FakeApi:
    def __init__(self, medias: list[dict[str, Any]]) -> None:
        self._medias = medias

    def list_favorites(self, mid: str) -> list[FavoriteFolder]:
        return [FavoriteFolder(media_id="42", title="VC.02", media_count=len(self._medias))]

    def get_favorite_medias(self, media_id: str, page_size: int = 20) -> list[dict[str, Any]]:
        return self._medias


def test_import_real_legacy_downfav_list_is_idempotent(db: MediaDatabase) -> None:
    downfav_path = Path(__file__).resolve().parent.parent / "legacy" / "downfav.list"
    parsed, inserted, skipped = import_downfav(db, downfav_path)
    assert parsed == 160
    assert inserted == 160
    assert skipped == 0

    # 验证带 _pN 的分 P 记录被正确拆解
    p2_item = db.get_item("BV1vx4y1t7rH", 2)
    assert p2_item is not None
    assert p2_item.video_status == "legacy_imported"

    # 第二次导入完全幂等
    parsed2, inserted2, skipped2 = import_downfav(db, downfav_path)
    assert parsed2 == 160
    assert inserted2 == 0
    assert skipped2 == 160


def test_claim_existing_matches_legacy_sanitized_and_truncated_names(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    fav_dir = app_config.video_path / "VC.02"
    fav_dir.mkdir(parents=True, exist_ok=True)

    # 1. 特殊字符替换匹配（旧版 "'/|:?* -> -）
    special_title = '洛天依 "星夜" 现场/版|2024:Live?*'
    (fav_dir / f"{sanitize_legacy_title(special_title)}.mp4").write_bytes(b"v1")

    # 2. 长标题截断至 80 字符前缀匹配
    long_title = "超级无敌特别长的VOCALOID中文曲合集标题" * 5
    (fav_dir / f"{sanitize_legacy_title(long_title)[:80]}.mp4").write_bytes(b"v2")

    medias = [
        {"bvid": "BV1special01", "title": special_title, "upper": {"name": "UP1"}},
        {"bvid": "BV1long00001", "title": long_title, "upper": {"name": "UP2"}},
        {"bvid": "BV1miss00001", "title": "本地没有的新视频", "upper": {"name": "UP3"}},
    ]
    api = _FakeApi(medias)
    dl = Downloader(app_config, db, api, _FakeAuth())  # type: ignore[arg-type]

    plan = plan_claim_existing(db, api, app_config, dl, "VC.02")  # type: ignore[arg-type]
    by_bvid = {e.bvid: e for e in plan.entries}
    assert by_bvid["BV1special01"].match_type == "exact"
    assert by_bvid["BV1long00001"].match_type == "prefix"
    assert by_bvid["BV1miss00001"].match_type == "unmatched"

    # 预览不写入数据库
    assert db.get_item("BV1special01", 1) is None

    # 确认执行后入库
    applied = apply_claim_plan(db, plan)
    assert applied == 2
    claimed = db.get_item("BV1special01", 1)
    assert claimed is not None
    assert claimed.video_status == "claimed"
    assert claimed.video_rel_path is not None
    assert claimed.video_rel_path.startswith("video/VC.02/")


def test_mark_ignored_and_export(tmp_path: Path, db: MediaDatabase) -> None:
    db.update_video_status("BV1done00001", 1, "downloaded", "video/a.mp4")
    mark_ignored(db, "BV1ign000001", 1, note="早期重命名保留")

    ign = db.get_item("BV1ign000001", 1)
    assert ign is not None
    assert ign.video_status == "ignored"

    out_txt = tmp_path / "export.txt"
    count = export_library(db, out_txt)
    assert count == 1
    assert "BV1done00001" in out_txt.read_text(encoding="utf-8")


def _make_tagged_m4a(dest: Path, title: str, bvid: str) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.3",
            "-c:a",
            "aac",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    write_audio_tags(dest, title=title, bvid=bvid)
    return dest


def test_relink_moved_multipart_audio_video_ass_and_edge_cases(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    # 1. 模拟多分 P 音频 audio/xyz/{后来,约定}.m4a（带真实 BVID 标签）移入 audio/经典歌曲/xyz/
    old_audio_dir = app_config.audio_path / "xyz"
    a1 = _make_tagged_m4a(old_audio_dir / "后来.m4a", "后来", "BV1xyz0000001")
    a2 = _make_tagged_m4a(old_audio_dir / "约定.m4a", "约定", "BV1xyz0000001")
    assert read_audio_bvid(a1) == "BV1xyz0000001"
    db.update_audio_status("BV1xyz0000001", 1, "downloaded", app_config.to_rel_path(a1), "m4a")
    db.update_audio_status("BV1xyz0000001", 2, "downloaded", app_config.to_rel_path(a2), "m4a")

    new_audio_dir = app_config.audio_path / "经典歌曲" / "xyz"
    new_audio_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_audio_dir), str(new_audio_dir))

    # 2. 模拟视频 + ASS 字幕从 video/xyz/ 移入 video/经典歌曲/xyz/
    old_video_dir = app_config.video_path / "xyz"
    old_video_dir.mkdir(parents=True, exist_ok=True)
    v1 = old_video_dir / "后来.mp4"
    s1 = old_video_dir / "后来.ass"
    v1.write_bytes(b"mp4")
    s1.write_text("[Events]\n", encoding="utf-8")
    db.update_video_status("BV1xyz0000001", 1, "downloaded", app_config.to_rel_path(v1))
    db.update_ass_path("BV1xyz0000001", 1, app_config.to_rel_path(s1), "current")

    new_video_dir = app_config.video_path / "经典歌曲" / "xyz"
    new_video_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_video_dir), str(new_video_dir))

    # 3. 边缘情况：多个同名无标签音频 -> ambiguous；已删除视频 -> missing
    amb1 = app_config.audio_path / "A" / "重名歌.mp3"
    amb2 = app_config.audio_path / "B" / "重名歌.mp3"
    amb1.parent.mkdir(parents=True, exist_ok=True)
    amb2.parent.mkdir(parents=True, exist_ok=True)
    amb1.write_bytes(b"1")
    amb2.write_bytes(b"2")
    db.update_audio_status("BV1amb000001", 1, "downloaded", "audio/old/重名歌.mp3", "mp3")
    db.update_video_status("BV1miss00001", 1, "downloaded", "video/gone/不存在.mp4")

    # 4. 正常未断链记录占用的文件不会被其他断链记录抢走
    occupied = app_config.video_path / "keep" / "独有.mp4"
    occupied.parent.mkdir(parents=True, exist_ok=True)
    occupied.write_bytes(b"keep")
    db.update_video_status("BV1keep00001", 1, "downloaded", app_config.to_rel_path(occupied))
    db.update_video_status("BV1steal0001", 1, "downloaded", "video/other/独有.mp4")

    # 预览不写入数据库
    plan = plan_relink_paths(db, app_config)
    entry_map = {(e.bvid, e.page, e.media_type): e for e in plan.entries}
    assert entry_map[("BV1xyz0000001", 1, "audio")].status == "matched"
    assert (
        entry_map[("BV1xyz0000001", 1, "audio")].new_rel_path
        == "audio/经典歌曲/xyz/后来.m4a"
    )
    assert (
        entry_map[("BV1xyz0000001", 2, "audio")].new_rel_path
        == "audio/经典歌曲/xyz/约定.m4a"
    )
    assert (
        entry_map[("BV1xyz0000001", 1, "video")].new_rel_path
        == "video/经典歌曲/xyz/后来.mp4"
    )
    assert (
        entry_map[("BV1xyz0000001", 1, "ass")].new_rel_path
        == "video/经典歌曲/xyz/后来.ass"
    )
    assert entry_map[("BV1amb000001", 1, "audio")].status == "ambiguous"
    assert entry_map[("BV1miss00001", 1, "video")].status == "missing"
    assert entry_map[("BV1steal0001", 1, "video")].status == "missing"
    assert db.get_item("BV1xyz0000001", 1).audio_rel_path == "audio/xyz/后来.m4a"  # type: ignore[union-attr]

    # 默认 clean_missing=False：只更新 4 条 matched，不重置 missing 记录（防误操作）
    relinked, reset_count = apply_relink_plan(db, plan, config=app_config)
    assert relinked == 4
    assert reset_count == 0
    assert db.get_item("BV1miss00001", 1).video_status == "downloaded"  # type: ignore[union-attr]
    item1 = db.get_item("BV1xyz0000001", 1)
    assert item1 is not None
    assert item1.audio_rel_path == "audio/经典歌曲/xyz/后来.m4a"
    assert item1.video_rel_path == "video/经典歌曲/xyz/后来.mp4"
    assert item1.ass_rel_path == "video/经典歌曲/xyz/后来.ass"
    assert db.get_item("BV1xyz0000001", 2).audio_rel_path == "audio/经典歌曲/xyz/约定.m4a"  # type: ignore[union-attr]


def test_relink_clean_missing_resets_single_side_and_guards_empty_disk(
    tmp_path: Path, app_config: AppConfig, db: MediaDatabase
) -> None:
    # 1. 同条目视频完好、音频被删除：开启 clean_missing 后仅重置音频侧，允许重新下载
    good_video = app_config.video_path / "Ai" / "歌曲.mp4"
    good_video.parent.mkdir(parents=True, exist_ok=True)
    good_video.write_bytes(b"mp4")
    db.update_video_status("BV1single0001", 1, "downloaded", app_config.to_rel_path(good_video))
    db.update_audio_status("BV1single0001", 1, "downloaded", "audio/Ai/歌曲.mp3", "mp3")

    plan = plan_relink_paths(db, app_config)
    assert len(plan.entries) == 1
    assert plan.entries[0].media_type == "audio"
    assert plan.entries[0].status == "missing"

    relinked, reset_count = apply_relink_plan(
        db, plan, config=app_config, clean_missing=True
    )
    assert relinked == 0
    assert reset_count == 1
    item = db.get_item("BV1single0001", 1)
    assert item is not None
    assert item.video_status == "downloaded"
    assert item.video_rel_path == "video/Ai/歌曲.mp4"
    assert item.audio_status == "none"
    assert item.audio_rel_path is None

    # 再次扫描不再报断链
    assert plan_relink_paths(db, app_config).entries == []

    # Downloader 认为该条目音频侧未完成，可重新下载
    dl = Downloader(app_config, db, _FakeApi([]), _FakeAuth())  # type: ignore[arg-type]
    assert dl._check_should_skip(
        "BV1single0001", 1, "歌曲", audio_only=True, out_dir=app_config.audio_path
    ) is None

    # 2. 同条目视频、音频、ASS 全部已删除：clean_missing 后自动清除空壳行
    db.update_video_status("BV1allGone01", 1, "downloaded", "video/gone/all.mp4")
    db.update_audio_status("BV1allGone01", 1, "downloaded", "audio/gone/all.mp3", "mp3")
    db.update_ass_path("BV1allGone01", 1, "video/gone/all.ass", "current")
    gone_plan = plan_relink_paths(db, app_config)
    relinked2, reset2 = apply_relink_plan(db, gone_plan, config=app_config, clean_missing=True)
    assert relinked2 == 0
    assert reset2 == 3
    assert db.get_item("BV1allGone01", 1) is None

    # 3. 空盘防误操作：storage_root 下无任何媒体文件时拒绝批量重置缺失记录
    empty_root = tmp_path / "unmounted_disk"
    empty_root.mkdir(parents=True)
    empty_cfg = AppConfig(storage=StorageConfig(root=empty_root))
    with MediaDatabase(empty_cfg.db_path) as empty_db:
        empty_db.update_video_status("BV1safe000001", 1, "downloaded", "video/a.mp4")
        empty_plan = plan_relink_paths(empty_db, empty_cfg)
        with pytest.raises(BiliError, match="安全保护"):
            apply_relink_plan(empty_db, empty_plan, config=empty_cfg, clean_missing=True)
        assert empty_db.get_item("BV1safe000001", 1).video_status == "downloaded"  # type: ignore[union-attr]
