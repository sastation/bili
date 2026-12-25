"""yt-dlp 下载引擎封装（720p/HEVC 优先、自动降级、--max-height 覆盖、纯音频与同名保护）。"""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import yt_dlp

from bili.api import BiliApiClient
from bili.auth import AuthManager
from bili.config import AppConfig, VideoDownloadConfig
from bili.db import MediaDatabase
from bili.models import (
    BiliError,
    DownloadPlanItem,
    DownloadSummary,
    FavoriteFolder,
    ProgressCallback,
    ProgressEvent,
    VideoDetail,
    VideoPageInfo,
)

CODEC_SORT_MAP = {
    "hevc": "vcodec:h265",
    "avc": "vcodec:h264",
    "av1": "vcodec:av01",
}

INVALID_FILENAME_CHARS = str.maketrans({c: "-" for c in "\"'/|:?*\n\r\t"})
BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")

PostAudioHook = Callable[[str, int, Path | None, VideoDetail | None, ProgressCallback | None], None]
PostDanmakuHook = Callable[[str, int, ProgressCallback | None], None]
EnqueueAudioJob = Callable[[str, int, Path | None, VideoDetail | None, DownloadPlanItem], bool]
DEFERRED_SUMMARY_ERR = "__DEFERRED__"

DONE_VIDEO_STATUSES = {"downloaded", "claimed", "legacy_imported"}
DONE_AUDIO_STATUSES = {"extracted", "downloaded", "claimed"}


def extract_bvid(target: str) -> str | None:
    match = BVID_RE.search(target)
    return match.group(1) if match else None


def sanitize_filename(name: str, max_len: int = 180) -> str:
    cleaned = name.translate(INVALID_FILENAME_CHARS).strip(" .")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


def find_duplicate_part_stems(pages: list[VideoPageInfo]) -> set[str]:
    """统计清洗后重名的分 P 文件名，以便自动补充 (P{page}) 防覆盖。"""
    counts: dict[str, int] = {}
    for pinfo in pages:
        stem = sanitize_filename(pinfo.part_title) if pinfo.part_title.strip() else f"P{pinfo.page}"
        counts[stem] = counts.get(stem, 0) + 1
    return {stem for stem, cnt in counts.items() if cnt > 1}


def resolve_page_output_location(
    base_dir: Path,
    *,
    bvid: str,
    title: str,
    page: int,
    part_title: str,
    total_pages: int,
    multipart_subdir_above: int,
    duplicate_part_stems: set[str] | None = None,
) -> tuple[Path, str]:
    """解析单分 P 的目标目录与不含扩展名的安全文件名。

    当 `total_pages > multipart_subdir_above` 时，按 `<base_dir>/<视频名>/<纯分P名>` 组织；
    若分 P 名为空回退 `P{page}`，若存在重名分 P 则追加 ` (P{page})` 防止覆盖。
    """
    if total_pages > multipart_subdir_above:
        target_dir = base_dir / sanitize_filename(title or bvid, max_len=80)
        base_stem = sanitize_filename(part_title) if part_title.strip() else f"P{page}"
        if duplicate_part_stems and base_stem in duplicate_part_stems:
            stem = sanitize_filename(f"{base_stem} (P{page})")
        else:
            stem = base_stem
        return target_dir, stem

    if page > 1:
        raw = f"{title or bvid} - P{page} {part_title}".strip()
        return base_dir, sanitize_filename(raw)
    return base_dir, sanitize_filename(title or bvid)


def parse_page_spec(spec: str, total_pages: int) -> list[int]:
    """解析分 P 范围（如 '1-3,5'）并返回升序去重后的有效页码列表。"""
    if not spec or not spec.strip():
        return list(range(1, max(total_pages, 1) + 1))

    pages: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            pieces = token.split("-", 1)
            if not (pieces[0].strip().isdigit() and pieces[1].strip().isdigit()):
                raise BiliError(f"无法解析分 P 范围：{token}")
            start, end = int(pieces[0].strip()), int(pieces[1].strip())
            if start > end:
                raise BiliError(f"分 P 范围起止顺序错误：{token}")
            pages.update(range(start, end + 1))
        elif token.isdigit():
            pages.add(int(token))
        else:
            raise BiliError(f"无法解析分 P 编号：{token}")

    valid = sorted(p for p in pages if 1 <= p <= total_pages)
    if not valid:
        raise BiliError(f"指定分 P 范围超出有效页数（共 {total_pages} P）：{spec}")
    return valid


