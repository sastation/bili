# Bilibili 视频内容下载与管理工具 — 架构设计文档

> 本文档对应已定稿的需求规格说明 [`requirements.md`](./requirements.md)，给出新系统的分层架构、数据模型、模块详细设计、CLI/TUI 映射以及分阶段实施与验收计划。

---

## 架构演进记录（后续架构调整与模块增删，原文保留供追溯）

- **2026-12-25**：
  - **模块精简**：彻底删除 `RenameConfig`、`RenameEntry`、`RenamePlan`、`extract_song_name()`、`plan_rename()`、`apply_rename()`、`update_audio_rel_path_by_old()` 及 `bili audio rename` / TUI 重命名控件；旧 `config.toml` 中残留的 `[audio.rename]` 由 TOML 解析层自动忽略。
  - **音频目录反查与镜像提取**：`AudioService._resolve_extract_source_dir()` 将 `audio/<子目录>` 映射至 `video/<子目录>` 并按相对子目录镜像输出；通过 `MediaDatabase.find_by_video_rel_path()` + 磁盘镜像路径两道去重；`Downloader` 遇到 `"已失效视频"` 且库内存在 `video_rel_path` 时改用 `update_note()` 保留原记录。
  - **标签联网与 TUI 交互加固**：`TagService` 联网源重构为 QQ 音乐（`c.y.qq.com`）→ 网易云 POST（带 `appver` Cookie）→ iTunes 三级回退并支持按源 HTTP 403/429/405 熔断去重告警；TUI 面板快捷键改为大写 `A`–`H` 并同步 `#sidebar.index`。
- **2026-12-24**：
  - **音频引擎性能重构**：`audio.py` 用单遍 `ebur128=peak=sample` 测量 + 线性 `volume`（必要时轻度 `alimiter`）替代 192kHz 重采样的 `2-pass loudnorm`，并统一覆盖 `mp3`（`libmp3lame -compression_level 7`）与 `m4a`；`downloader.py` 新增 `_AudioTranscodePipeline` 解耦单路串行下载与 `audio.transcode_workers` 并发转码，所有 SQLite 写入收口主线程。
  - **批处理容错隔离**：纯音频格式选流收紧为 `ba/best[acodec!=none]`，单 P/单文件异常隔离记录并汇总至 `errors` 列表，新增 `scripts/bench_audio_pipeline.py` 全链路耗时诊断脚本。
- **2026-12-23**：
  - **新增标签引擎 `src/bili/tagger.py`**：实现 Vsinger 规则优先 + 流行歌联网查验的预览/写入闭环，精简写入 ID3v2.3（UTF-16）。
  - **索引维护与 TUI 体验增强**：`migration.py` 与 `db.py` 增强 `relink` 缺失侧重置与 `delete_if_empty()` 空壳清理；`tui/app.py` 增加 `ConfirmQuitModal` 与 `tui_state.json` 皮肤持久化。

---

## 1. 设计目标与分层架构

### 1.1 分层架构总览

系统采用清晰的三层解耦架构，**CLI 与 TUI 仅负责交互和展示，不承载任何业务逻辑**：

```text
┌────────────────────────────────────────────────────────────────────┐
│  表现层 (Presentation Layer)                                       │
│  ├── cli.py          Typer + Rich 非交互命令行入口                 │
│  └── tui/            Textual 终端交互菜单（异步调用核心层）         │
├────────────────────────────────────────────────────────────────────┤
│  业务核心层 (Domain / Service Layer)                               │
│  ├── auth.py         终端扫码登录、0600 凭证管理、续期与兜底        │
│  ├── downloader.py   yt-dlp 封装、格式选择/降级、同名保护           │
│  ├── audio.py        双路径音频获取、2-pass loudnorm、标签与重命名  │
│  ├── danmaku.py      Protobuf 解码、历史断点续抓、内存直出 ASS      │
│  └── migration.py    downfav 导入、存量对账认领、忽略标记           │
├────────────────────────────────────────────────────────────────────┤
│  数据与基础设施层 (Infrastructure Layer)                           │
│  ├── config.py       TOML 配置加载、校验、相对/绝对路径解析         │
│  ├── models.py       Dataclass 结构化模型与进度回调协议             │
│  ├── db.py           单文件 SQLite 索引（纯参数化 SQL + 相对路径）  │
│  └── api.py          httpx B 站 HTTP 客户端（限速、超时、重试）     │
└────────────────────────────────────────────────────────────────────┘
```

