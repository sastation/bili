"""TOML 配置加载、校验、默认路径解析与相对路径安全转换。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bili.models import ConfigError

DEFAULT_CONFIG_SUBPATH = Path("bili") / "config.toml"
DEFAULT_CREDENTIALS_SUBPATH = Path("bili") / "credentials.json"
DEFAULT_COOKIES_SUBPATH = Path("bili") / "cookies.txt"


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "bili"


def resolve_config_path(explicit: str | Path | None = None) -> Path:
    """按优先级解析配置文件路径：显式参数 > 环境变量 BILI_CONFIG > 默认 XDG 路径。"""
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("BILI_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return default_config_dir() / "config.toml"


@dataclass(slots=True)
class StorageConfig:
    root: Path = Path("./data")
    db_name: str = "bili.db"
    video_dir: str = "video"
    audio_dir: str = "audio"


@dataclass(slots=True)
class AuthConfig:
    mode: str = "qr"  # qr | browser | cookie_file
    browser: str = "firefox"
    cookie_file: str = ""
    credentials_file: str = ""
    auto_refresh: bool = True


@dataclass(slots=True)
class VideoDownloadConfig:
    max_height: int = 720
    max_fps: int = 60
    max_bitrate_kbps: int = 0
    codec_preference: tuple[str, ...] = ("hevc", "avc", "av1")
    prefer_higher_bitrate: bool = True
    container: str = "mp4"
    format_override: str = ""


@dataclass(slots=True)
class DownloadConfig:
    rate_limit_kbps: int = 0
    retries: int = 3
    concurrent_fragments: int = 4
    skip_existing_filename: bool = True
    multipart_subdir_above: int = 2
    write_danmaku: bool = False
    extract_audio_after_video: bool = False
    video: VideoDownloadConfig = field(default_factory=VideoDownloadConfig)


@dataclass(slots=True)
class RenameConfig:
    rules: tuple[str, ...] = ("book_title", "brackets")
    custom_regex: str = ""


@dataclass(slots=True)
class AudioConfig:
    output_format: str = "mp3"  # mp3 | m4a
    mp3_quality: str = "vbr2"
    transcode_workers: int = 2
    loudnorm_enabled: bool = True
    loudnorm_i: float = -14.0
    loudnorm_tp: float = -1.5
    loudnorm_lra: float = 11.0
    embed_cover: bool = True
    embed_metadata: bool = True
    rename: RenameConfig = field(default_factory=RenameConfig)


@dataclass(slots=True)
class AssConfig:
    width: int = 1920
    height: int = 1080
    font_name: str = "Noto Sans CJK SC"
    font_size: int = 48
    alpha: float = 0.8
    scroll_duration: float = 10.0
    static_duration: float = 5.0
    display_area: float = 0.85


@dataclass(slots=True)
class DanmakuConfig:
    history_rate_limit_sec: float = 1.5
    history_chunk_months: int = 1
    ass: AssConfig = field(default_factory=AssConfig)


@dataclass(slots=True)
class NetworkConfig:
    timeout_sec: float = 20.0
    min_interval_sec: float = 0.5
    max_retries: int = 3


@dataclass(slots=True)
class TuiConfig:
    theme: str = ""


@dataclass(slots=True)
class AppConfig:
    storage: StorageConfig = field(default_factory=StorageConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    download: DownloadConfig = field(default_factory=DownloadConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    danmaku: DanmakuConfig = field(default_factory=DanmakuConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    tui: TuiConfig = field(default_factory=TuiConfig)
    config_path: Path | None = None

    @property
    def storage_root(self) -> Path:
        return self.storage.root.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.storage_root / self.storage.db_name

    @property
    def video_path(self) -> Path:
        return self.storage_root / self.storage.video_dir

    @property
    def audio_path(self) -> Path:
        return self.storage_root / self.storage.audio_dir

    @property
    def credentials_path(self) -> Path:
        if self.auth.credentials_file:
            return Path(self.auth.credentials_file).expanduser()
        return default_config_dir() / "credentials.json"

    @property
    def derived_cookies_path(self) -> Path:
        return self.credentials_path.parent / "cookies.txt"

    @property
    def tui_state_path(self) -> Path:
        return self.credentials_path.parent / "tui_state.json"

    def ensure_storage_dirs(self) -> None:
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.video_path.mkdir(parents=True, exist_ok=True)
        self.audio_path.mkdir(parents=True, exist_ok=True)

    def resolve_rel_path(self, rel_path: str | Path) -> Path:
        """将库内 POSIX 相对路径解析为当前 storage.root 下的绝对路径，防止路径穿越。"""
        p = Path(rel_path)
        if p.is_absolute():
            raise ConfigError(f"拒绝解析绝对路径为存储相对路径：{rel_path}")
        resolved = (self.storage_root / p).resolve()
        try:
            resolved.relative_to(self.storage_root)
        except ValueError as exc:
            raise ConfigError(f"路径越出 storage.root：{rel_path}") from exc
        return resolved

    def to_rel_path(self, abs_or_rel: str | Path) -> str:
        """将路径转换为相对于 storage.root 的 POSIX 相对路径。"""
        p = Path(abs_or_rel).expanduser()
        resolved = (self.storage_root / p).resolve() if not p.is_absolute() else p.resolve()
        try:
            rel = resolved.relative_to(self.storage_root)
        except ValueError as exc:
            raise ConfigError(
                f"路径不在 storage.root ({self.storage_root}) 下：{resolved}"
            ) from exc
        return rel.as_posix()


def _section(data: dict[str, Any], *keys: str) -> dict[str, Any]:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key, {})
    return cur if isinstance(cur, dict) else {}


def _validate_config(cfg: AppConfig) -> AppConfig:
    if cfg.auth.mode not in {"qr", "browser", "cookie_file"}:
        raise ConfigError(f"不支持的 auth.mode: {cfg.auth.mode}（可选 qr / browser / cookie_file）")
    if cfg.download.video.container not in {"mp4", "mkv"}:
        raise ConfigError(f"不支持的 download.video.container: {cfg.download.video.container}")
    if cfg.download.video.max_height <= 0:
        raise ConfigError("download.video.max_height 必须为正整数")
    if cfg.download.multipart_subdir_above < 1:
        raise ConfigError("download.multipart_subdir_above 必须为大于等于 1 的整数")
    valid_codecs = {"hevc", "avc", "av1"}
    for codec in cfg.download.video.codec_preference:
        if codec not in valid_codecs:
            raise ConfigError(f"不支持的视频编码偏好：{codec}（可选 hevc / avc / av1）")
    if cfg.audio.output_format not in {"mp3", "m4a"}:
        raise ConfigError(f"不支持的 audio.output_format: {cfg.audio.output_format}")
    if cfg.audio.transcode_workers < 1:
        raise ConfigError("audio.transcode_workers 必须大于等于 1")
    if not (0.0 <= cfg.danmaku.ass.alpha <= 1.0):
        raise ConfigError("danmaku.ass.alpha 必须在 0.0 到 1.0 之间")
    if not (0.1 <= cfg.danmaku.ass.display_area <= 1.0):
        raise ConfigError("danmaku.ass.display_area 必须在 0.1 到 1.0 之间")
    return cfg


def load_config(explicit_path: str | Path | None = None) -> AppConfig:
    """加载并校验配置；配置文件不存在时返回默认配置对象。"""
    cfg_path = resolve_config_path(explicit_path)
    if explicit_path is not None and not cfg_path.exists():
        raise ConfigError(f"指定的配置文件不存在：{cfg_path}")

    if not cfg_path.exists():
        return AppConfig(config_path=cfg_path)

    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"读取配置文件失败 ({cfg_path})：{exc}") from exc

    storage_raw = _section(raw, "storage")
    auth_raw = _section(raw, "auth")
    dl_raw = _section(raw, "download")
    video_raw = _section(raw, "download", "video")
    audio_raw = _section(raw, "audio")
    rename_raw = _section(raw, "audio", "rename")
    dm_raw = _section(raw, "danmaku")
    ass_raw = _section(raw, "danmaku", "ass")
    net_raw = _section(raw, "network")
    tui_raw = _section(raw, "tui")

    d = AppConfig()
    storage = StorageConfig(
        root=Path(str(storage_raw.get("root", d.storage.root))),
        db_name=str(storage_raw.get("db_name", d.storage.db_name)),
        video_dir=str(storage_raw.get("video_dir", d.storage.video_dir)),
        audio_dir=str(storage_raw.get("audio_dir", d.storage.audio_dir)),
    )
    auth = AuthConfig(
        mode=str(auth_raw.get("mode", d.auth.mode)).lower(),
        browser=str(auth_raw.get("browser", d.auth.browser)),
        cookie_file=str(auth_raw.get("cookie_file", "")),
        credentials_file=str(auth_raw.get("credentials_file", "")),
        auto_refresh=bool(auth_raw.get("auto_refresh", d.auth.auto_refresh)),
    )
    codec_raw = video_raw.get("codec_preference", list(d.download.video.codec_preference))
    video = VideoDownloadConfig(
        max_height=int(video_raw.get("max_height", d.download.video.max_height)),
        max_fps=int(video_raw.get("max_fps", d.download.video.max_fps)),
        max_bitrate_kbps=int(
            video_raw.get("max_bitrate_kbps", d.download.video.max_bitrate_kbps)
        ),
        codec_preference=tuple(str(c).lower() for c in codec_raw),
        prefer_higher_bitrate=bool(
            video_raw.get("prefer_higher_bitrate", d.download.video.prefer_higher_bitrate)
        ),
        container=str(video_raw.get("container", d.download.video.container)).lower(),
        format_override=str(video_raw.get("format_override", "")),
    )
    download = DownloadConfig(
        rate_limit_kbps=int(dl_raw.get("rate_limit_kbps", d.download.rate_limit_kbps)),
        retries=int(dl_raw.get("retries", d.download.retries)),
        concurrent_fragments=int(
            dl_raw.get("concurrent_fragments", d.download.concurrent_fragments)
        ),
        skip_existing_filename=bool(
            dl_raw.get("skip_existing_filename", d.download.skip_existing_filename)
        ),
        multipart_subdir_above=int(
            dl_raw.get("multipart_subdir_above", d.download.multipart_subdir_above)
        ),
        write_danmaku=bool(dl_raw.get("write_danmaku", d.download.write_danmaku)),
        extract_audio_after_video=bool(
            dl_raw.get("extract_audio_after_video", d.download.extract_audio_after_video)
        ),
        video=video,
    )
    rules_raw = rename_raw.get("rules", list(d.audio.rename.rules))
    rename = RenameConfig(
        rules=tuple(str(r) for r in rules_raw),
        custom_regex=str(rename_raw.get("custom_regex", "")),
    )
    audio = AudioConfig(
        output_format=str(audio_raw.get("output_format", d.audio.output_format)).lower(),
        mp3_quality=str(audio_raw.get("mp3_quality", d.audio.mp3_quality)).lower(),
        transcode_workers=int(audio_raw.get("transcode_workers", d.audio.transcode_workers)),
        loudnorm_enabled=bool(audio_raw.get("loudnorm_enabled", d.audio.loudnorm_enabled)),
        loudnorm_i=float(audio_raw.get("loudnorm_i", d.audio.loudnorm_i)),
        loudnorm_tp=float(audio_raw.get("loudnorm_tp", d.audio.loudnorm_tp)),
        loudnorm_lra=float(audio_raw.get("loudnorm_lra", d.audio.loudnorm_lra)),
        embed_cover=bool(audio_raw.get("embed_cover", d.audio.embed_cover)),
        embed_metadata=bool(audio_raw.get("embed_metadata", d.audio.embed_metadata)),
        rename=rename,
    )
    ass = AssConfig(
        width=int(ass_raw.get("width", d.danmaku.ass.width)),
        height=int(ass_raw.get("height", d.danmaku.ass.height)),
        font_name=str(ass_raw.get("font_name", d.danmaku.ass.font_name)),
        font_size=int(ass_raw.get("font_size", d.danmaku.ass.font_size)),
        alpha=float(ass_raw.get("alpha", d.danmaku.ass.alpha)),
        scroll_duration=float(ass_raw.get("scroll_duration", d.danmaku.ass.scroll_duration)),
        static_duration=float(ass_raw.get("static_duration", d.danmaku.ass.static_duration)),
        display_area=float(ass_raw.get("display_area", d.danmaku.ass.display_area)),
    )
    danmaku = DanmakuConfig(
        history_rate_limit_sec=float(
            dm_raw.get("history_rate_limit_sec", d.danmaku.history_rate_limit_sec)
        ),
        history_chunk_months=int(
            dm_raw.get("history_chunk_months", d.danmaku.history_chunk_months)
        ),
        ass=ass,
    )
    network = NetworkConfig(
        timeout_sec=float(net_raw.get("timeout_sec", d.network.timeout_sec)),
        min_interval_sec=float(net_raw.get("min_interval_sec", d.network.min_interval_sec)),
        max_retries=int(net_raw.get("max_retries", d.network.max_retries)),
    )
    tui = TuiConfig(
        theme=str(tui_raw.get("theme", d.tui.theme)).strip(),
    )

    return _validate_config(
        AppConfig(
            storage=storage,
            auth=auth,
            download=download,
            audio=audio,
            danmaku=danmaku,
            network=network,
            tui=tui,
            config_path=cfg_path,
        )
    )


EXAMPLE_CONFIG_TEMPLATE = """\
# Bilibili 视频内容下载与管理工具 — 配置文件

