"""核心数据模型、异常定义与进度回调协议。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

VideoStatus = Literal[
    "none",
    "downloaded",
    "claimed",
    "legacy_imported",
    "invalid",
    "ignored",
    "failed",
]

AudioStatus = Literal[
    "none",
    "extracted",
    "downloaded",
    "claimed",
    "failed",
]


class BiliError(Exception):
    """项目基础异常。"""


class ConfigError(BiliError):
    """配置加载或校验错误。"""


class AuthRequiredError(BiliError):
    """需要登录或登录态已失效。"""


class PermissionDeniedError(BiliError):
    """账号权限不足（如缺少大会员或历史弹幕受限）。"""


class ApiError(BiliError):
    """B 站 API 返回错误或网络请求失败。"""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class ExternalToolError(BiliError):
    """外部工具（如 ffmpeg）缺失或执行失败。"""


@dataclass(slots=True)
class ProgressEvent:
    """统一的进度上报事件，供 CLI 与 TUI 共同消费。"""

    stage: str
    message: str
    current: int | None = None
    total: int | None = None
    level: Literal["info", "warning", "error", "success"] = "info"
    extra: dict[str, Any] = field(default_factory=dict)


ProgressCallback = Callable[[ProgressEvent], None]


@dataclass(slots=True)
class Credentials:
    """持久化登录凭证。"""

    cookies: dict[str, str]
    refresh_token: str = ""
    dede_user_id: str = ""
    updated_at: str = ""
    source: str = "qr"

    @property
    def sessdata(self) -> str:
        return self.cookies.get("SESSDATA", "")

    @property
    def bili_jct(self) -> str:
        return self.cookies.get("bili_jct", "")


@dataclass(slots=True)
class AuthStatus:
    """当前账号认证状态。"""

    logged_in: bool
    mode: str
    message: str = ""
    mid: str = ""
    username: str = ""
    vip_type: int = 0
    vip_label: str = ""
    need_refresh: bool = False


@dataclass(slots=True)
class FavoriteFolder:
    """B 站收藏夹信息。"""

    media_id: str
    title: str
    media_count: int
    attr: int = 0


@dataclass(slots=True)
class VideoPageInfo:
    """视频分 P 信息。"""

    page: int
    cid: int
    part_title: str
    duration_sec: int = 0


@dataclass(slots=True)
class VideoDetail:
    """视频元数据详情。"""

    bvid: str
    title: str
    uploader: str
    duration_sec: int = 0
    cover_url: str = ""
    aid: int | None = None
    pages: list[VideoPageInfo] = field(default_factory=list)


@dataclass(slots=True)
class MediaItem:
    """SQLite `media_items` 表记录。"""

    bvid: str
    page: int = 1
    cid: int | None = None
    title: str = ""
    part_title: str = ""
    uploader: str = ""
    duration_sec: int | None = None
    cover_url: str = ""
    source_fav_id: str = ""
    source_fav_name: str = ""

    video_status: str = "none"
    video_rel_path: str | None = None
    video_downloaded_at: str | None = None

    audio_status: str = "none"
    audio_rel_path: str | None = None
    audio_format: str | None = None
    audio_processed_at: str | None = None

    ass_rel_path: str | None = None
    ass_mode: str | None = None
    ass_updated_at: str | None = None

    note: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class DanmakuEvent:
    """单条弹幕事件。"""

    dmid: int
    progress_ms: int
    mode: int
    font_size: int
    color: int
    ctime: int
    content: str


@dataclass(slots=True)
class DownloadPlanItem:
    """单条下载计划（用于 --dry-run 与结果汇总）。"""

    bvid: str
    page: int
    title: str
    uploader: str = ""
    action: Literal["download", "skip_done", "skip_invalid", "skip_ignored", "skip_exists"] = (
        "download"
    )
    reason: str = ""
    target_rel_path: str | None = None


@dataclass(slots=True)
class DownloadSummary:
    """一次下载/同步任务的统计摘要。"""

    items: list[DownloadPlanItem] = field(default_factory=list)
    downloaded: int = 0
    skipped: int = 0
    invalid: int = 0
    failed: int = 0
    dry_run: bool = False
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ClaimEntry:
    """存量对账认领单条预览项。"""

    bvid: str
    page: int
    title: str
    uploader: str
    rel_path: str | None
    match_type: Literal["exact", "prefix", "unmatched", "already_recorded"]
    media_type: Literal["video", "audio"] = "video"
    cid: int | None = None
    fav_id: str = ""
    fav_name: str = ""


@dataclass(slots=True)
class ClaimPlan:
    """存量对账认领完整计划。"""

    fav_id: str
    fav_name: str
    media_type: Literal["video", "audio"]
    entries: list[ClaimEntry] = field(default_factory=list)


@dataclass(slots=True)
class RenameEntry:
    """音频文件名规整单条预览项。"""

    old_rel_path: str
    new_rel_path: str
    status: Literal["ok", "conflict", "unchanged"]
    reason: str = ""
    bvid: str | None = None
    page: int | None = None


@dataclass(slots=True)
class RenamePlan:
    """音频文件名规整完整计划。"""

    entries: list[RenameEntry] = field(default_factory=list)


@dataclass(slots=True)
class RelinkEntry:
    """断链路径重连单条预览项。"""

    bvid: str
    page: int
    media_type: Literal["video", "audio", "ass"]
    old_rel_path: str
    new_rel_path: str | None
    status: Literal["matched", "ambiguous", "missing"]
    reason: str = ""


@dataclass(slots=True)
class RelinkPlan:
    """断链路径重连完整计划。"""

    entries: list[RelinkEntry] = field(default_factory=list)


@dataclass(slots=True)
class AudioTaskResult:
    """音频批量提取/转码结果统计。"""

    processed: int = 0
    skipped: int = 0
    failed: int = 0
    outputs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DanmakuResult:
    """弹幕抓取与 ASS 渲染结果。"""

    bvid: str
    page: int
    cid: int
    mode: Literal["current", "history"]
    event_count: int
    ass_rel_path: str | None = None
    fetched_dates: list[str] = field(default_factory=list)
    skipped_dates: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TagEntry:
    """音频标签识别单条预览项。"""

    rel_path: str
    current_title: str = ""
    current_artist: str = ""
    new_title: str = ""
    new_artist: str = ""
    bvid: str = ""
    status: Literal["matched", "unchanged", "unmatched"] = "unmatched"
    source: str = ""
    reason: str = ""


@dataclass(slots=True)
class TagPlan:
    """音频标签识别完整计划。"""

    entries: list[TagEntry] = field(default_factory=list)
    scanned: int = 0
    offline: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TagApplyResult:
    """音频标签批量写入结果统计。"""

    updated: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