### 1.2 核心设计原则

1. **CLI 与 TUI 零逻辑重复**：所有业务函数接收类型化参数并返回结构化结果对象（`dataclass`），通过可选回调 `ProgressCallback = Callable[[ProgressEvent], None]` 上报进度；CLI 用 Rich 渲染，TUI 用日志栏与表格渲染。
2. **随盘单文件索引 + 相对路径**：`bili.db` 存放在 `<storage_root>` 根目录，内部所有音视频/字幕路径一律使用 POSIX 相对路径（如 `video/Ai/xxx.mp4`），换机或变更挂载点仅需修改配置。
3. **音视频状态正交独立**：同一 `(bvid, page)` 的视频状态与音频状态各自独立记录，支持“只下音频”、“有视频抽音频”、“先音频后补视频”任意组合互不拦截。
4. **全程安全可控**：所有 SQL 强制参数化绑定；所有外部进程（`ffmpeg`）强制参数列表 `subprocess.run([...])` 禁用 `shell=True`；凭证文件固定权限 `0600`；破坏性/批量变更（存量认领、文件名规整）默认预览、确认后执行。
5. **零 XML 冗余落盘**：弹幕数据全程在内存解码与数据库去重合并后直接渲染 `.ass`，不产生或残留 `.xml`。

### 1.3 目标仓库目录规划

```text
pyproject.toml                  # uv + Python 3.12 项目配置与依赖声明
uv.lock                         # 依赖锁文件（跨机 uv sync 一键还原）
config.example.toml             # 带中文注释的配置模板
README.md                       # 新版项目快速上手与跨机部署指南
docs/
├── requirements.md             # 需求规格文档
└── design.md                   # 本文档（架构设计文档）
legacy/                         # 归档的旧版项目（tag: archive-v1）
src/bili/
├── __init__.py
├── __main__.py                 # 支持 python -m bili
├── config.py
├── models.py
├── db.py
├── api.py
├── auth.py
├── downloader.py
├── audio.py
├── danmaku.py
├── migration.py
├── cli.py
└── tui/
    ├── __init__.py
    ├── app.py                  # Textual 主应用与导航框架
    ├── widgets.py              # 通用预览表格、日志面板、二维码视图
    └── screens/                # 各功能菜单视图（认证/收藏夹/下载/音频/弹幕/索引/迁移/配置）
tests/
├── conftest.py                 # 临时存储根目录与 Mock 工厂
├── test_config.py
├── test_db.py
├── test_auth_api.py
├── test_downloader.py
├── test_migration.py
├── test_audio.py               # 含基于真实 ffmpeg 的端到端测试
├── test_danmaku.py
├── test_cli.py
└── test_tui.py                 # Textual 无头自动化测试
```

---

## 2. 技术栈与依赖设计

- **运行与包管理**：`uv` + `Python 3.12`（标准库原生支持 `sqlite3`、`tomllib`、`dataclasses`、`pathlib`）。
- **系统级外部依赖**：仅 `ffmpeg`（已验证本机 `ffmpeg 5.1.9` 就绪）。

### 2.1 Python 运行时依赖

| 依赖包 | 职责 | 选型说明 |
| :--- | :--- | :--- |
| `yt-dlp` | 音视频流下载与元数据提取 | Python 库形式直接调用，跟随 B 站接口更新快，一条命令即可升级 |
| `httpx` | B 站 Web API 请求 | 支持连接复用、超时控制与清晰异常模型，便于 Mock 测试 |
| `typer` | CLI 命令解析与帮助文档 | 类型注解驱动，简洁清晰，自带子命令与参数校验 |
| `rich` | CLI 表格、进度条与终端输出 | 与 Typer / Textual 同生态，美观一致 |
| `textual` | TUI 终端交互菜单框架 | 支持异步 worker、表格、表单、快捷键与鼠标、无头测试 |
| `qrcode` | 终端二维码渲染 | 轻量纯 Python，SSH 无桌面环境直接打印扫码二维码 |
| `mutagen` | MP3（ID3v2）/ M4A（MP4）标签与封面 | 成熟稳定，同时支持两类格式的封面与元数据内嵌 |