[storage]
root = "{storage_root}"              # 存储根目录，兼容外部挂载盘
db_name = "bili.db"                  # 单文件 SQLite 文件名（位于 storage.root 下）
video_dir = "video"                  # 视频子目录（相对 storage.root）
audio_dir = "audio"                  # 音频子目录（相对 storage.root）

[auth]
mode = "qr"                          # 认证方式：qr（推荐）| browser | cookie_file
browser = "firefox"                  # mode=browser 时读取的浏览器名
cookie_file = ""                     # mode=cookie_file 时手工指定的 Netscape cookie.txt
credentials_file = ""                # 留空默认 ~/.config/bili/credentials.json（权限 0600）
auto_refresh = true                  # 任务前自动检查并尝试续期登录态

[download]
rate_limit_kbps = 0                  # 下载限速（KB/s），0 表示不限速
retries = 3                          # 下载失败重试次数
concurrent_fragments = 4             # 分片并发数
skip_existing_filename = true        # 目标同名文件存在时跳过并告警
multipart_subdir_above = 2           # 总分 P 数大于此值时建「视频名/分P名」子目录（默认 2）
write_danmaku = false                # 下载视频时是否默认联动拉取当前弹幕并直出 ASS
extract_audio_after_video = false    # 下载视频后是否默认联动提取音频