def build_video_format_options(
    video_cfg: VideoDownloadConfig,
    *,
    max_height_override: int | None = None,
    audio_only: bool = False,
) -> dict[str, Any]:
    """将配置与单次覆盖参数编译为 yt-dlp 格式选项（支持自动降级回退）。"""
    if audio_only:
        return {
            "format": "ba/best[acodec!=none]",
            "format_sort": ["abr", "acodec:aac"],
        }

    if video_cfg.format_override.strip():
        return {
            "format": video_cfg.format_override.strip(),
            "merge_output_format": video_cfg.container,
        }

    max_h = max_height_override if max_height_override is not None else video_cfg.max_height
    if max_h <= 0:
        raise BiliError("max_height 必须为正整数")

    filters = [f"height<={max_h}"]
    if video_cfg.max_fps > 0:
        filters.append(f"fps<={video_cfg.max_fps}")
    if video_cfg.max_bitrate_kbps > 0:
        filters.append(f"vbr<={video_cfg.max_bitrate_kbps}")
    filter_expr = "".join(f"[{f}]" for f in filters)

    # 自动向下回退链：严格限制 -> 仅高度限制 -> 任意最佳流
    fmt_expr = (
        f"bv*{filter_expr}+ba/"
        f"b{filter_expr}/"
        f"bv*[height<={max_h}]+ba/"
        f"b[height<={max_h}]/"
        "bv*+ba/b"
    )

    sort_items: list[str] = [f"res:{max_h}"]
    if video_cfg.codec_preference:
        for codec in video_cfg.codec_preference:
            mapped = CODEC_SORT_MAP.get(codec.lower())
            if mapped:
                sort_items.append(mapped)
    sort_items.append("vbr" if video_cfg.prefer_higher_bitrate else "+vbr")
    sort_items.append("ext:mp4:m4a")

    return {
        "format": fmt_expr,
        "format_sort": sort_items,
        "merge_output_format": video_cfg.container,
    }


def _emit(
    callback: ProgressCallback | None,
    stage: str,
    message: str,
    *,
    level: str = "info",
    current: int | None = None,
    total: int | None = None,
) -> None:
    if callback:
        callback(
            ProgressEvent(
                stage=stage,
                message=message,
                level=level,  # type: ignore[arg-type]
                current=current,
                total=total,
            )
        )


def _format_speed(speed_bps: float | int | None) -> str:
    if not speed_bps or speed_bps <= 0:
        return ""
    if speed_bps >= 1024 * 1024:
        return f" ({speed_bps / (1024 * 1024):.1f} MB/s)"
    return f" ({speed_bps / 1024:.0f} KB/s)"


def make_ytdlp_progress_hook(
    label: str,
    on_progress: ProgressCallback | None,
) -> Callable[[dict[str, Any]], None]:
    """构建节流的 yt-dlp 下载进度回调（仅在 25%/50%/75% 与完成封装时播报）。"""
    milestones = (25, 50, 75)
    reported: set[int] = set()
    finished_reported = False

    def _hook(data: dict[str, Any]) -> None:
        nonlocal finished_reported
        if on_progress is None:
            return
        status = data.get("status")
        if status == "downloading":
            downloaded = data.get("downloaded_bytes") or 0
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            if total <= 0:
                return
            pct = (downloaded / total) * 100.0
            reached = [m for m in milestones if pct >= m and m not in reported]
            if not reached:
                return
            highest = reached[-1]
            reported.update(reached)
            speed_text = _format_speed(data.get("speed"))
            _emit(
                on_progress,
                "download",
                f"下载中 {label}：{highest}%{speed_text}",
            )
        elif status == "finished" and not finished_reported:
            finished_reported = True
            _emit(on_progress, "download", f"流下载完成，正在封装：{label}")

    return _hook


def _extract_downloaded_path(info: dict[str, Any] | None) -> Path | None:
    if not info:
        return None
    requested = info.get("requested_downloads")
    if isinstance(requested, list) and requested:
        fp = requested[0].get("filepath")
        if fp:
            return Path(str(fp))
    for key in ("filepath", "_filename"):
        if info.get(key):
            return Path(str(info[key]))
    return None


def _is_unavailable_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(
        token in msg
        for token in (
            "已失效",
            "稿件不可见",
            "HTTP Error 404",
            "does not exist",
            "video is unavailable",
            "code=-404",
            "code=62002",
        )
    )