### 2.2 轻量内置实现

- **纯 Python Protobuf Wire 解码器**（置于 `danmaku.py` 内部）：B 站弹幕分段接口 `DmSegMobileReply` / `DanmakuElem` 结构简单固定（varint、fixed64、length-delimited 字段），用约 60~80 行标准库代码即可准确解码，**无需引入 `protobuf` 运行时或 `protoc` 编译链**。

### 2.3 开发与测试依赖

| 依赖包 | 职责 |
| :--- | :--- |
| `pytest` | 单元测试、集成测试与 TUI 自动化测试 |
| `ruff` | 代码规范检查与格式化 |

---

## 3. 配置体系设计（`config.toml`）

### 3.1 配置文件查找优先级

1. CLI 显式参数 `--config <path>`
2. 环境变量 `BILI_CONFIG`
3. 默认用户配置路径 `~/.config/bili/config.toml`（遵循 `XDG_CONFIG_HOME`）
4. 内置安全默认值（未创建配置文件时仍可启动 `bili init` 与查阅帮助）

### 3.2 `config.example.toml` 完整结构

```toml
[storage]
root = "/mnt/ssd/pan/bilibili"       # 存储根目录，兼容外部挂载盘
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
output_format = "mp3"                # mp3（默认，做响度均衡）| m4a（原格式零重编码）
mp3_quality = "vbr2"                 # MP3 音质：vbr0~vbr9 或码率如 "192k" / "320k"
loudnorm_enabled = true              # 仅在转码（mp3）时生效
loudnorm_i = -14.0                   # 目标综合响度（LUFS）
loudnorm_tp = -1.5                   # 真峰值上限（dBTP）
loudnorm_lra = 11.0                  # 目标响度范围（LU）
embed_cover = true                   # 内嵌视频封面
embed_metadata = true                # 写入标题/UP主/来源等基础标签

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
```

---

## 4. SQLite 数据模型设计（`<storage_root>/bili.db`）

连接初始化时开启 `PRAGMA journal_mode = WAL;`、`PRAGMA foreign_keys = ON;` 与 `PRAGMA busy_timeout = 5000;`。所有本地路径字段均存储相对于 `storage.root` 的 POSIX 路径，禁止写入绝对路径。

