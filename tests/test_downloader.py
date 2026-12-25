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
    make_ytdlp_progress_hook,
    parse_page_spec,
)
from bili.models import (
    AuthStatus,
    BiliError,
    FavoriteFolder,
    ProgressEvent,
    VideoDetail,
    VideoPageInfo,
)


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

    # 纯音频模式绝不选无音轨视频流
    audio_opts = build_video_format_options(cfg, audio_only=True)
    assert audio_opts["format"] == "ba/best[acodec!=none]"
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
    assert calls[-1]["opts"]["format"] == "ba/best[acodec!=none]"


class _MultipartFakeApi:
    def __init__(self, detail: VideoDetail) -> None:
        self._detail = detail

    def list_favorites(self, mid: str) -> list[FavoriteFolder]:
        return [FavoriteFolder(media_id="999", title="Ai", media_count=1)]

    def get_favorite_medias(self, media_id: str, page_size: int = 20) -> list[dict[str, Any]]:
        return [
            {
                "bvid": self._detail.bvid,
                "title": self._detail.title,
                "upper": {"name": self._detail.uploader},
                "page": len(self._detail.pages),
            }
        ]

    def get_video_detail(self, bvid: str) -> VideoDetail:
        return self._detail


def test_multipart_subdir_threshold_and_pure_part_names(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    # 1. 默认阈值 2：3P 视频（>2）全部存入 <base>/<视频名>/<纯分P名>.<ext>
    detail_3p = VideoDetail(
        bvid="BV1multi00003",
        title="经典合集",
        uploader="UP主",
        duration_sec=180,
        pages=[
            VideoPageInfo(page=1, cid=101, part_title="后来", duration_sec=60),
            VideoPageInfo(page=2, cid=102, part_title="", duration_sec=60),  # 空标题回退 P2
            VideoPageInfo(page=3, cid=103, part_title="约定", duration_sec=60),
        ],
    )
    calls: list[dict[str, Any]] = []
    dl = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_3p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )

    # dry-run（fav sync）
    plan = dl.sync_favorite("Ai", dry_run=True)
    assert [i.target_rel_path for i in plan.items] == [
        "video/Ai/经典合集/后来.mp4",
        "video/Ai/经典合集/P2.mp4",
        "video/Ai/经典合集/约定.mp4",
    ]

    # 实际下载（fav sync）
    summary = dl.sync_favorite("Ai")
    assert summary.downloaded == 3
    assert db.get_item("BV1multi00003", 1).video_rel_path == "video/Ai/经典合集/后来.mp4"  # type: ignore[union-attr]
    assert db.get_item("BV1multi00003", 2).video_rel_path == "video/Ai/经典合集/P2.mp4"  # type: ignore[union-attr]
    assert db.get_item("BV1multi00003", 3).video_rel_path == "video/Ai/经典合集/约定.mp4"  # type: ignore[union-attr]

    # 纯音频直下（dl）也按 <视频名>/<纯分P名> 存放
    audio_sum = dl.download_target("BV1multi00003", audio_only=True)
    assert audio_sum.downloaded == 3
    assert db.get_item("BV1multi00003", 1).audio_rel_path == "audio/经典合集/后来.m4a"  # type: ignore[union-attr]
    assert db.get_item("BV1multi00003", 2).audio_rel_path == "audio/经典合集/P2.m4a"  # type: ignore[union-attr]

    # 2. 同视频下存在重名分 P 时自动追加 (P{page}) 防覆盖
    detail_dup = VideoDetail(
        bvid="BV1dup0000003",
        title="重名合集",
        uploader="UP主",
        duration_sec=180,
        pages=[
            VideoPageInfo(page=1, cid=201, part_title="同名曲", duration_sec=60),
            VideoPageInfo(page=2, cid=202, part_title="同名曲", duration_sec=60),
            VideoPageInfo(page=3, cid=203, part_title="独立曲", duration_sec=60),
        ],
    )
    dl_dup = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_dup),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )
    dup_sum = dl_dup.download_target("BV1dup0000003", dry_run=True)
    assert [i.target_rel_path for i in dup_sum.items] == [
        "video/重名合集/同名曲 (P1).mp4",
        "video/重名合集/同名曲 (P2).mp4",
        "video/重名合集/独立曲.mp4",
    ]

    # 3. 2P 视频在默认阈值 2 下保持平铺；调低为 1 后自动建子目录
    detail_2p = VideoDetail(
        bvid="BV1two0000002",
        title="双P视频",
        uploader="UP主",
        duration_sec=120,
        pages=[
            VideoPageInfo(page=1, cid=301, part_title="上集", duration_sec=60),
            VideoPageInfo(page=2, cid=302, part_title="下集", duration_sec=60),
        ],
    )
    dl_2p = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_2p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )
    plan_flat = dl_2p.download_target("BV1two0000002", dry_run=True)
    assert [i.target_rel_path for i in plan_flat.items] == [
        "video/双P视频.mp4",
        "video/双P视频 - P2 下集.mp4",
    ]

    app_config.download.multipart_subdir_above = 1
    plan_sub = dl_2p.download_target("BV1two0000002", dry_run=True)
    assert [i.target_rel_path for i in plan_sub.items] == [
        "video/双P视频/上集.mp4",
        "video/双P视频/下集.mp4",
    ]


