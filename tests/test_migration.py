"""三层防重与存量迁移测试：真实 legacy/downfav.list 160 条幂等导入与存量对账认领。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bili.config import AppConfig
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.migration import (
    apply_claim_plan,
    export_library,
    import_downfav,
    mark_ignored,
    plan_claim_existing,
    sanitize_legacy_title,
)
from bili.models import AuthStatus, FavoriteFolder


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