```sql
-- 1. Schema 版本元信息（便于后续平滑演进）
CREATE TABLE IF NOT EXISTS schema_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL
);

-- 2. 核心媒体索引表（音视频状态与路径完全独立）
CREATE TABLE IF NOT EXISTS media_items (
    bvid             TEXT NOT NULL,
    page             INTEGER NOT NULL DEFAULT 1,
    cid              INTEGER,
    title            TEXT NOT NULL DEFAULT '',
    part_title       TEXT NOT NULL DEFAULT '',
    uploader         TEXT NOT NULL DEFAULT '',
    duration_sec     INTEGER,
    cover_url        TEXT NOT NULL DEFAULT '',
    source_fav_id    TEXT NOT NULL DEFAULT '',
    source_fav_name  TEXT NOT NULL DEFAULT '',

    -- 视频状态：none | downloaded | claimed | legacy_imported | invalid | ignored | failed
    video_status     TEXT NOT NULL DEFAULT 'none',
    video_rel_path   TEXT,
    video_downloaded_at TEXT,

    -- 音频状态：none | extracted | downloaded | claimed | failed
    audio_status     TEXT NOT NULL DEFAULT 'none',
    audio_rel_path   TEXT,
    audio_format     TEXT,
    audio_processed_at TEXT,

    -- 弹幕 ASS 字幕
    ass_rel_path     TEXT,
    ass_mode         TEXT,           -- current | history
    ass_updated_at   TEXT,

    note             TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (bvid, page)
);

CREATE INDEX IF NOT EXISTS idx_media_fav ON media_items (source_fav_id);
CREATE INDEX IF NOT EXISTS idx_media_uploader ON media_items (uploader);
CREATE INDEX IF NOT EXISTS idx_media_status ON media_items (video_status, audio_status);

-- 3. 历史弹幕抓取进度表（支撑断点续抓）
CREATE TABLE IF NOT EXISTS danmaku_history_progress (
    cid         INTEGER NOT NULL,
    dm_date     TEXT NOT NULL,       -- YYYY-MM-DD
    event_count INTEGER NOT NULL DEFAULT 0,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (cid, dm_date)
);

-- 4. 历史弹幕去重暂存表（主键保证按 dmid 精确去重，杜绝 XML 落盘）
CREATE TABLE IF NOT EXISTS danmaku_events (
    cid         INTEGER NOT NULL,
    dmid        INTEGER NOT NULL,
    progress_ms INTEGER NOT NULL,    -- 出现时间（毫秒）
    mode        INTEGER NOT NULL,    -- 1/2/3 滚动 4 底部 5 顶部 等
    font_size   INTEGER NOT NULL,
    color       INTEGER NOT NULL,    -- RGB 十进制
    ctime       INTEGER NOT NULL,    -- 发送时间戳
    content     TEXT NOT NULL,
    PRIMARY KEY (cid, dmid)
);

CREATE INDEX IF NOT EXISTS idx_dm_cid_time ON danmaku_events (cid, progress_ms);
```

---

## 5. 核心子系统详细设计

### 5.1 认证与 B 站 API 层（`auth.py` & `api.py`）

- **扫码登录流程**：
  1. 请求 `https://passport.bilibili.com/x/passport-login/web/qrcode/generate` 取得 `url` 与 `qrcode_key`；
  2. 在 CLI（`qrcode` ASCII）或 TUI（二维码组件）渲染二维码；
  3. 轮询 `.../web/qrcode/poll?qrcode_key=...`（识别 `86101` 未扫码、`86090` 待确认、`86038` 已过期、`0` 成功）；
  4. 成功后提取 `SESSDATA`、`bili_jct`、`DedeUserID` 等 Cookie 及 `refresh_token`，同步写入：
     - `credentials.json`（含 `refresh_token` 与元信息，权限 `0600`）；
     - 派生临时或同目录 Netscape `cookies.txt`（供 `yt-dlp` 使用，权限 `0600`）。
- **登录态自检与续期**：
  - 调用 `/x/web-interface/nav` 校验登录有效性、获取昵称与大会员类型；
  - `auto_refresh = true` 时检测 cookie 是否需刷新（`passport.bilibili.com/x/passport-login/web/cookie/info`），必要时按官方刷新流程尝试续期并原子更新凭证文件；彻底失效时抛出带明确中文指引的 `AuthRequiredError`。
- **兜底模式**：`mode = "browser"` 直接把 `cookiesfrombrowser` 传给 `yt-dlp` 并提示 B 站直连接口依赖 Cookie 导出；`mode = "cookie_file"` 解析用户指定 Netscape `cookie.txt` 统一供 `httpx` 与 `yt-dlp` 共享。
- **HTTP 客户端（`api.py`）**：统一 `httpx.Client` 封装 `User-Agent` / `Referer`、最小请求间隔限速、超时与指数退避重试（仅对网络抖动/429/5xx 重试）。

### 5.2 下载引擎（`downloader.py`）

- **格式规则编译器**：将 `[download.video]` 配置（或 CLI 单次覆盖参数 `--max-height`）动态编译为 `yt-dlp` 的 `format` 与 `format_sort` 选项：
  - 编码映射：`hevc` → `h265/hev1/hevc`，`avc` → `h264/avc1/avc`，`av1` → `av01/av1`；
  - 若 `format_override` 非空，直接透传；
  - 否则构建带过滤条件（`height<=N`、`fps<=M`、可选 `vbr<=K`）与自动降级回退链的格式表达式，并通过 `format_sort` 表达编码优先级与码率偏好，确保老视频无 HEVC 或无 720p 时自动回退不中断。