[download.video]
max_height = 720                     # 默认最高清晰度上限（支持 --max-height 单次覆盖）
max_fps = 60                         # 最高帧率上限
max_bitrate_kbps = 0                 # 视频码率上限（kbps），0 表示不限
codec_preference = ["hevc", "avc", "av1"]  # 编码优先级（电脑播放首选 HEVC）
prefer_higher_bitrate = true         # 同档位同编码下是否优先高码率
container = "mp4"                    # 输出封装容器：mp4 | mkv
format_override = ""                 # 可选高级字段：非空时直接使用 yt-dlp 格式表达式

[audio]
output_format = "mp3"                # mp3 | m4a（开启 loudnorm_enabled 时两者均做快速响度均衡）
mp3_quality = "vbr2"                 # MP3 音质：vbr0~vbr9 或 "192k"（带快速级别 7）
transcode_workers = 2                # 本地并发 ffmpeg 转码数（1=串行，R4S 可设 2~4）
loudnorm_enabled = true              # 开启时 mp3 与 m4a 均启用快速响度均衡；关闭时 m4a 无损直拷
loudnorm_i = -14.0                   # 目标综合响度（LUFS）
loudnorm_tp = -1.5                   # 真峰值上限（dBTP）
loudnorm_lra = 11.0                  # 兼容保留字段（快速模式下不依赖 LRA）
embed_cover = true                   # 兼容保留字段（当前默认写入精简 ID3v2.3 标签）
embed_metadata = true                # 写入精简 ID3v2.3 标签（歌曲名 + 歌手 + 隐藏 BVID）