def test_progress_events_and_ytdlp_hook_throttling(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    # 1. yt-dlp progress hook 节流测试（10%->30%->40%->60%->80%->90%->finished）
    hook_events: list[ProgressEvent] = []
    hook = make_ytdlp_progress_hook("示例视频", hook_events.append)
    for downloaded in (100, 300, 400, 600, 800, 900):
        hook(
            {
                "status": "downloading",
                "downloaded_bytes": downloaded,
                "total_bytes": 1000,
                "speed": 2 * 1024 * 1024,
            }
        )
    hook({"status": "finished"})
    hook({"status": "finished"})  # 重复 finished 不重复播报
    msgs = [e.message for e in hook_events]
    assert len(msgs) == 4
    assert "25%" in msgs[0] and "2.0 MB/s" in msgs[0]
    assert "50%" in msgs[1]
    assert "75%" in msgs[2]
    assert "流下载完成，正在封装" in msgs[3]

    # 2. download_target（3P）先发「正在处理第 n 个，共 m 个」，早于「下载完成」
    detail_3p = VideoDetail(
        bvid="BV1prog000003",
        title="进度合集",
        uploader="UP主",
        duration_sec=180,
        pages=[
            VideoPageInfo(page=1, cid=1, part_title="一", duration_sec=60),
            VideoPageInfo(page=2, cid=2, part_title="二", duration_sec=60),
            VideoPageInfo(page=3, cid=3, part_title="三", duration_sec=60),
        ],
    )
    calls: list[dict[str, Any]] = []
    events: list[ProgressEvent] = []
    dl = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_3p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )
    dl.download_target("BV1prog000003", on_progress=events.append)
    messages = [e.message for e in events]
    idx_p1 = next(i for i, m in enumerate(messages) if "正在处理第 1 个，共 3 个" in m)
    idx_p1_done = next(i for i, m in enumerate(messages) if "下载完成：" in m)
    idx_p2 = next(i for i, m in enumerate(messages) if "正在处理第 2 个，共 3 个" in m)
    idx_p3 = next(i for i, m in enumerate(messages) if "正在处理第 3 个，共 3 个" in m)
    assert idx_p1 < idx_p1_done < idx_p2 < idx_p3

    # 确认 yt-dlp 选项确实注入了 progress_hooks
    assert "progress_hooks" in calls[0]["opts"]
    assert len(calls[0]["opts"]["progress_hooks"]) == 1

    # 3. sync_favorite 同时播报条目进度与分 P 进度
    sync_events: list[ProgressEvent] = []
    dl.sync_favorite("Ai", dry_run=True, on_progress=sync_events.append)
    sync_msgs = [e.message for e in sync_events]
    assert any("正在处理第 1 个，共 1 个：BV1prog000003" in m for m in sync_msgs)
    assert any("分 P（第 1 个，共 3 个）：一" in m for m in sync_msgs)


