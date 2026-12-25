# Bilibili 视频内容下载与管理工具 (`bili`)

重构后的统一工具，基于 `uv` + `Python 3.12`、`yt-dlp`、`ffmpeg`、`SQLite` 与 `textual`，覆盖**收藏夹 / 单视频 / 多分 P / 合集下载、音频提取与响度均衡、弹幕直出 ASS 字幕、终端扫码登录与统一 TUI 交互菜单**。

- 需求文档：[`docs/requirements.md`](docs/requirements.md)
- 架构设计：[`docs/design.md`](docs/design.md)
- 配置模板：[`config.example.toml`](config.example.toml)
- 旧版归档：[`legacy/`](legacy/)（Git 标签 `archive-v1`）

---

## 环境要求与安装

- **`uv`** + **`Python 3.12`**
- **`ffmpeg`**（用于音频提取、2-pass `loudnorm` 响度均衡与音视频封装）

```bash
# 安装运行与开发依赖（生成/使用 .venv）
uv sync --python 3.12

# 初始化配置文件并检测 ffmpeg
uv run bili init --storage-root /mnt/ssd/pan/bilibili
```

如需跟随 B 站接口变动升级 `yt-dlp`：

```bash
uv lock --upgrade-package yt-dlp && uv sync
```

---

## 配置文件与凭证位置

### 1. `config.toml` 默认路径与查找优先级

`uv run bili init` **默认不会在项目根目录生成文件**，而是写入用户配置目录：

- **默认位置**：`~/.config/bili/config.toml`

如需查看或编辑配置：

```bash
cat ~/.config/bili/config.toml
# 或在 TUI 菜单中按数字键 8 打开「配置与环境总览」查看当前生效路径与参数
```

配置文件查找优先级（从高到低）：

| 优先级 | 来源 | 示例 |
| :---: | :--- | :--- |
| 1 | CLI 全局选项 `--config` / `-c` | `uv run bili -c ./config.toml fav list` |
| 2 | 环境变量 `BILI_CONFIG` | `export BILI_CONFIG=./config.toml` |
| 3 | XDG 配置目录 | `$XDG_CONFIG_HOME/bili/config.toml` |
| 4 | 默认用户配置目录 | `~/.config/bili/config.toml` |
| 5 | 内置默认值 | 配置文件不存在时自动回退（存储根目录默认为 `./data`） |

> 如希望把配置文件直接放在当前项目目录（[`.gitignore`](.gitignore) 已默认忽略 `config.toml`，不会误提交）：
>
> ```bash
> uv run bili -c ./config.toml init --storage-root /mnt/ssd/pan/bilibili
> ```
>
> 若目标文件已存在并需要重新生成模板，加上 `--force`。

### 2. 登录凭证位置与认证模式

- **扫码凭证文件**（默认 `auth.mode = "qr"`）：
  - `~/.config/bili/credentials.json`（含 `refresh_token` 等）
  - `~/.config/bili/cookies.txt`（自动派生的 Netscape 格式，供 `yt-dlp` 共用）
  - 两个文件均自动设为 **`0600`** 权限（仅当前用户可读写），且均被 `.gitignore` 忽略。
- **自定义凭证位置**：在 `config.toml` 的 `[auth]` 中设置 `credentials_file`。
- **兜底认证模式**（通过 `auth.mode` 切换）：
  - `qr`（推荐）：终端二维码扫码登录，无桌面 / SSH 远端机友好；
  - `browser`：`yt-dlp` 直接读取本机浏览器 Cookie（`auth.browser`，默认 `firefox`）；若需调用收藏夹列表或历史弹幕 API，建议改用 `qr` 或 `cookie_file`；
  - `cookie_file`：手工指定 Netscape 格式 `cookie.txt`（`auth.cookie_file`）。

---

## 存储布局与核心配置说明

### 推荐目录结构（随盘单文件 SQLite + 相对路径）

```text
<storage_root>/          # 由 config.toml 中 [storage].root 指定，兼容外部挂载盘
├── bili.db              # 单文件 SQLite 索引（内部仅存相对路径）
├── video/               # 下载的视频与同名 .ass 字幕（无 .xml 残留）
│   └── <收藏夹>/
│       ├── 单P视频.mp4
│       └── <多分P视频名>/    # 总分 P 数 > multipart_subdir_above 时自动建子目录
│           ├── 分P名1.mp4
│           └── 分P名1.ass
└── audio/               # 提取或直下的音频（MP3 或无损 M4A，自动镜像视频子目录）
```