class _AudioTranscodePipeline:
    """单路下载与多进程 ffmpeg 转码解耦流水线（主线程统一读写 SQLite）。"""

    def __init__(
        self,
        *,
        db: MediaDatabase,
        audio_pipeline: Any,
        workers: int,
        summary: DownloadSummary,
        on_progress: ProgressCallback | None,
    ) -> None:
        self.db = db
        self.audio_pipeline = audio_pipeline
        self.workers = max(1, workers)
        self.max_in_flight = self.workers * 2
        self.summary = summary
        self.on_progress = on_progress
        self._executor: ThreadPoolExecutor | None = None
        self._in_flight: dict[Future[tuple[str, float]], tuple[Any, DownloadPlanItem]] = {}

    def __enter__(self) -> _AudioTranscodePipeline:
        self._executor = ThreadPoolExecutor(max_workers=self.workers)
        return self

    def __exit__(self, *_: object) -> None:
        self.drain(wait_all=True)
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    def drain(self, *, wait_for_one: bool = False, wait_all: bool = False) -> None:
        if not self._in_flight:
            return
        if wait_all:
            done, _ = wait(list(self._in_flight.keys()))
        elif wait_for_one:
            done, _ = wait(list(self._in_flight.keys()), return_when=FIRST_COMPLETED)
        else:
            done = {f for f in self._in_flight if f.done()}

        for fut in done:
            job, plan_item = self._in_flight.pop(fut)
            try:
                rel_path, elapsed_sec = fut.result()
                self.audio_pipeline.commit_transcode_result(
                    job, rel_path, elapsed_sec, on_progress=self.on_progress
                )
                plan_item.target_rel_path = rel_path
                Downloader._record_summary(self.summary, plan_item, True, None)
            except Exception as exc:
                try:
                    self.db.update_audio_status(job.bvid, job.page, "failed")
                except Exception:
                    pass
                label = getattr(job, "display_title", "") or getattr(job, "title", "") or job.bvid
                err_msg = f"{job.bvid} (P{job.page}) {label}：{exc}"
                plan_item.reason = f"音频处理失败：{exc}"
                _emit(
                    self.on_progress,
                    "audio",
                    f"音频处理失败 {job.bvid} (P{job.page})：{exc}",
                    level="error",
                )
                Downloader._record_summary(self.summary, plan_item, False, err_msg)

    def enqueue(
        self,
        bvid: str,
        page: int,
        downloaded_audio_path: Path | None,
        detail: VideoDetail | None,
        plan_item: DownloadPlanItem,
    ) -> bool:
        assert self._executor is not None
        if len(self._in_flight) >= self.max_in_flight:
            self.drain(wait_for_one=True)
        job = self.audio_pipeline.prepare_hook_job(bvid, page, downloaded_audio_path, detail)
        if job is None:
            return False
        fut = self._executor.submit(
            self.audio_pipeline.run_transcode_job, job, on_progress=self.on_progress
        )
        self._in_flight[fut] = (job, plan_item)
        label = getattr(job, "display_title", "") or getattr(job, "title", "") or bvid
        _emit(
            self.on_progress,
            "audio",
            f"已入后台转码队列（并发 {self.workers}，在途 {len(self._in_flight)}）：{label}",
        )
        return True


