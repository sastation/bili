"""下载引擎测试：格式编译/降级、--max-height 覆盖、纯音频、dry-run、同名保护与失效标记。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bili.config import AppConfig, VideoDownloadConfig
from bili.db import MediaDatabase
from bili.downloader import (
    Downloader,
    build_video_format_options,
    extract_bvid,
    parse_page_spec,
)
from bili.models import AuthStatus, BiliError, FavoriteFolder, VideoDetail, VideoPageInfo


class _FakeAuth:
    def ensure_valid_auth(self, *, require_mid: bool = False) -> AuthStatus:
        return AuthStatus(logged_in=True, mode="qr", mid="123", username="大王")

    def get_ytdlp_cookie_options(self) -> dict[str, Any]:
        return {}


class _FakeApi:
    def __init__(self, medias: list[dict[str, Any]] | None = None) -> None:
        self._medias = medias or []

    def list_favorites(self, mid: str) -> list[FavoriteFolder]:
        return [FavoriteFolder(media_id="999", title="Ai", media_count=len(self._medias))]

    def get_favorite_medias(self, media_id: str, page_size: int = 20) -> list[dict[str, Any]]:
        return self._medias

    def get_video_detail(self, bvid: str) -> VideoDetail:
        return VideoDetail(
            bvid=bvid,
            title="合集测试",
            uploader="UP主",
            duration_sec=120,
            pages=[
                VideoPageInfo(page=1, cid=11, part_title="第一首", duration_sec=60),
                VideoPageInfo(page=2, cid=12, part_title="第二首", duration_sec=60),
            ],
        )


class _FakeYdl:
    def __init__(self, opts: dict[str, Any], calls: list[dict[str, Any]]) -> None:
        self.opts = opts
        self.calls = calls

    def __enter__(self) -> _FakeYdl:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        self.calls.append({"url": url, "opts": self.opts, "download": download})
        outtmpl = self.opts["outtmpl"]
        if ".tmp_audio" in outtmpl:
            fp = Path(outtmpl.replace("%(ext)s", "m4a"))
        else:
            fp = Path(outtmpl.replace("%(ext)s", self.opts.get("merge_output_format", "mp4")))
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(b"fake-media")
        return {"requested_downloads": [{"filepath": str(fp)}]}


def test_parse_page_spec_and_bvid() -> None:
    assert parse_page_spec("1-3,5", 6) == [1, 2, 3, 5]
    assert parse_page_spec("", 3) == [1, 2, 3]
    with pytest.raises(BiliError):
        parse_page_spec("9", 3)
    assert extract_bvid("https://www.bilibili.com/video/BV1xx411c7mD/?p=2") == "BV1xx411c7mD"


def test_build_video_format_options() -> None:
    cfg = VideoDownloadConfig()
    opts = build_video_format_options(cfg)
    assert "height<=720" in opts["format"]
    assert "fps<=60" in opts["format"]
    assert opts["format_sort"][:4] == ["res:720", "vcodec:h265", "vcodec:h264", "vcodec:av01"]
    assert opts["merge_output_format"] == "mp4"

    # 单次覆盖最高清晰度
    opts_1080 = build_video_format_options(cfg, max_height_override=1080)
    assert "height<=1080" in opts_1080["format"]
    assert opts_1080["format_sort"][0] == "res:1080"

    # format_override 优先生效
    cfg_ov = VideoDownloadConfig(format_override="bestvideo[height<=480]+bestaudio")
    assert build_video_format_options(cfg_ov)["format"] == "bestvideo[height<=480]+bestaudio"

    # 纯音频模式绝不选视频流
    audio_opts = build_video_format_options(cfg, audio_only=True)
    assert audio_opts["format"] == "ba/bestaudio/best"
    assert "merge_output_format" not in audio_opts


def test_sync_favorite_skips_invalid_existing_ignored_and_dry_run(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    # 预先存在一个同名文件
    fav_dir = app_config.video_path / "Ai"
    fav_dir.mkdir(parents=True, exist_ok=True)
    (fav_dir / "已存在视频.mp4").write_bytes(b"old")

    # 手动忽略一个视频
    db.update_video_status("BV1ignored001", 1, "ignored")

    medias = [
        {"bvid": "BV1good00001", "title": "新视频", "upper": {"name": "UP1"}, "page": 1},
        {"bvid": "BV1invalid01", "title": "已失效视频", "upper": {"name": "UP2"}, "page": 1},
        {"bvid": "BV1exists001", "title": "已存在视频", "upper": {"name": "UP3"}, "page": 1},
        {"bvid": "BV1ignored001", "title": "忽略视频", "upper": {"name": "UP4"}, "page": 1},
    ]
    calls: list[dict[str, Any]] = []
    dl = Downloader(
        app_config,
        db,
        _FakeApi(medias),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )

    # 1. dry-run 不下载也不写盘
    plan = dl.sync_favorite("Ai", dry_run=True, max_height=1080)
    assert plan.dry_run is True
    assert len(calls) == 0
    assert plan.invalid == 1
    assert any(i.action == "skip_exists" for i in plan.items)
    assert any(i.action == "skip_ignored" for i in plan.items)
    assert sum(1 for i in plan.items if i.action == "download") == 1

    # 2. 实际同步
    summary = dl.sync_favorite("Ai", max_height=1080)
    assert summary.downloaded == 1
    assert len(calls) == 1
    assert "height<=1080" in calls[0]["opts"]["format"]
    saved = db.get_item("BV1good00001", 1)
    assert saved is not None
    assert saved.video_status == "downloaded"
    assert saved.video_rel_path == "video/Ai/新视频.mp4"

    # 3. 再次同步全部跳过，不重复下载
    summary2 = dl.sync_favorite("Ai")
    assert summary2.downloaded == 0
    assert len(calls) == 1

    # 4. 纯音频下载不受 video_status=downloaded 影响
    audio_summary = dl.download_target("BV1good00001", pages_spec="1", audio_only=True)
    assert audio_summary.downloaded == 1
    assert calls[-1]["opts"]["format"] == "ba/bestaudio/best"