> 同一 `(bvid, page)` 的视频状态与音频状态在 `bili.db` 中正交独立记录，支持“只下音频”、“有视频抽音频”、“先下音频再补视频”互不拦截。

### 关键配置项速查（完整示例见 [`config.example.toml`](config.example.toml)）

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `download.multipart_subdir_above` | `2` | 总分 P 数**大于**此值时（默认 3P 及以上），按 `<基础目录>/<视频名>/<纯分P名>.<ext>` 建子目录；空分 P 名回退 `P{n}`，同视频重名分 P 自动追加 ` (P{n})` 防覆盖；2P 及以下保持平铺。设为 `1` 可对 2P 生效 |
| `download.skip_existing_filename` | `true` | 目标路径已存在同名文件时默认跳过并告警 |
| `download.write_danmaku` | `false` | 下载视频时是否默认联动拉取当前弹幕并直出 `.ass` |
| `download.extract_audio_after_video` | `false` | 下载视频后是否默认联动提取音频 |
| `download.video.max_height` | `720` | 默认最高清晰度上限（自动向下回退），可通过 `--max-height` 单次覆盖 |
| `download.video.max_fps` | `60` | 最高帧率上限 |
| `download.video.max_bitrate_kbps` | `0` | 视频码率上限（kbps），`0` 表示不限 |
| `download.video.codec_preference` | `["hevc", "avc", "av1"]` | 编码优先级（电脑播放首选 HEVC，不可用自动回退） |
| `download.video.prefer_higher_bitrate` | `true` | 同档位同编码下是否优先高码率 |
| `download.video.container` | `"mp4"` | 输出封装容器（`mp4` / `mkv`） |
| `download.video.format_override` | `""` | 高级兜底：非空时直接透传 `yt-dlp` 原生格式表达式 |
| `audio.output_format` | `"mp3"` | 输出音频格式：`"mp3"` 或 `"m4a"`（开启 `loudnorm_enabled` 时两者均做响度均衡） |
| `audio.mp3_quality` | `"vbr2"` | MP3 音质：`vbr0`–`vbr9` 或固定码率如 `"192k"` / `"320k"`（默认附带 `-compression_level 7` 快速编码，音质仍远优于 CBR 128k） |
| `audio.transcode_workers` | `2` | 本地并发 `ffmpeg` 转码进程数（下载端始终保持单路串行防爬，仅转码端解耦并发；R4S 等多核主机推荐 `2`–`4`，设为 `1` 可退回串行） |
| `audio.loudnorm_enabled` | `true` | 开启时 `mp3` 与 `m4a` 均启用快速响度均衡（`ebur128` + 线性增益/轻度限幅）；关闭时 `m4a` 走零重编码无损直拷 |
| `audio.loudnorm_i` / `loudnorm_tp` / `loudnorm_lra` | `-14.0` / `-1.5` / `11.0` | 目标响度（LUFS）与峰值上限（dBTP）；`lra` 保留作配置兼容字段 |
| `audio.embed_cover` / `embed_metadata` | `true` / `true` | MP3 与 M4A 均自动内嵌封面及标题 / UP 主 / 来源 / BVID 标签 |
| `audio.rename.rules` / `custom_regex` | `["book_title", "brackets"]` / `""` | 文件名规整规则顺序：`book_title`（`《》`）、`brackets`（`()` / `（）`）、`regex`（`(?P<name>...)`） |
| `danmaku.history_rate_limit_sec` | `1.5` | 历史弹幕单日请求最小间隔（秒），支持中断后断点续抓 |
| `danmaku.ass.*` | `1920x1080`、`48pt`、`alpha=0.8` | 内存直出 ASS 字体、字号、透明度、时长与显示区域比例 |

---

## TUI 交互菜单（推荐，SSH 友好）

无参数运行 `bili` 或显式运行 `bili tui` 进入基于 `textual` 的交互界面（可配合 `-c <path>` 指定配置文件）：