- **核心行为**：
  - `audio_only=True`：仅选择 `ba/bestaudio`，绝不拉取视频流，交由 `audio.py` 做后处理（2-pass MP3 或无损 M4A）；
  - `dry_run=True`：启用 `skip_download` 与信息提取模式，仅返回计划下载列表；
  - **防重与同名保护**：先查 SQLite `media_items` 判断目标路径（`video_status` 或 `audio_status`）是否已完成；落盘前若目标路径已存在同名文件且 `skip_existing_filename=true`，跳过并记录告警日志；
  - **多分 P 目录化与进度播报**：`resolve_page_output_location` / `find_duplicate_part_stems` 依据 `download.multipart_subdir_above`（默认 `2`）决定是否在总分 P 数超过阈值时按 `<基础目录>/<视频名>/<纯分P名>.<ext>` 建子目录（空名回退 `P{page}`、同视频重名追加 ` (P{page})`）；`sync_favorite` 与 `download_target` 在每项处理前播报“正在处理第 n 个，共 m 个”，并通过 `make_ytdlp_progress_hook` 节流播报 `25%` / `50%` / `75%` 与封装进度；
  - **失效视频容错**：收藏夹标题含“已失效视频”或 B 站接口返回稿件不可见错误码（如 `-404` / `62002`）时，自动将 `video_status` 标为 `invalid` 并继续处理其余条目。

### 5.3 三层防重、存量迁移与路径重连（`migration.py`）

1. **`downfav.list` 幂等导入**：
   - 逐行解析 `bilibili <BVID>` 或 `bilibili <BVID>_p<N>`（兼容空行与注释行）；
   - 使用 `INSERT ... ON CONFLICT(bvid, page) DO NOTHING` 写入 `video_status = 'legacy_imported'`，重复导入完全幂等，绝不覆盖已有真实路径记录。
2. **存量目录对账认领**：
   - 拉取目标收藏夹在线列表，扫描本地 `<storage_root>/video/<fav>` 或指定目录中的音视频文件；
   - 文件名标准化函数兼容旧版 `legacy/bb_favlist.py` 规则（替换 `"'/|:?*` 为 `-`、忽略扩展名及旧版 80/255 字符截断前缀匹配）；
   - 默认返回 `ClaimPlan` 预览列表（`exact` 精确匹配、`prefix` 前缀匹配、`unmatched` 未匹配）；仅在用户确认（CLI `--apply` / TUI 确认按钮）后写入 `bvid ↔ rel_path` 并标记 `claimed`。
3. **手动标记与兜底**：
   - `mark-ignored` 将指定 `(bvid, page)` 标为 `ignored`（可选附带 `note`），后续同步自动跳过。
4. **断链路径自动重连（`plan_relink_paths` / `apply_relink_plan`）**：
   - 面向用户手工 `mv` 归类移动目录的场景，扫描 SQLite 中已断链的相对路径并在有效记录占用池之外重新定位：音频优先按内嵌 `BVID` 标签（MP3 `TXXX:BVID` / M4A `----:com.bili:bvid`）+ 文件名匹配，其次按父目录名 + 文件名与唯一同名匹配；视频按父目录名 + 文件名与唯一同名匹配；弹幕 `.ass` 优先跟随对应视频；
   - `RelinkEntry` / `RelinkPlan` 仅为内存预览模型，确认后调用 `update_{video,audio,ass}_rel_path` 更新既有字段，**不改变 SQLite 表结构（`schema_version = 1`）**。

### 5.4 音频处理与规整（`audio.py`）

- **双路径智能分发**：
  - 处理某 `(bvid, page)` 的音频请求时，优先检查本地 `video_rel_path` 是否存在；存在则直接本地 `ffmpeg` 提取，绝不重复联网下载；
  - 不存在视频且请求纯音频时，调用 `downloader.py` 以 `audio_only=True` 拉取纯音频流至临时文件，完成后续封装/转码与元数据写入后清理临时文件。