class Downloader:
    """统一封装收藏夹、单视频、分 P 与合集下载。"""

    def __init__(
        self,
        config: AppConfig,
        db: MediaDatabase,
        api: BiliApiClient,
        auth: AuthManager,
        *,
        yt_dlp_factory: Callable[[dict[str, Any]], Any] | None = None,
        post_audio_hook: PostAudioHook | None = None,
        post_danmaku_hook: PostDanmakuHook | None = None,
        audio_pipeline: Any = None,
    ) -> None:
        self.config = config
        self.db = db
        self.api = api
        self.auth = auth
        self._yt_dlp_factory = yt_dlp_factory or (lambda opts: yt_dlp.YoutubeDL(opts))
        self.post_audio_hook = post_audio_hook
        self.post_danmaku_hook = post_danmaku_hook
        self.audio_pipeline = audio_pipeline

    def list_favorites(self) -> list[FavoriteFolder]:
        st = self.auth.ensure_valid_auth(require_mid=True)
        return self.api.list_favorites(st.mid)

    def resolve_favorite(self, fav_name_or_id: str) -> FavoriteFolder:
        folders = self.list_favorites()
        for folder in folders:
            if folder.media_id == fav_name_or_id or folder.title == fav_name_or_id:
                return folder
        available = "、".join(f"{f.title}({f.media_id})" for f in folders) or "无"
        raise BiliError(f"未找到收藏夹：{fav_name_or_id}（可用收藏夹：{available}）")

    def _build_base_ydl_opts(
        self,
        out_dir: Path,
        *,
        max_height: int | None = None,
        audio_only: bool = False,
        dry_run: bool = False,
        outtmpl: str | None = None,
        progress_hooks: list[Callable[[dict[str, Any]], None]] | None = None,
    ) -> dict[str, Any]:
        fmt_opts = build_video_format_options(
            self.config.download.video,
            max_height_override=max_height,
            audio_only=audio_only,
        )
        opts: dict[str, Any] = {
            "outtmpl": outtmpl or str(out_dir / "%(title)s.%(ext)s"),
            "retries": self.config.download.retries,
            "concurrent_fragment_downloads": self.config.download.concurrent_fragments,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "skip_download": dry_run,
            "overwrites": not self.config.download.skip_existing_filename,
            "writethumbnail": False,
        }
        if progress_hooks:
            opts["progress_hooks"] = progress_hooks
        opts.update(fmt_opts)
        opts.update(self.auth.get_ytdlp_cookie_options())
        if self.config.download.rate_limit_kbps > 0:
            opts["ratelimit"] = self.config.download.rate_limit_kbps * 1024
        return opts

    def _find_existing_file(self, out_dir: Path, title: str, exts: tuple[str, ...]) -> Path | None:
        safe = sanitize_filename(title)
        for ext in exts:
            candidate = out_dir / f"{safe}.{ext}"
            if candidate.exists():
                return candidate
        return None

    def _check_should_skip(
        self,
        bvid: str,
        page: int,
        title: str,
        *,
        audio_only: bool,
        out_dir: Path,
    ) -> DownloadPlanItem | None:
        existing = self.db.get_item(bvid, page)
        if "已失效视频" in title:
            keep_local = bool(existing and existing.video_rel_path)
            if keep_local:
                self.db.update_note(bvid, page, "收藏夹显示已失效视频（保留本地记录）")
            else:
                self.db.update_video_status(bvid, page, "invalid", note="收藏夹显示已失效视频")
            return DownloadPlanItem(
                bvid=bvid,
                page=page,
                title=(existing.title if keep_local and existing and existing.title else title),
                action="skip_invalid",
                reason="已失效视频",
            )

        if existing:
            if existing.video_status == "ignored":
                return DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=title or existing.title,
                    uploader=existing.uploader,
                    action="skip_ignored",
                    reason="已手动标记忽略",
                )
            if existing.video_status == "invalid" and not audio_only:
                return DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=title or existing.title,
                    uploader=existing.uploader,
                    action="skip_invalid",
                    reason="已标记为失效视频",
                )
            if audio_only and existing.audio_status in DONE_AUDIO_STATUSES:
                return DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=title or existing.title,
                    uploader=existing.uploader,
                    action="skip_done",
                    reason=f"音频已完成 ({existing.audio_status})",
                    target_rel_path=existing.audio_rel_path,
                )
            if not audio_only and existing.video_status in DONE_VIDEO_STATUSES:
                return DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=title or existing.title,
                    uploader=existing.uploader,
                    action="skip_done",
                    reason=f"视频已完成 ({existing.video_status})",
                    target_rel_path=existing.video_rel_path,
                )

        if self.config.download.skip_existing_filename and title:
            exts = ("mp3", "m4a", "aac", "opus") if audio_only else ("mp4", "mkv", "flv")
            found = self._find_existing_file(out_dir, title, exts)
            if found is not None:
                return DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=title,
                    action="skip_exists",
                    reason=f"目标目录已存在同名文件：{found.name}",
                    target_rel_path=self.config.to_rel_path(found),
                )
        return None

    def _download_single_page(
        self,
        *,
        bvid: str,
        page: int,
        title: str,
        part_title: str,
        uploader: str,
        out_dir: Path,
        detail: VideoDetail | None,
        audio_only: bool,
        max_height: int | None,
        dry_run: bool,
        write_danmaku: bool,
        extract_audio: bool,
        on_progress: ProgressCallback | None,
        total_pages: int = 1,
        duplicate_part_stems: set[str] | None = None,
        extra_errors: list[str] | None = None,
        enqueue_audio_job: EnqueueAudioJob | None = None,
    ) -> tuple[DownloadPlanItem, bool, str | None]:
        label = part_title or title or bvid
        display_title = (
            f"{title} - P{page} {part_title}".strip()
            if part_title and page > 1
            else (title or bvid)
        )
        page_dir, safe_stem = resolve_page_output_location(
            out_dir,
            bvid=bvid,
            title=title,
            page=page,
            part_title=part_title,
            total_pages=total_pages,
            multipart_subdir_above=self.config.download.multipart_subdir_above,
            duplicate_part_stems=duplicate_part_stems,
        )

        skip_item = self._check_should_skip(
            bvid, page, safe_stem, audio_only=audio_only, out_dir=page_dir
        )
        if skip_item:
            skip_item.title = display_title
            level = "warning" if skip_item.action in {"skip_exists", "skip_invalid"} else "info"
            _emit(
                on_progress,
                "download",
                f"跳过 {bvid} (P{page})：{skip_item.reason}",
                level=level,
            )
            return skip_item, False, None

        if dry_run:
            ext = (
                self.config.audio.output_format
                if audio_only
                else self.config.download.video.container
            )
            rel = self.config.to_rel_path(page_dir / f"{safe_stem}.{ext}")
            return (
                DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason="计划下载（dry-run）",
                    target_rel_path=rel,
                ),
                False,
                None,
            )

        page_dir.mkdir(parents=True, exist_ok=True)
        # 若纯音频且本地已有视频，优先走本地提取不重复联网下载
        existing = self.db.get_item(bvid, page)
        if audio_only and existing and existing.video_rel_path:
            video_file = self.config.resolve_rel_path(existing.video_rel_path)
            if video_file.exists() and (enqueue_audio_job or self.post_audio_hook):
                _emit(on_progress, "audio", f"检测到本地视频，直接提取音频：{bvid} (P{page})")
                plan_item = DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason="从本地视频提取音频",
                )
                if enqueue_audio_job is not None:
                    try:
                        enqueued = enqueue_audio_job(bvid, page, None, detail, plan_item)
                    except Exception as exc:
                        self.db.update_audio_status(bvid, page, "failed")
                        return (
                            DownloadPlanItem(
                                bvid=bvid,
                                page=page,
                                title=display_title,
                                uploader=uploader,
                                action="download",
                                reason=f"音频提取失败：{exc}",
                            ),
                            False,
                            f"{bvid} (P{page}) {label}：{exc}",
                        )
                    if enqueued:
                        return plan_item, False, DEFERRED_SUMMARY_ERR
                    return plan_item, True, None
                assert self.post_audio_hook is not None
                try:
                    self.post_audio_hook(bvid, page, None, detail, on_progress)
                except Exception as exc:
                    self.db.update_audio_status(bvid, page, "failed")
                    _emit(
                        on_progress,
                        "audio",
                        f"音频提取失败 {bvid} (P{page})：{exc}",
                        level="error",
                    )
                    return (
                        DownloadPlanItem(
                            bvid=bvid,
                            page=page,
                            title=display_title,
                            uploader=uploader,
                            action="download",
                            reason=f"音频提取失败：{exc}",
                        ),
                        False,
                        f"{bvid} (P{page}) {label}：{exc}",
                    )
                updated = self.db.get_item(bvid, page)
                plan_item.target_rel_path = updated.audio_rel_path if updated else None
                return plan_item, True, None

        if audio_only:
            tmp_dir = self.config.storage_root / ".tmp_audio"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            outtmpl = str(tmp_dir / f"{bvid}_p{page}.%(ext)s")
        else:
            outtmpl = str(page_dir / f"{safe_stem}.%(ext)s")

        url = f"https://www.bilibili.com/video/{bvid}"
        if page > 1:
            url = f"{url}?p={page}"

        hooks = (
            [make_ytdlp_progress_hook(safe_stem, on_progress)]
            if on_progress is not None
            else None
        )
        opts = self._build_base_ydl_opts(
            page_dir,
            max_height=max_height,
            audio_only=audio_only,
            dry_run=False,
            outtmpl=outtmpl,
            progress_hooks=hooks,
        )

        start_prefix = "开始下载纯音频流" if audio_only else "开始下载"
        _emit(on_progress, "download", f"{start_prefix}：{display_title}")

        try:
            with self._yt_dlp_factory(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as exc:
            if _is_unavailable_error(exc):
                self.db.update_video_status(bvid, page, "invalid", note=str(exc)[:200])
                _emit(on_progress, "download", f"视频已失效，已标记跳过：{bvid}", level="warning")
                return (
                    DownloadPlanItem(
                        bvid=bvid,
                        page=page,
                        title=display_title,
                        uploader=uploader,
                        action="skip_invalid",
                        reason=str(exc),
                    ),
                    False,
                    None,
                )
            if not audio_only:
                self.db.update_video_status(bvid, page, "failed")
            else:
                self.db.update_audio_status(bvid, page, "failed")
            _emit(on_progress, "download", f"下载失败 {bvid} (P{page})：{exc}", level="error")
            return (
                DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason=f"失败：{exc}",
                ),
                False,
                f"{bvid} (P{page}) {label}：{exc}",
            )

        downloaded_path = _extract_downloaded_path(info)
        if audio_only:
            if enqueue_audio_job is not None and downloaded_path is not None:
                plan_item = DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason="纯音频下载完成",
                )
                try:
                    enqueued = enqueue_audio_job(bvid, page, downloaded_path, detail, plan_item)
                except Exception as exc:
                    downloaded_path.unlink(missing_ok=True)
                    self.db.update_audio_status(bvid, page, "failed")
                    _emit(
                        on_progress,
                        "audio",
                        f"音频处理失败 {bvid} (P{page})：{exc}",
                        level="error",
                    )
                    return (
                        DownloadPlanItem(
                            bvid=bvid,
                            page=page,
                            title=display_title,
                            uploader=uploader,
                            action="download",
                            reason=f"音频处理失败：{exc}",
                        ),
                        False,
                        f"{bvid} (P{page}) {label}：{exc}",
                    )
                if enqueued:
                    return plan_item, False, DEFERRED_SUMMARY_ERR
                return plan_item, True, None
            if self.post_audio_hook and downloaded_path is not None:
                try:
                    self.post_audio_hook(bvid, page, downloaded_path, detail, on_progress)
                except Exception as exc:
                    downloaded_path.unlink(missing_ok=True)
                    self.db.update_audio_status(bvid, page, "failed")
                    _emit(
                        on_progress,
                        "audio",
                        f"音频处理失败 {bvid} (P{page})：{exc}",
                        level="error",
                    )
                    return (
                        DownloadPlanItem(
                            bvid=bvid,
                            page=page,
                            title=display_title,
                            uploader=uploader,
                            action="download",
                            reason=f"音频处理失败：{exc}",
                        ),
                        False,
                        f"{bvid} (P{page}) {label}：{exc}",
                    )
            elif downloaded_path is not None:
                final_path = page_dir / f"{safe_stem}{downloaded_path.suffix}"
                if downloaded_path != final_path:
                    downloaded_path.replace(final_path)
                    downloaded_path = final_path
                rel = self.config.to_rel_path(downloaded_path)
                self.db.update_audio_status(
                    bvid, page, "downloaded", rel, downloaded_path.suffix.lstrip(".")
                )
            updated = self.db.get_item(bvid, page)
            return (
                DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason="纯音频下载完成",
                    target_rel_path=updated.audio_rel_path if updated else None,
                ),
                True,
                None,
            )

        rel_path: str | None = None
        if downloaded_path is not None and downloaded_path.exists():
            rel_path = self.config.to_rel_path(downloaded_path)
        self.db.update_video_status(bvid, page, "downloaded", rel_path)
        _emit(on_progress, "download", f"下载完成：{display_title}", level="success")

        if write_danmaku and self.post_danmaku_hook:
            try:
                self.post_danmaku_hook(bvid, page, on_progress)
            except Exception as exc:
                if extra_errors is not None:
                    extra_errors.append(f"{bvid} (P{page}) {label} [联动弹幕]：{exc}")
                _emit(
                    on_progress,
                    "danmaku",
                    f"弹幕抓取失败 {bvid} (P{page})：{exc}",
                    level="warning",
                )
        if extract_audio and self.post_audio_hook:
            try:
                self.post_audio_hook(bvid, page, None, detail, on_progress)
            except Exception as exc:
                self.db.update_audio_status(bvid, page, "failed")
                if extra_errors is not None:
                    extra_errors.append(f"{bvid} (P{page}) {label} [联动抽音频]：{exc}")
                _emit(
                    on_progress,
                    "audio",
                    f"音频提取失败 {bvid} (P{page})：{exc}",
                    level="error",
                )

        return (
            DownloadPlanItem(
                bvid=bvid,
                page=page,
                title=display_title,
                uploader=uploader,
                action="download",
                reason="视频下载完成",
                target_rel_path=rel_path,
            ),
            True,
            None,
        )

    def _run_single_page_safe(
        self,
        *,
        bvid: str,
        page: int,
        title: str,
        part_title: str,
        uploader: str,
        out_dir: Path,
        detail: VideoDetail | None,
        audio_only: bool,
        max_height: int | None,
        dry_run: bool,
        write_danmaku: bool,
        extract_audio: bool,
        on_progress: ProgressCallback | None,
        total_pages: int = 1,
        duplicate_part_stems: set[str] | None = None,
        extra_errors: list[str] | None = None,
        enqueue_audio_job: EnqueueAudioJob | None = None,
    ) -> tuple[DownloadPlanItem, bool, str | None]:
        """兜底包裹单分 P 处理，确保任何未预期异常都只记录并跳过，不中断整批任务。"""
        try:
            return self._download_single_page(
                bvid=bvid,
                page=page,
                title=title,
                part_title=part_title,
                uploader=uploader,
                out_dir=out_dir,
                detail=detail,
                audio_only=audio_only,
                max_height=max_height,
                dry_run=dry_run,
                write_danmaku=write_danmaku,
                extract_audio=extract_audio,
                on_progress=on_progress,
                total_pages=total_pages,
                duplicate_part_stems=duplicate_part_stems,
                extra_errors=extra_errors,
                enqueue_audio_job=enqueue_audio_job,
            )
        except Exception as exc:
            label = part_title or title or bvid
            display_title = (
                f"{title} - P{page} {part_title}".strip()
                if part_title and page > 1
                else (title or bvid)
            )
            if not dry_run:
                try:
                    if audio_only:
                        self.db.update_audio_status(bvid, page, "failed")
                    else:
                        self.db.update_video_status(bvid, page, "failed")
                except Exception:
                    pass
            _emit(
                on_progress,
                "download",
                f"处理异常跳过 {bvid} (P{page}) {label}：{exc}",
                level="error",
            )
            return (
                DownloadPlanItem(
                    bvid=bvid,
                    page=page,
                    title=display_title,
                    uploader=uploader,
                    action="download",
                    reason=f"失败：{exc}",
                ),
                False,
                f"{bvid} (P{page}) {label}：{exc}",
            )

    def sync_favorite(
        self,
        fav_name_or_id: str,
        *,
        dry_run: bool = False,
        audio_only: bool = False,
        max_height: int | None = None,
        write_danmaku: bool | None = None,
        extract_audio: bool | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> DownloadSummary:
        """增量同步指定收藏夹。"""
        folder = self.resolve_favorite(fav_name_or_id)
        medias = self.api.get_favorite_medias(folder.media_id)
        _emit(
            on_progress,
            "sync",
            f"收藏夹「{folder.title}」共 {len(medias)} 个条目",
            total=len(medias),
        )

        do_dm = self.config.download.write_danmaku if write_danmaku is None else write_danmaku
        do_audio = (
            self.config.download.extract_audio_after_video
            if extract_audio is None
            else extract_audio
        )
        base_dir = self.config.audio_path if audio_only else self.config.video_path
        out_dir = base_dir / sanitize_filename(folder.title, max_len=80)

        summary = DownloadSummary(dry_run=dry_run)
        use_pipeline = (
            audio_only
            and not dry_run
            and self.audio_pipeline is not None
            and self.config.audio.transcode_workers > 1
        )
        pipeline = (
            _AudioTranscodePipeline(
                db=self.db,
                audio_pipeline=self.audio_pipeline,
                workers=self.config.audio.transcode_workers,
                summary=summary,
                on_progress=on_progress,
            )
            if use_pipeline
            else None
        )
        if pipeline is not None:
            pipeline.__enter__()
        try:
            for idx, media in enumerate(medias, start=1):
                bvid = str(media.get("bvid") or "")
                if not bvid:
                    continue
                title = str(media.get("title") or "")
                uploader = str((media.get("upper") or {}).get("name") or "")
                page_count = int(media.get("page") or 1)
                cover_url = str(media.get("cover") or "")
                duration = int(media.get("duration") or 0)

                _emit(
                    on_progress,
                    "sync",
                    f"正在处理第 {idx} 个，共 {len(medias)} 个：{bvid} {title}",
                    current=idx,
                    total=len(medias),
                )

                if "已失效视频" in title:
                    existing = self.db.get_item(bvid, 1)
                    keep_local = bool(existing and existing.video_rel_path)
                    if keep_local:
                        self.db.update_note(bvid, 1, "收藏夹显示已失效视频（保留本地记录）")
                    else:
                        self.db.upsert_metadata(
                            bvid=bvid,
                            page=1,
                            title=title,
                            uploader=uploader,
                            source_fav_id=folder.media_id,
                            source_fav_name=folder.title,
                        )
                        self.db.update_video_status(
                            bvid, 1, "invalid", note="收藏夹显示已失效视频"
                        )
                    summary.items.append(
                        DownloadPlanItem(
                            bvid=bvid,
                            page=1,
                            title=(
                                existing.title
                                if keep_local and existing and existing.title
                                else title
                            ),
                            uploader=(
                                existing.uploader
                                if keep_local and existing and existing.uploader
                                else uploader
                            ),
                            action="skip_invalid",
                            reason="已失效视频",
                        )
                    )
                    summary.invalid += 1
                    summary.skipped += 1
                    continue

                detail: VideoDetail | None = None
                if page_count > 1:
                    try:
                        detail = self.api.get_video_detail(bvid)
                    except Exception as exc:
                        detail = None
                        _emit(
                            on_progress,
                            "sync",
                            f"获取分 P 详情失败，降级单条继续 {bvid}：{exc}",
                            level="warning",
                        )

                if detail and detail.pages:
                    total_pages = len(detail.pages)
                    dup_stems = find_duplicate_part_stems(detail.pages)
                    for p_idx, pinfo in enumerate(detail.pages, start=1):
                        _emit(
                            on_progress,
                            "sync",
                            f"正在处理第 {idx}/{len(medias)} 个视频的分 P"
                            f"（第 {p_idx} 个，共 {total_pages} 个）："
                            f"{pinfo.part_title or f'P{pinfo.page}'}",
                            current=p_idx,
                            total=total_pages,
                        )
                        self.db.upsert_metadata(
                            bvid=bvid,
                            page=pinfo.page,
                            cid=pinfo.cid,
                            title=detail.title or title,
                            part_title=pinfo.part_title,
                            uploader=detail.uploader or uploader,
                            duration_sec=pinfo.duration_sec or duration,
                            cover_url=detail.cover_url or cover_url,
                            source_fav_id=folder.media_id,
                            source_fav_name=folder.title,
                        )
                        item, ok, err = self._run_single_page_safe(
                            bvid=bvid,
                            page=pinfo.page,
                            title=detail.title or title,
                            part_title=pinfo.part_title,
                            uploader=detail.uploader or uploader,
                            out_dir=out_dir,
                            detail=detail,
                            audio_only=audio_only,
                            max_height=max_height,
                            dry_run=dry_run,
                            write_danmaku=do_dm,
                            extract_audio=do_audio,
                            on_progress=on_progress,
                            total_pages=total_pages,
                            duplicate_part_stems=dup_stems,
                            extra_errors=summary.errors,
                            enqueue_audio_job=pipeline.enqueue if pipeline else None,
                        )
                        if err != DEFERRED_SUMMARY_ERR:
                            self._record_summary(summary, item, ok, err)
                        if pipeline is not None:
                            pipeline.drain()
                else:
                    self.db.upsert_metadata(
                        bvid=bvid,
                        page=1,
                        title=title,
                        uploader=uploader,
                        duration_sec=duration or None,
                        cover_url=cover_url,
                        source_fav_id=folder.media_id,
                        source_fav_name=folder.title,
                    )
                    item, ok, err = self._run_single_page_safe(
                        bvid=bvid,
                        page=1,
                        title=title,
                        part_title="",
                        uploader=uploader,
                        out_dir=out_dir,
                        detail=detail,
                        audio_only=audio_only,
                        max_height=max_height,
                        dry_run=dry_run,
                        write_danmaku=do_dm,
                        extract_audio=do_audio,
                        on_progress=on_progress,
                        total_pages=page_count,
                        extra_errors=summary.errors,
                        enqueue_audio_job=pipeline.enqueue if pipeline else None,
                    )
                    if err != DEFERRED_SUMMARY_ERR:
                        self._record_summary(summary, item, ok, err)
                    if pipeline is not None:
                        pipeline.drain()
        finally:
            if pipeline is not None:
                pipeline.__exit__(None, None, None)

        return summary

    def download_target(
        self,
        target: str,
        *,
        pages_spec: str = "",
        dry_run: bool = False,
        audio_only: bool = False,
        max_height: int | None = None,
        write_danmaku: bool | None = None,
        extract_audio: bool | None = None,
        out_subdir: str = "",
        on_progress: ProgressCallback | None = None,
    ) -> DownloadSummary:
        """下载单个视频、指定分 P 范围或合集。"""
        bvid = extract_bvid(target)
        if not bvid:
            raise BiliError(f"无法从目标中识别 BVID：{target}")

        do_dm = self.config.download.write_danmaku if write_danmaku is None else write_danmaku
        do_audio = (
            self.config.download.extract_audio_after_video
            if extract_audio is None
            else extract_audio
        )

        detail = self.api.get_video_detail(bvid)
        total_pages = len(detail.pages) if detail.pages else 1
        selected_pages = parse_page_spec(pages_spec, total_pages)

        base_dir = self.config.audio_path if audio_only else self.config.video_path
        out_dir = base_dir / sanitize_filename(out_subdir, max_len=80) if out_subdir else base_dir
        summary = DownloadSummary(dry_run=dry_run)

        dup_stems = find_duplicate_part_stems(detail.pages) if detail.pages else None
        page_map = {p.page: p for p in detail.pages}
        selected_count = len(selected_pages)
        _emit(
            on_progress,
            "download",
            f"准备处理「{detail.title}」（共 {selected_count} 个分 P）",
            total=selected_count,
        )
        use_pipeline = (
            audio_only
            and not dry_run
            and self.audio_pipeline is not None
            and self.config.audio.transcode_workers > 1
        )
        pipeline = (
            _AudioTranscodePipeline(
                db=self.db,
                audio_pipeline=self.audio_pipeline,
                workers=self.config.audio.transcode_workers,
                summary=summary,
                on_progress=on_progress,
            )
            if use_pipeline
            else None
        )
        if pipeline is not None:
            pipeline.__enter__()
        try:
            for idx, page_num in enumerate(selected_pages, start=1):
                pinfo = page_map.get(page_num)
                part_title = pinfo.part_title if pinfo else ""
                _emit(
                    on_progress,
                    "download",
                    f"正在处理第 {idx} 个，共 {selected_count} 个："
                    f"{part_title or detail.title} (P{page_num})",
                    current=idx,
                    total=selected_count,
                )
                self.db.upsert_metadata(
                    bvid=detail.bvid,
                    page=page_num,
                    cid=pinfo.cid if pinfo else None,
                    title=detail.title,
                    part_title=part_title,
                    uploader=detail.uploader,
                    duration_sec=(pinfo.duration_sec if pinfo else detail.duration_sec) or None,
                    cover_url=detail.cover_url,
                )
                item, ok, err = self._run_single_page_safe(
                    bvid=detail.bvid,
                    page=page_num,
                    title=detail.title,
                    part_title=part_title,
                    uploader=detail.uploader,
                    out_dir=out_dir,
                    detail=detail,
                    audio_only=audio_only,
                    max_height=max_height,
                    dry_run=dry_run,
                    write_danmaku=do_dm,
                    extract_audio=do_audio,
                    on_progress=on_progress,
                    total_pages=total_pages,
                    duplicate_part_stems=dup_stems,
                    extra_errors=summary.errors,
                    enqueue_audio_job=pipeline.enqueue if pipeline else None,
                )
                if err != DEFERRED_SUMMARY_ERR:
                    self._record_summary(summary, item, ok, err)
                if pipeline is not None:
                    pipeline.drain()
        finally:
            if pipeline is not None:
                pipeline.__exit__(None, None, None)

        return summary

    @staticmethod
    def _record_summary(
        summary: DownloadSummary,
        item: DownloadPlanItem,
        ok: bool,
        err: str | None,
    ) -> None:
        summary.items.append(item)
        if err:
            summary.failed += 1
            summary.errors.append(err)
        elif ok:
            summary.downloaded += 1
        elif item.action == "skip_invalid":
            summary.invalid += 1
            summary.skipped += 1
        elif item.action != "download":
            summary.skipped += 1