```bash
uv run bili
# 或
uv run bili tui
uv run bili -c ./config.toml tui
```

- **操作方式**：方向键、鼠标点击，按大写字母 **`A`–`H`**（`Shift+A~H`）快速切换功能，按 **`l`** 随时放大/还原底部日志区，按 **`Ctrl+P`** 切换皮肤主题（所选皮肤自动保存至 `~/.config/bili/tui_state.json` 并于下次启动恢复；也可在 `config.toml` 的 `[tui].theme` 中指定默认皮肤），按 **`q`** 退出。
- **异步防重入与日志放大**：点击任意异步任务按钮瞬间显示 `⏳` 运行状态并自动禁用耗时按钮防止重复点击（结束或异常后必解锁）；执行下载/同步/提取/弹幕/路径重连预览等长任务时，底部日志区自动放大至 **65% 屏高**（自动换行与滚底），顶部提供“放大/还原日志 (l)”与“清空日志”按钮，空闲时切换左侧菜单自动还原。
- **左侧 8 项菜单**：
  1. **账号认证**：查看登录态与大会员、终端二维码扫码登录、手动刷新续期
  2. **收藏夹同步**：拉取收藏夹列表、勾选 `dry-run` / 纯音频 / 联动弹幕与抽音频 / 手动清晰度并执行同步
  3. **单视频/合集下载**：填写 BVID 或 URL、分 P 范围、子目录与下载选项
  4. **音频提取与规整**：本地批量提取缺失音频、规则预览表格对比原名/新名及冲突检测、智能识别并写入精简 `ID3v2.3` 标签（仅歌名 + 歌手 + 隐藏 BVID，支持离线模式）
  5. **弹幕直出 ASS**：选择当前弹幕或历史弹幕（起止日期、断点续抓），全程零 `.xml`
  6. **本地索引管理**：按关键词 / UP 主 / 收藏夹筛选表格、导出清单、手动标记忽略、预览/确认路径重连
  7. **存量迁移与防重**：一键导入 `downfav.list`、存量目录对账预览表格确认入库
  8. **配置与环境总览**：查看当前 `config.toml` 路径与参数、生成配置模板、检测 `ffmpeg` 与索引统计

---

## CLI 完整命令参考

### 全局选项

```text
-c, --config <path>   指定 config.toml 路径（优先级高于 BILI_CONFIG 与默认路径）
-v, --version         显示版本号并退出
    --help            查看帮助
```

### 命令速查

| 命令 | 参数与常用选项 | 说明 |
| :--- | :--- | :--- |
| `bili init` | `[--storage-root <dir>] [--force]` | 生成 `config.toml` 模板并检测 `ffmpeg` |
| `bili tui`（或无参 `bili`） | — | 启动 Textual 交互菜单 |
| `bili auth login` | — | 终端二维码扫码登录并保存 `0600` 凭证 |
| `bili auth status` | — | 查看登录有效性、昵称、UID 与大会员状态 |
| `bili auth refresh` | — | 检查并尝试续期当前登录态 |
| `bili fav list` | — | 动态列出登录账号下全部收藏夹 |
| `bili fav sync <fav>` | `[--dry-run] [--audio-only] [--max-height N] [--danmaku] [--extract-audio]` | 按名称或 ID 增量同步指定收藏夹 |
| `bili dl <target>` | `[--pages 1-3,5] [--dry-run] [--audio-only] [--max-height N] [--danmaku] [--extract-audio] [--subdir S]` | 下载单视频、多分 P 范围或合集 |
| `bili audio extract` | `[--dir P] [--fav F] [--missing] [--format mp3\|m4a]` | 从本地视频批量提取音频（自动镜像子目录） |
| `bili audio rename` | `[--dir P] [--rule R]... [--regex EXPR] [--apply]` | 规整音频文件名并同步 SQLite（默认仅预览） |
| `bili audio tag` | `[--dir P] [--offline] [--force] [--apply]` | 智能识别歌名与歌手，预览或写入精简 `ID3v2.3` 标签（仅歌名 + 歌手 + 隐藏 BVID） |
| `bili danmaku fetch <target>` | `[-p/--page N] [--mode current\|history] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [-o/--output P]` | 拉取当前或历史弹幕并直出 `.ass`（零 `.xml`） |
| `bili lib ls` | `[-k/--keyword K] [-u/--uploader U] [-f/--fav F] [-s/--status S] [--missing-audio] [-n/--limit N]` | 查询本地 SQLite 媒体索引 |
| `bili lib export <output>` | — | 导出纯文本已下载备份清单 |
| `bili lib mark-ignored <bvid>` | `[-p/--page N] [--note TEXT]` | 手动标记指定视频为已拥有/忽略 |
| `bili lib relink` | `[--apply] [--clean-missing]` | 扫描手工 `mv` 移动后的断链路径并重连（默认仅预览，加 `--clean-missing` 可重置已删除记录为未下载） |
| `bili migrate import-downfav <path>` | — | 幂等导入旧版 `downfav.list` 至 SQLite 基线 |
| `bili migrate claim-existing <fav>` | `[--dir P] [--type video\|audio] [--apply]` | 对账认领存量目录文件（默认仅预览） |