def test_post_audio_hook_failure_isolated_and_cleans_temp_file(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    from bili.models import ExternalToolError

    detail_2p = VideoDetail(
        bvid="BV1iso0000002",
        title="隔离测试合集",
        uploader="UP主",
        duration_sec=120,
        pages=[
            VideoPageInfo(page=1, cid=1, part_title="坏分P", duration_sec=60),
            VideoPageInfo(page=2, cid=2, part_title="好分P", duration_sec=60),
        ],
    )
    seen_pages: list[int] = []

    def _hook(
        bvid: str,
        page: int,
        src_path: Path | None,
        detail: VideoDetail | None,
        on_progress: Any,
    ) -> None:
        seen_pages.append(page)
        if page == 1:
            raise ExternalToolError("源文件不含音频轨（可能为无音轨/静音分 P）")
        assert src_path is not None and src_path.exists()
        dst = app_config.audio_path / f"{bvid}_p{page}.mp3"
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_path.replace(dst)
        db.update_audio_status(bvid, page, "downloaded", app_config.to_rel_path(dst), "mp3")

    calls: list[dict[str, Any]] = []
    dl = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_2p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
        post_audio_hook=_hook,
    )
    summary = dl.download_target("BV1iso0000002", audio_only=True)
    assert seen_pages == [1, 2]
    assert summary.failed == 1
    assert summary.downloaded == 1
    assert len(summary.errors) == 1
    assert db.get_item("BV1iso0000002", 1).audio_status == "failed"  # type: ignore[union-attr]
    assert db.get_item("BV1iso0000002", 2).audio_status == "downloaded"  # type: ignore[union-attr]
    assert not (app_config.storage_root / ".tmp_audio" / "BV1iso0000002_p1.m4a").exists()
    assert (app_config.audio_path / "BV1iso0000002_p2.mp3").exists()


def test_unexpected_page_error_and_post_hooks_do_not_abort_batch(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    detail_2p = VideoDetail(
        bvid="BV1errList001",
        title="容错合集",
        uploader="UP主",
        duration_sec=120,
        pages=[
            VideoPageInfo(page=1, cid=1, part_title="坏分P1", duration_sec=60),
            VideoPageInfo(page=2, cid=2, part_title="好分P2", duration_sec=60),
        ],
    )
    calls: list[dict[str, Any]] = []

    def _bad_dm(bvid: str, page: int, cb: Any) -> None:
        if page == 2:
            raise RuntimeError("弹幕接口临时故障")

    def _bad_audio(
        bvid: str, page: int, src: Path | None, detail: VideoDetail | None, cb: Any
    ) -> None:
        if page == 2:
            raise RuntimeError("音频转码模拟异常")

    dl = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_2p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
        post_danmaku_hook=_bad_dm,
        post_audio_hook=_bad_audio,
    )
    orig = dl._download_single_page

    def _flaky_single_page(**kwargs: Any) -> Any:
        if kwargs["page"] == 1:
            raise OSError("模拟磁盘只读异常")
        return orig(**kwargs)

    dl._download_single_page = _flaky_single_page  # type: ignore[method-assign]
    summary = dl.download_target(
        "BV1errList001",
        write_danmaku=True,
        extract_audio=True,
    )
    assert summary.failed == 1
    assert summary.downloaded == 1
    assert db.get_item("BV1errList001", 1).video_status == "failed"  # type: ignore[union-attr]
    assert db.get_item("BV1errList001", 2).video_status == "downloaded"  # type: ignore[union-attr]
    assert any("坏分P1" in e and "模拟磁盘只读异常" in e for e in summary.errors)
    assert any("联动弹幕" in e and "弹幕接口临时故障" in e for e in summary.errors)
    assert any("联动抽音频" in e and "音频转码模拟异常" in e for e in summary.errors)