- **转码策略**：
  - **MP3 模式（默认）**：
    - Pass 1：`ffmpeg -hide_banner -i <src> -vn -af loudnorm=I={I}:TP={TP}:LRA={LRA}:print_format=json -f null -` 解析 `stderr` JSON 获得 `measured_I`、`measured_TP`、`measured_LRA`、`measured_thresh`、`target_offset`；
    - Pass 2：`ffmpeg -y -i <src> -vn -af loudnorm=...:linear=true <codec_args> <dst.mp3>`（若极端音频测量值异常导致线性模式不可用，自动回退安全单遍并记告警）；
    - `mp3_quality` 解析：`vbr<0-9>` → `["-c:a", "libmp3lame", "-q:a", "<n>"]`，`<num>k` → `["-c:a", "libmp3lame", "-b:a", "<num>k"]`。
  - **原格式 `m4a` 模式**：
    - `ffmpeg -y -i <src> -vn -c:a copy <dst.m4a>`，零重编码无损封装，不执行 `loudnorm`。
- **标签与封面**：
  - 通过 `mutagen` 统一写入：
    - MP3：ID3v2.4（`TIT2`、`TPE1`、`TALB`、`TXXX:BVID`、`APIC`）；
    - M4A：MP4 atoms（`\xa9nam`、`\xa9ART`、`\xa9alb`、`----:com.bili:bvid`、`covr`）。
- **文件名规整**：
  - 规则链按配置顺序尝试提取（`book_title` 提取 `《...》`、`brackets` 提取 `(...)` / `（...）`、`regex` 使用用户自定义命名捕获组 `(?P<name>...)`），保留安全字符并防止路径穿越；
  - 输出 `RenamePlan`（含原相对路径、新相对路径、状态 `ok` / `conflict` / `unchanged`）；默认仅预览不改盘；确认执行时跳过冲突项，重命名成功立即事务更新 `media_items.audio_rel_path`。

### 5.5 弹幕直出 ASS 引擎（`danmaku.py`）

- **当前弹幕**：按视频 `duration_sec` 计算 6 分钟分段数，依次请求 `https://api.bilibili.com/x/v2/dm/web/seg.so?type=1&oid=<cid>&segment_index=<i>`，在内存中完成 Protobuf 解码并按 `dmid` 去重排序后直接渲染 `.ass`。
- **历史弹幕**：
  1. 校验有效登录态（需鉴权）；
  2. 按月请求 `https://api.bilibili.com/x/v2/dm/history/index?type=1&oid=<cid>&month=YYYY-MM` 获取有弹幕日期清单；
  3. 过滤掉 `danmaku_history_progress` 中已完成的日期（实现**断点续抓**）；
  4. 按 `history_rate_limit_sec` 限速请求 `https://api.bilibili.com/x/v2/dm/web/history/seg.so?type=1&oid=<cid>&date=YYYY-MM-DD`，解码后批量 `INSERT OR IGNORE` 写入 `danmaku_events` 并记录 `danmaku_history_progress`；
  5. 若途中遇到登录失效、无大会员/权限限制或网络异常，已完成日期的进度与弹幕已安全落库，抛出友好提示；
  6. 全部（或当前已抓取）数据直接从 `danmaku_events` 按 `progress_ms ASC` 读出并渲染 `.ass`，全程**零 `.xml` 文件生成**。
- **ASS 渲染器**：读取 `[danmaku.ass]` 样式配置生成标准 `[Script Info]`、`[V4+ Styles]`、`[Events]`，实现滚动弹幕、顶部/底部固定弹幕的简易轨道防重叠排布与正确颜色（BGR 十六进制）转换。

### 5.6 TUI 界面架构（`tui/`）