### 常用示例

```bash
# 认证
uv run bili auth login
uv run bili auth status

# 下载与同步（默认 720p + HEVC 优先，3P+ 自动建「视频名/分P名」子目录）
uv run bili fav list
uv run bili fav sync Ai --dry-run
uv run bili fav sync Ai --max-height 1080 --danmaku --extract-audio
uv run bili dl BV1xx411c7mD --pages 1-3 --audio-only --subdir 合集

# 音频提取与文件名规整
uv run bili audio extract --missing
uv run bili audio extract --fav Ai --format m4a
uv run bili audio rename                           # 默认仅预览与冲突检测
uv run bili audio rename --rule book_title --apply # 确认执行并同步 SQLite 相对路径
uv run bili audio tag                              # 预览歌名/歌手识别结果（Vsinger规则 + 网易云/iTunes）
uv run bili audio tag --offline                    # 仅按本地规则离线预览
uv run bili audio tag --apply                      # 确认写入精简 ID3v2.3 标签（保留隐藏 BVID）

# 弹幕直出 ASS（零 XML 落盘）
uv run bili danmaku fetch BV1xx411c7mD --mode current
uv run bili danmaku fetch BV1xx411c7mD --mode history --from 2024-01-01 --to 2024-01-31

# 本地索引查询、导出、忽略与断链重连
uv run bili lib ls --keyword 星夜 --missing-audio
uv run bili lib export backup.txt
uv run bili lib mark-ignored BV1xxxxxxxxxx --note "早期已重命名保留"
uv run bili lib relink                           # 预览手工移动后的断链路径重连
uv run bili lib relink --apply                   # 确认更新库内相对路径
```

---

## 远端存量机器首次部署与三层防重迁移

本工具采用**单文件 SQLite（`<storage_root>/bili.db`）+ 相对路径**，在开发机与存量音视频机器分离部署时按以下顺序接管老数据：

```bash
# 1. 在存量机器安装依赖并初始化配置（指向真实音视频根目录）
uv sync --python 3.12
uv run bili init --storage-root /mnt/ssd/pan/bilibili

# 2. 终端扫码登录（SSH 无桌面环境可用）
uv run bili auth login

# 3. 第一层防重：幂等导入旧版 downfav.list（160 条记录，含 _pN）
uv run bili migrate import-downfav legacy/downfav.list

# 4. 第二层防重：存量目录对账预览与确认认领（兼容旧版 "'/|:?* -> - 与 80 字符截断命名）
uv run bili migrate claim-existing VC.02          # 预览
uv run bili migrate claim-existing VC.02 --apply  # 确认入库（可加 --type audio 或 --dir）

# 5. 第三层防重：正式同步前先 --dry-run 核对清单
uv run bili fav sync VC.02 --dry-run
```

> 极少数既不在 `downfav.list` 中、又曾被旧脚本大幅重命名的早期文件，可通过 `uv run bili lib mark-ignored <BVID>` 手动标记兜底。

---

## 已有机器日常更新（无需重新初始化数据）

配置文件（`~/.config/bili/config.toml`）、扫码凭证（`credentials.json`）和数据盘（`bili.db` + `video/` + `audio/`）均位于 Git 仓库之外，且 `bili.db` 表结构保持兼容。在另一台已部署的机器上更新代码仅需：

```bash
git pull
uv sync --python 3.12
```