def test_async_audio_transcode_pipeline_overlaps_and_isolates_error(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    import threading
    import time

    from bili.audio import AudioTranscodeJob
    from bili.models import ExternalToolError

    app_config.audio.transcode_workers = 2
    detail_3p = VideoDetail(
        bvid="BV1pipe000003",
        title="流水线合集",
        uploader="UP主",
        duration_sec=180,
        pages=[
            VideoPageInfo(page=1, cid=1, part_title="一", duration_sec=60),
            VideoPageInfo(page=2, cid=2, part_title="二", duration_sec=60),
            VideoPageInfo(page=3, cid=3, part_title="三", duration_sec=60),
        ],
    )

    lock = threading.Lock()
    active = 0
    max_active = 0
    dl_order: list[str] = []

    class _FakeAudioPipeline:
        def prepare_hook_job(
            self,
            bvid: str,
            page: int,
            downloaded_audio_path: Path | None,
            detail: VideoDetail | None,
        ) -> AudioTranscodeJob:
            assert downloaded_audio_path is not None
            dst = app_config.audio_path / f"{bvid}_p{page}.mp3"
            return AudioTranscodeJob(
                bvid=bvid,
                page=page,
                src_path=downloaded_audio_path,
                dst_path=dst,
                fmt="mp3",
                title=f"曲{page}",
                delete_src=True,
                display_title=f"曲{page}",
            )

        def run_transcode_job(
            self, job: AudioTranscodeJob, *, on_progress: Any = None
        ) -> tuple[str, float]:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.15)
                if job.page == 2:
                    raise ExternalToolError("模拟 P2 无音轨失败")
                job.dst_path.parent.mkdir(parents=True, exist_ok=True)
                job.dst_path.write_bytes(b"mp3")
                return app_config.to_rel_path(job.dst_path), 0.15
            finally:
                job.src_path.unlink(missing_ok=True)
                with lock:
                    active -= 1

        def commit_transcode_result(
            self,
            job: AudioTranscodeJob,
            rel_path: str,
            elapsed_sec: float,
            *,
            on_progress: Any = None,
        ) -> None:
            db.update_audio_status(job.bvid, job.page, "downloaded", rel_path, job.fmt)

    calls: list[dict[str, Any]] = []

    class _TrackingYdl(_FakeYdl):
        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            dl_order.append(url)
            return super().extract_info(url, download=download)

    dl = Downloader(
        app_config,
        db,
        _MultipartFakeApi(detail_3p),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _TrackingYdl(opts, calls),
        audio_pipeline=_FakeAudioPipeline(),
    )
    summary = dl.download_target("BV1pipe000003", audio_only=True)
    # 1. 下载严格按顺序单路串行
    assert len(dl_order) == 3
    assert dl_order[0].endswith("BV1pipe000003")
    assert dl_order[1].endswith("?p=2")
    assert dl_order[2].endswith("?p=3")
    # 2. 后台转码实际并发重叠（峰值 == 2）
    assert max_active == 2
    # 3. 单 P 失败被隔离，临时文件被清理，其余正常入库并汇总 errors
    assert summary.downloaded == 2
    assert summary.failed == 1
    assert len(summary.errors) == 1
    assert "模拟 P2 无音轨失败" in summary.errors[0]
    assert db.get_item("BV1pipe000003", 1).audio_status == "downloaded"  # type: ignore[union-attr]
    assert db.get_item("BV1pipe000003", 2).audio_status == "failed"  # type: ignore[union-attr]
    assert db.get_item("BV1pipe000003", 3).audio_status == "downloaded"  # type: ignore[union-attr]
    assert not (app_config.storage_root / ".tmp_audio" / "BV1pipe000003_p2.m4a").exists()


def test_sync_favorite_invalid_preserves_existing_local_video_metadata(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    local_video = app_config.video_path / "Ai" / "珍藏老歌.mp4"
    local_video.parent.mkdir(parents=True, exist_ok=True)
    local_video.write_bytes(b"mp4")
    db.upsert_metadata(
        bvid="BV1kept00001",
        page=1,
        title="珍藏老歌",
        uploader="原UP主",
        source_fav_name="Ai",
    )
    db.update_video_status("BV1kept00001", 1, "downloaded", app_config.to_rel_path(local_video))

    medias = [
        {"bvid": "BV1kept00001", "title": "已失效视频", "upper": {"name": "未知"}, "page": 1},
        {"bvid": "BV1gone00001", "title": "已失效视频", "upper": {"name": "未知"}, "page": 1},
    ]
    calls: list[dict[str, Any]] = []
    dl = Downloader(
        app_config,
        db,
        _FakeApi(medias),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
        yt_dlp_factory=lambda opts: _FakeYdl(opts, calls),
    )

    summary = dl.sync_favorite("Ai")
    assert summary.invalid == 2
    assert summary.skipped == 2
    assert calls == []

    kept = db.get_item("BV1kept00001", 1)
    assert kept is not None
    assert kept.title == "珍藏老歌"
    assert kept.uploader == "原UP主"
    assert kept.video_status == "downloaded"
    assert "保留本地记录" in kept.note

    kept_plan = next(i for i in summary.items if i.bvid == "BV1kept00001")
    assert kept_plan.title == "珍藏老歌"
    assert kept_plan.uploader == "原UP主"

    gone = db.get_item("BV1gone00001", 1)
    assert gone is not None
    assert gone.video_status == "invalid"
    assert gone.title == "已失效视频"