- **入口路由**：`cli.py` 使用 Typer callback 判断 `ctx.invoked_subcommand is None` 时自动启动 `BiliApp().run()`；显式执行 `bili tui` 同样启动 `BiliApp`；传递任何子命令时走纯 CLI 路径。
- **界面布局**：
  - 顶部标题栏：显示当前账号状态（昵称/大会员）与 `storage_root`；
  - 左侧导航菜单（`ListView`）：8 个功能模块，支持上下键、数字快捷键与鼠标点击；
  - 右侧主工作区（`ContentSwitcher`）：对应模块的表单、操作按钮、二维码面板、预览/筛选 `DataTable`；
  - 底部实时日志区（`#log-container`）：含状态操作条（`#task-status`、`放大/还原日志 (l)` 与 `清空日志` 按钮）和 `RichLog`（`wrap=True`、`auto_scroll=True`）；执行长任务时自动切换 `.expanded`（65% 屏高），空闲切换左侧菜单自动还原。
- **异步与防重入模型**：所有控件取值均在主线程读取后传入 `@work(thread=True)` 工作线程，通过 `self.call_from_thread(...)` 安全更新日志与表格；全部异步按钮统一经 `_begin_task` / `_end_task`（配合 `try ... finally`）锁定防重入并即时展示 `⏳` / `✓` 状态。

---

## 6. CLI 命令与 TUI 菜单对照表

| CLI 命令 | 核心参数/子命令 | 对应 TUI 菜单项 | 核心职责 |
| :--- | :--- | :--- | :--- |
| `bili init` | `[--force]` | 配置与环境总览 | 生成 `config.toml` 模板并检查 `ffmpeg`/目录 |
| `bili auth login` | — | 账号认证 | 终端二维码扫码登录并写入 `0600` 凭证 |
| `bili auth status` | — | 账号认证 | 查看登录态、昵称、大会员与认证模式 |
| `bili auth refresh` | — | 账号认证 | 手动触发登录态刷新续期 |
| `bili fav list` | — | 收藏夹同步 | 列出账号下全部收藏夹与视频数 |
| `bili fav sync` | `<fav> [--dry-run] [--audio-only] [--max-height N] [--danmaku] [--extract-audio]` | 收藏夹同步 | 增量同步指定收藏夹 |
| `bili dl <target>` | `[--pages 1-3] [--dry-run] [--audio-only] [--max-height N] [--danmaku] [--extract-audio]` | 单视频 / 合集下载 | 下载单视频、分 P 范围或合集 |
| `bili audio extract` | `[--dir P \| --fav F \| --missing] [--format mp3\|m4a]` | 音频提取与规整 | 本地批量提取音频（2-pass `loudnorm` 或 `m4a`） |
| `bili audio rename` | `[--dir P] [--rule ...] [--apply]` | 音频提取与规整 | 歌名提取预览与确认重命名（同步 SQLite） |
| `bili danmaku fetch` | `<target> [--mode current\|history] [--from YYYY-MM-DD] [--to YYYY-MM-DD]` | 弹幕直出 ASS | 当前/历史弹幕直出 `.ass`（断点续抓，零 XML） |
| `bili lib ls` | `[--keyword K] [--uploader U] [--fav F] [--status S]` | 本地索引管理 | 查询本地 SQLite 媒体库 |
| `bili lib export` | `<output.txt>` | 本地索引管理 | 导出纯文本已下载备份清单 |
| `bili lib mark-ignored` | `<bvid> [--page N] [--note ...]` | 本地索引管理 | 手动标记已拥有/忽略 |
| `bili lib relink` | `[--apply]` | 本地索引管理 | 扫描手工移动后的断链路径并重连（默认仅预览） |
| `bili migrate import-downfav` | `<downfav.list>` | 存量迁移与防重 | 幂等导入旧版 `downfav.list`（160 条） |
| `bili migrate claim-existing` | `<fav> [--dir P] [--apply]` | 存量迁移与防重 | 存量目录对账预览与确认认领 |
| `bili tui`（或无参 `bili`） | — | — | 启动 Textual 交互菜单 |

---

## 7. 分阶段实施计划与验收标准（共 4 个可连续提交阶段）

为兼顾推进效率与提交粒度清晰，整体划分为 **4 个高内聚阶段**；每完成一个阶段运行对应自动化测试与 `ruff check`，通过后执行**一次独立本地 Git 提交**（不执行 `git push`）：