- **无需**重跑 `bili init`、**无需**重新扫码登录或重导 `downfav.list`；
- 旧 `config.toml` 中未写入的新增配置项（如 `download.multipart_subdir_above`）会自动按默认值 `2` 生效；
- 更新后若之前手工 `mv` 整理过目录，按需运行一次 `uv run bili lib relink` 预览及 `--apply` 即可对齐路径。

---

## 常见问题（FAQ）

1. **执行 `uv run bili init` 后没在项目目录看到 `config.toml`？**
   默认生成在 `~/.config/bili/config.toml`（可在 TUI 按 `H` 或运行 `cat ~/.config/bili/config.toml` 查看）。若想放当前目录，请使用 `uv run bili -c ./config.toml init --storage-root <目录>`。
2. **更换电脑或修改外部 SSD 挂载点怎么办？**
   将整个 `<storage_root>` 目录（含 `bili.db`、`video/`、`audio/`）拷走或重新挂载后，只需修改 `config.toml` 中的 `[storage].root`，库内全部相对路径自动生效。
3. **提示 Cookie 需要续期或历史弹幕无权限？**
   B 站主动刷新 Cookie 需要额外 `CorrespondPath` 校验，安全起见可直接重新运行 `uv run bili auth login` 扫码更新。历史弹幕依赖有效登录态/大会员权限；抓取中途若中断或受限，已完成日期的进度和弹幕会保留在 SQLite 中，恢复后重跑即可断点续抓。
4. **手工 `mv` 归类移动了下载目录，对数据有影响吗？**
   不会触发重复下载（去重依据 `bvid` + `page`）；但库内相对路径会变成旧路径。整理完成后执行 `uv run bili lib relink`（预览）和 `uv run bili lib relink --apply`（或在 TUI 索引页点“预览路径重连 / 确认重连路径”）即可自动重新关联（音频优先按内嵌 `BVID` 标签匹配，视频按父目录+文件名匹配，弹幕 `.ass` 自动跟随视频）。若文件已被删除且希望允许重新下载，可加 `--apply --clean-missing`（或在 TUI 勾选“确认重连时同时重置缺失记录为未下载”）：单侧缺失重置为未下载，若某条目所有本地文件均已删除则顺手清除该空壳记录（内置未挂载空盘防误操作保护）。
5. **怎么确认 `ffmpeg` 已就绪？**
   运行 `uv run bili init`（新配置时）或在 TUI 中按 `H` 查看「配置与环境总览」中的 `ffmpeg` 路径。
6. **纯音频下载与转码流水线怎么调优？**
   下载端始终保持**单路串行**以规避 B 站风控；本地转码默认开启 **2 个 `ffmpeg` 并发进程**（`audio.transcode_workers = 2`），下完一首立刻入后台队列转码并继续下下一首，主线程统一收口写 SQLite。在 NanoPi R4S（RK3399）等 6 核主机上，可将 `audio.transcode_workers` 调整为 `3` 或 `4` 进一步提升吞吐；如需逐首诊断瓶颈，可运行 `uv run python scripts/bench_audio_pipeline.py <BVID或URL> --compare-fast`。

---

## 开发与测试

```bash
uv run pytest -v
uv run ruff check .
```

项目结构概览：

```text
src/bili/
├── config.py        # TOML 配置加载、校验与相对路径安全转换
├── models.py        # 数据模型、异常与进度回调协议
├── db.py            # 单文件 SQLite 索引（纯参数化 SQL）
├── api.py           # B 站 HTTP 客户端（限速、超时、退避重试）
├── auth.py          # 扫码登录、0600 凭证、状态自检与兜底模式
├── downloader.py    # yt-dlp 封装、格式降级、多分 P 子目录与同名保护
├── audio.py         # 双路径音频提取、快速响度均衡（ebur128+volume）支持 mp3/m4a、标签与规整
├── danmaku.py       # 纯 Python Protobuf 解码、历史断点续抓、内存直出 ASS
├── migration.py     # downfav.list 幂等导入、存量对账认领、清单导出与断链路径重连
├── cli.py           # Typer + Rich 命令行入口与 TUI 路由
└── tui/             # Textual 交互菜单（8 项面板 + 异步日志栏）
```