[audio.rename]
rules = ["book_title", "brackets"]   # 内置规则顺序：book_title(《》) | brackets(()) | regex
custom_regex = ""                    # 自定义命名捕获组正则，如 "(?P<name>.*)"

[danmaku]
history_rate_limit_sec = 1.5         # 历史弹幕单日请求最小间隔（秒）
history_chunk_months = 1             # 按月索引抓取粒度

[danmaku.ass]
width = 1920                         # 字幕参考分辨率宽
height = 1080                        # 字幕参考分辨率高
font_name = "Noto Sans CJK SC"       # 默认字体（可改为 微软雅黑 等）
font_size = 48                       # 字号
alpha = 0.8                          # 不透明度（0.0~1.0）
scroll_duration = 10.0               # 滚动弹幕停留秒数
static_duration = 5.0                # 顶部/底部固定弹幕停留秒数
display_area = 0.85                  # 允许占用的屏幕高度比例

[network]
timeout_sec = 20.0                   # API 请求超时时间
min_interval_sec = 0.5               # 常规 API 最小请求间隔
max_retries = 3                      # 指数退避最大重试次数

[tui]
theme = ""                           # TUI 默认皮肤（留空则自动记忆上次 Ctrl+P 所选皮肤）
"""


def write_example_config(
    target_path: str | Path,
    *,
    storage_root: str | Path = "./data",
    force: bool = False,
) -> Path:
    """在目标路径写入 config.toml 模板；已存在且非 force 时抛出 ConfigError。"""
    dest = Path(target_path).expanduser()
    if dest.exists() and not force:
        raise ConfigError(f"配置文件已存在：{dest}（如需覆盖请加 --force）")
    dest.parent.mkdir(parents=True, exist_ok=True)
    rendered = EXAMPLE_CONFIG_TEMPLATE.format(storage_root=str(storage_root))
    dest.write_text(rendered, encoding="utf-8")
    return dest
