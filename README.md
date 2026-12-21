# Bilibili 视频内容下载与管理工具 (`bili`)

重构后的统一工具，基于 `uv` + `Python 3.12`、`yt-dlp`、`ffmpeg`、`SQLite` 与 `textual`，覆盖**收藏夹/单视频/合集下载、音频提取与响度均衡、弹幕直出 ASS 字幕、终端扫码登录与统一 TUI 交互菜单**。

- 需求文档：[`docs/requirements.md`](docs/requirements.md)
- 架构设计：[`docs/design.md`](docs/design.md)
- 旧版归档：[`legacy/`](legacy/)（Git 标签 `archive-v1`）

---

## 环境要求

- **`uv`** + **`Python 3.12`**
- **`ffmpeg`**（用于音频提取、2-pass `loudnorm` 响度均衡与音视频封装）

## 安装与初始化

```bash
uv sync --python 3.12
uv run bili init --storage-root /mnt/ssd/pan/bilibili
```

如需升级 `yt-dlp` 以适配 B 站接口变动：

```bash
uv lock --upgrade-package yt-dlp && uv sync
```

---

## 快速上手

### 方式一：TUI 交互菜单（推荐，SSH 友好）

直接运行无参数 `bili` 或显式 `bili tui` 进入菜单（方向键 / 鼠标 / 数字键 `1`–`8` 切换功能，`q` 退出）：

```bash
uv run bili
# 或
uv run bili tui
```

### 方式二：CLI 子命令（适合脚本与定时任务）

```bash
# 1. 认证（终端扫码，凭证权限自动设为 0600）
uv run bili auth login
uv run bili auth status

# 2. 收藏夹与单视频/合集下载（默认 720p + HEVC 优先，可 --max-height 覆盖）
uv run bili fav list
uv run bili fav sync Ai --dry-run
uv run bili fav sync Ai --max-height 1080 --danmaku --extract-audio
uv run bili dl BV1xx411c7mD --pages 1-3 --audio-only

# 3. 音频提取（默认高质量 MP3 + 2-pass -14 LUFS loudnorm）与可预览重命名
uv run bili audio extract --missing
uv run bili audio extract --fav Ai --format m4a
uv run bili audio rename              # 默认仅预览
uv run bili audio rename --apply      # 确认执行并同步 SQLite 相对路径

# 4. 弹幕直出 ASS（零 XML 落盘）
uv run bili danmaku fetch BV1xx411c7mD --mode current
uv run bili danmaku fetch BV1xx411c7mD --mode history --from 2024-01-01 --to 2024-01-31

# 5. 本地索引查询、导出与忽略
uv run bili lib ls --keyword 星夜
uv run bili lib export backup.txt
uv run bili lib mark-ignored BV1xxxxxxxxxx --note "早期已重命名保留"
```

---

## 远端存量机器首次部署与防重迁移

本工具采用**单文件 SQLite（`<storage_root>/bili.db`）+ 相对路径**，在开发机与存量存储机分离部署时按以下步骤无缝接管老数据：

```bash
# 1. 在存量机器同步环境并指向真实音视频根目录
uv sync --python 3.12
uv run bili init --storage-root /mnt/ssd/pan/bilibili

# 2. 扫码登录
uv run bili auth login

# 3. 第一层防重：幂等导入旧版 downfav.list（160 条记录）
uv run bili migrate import-downfav legacy/downfav.list

# 4. 第二层防重：存量目录对账预览与确认认领（兼容旧版特殊字符与截断命名）
uv run bili migrate claim-existing VC.02          # 预览
uv run bili migrate claim-existing VC.02 --apply  # 确认入库

# 5. 第三层防重：正式同步前先 --dry-run 确认待下载清单
uv run bili fav sync VC.02 --dry-run
```

---

## 开发与测试

```bash
uv run pytest
uv run ruff check .
```