### 阶段 1：工程骨架、配置系统、SQLite 索引层与认证/API 基础
- **交付范围**：`pyproject.toml`、`uv.lock`、`config.example.toml`、`src/bili/{__init__,__main__,config,models,db,api,auth,cli}.py`（含 `init` 与 `auth` 命令）及对应单测。
- **验收标准**：
  - `uv sync` 在 `Python 3.12` 下正常安装，`uv run bili --help` 可运行；
  - 配置加载严格遵循优先级与默认值（`720p`、`["hevc","avc","av1"]`、`-14.0 LUFS` / `-1.5 dBTP`）；
  - SQLite 建表、参数化 CRUD、音视频状态独立追踪、相对路径在 `<storage_root>` 整体迁移后解析全部通过单测；
  - 扫码登录（Mock）、`0600` 权限落盘、`auth status`、`refresh_token` 续期、浏览器/`cookie.txt` 兜底及 API 限速重试单测全部通过；
  - `uv run pytest` 与 `uv run ruff check .` 通过 → 提交 `feat: 初始化工程骨架、配置、SQLite 索引与认证 API 层`。

### 阶段 2：核心下载引擎、三层防重与存量迁移
- **交付范围**：`src/bili/{downloader,migration}.py`、完善 `cli.py`（`fav`、`dl`、`lib`、`migrate`）及对应单测。
- **验收标准**：
  - 格式编译器正确生成 `720p` + `HEVC -> AVC -> AV1` 自动降级规则，`--max-height` 单次覆盖与 `format_override` 生效；
  - `--dry-run` 零落盘、同名文件默认跳过告警、失效视频自动标记跳过、纯音频模式不拉视频流单测全部通过；
  - [`legacy/downfav.list`](../legacy/downfav.list) 160 条记录（含 `_pN`）幂等导入通过；
  - 存量对账认领兼容旧版特殊字符替换与截断规则，默认预览零写库、`--apply` 正确写入映射；
  - `lib ls` / `export` / `mark-ignored` 测试通过，`uv run pytest` 与 `uv run ruff check .` 通过 → 提交 `feat: 实现 yt-dlp 下载引擎、索引查询与三层防重迁移`。

### 阶段 3：音频处理、弹幕直出 ASS 字幕与媒体联动
- **交付范围**：`src/bili/{audio,danmaku}.py`、完善 `cli.py`（`audio`、`danmaku` 以及下载后联动开关）及对应单测（含基于本机真实 `ffmpeg 5.1.9` 的音频端到端测试）。
- **验收标准**：
  - 真实 `ffmpeg` 生成测试样本验证：2-pass `loudnorm` 输出高质量 MP3 且响度对齐目标、切换 `m4a` 时零重编码无损封装、MP3 与 M4A 均正确内嵌标签与封面；
  - 文件名规整支持 `《》`/`()`/自定义正则，默认预览与冲突检测，执行后同步更新 SQLite 相对路径；
  - 纯 Python Protobuf 解码器、当前与历史弹幕直出 `.ass`（零 `.xml` 残留）、`dmid` 去重与时间排序、历史断点续抓与权限受限友好提示全部通过单测；
  - `uv run pytest` 与 `uv run ruff check .` 通过 → 提交 `feat: 实现音频处理与弹幕直出 ASS 引擎`。

### 阶段 4：统一 TUI 交互界面、使用文档与全项目总验收
- **交付范围**：`src/bili/tui/` 全部组件与 8 个功能面板、更新 `cli.py` 无参 `bili` / `bili tui` 入口路由、编写根目录新 `README.md` 与 `tests/test_tui.py`。
- **验收标准**：
  - 无参 `bili` 与 `bili tui` 均可正常启动 Textual 界面，带子命令保持非交互 CLI 行为；
  - 8 项左侧菜单完整覆盖所有 CLI 命令，表单参数、预览表格与异步日志栏正常联动；
  - Textual 无头测试覆盖菜单切换、核心表单交互与业务调用；
  - 全量 `uv run pytest`、`uv run ruff check .` 通过，根目录 `README.md` 包含完整本机开发与远端存储机迁移指引 → 提交 `feat: 实现统一 TUI 交互菜单与新版使用文档`。
