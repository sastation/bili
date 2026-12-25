"""基于 Textual 的统一 TUI 交互菜单（覆盖全部 CLI 功能，异步执行不卡顿）。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Literal

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    ContentSwitcher,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    RichLog,
    Select,
    Static,
)

from bili.config import load_config, resolve_config_path, write_example_config
from bili.migration import (
    apply_claim_plan,
    apply_relink_plan,
    export_library,
    import_downfav,
    mark_ignored,
    plan_claim_existing,
    plan_relink_paths,
)
from bili.models import BiliError, ClaimPlan, ProgressEvent, RelinkPlan, RenamePlan, TagPlan
from bili.tui.context import AppContext

MENU_ITEMS: list[tuple[str, str]] = [
    ("panel-auth", "A. 账号认证"),
    ("panel-fav", "B. 收藏夹同步"),
    ("panel-dl", "C. 单视频/合集下载"),
    ("panel-audio", "D. 音频提取与规整"),
    ("panel-danmaku", "E. 弹幕直出 ASS"),
    ("panel-lib", "F. 本地索引管理"),
    ("panel-migrate", "G. 存量迁移与防重"),
    ("panel-config", "H. 配置与环境总览"),
]

ASYNC_BUTTON_IDS: tuple[str, ...] = (
    "btn-auth-status",
    "btn-auth-login",
    "btn-auth-refresh",
    "btn-fav-list",
    "btn-fav-sync",
    "btn-dl-run",
    "btn-audio-extract",
    "btn-audio-rename-preview",
    "btn-audio-rename-apply",
    "btn-audio-tag-preview",
    "btn-audio-tag-apply",
    "btn-dm-fetch",
    "btn-lib-relink-preview",
    "btn-mig-claim-preview",
)


def load_saved_tui_theme(state_path: Path) -> str | None:
    """读取上次保存的 TUI 皮肤名；文件缺失或损坏时安全返回 None。"""
    if not state_path.exists():
        return None
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    theme = raw.get("theme")
    return theme.strip() if isinstance(theme, str) and theme.strip() else None


def save_tui_theme(state_path: Path, theme_name: str) -> None:
    """原子保存当前 TUI 皮肤名至 tui_state.json。"""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps({"theme": theme_name}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(state_path)


class ConfirmQuitModal(ModalScreen[bool]):
    """后台任务执行中按退出键时弹出的确认对话框。"""

    DEFAULT_CSS = """
    ConfirmQuitModal {
        align: center middle;
        background: $background 60%;
    }
    #quit-dialog {
        width: 62;
        height: auto;
        padding: 1 2;
        border: thick $warning;
        background: $surface;
    }
    #quit-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
    }
    #quit-msg {
        margin-bottom: 1;
    }
    #quit-actions {
        height: auto;
        align: right middle;
    }
    #quit-actions Button {
        margin-left: 1;
    }
    """

    BINDINGS = [
        Binding("escape", "cancel", "继续执行", show=False),
        Binding("n", "cancel", "继续执行", show=False),
        Binding("y", "confirm", "确认退出", show=False),
    ]

    def __init__(self, task_name: str) -> None:
        super().__init__()
        self.task_name = task_name

    def compose(self) -> ComposeResult:
        with Vertical(id="quit-dialog"):
            yield Static("⚠ 后台任务正在执行中", id="quit-title")
            yield Static(
                f"当前正在执行「{self.task_name}」，直接退出可能中断当前文件写入。\n"
                "确定要立即退出吗？",
                id="quit-msg",
            )
            with Horizontal(id="quit-actions"):
                yield Button("继续执行 (Esc)", id="btn-quit-cancel", variant="primary")
                yield Button("确认退出 (y)", id="btn-quit-confirm", variant="error")

    def on_mount(self) -> None:
        self.query_one("#btn-quit-cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#btn-quit-cancel")
    def _on_cancel_clicked(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#btn-quit-confirm")
    def _on_confirm_clicked(self) -> None:
        self.dismiss(True)


class BiliApp(App[None]):
    """Bilibili 下载与管理工具统一 TUI 菜单。"""

    TITLE = "bili-manager"
    SUB_TITLE = "Bilibili 视频下载 / 音频处理 / 弹幕直出 ASS / 本地索引"

    CSS = """
    Screen {
        layout: vertical;
    }
    #status-bar {
        height: 1;
        background: $panel;
        color: $text;
        padding: 0 1;
    }
    #body {
        height: 1fr;
    }
    #sidebar {
        width: 26;
        border-right: solid $primary;
        background: $surface;
    }
    #workspace {
        width: 1fr;
        padding: 1 2;
    }
    .panel-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    .form-row {
        height: auto;
        margin-bottom: 1;
        align: left middle;
    }
    .form-label {
        width: 16;
    }
    .form-input {
        width: 1fr;
    }
    .btn-row {
        height: auto;
        margin-bottom: 1;
    }
    .btn-row Button {
        margin-right: 1;
    }
    .btn-row Button.-default {
        background: $primary-darken-2;
        color: $text;
        border: tall $primary-lighten-1;
    }
    .btn-row Button.-default:hover,
    .btn-row Button.-default:focus {
        background: $primary;
        color: $text;
        border: tall $accent;
    }
    .chk-row {
        height: auto;
        margin-bottom: 1;
    }
    .chk-row Checkbox {
        margin-right: 2;
    }
    DataTable {
        height: 1fr;
        min-height: 6;
        margin-top: 1;
    }
    #log-container {
        height: 11;
        border-top: solid $primary;
    }
    #log-container.expanded {
        height: 65%;
    }
    #log-bar {
        height: 1;
        background: $panel;
        padding: 0 1;
    }
    #task-status {
        width: 1fr;
    }
    .mini-btn {
        height: 1;
        border: none;
        min-width: 10;
        padding: 0 1;
        margin-left: 1;
        background: $primary-darken-1;
        color: $text;
    }
    .mini-btn:hover,
    .mini-btn:focus {
        background: $accent;
        color: $background;
    }
    #log-panel {
        height: 1fr;
        padding: 0 1;
    }
    #qr-view {
        height: auto;
        margin-top: 1;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("l", "toggle_log", "放大/还原日志"),
        Binding("A", "switch_panel('panel-auth')", "认证", show=False),
        Binding("B", "switch_panel('panel-fav')", "收藏夹", show=False),
        Binding("C", "switch_panel('panel-dl')", "下载", show=False),
        Binding("D", "switch_panel('panel-audio')", "音频", show=False),
        Binding("E", "switch_panel('panel-danmaku')", "弹幕", show=False),
        Binding("F", "switch_panel('panel-lib')", "索引", show=False),
        Binding("G", "switch_panel('panel-migrate')", "迁移", show=False),
        Binding("H", "switch_panel('panel-config')", "配置", show=False),
    ]

    def __init__(self, context: AppContext) -> None:
        super().__init__()
        self.ctx = context
        self._last_rename_plan: RenamePlan | None = None
        self._last_tag_plan: TagPlan | None = None
        self._last_claim_plan: ClaimPlan | None = None
        self._last_relink_plan: RelinkPlan | None = None
        self._busy_task: str | None = None
        self._log_expanded: bool = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            f"存储目录: {self.ctx.config.storage_root}  |  "
            f"数据库: {self.ctx.config.db_path.name}  |  "
            f"默认清晰度: {self.ctx.config.download.video.max_height}p  |  "
            f"认证模式: {self.ctx.config.auth.mode}",
            id="status-bar",
        )
        with Horizontal(id="body"):
            with ListView(id="sidebar"):
                for panel_id, label in MENU_ITEMS:
                    yield ListItem(Label(label), id=f"nav-{panel_id}")
            with ContentSwitcher(initial="panel-auth", id="workspace"):
                yield self._build_auth_panel()
                yield self._build_fav_panel()
                yield self._build_dl_panel()
                yield self._build_audio_panel()
                yield self._build_danmaku_panel()
                yield self._build_lib_panel()
                yield self._build_migrate_panel()
                yield self._build_config_panel()
        with Vertical(id="log-container"):
            with Horizontal(id="log-bar"):
                yield Static("✓ 就绪", id="task-status")
                yield Button("放大日志 (l)", id="btn-log-toggle", classes="mini-btn")
                yield Button("清空日志", id="btn-log-clear", classes="mini-btn")
            yield RichLog(id="log-panel", highlight=True, markup=True, wrap=True, auto_scroll=True)
        yield Footer()

    def on_mount(self) -> None:
        self._init_tables()
        self._restore_saved_theme()
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        self.log_msg(
            "info",
            "欢迎使用 bili-manager TUI，点击左侧菜单或按大写字母 A-H（Shift+A~H）切换功能。",
        )
        self.refresh_config_summary()

    def _restore_saved_theme(self) -> None:
        saved = load_saved_tui_theme(self.ctx.config.tui_state_path)
        desired = saved or self.ctx.config.tui.theme.strip()
        if not desired:
            return
        if desired in self.available_themes:
            self.theme = desired
        else:
            self.log_msg("warning", f"未找到已保存/配置的 TUI 皮肤「{desired}」，已回退默认皮肤。")

    def _on_theme_changed(self, theme: object) -> None:
        name = str(getattr(theme, "name", theme)).strip()
        if not name:
            return
        save_tui_theme(self.ctx.config.tui_state_path, name)
        self.log_msg("info", f"已保存 TUI 皮肤：{name}")

    def on_unmount(self) -> None:
        self.ctx.close()

    def _init_tables(self) -> None:
        self.query_one("#fav-table", DataTable).add_columns("ID", "收藏夹名称", "视频数")
        self.query_one("#audio-rename-table", DataTable).add_columns(
            "状态", "原路径", "新路径", "说明"
        )
        self.query_one("#lib-table", DataTable).add_columns(
            "BVID", "P", "视频状态", "音频状态", "弹幕", "UP 主", "标题"
        )
        self.query_one("#claim-table", DataTable).add_columns(
            "BVID", "匹配方式", "标题", "本地相对路径"
        )

    # ---- 8 个功能面板构建 ----

    def _build_auth_panel(self) -> VerticalScroll:
        return VerticalScroll(
            Static("账号认证与登录态管理", classes="panel-title"),
            Horizontal(
                Button("查看状态", id="btn-auth-status", variant="primary"),
                Button("扫码登录", id="btn-auth-login", variant="success"),
                Button("刷新续期", id="btn-auth-refresh"),
                classes="btn-row",
            ),
            Static(
                "点击“查看状态”检查当前登录态，或点击“扫码登录”在下方显示二维码。",
                id="auth-summary",
            ),
            Static("", id="qr-view"),
            id="panel-auth",
        )

    def _build_fav_panel(self) -> Vertical:
        return Vertical(
            Static("收藏夹列表与增量同步", classes="panel-title"),
            Horizontal(
                Label("收藏夹名/ID:", classes="form-label"),
                Input(placeholder="例如 Ai 或 1604743267", id="fav-input", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("覆盖清晰度:", classes="form-label"),
                Input(
                    placeholder="留空用默认 720p，如 1080",
                    id="fav-height",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Checkbox("仅预览 (dry-run)", value=True, id="fav-dry-run"),
                Checkbox("仅下纯音频", value=False, id="fav-audio-only"),
                Checkbox("联动弹幕 ASS", value=False, id="fav-danmaku"),
                Checkbox("联动抽音频", value=False, id="fav-extract-audio"),
                classes="chk-row",
            ),
            Horizontal(
                Button("拉取收藏夹列表", id="btn-fav-list"),
                Button("执行同步", id="btn-fav-sync", variant="primary"),
                classes="btn-row",
            ),
            DataTable(id="fav-table"),
            id="panel-fav",
        )

    def _build_dl_panel(self) -> VerticalScroll:
        return VerticalScroll(
            Static("单视频 / 多分 P / 合集下载", classes="panel-title"),
            Horizontal(
                Label("BVID / URL:", classes="form-label"),
                Input(placeholder="BV 号或完整视频链接", id="dl-target", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("分 P 范围:", classes="form-label"),
                Input(placeholder="留空全部，如 1-3,5", id="dl-pages", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("覆盖清晰度:", classes="form-label"),
                Input(
                    placeholder="留空用配置默认值，如 1080",
                    id="dl-height",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Label("输出子目录:", classes="form-label"),
                Input(placeholder="可选，如 合集名", id="dl-subdir", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Checkbox("仅预览 (dry-run)", value=True, id="dl-dry-run"),
                Checkbox("仅下纯音频", value=False, id="dl-audio-only"),
                Checkbox("联动弹幕 ASS", value=False, id="dl-danmaku"),
                Checkbox("联动抽音频", value=False, id="dl-extract-audio"),
                classes="chk-row",
            ),
            Horizontal(
                Button("开始下载", id="btn-dl-run", variant="primary"),
                classes="btn-row",
            ),
            id="panel-dl",
        )

    def _build_audio_panel(self) -> Vertical:
        return Vertical(
            Static("音频提取与文件名规整", classes="panel-title"),
            Horizontal(
                Label("目录(可选):", classes="form-label"),
                Input(
                    value=f"{self.ctx.config.audio_path}/",
                    placeholder="留空默认 audio/，支持相对子目录（如 经典歌曲/合集名）",
                    id="audio-dir",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Label("输出格式:", classes="form-label"),
                Select(
                    [
                        ("默认配置", "default"),
                        ("mp3 (2-pass loudnorm)", "mp3"),
                        ("m4a (无损)", "m4a"),
                    ],
                    value="default",
                    id="audio-format",
                ),
                classes="form-row",
            ),
            Horizontal(
                Label("自定义正则:", classes="form-label"),
                Input(
                    placeholder="可选，支持 (?P<name>...)",
                    id="audio-regex",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Checkbox("标签仅本地不联网 (--offline)", value=False, id="audio-tag-offline"),
                classes="chk-row",
            ),
            Horizontal(
                Button("提取缺失音频", id="btn-audio-extract", variant="primary"),
                Button("预览重命名", id="btn-audio-rename-preview"),
                Button("确认执行重命名", id="btn-audio-rename-apply", variant="warning"),
                Button("预览音频标签", id="btn-audio-tag-preview", variant="primary"),
                Button("确认写入标签", id="btn-audio-tag-apply", variant="warning"),
                classes="btn-row",
            ),
            DataTable(id="audio-rename-table"),
            id="panel-audio",
        )

    def _build_danmaku_panel(self) -> VerticalScroll:
        return VerticalScroll(
            Static("弹幕抓取与直出 ASS 字幕（零 XML 落盘）", classes="panel-title"),
            Horizontal(
                Label("BVID / URL:", classes="form-label"),
                Input(placeholder="BV 号或视频链接", id="dm-target", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("分 P 序号:", classes="form-label"),
                Input(value="1", id="dm-page", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("弹幕模式:", classes="form-label"),
                Select(
                    [("当前弹幕", "current"), ("历史弹幕（断点续抓）", "history")],
                    value="current",
                    id="dm-mode",
                ),
                classes="form-row",
            ),
            Horizontal(
                Label("起始日期:", classes="form-label"),
                Input(placeholder="历史模式 YYYY-MM-DD", id="dm-from", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("结束日期:", classes="form-label"),
                Input(placeholder="历史模式 YYYY-MM-DD", id="dm-to", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Button("抓取并生成 ASS", id="btn-dm-fetch", variant="primary"),
                classes="btn-row",
            ),
            id="panel-danmaku",
        )

    def _build_lib_panel(self) -> Vertical:
        return Vertical(
            Static("本地 SQLite 索引管理", classes="panel-title"),
            Horizontal(
                Label("关键词:", classes="form-label"),
                Input(placeholder="标题或 BVID", id="lib-keyword", classes="form-input"),
                Label("UP 主:", classes="form-label"),
                Input(placeholder="UP 主名称", id="lib-uploader", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("收藏夹:", classes="form-label"),
                Input(placeholder="收藏夹名或 ID", id="lib-fav", classes="form-input"),
                Label("导出路径:", classes="form-label"),
                Input(value="export.txt", id="lib-export-path", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Label("忽略 BVID:", classes="form-label"),
                Input(
                    placeholder="手动标记忽略的 BV 号",
                    id="lib-ignore-bvid",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Checkbox(
                    "确认重连时同时重置缺失记录为未下载（允许重下）",
                    value=False,
                    id="lib-relink-clean-missing",
                ),
                classes="chk-row",
            ),
            Horizontal(
                Button("查询索引", id="btn-lib-query", variant="primary"),
                Button("导出清单", id="btn-lib-export"),
                Button("标记忽略", id="btn-lib-ignore", variant="warning"),
                Button("预览路径重连", id="btn-lib-relink-preview"),
                Button("确认重连路径", id="btn-lib-relink-apply", variant="warning"),
                classes="btn-row",
            ),
            DataTable(id="lib-table"),
            id="panel-lib",
        )

    def _build_migrate_panel(self) -> Vertical:
        return Vertical(
            Static("存量迁移与三层防重复下载", classes="panel-title"),
            Horizontal(
                Label("downfav.list:", classes="form-label"),
                Input(
                    value="legacy/downfav.list",
                    id="mig-downfav-path",
                    classes="form-input",
                ),
                classes="form-row",
            ),
            Horizontal(
                Label("认领收藏夹:", classes="form-label"),
                Input(placeholder="收藏夹名称或 ID", id="mig-fav", classes="form-input"),
                Label("扫描目录:", classes="form-label"),
                Input(placeholder="留空用默认目录", id="mig-scan-dir", classes="form-input"),
                classes="form-row",
            ),
            Horizontal(
                Button("导入 downfav.list", id="btn-mig-import", variant="primary"),
                Button("预览存量认领", id="btn-mig-claim-preview"),
                Button("确认认领入库", id="btn-mig-claim-apply", variant="warning"),
                classes="btn-row",
            ),
            DataTable(id="claim-table"),
            id="panel-migrate",
        )

    def _build_config_panel(self) -> VerticalScroll:
        return VerticalScroll(
            Static("配置与运行环境总览", classes="panel-title"),
            Horizontal(
                Button("刷新总览", id="btn-cfg-refresh", variant="primary"),
                Button("生成配置模板", id="btn-cfg-init"),
                classes="btn-row",
            ),
            Static("", id="config-summary"),
            id="panel-config",
        )

    # ---- 导航与日志辅助 ----

    def action_switch_panel(self, panel_id: str) -> None:
        self.query_one("#workspace", ContentSwitcher).current = panel_id
        sidebar = self.query_one("#sidebar", ListView)
        for idx, (pid, _) in enumerate(MENU_ITEMS):
            if pid == panel_id:
                if sidebar.index != idx:
                    sidebar.index = idx
                break
        if self._busy_task is None and self._log_expanded:
            self.set_log_expanded(False)

    def set_log_expanded(self, expanded: bool) -> None:
        self._log_expanded = expanded
        container = self.query_one("#log-container", Vertical)
        toggle_btn = self.query_one("#btn-log-toggle", Button)
        if expanded:
            container.add_class("expanded")
            toggle_btn.label = "还原日志 (l)"
        else:
            container.remove_class("expanded")
            toggle_btn.label = "放大日志 (l)"

    def action_toggle_log(self) -> None:
        self.set_log_expanded(not self._log_expanded)

    def _handle_quit_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self.exit()
        else:
            self.log_msg("info", "已取消退出，继续执行后台任务。")

    async def action_quit(self) -> None:
        if self._busy_task is None:
            self.exit()
            return
        if isinstance(self.screen, ConfirmQuitModal):
            return
        self.push_screen(ConfirmQuitModal(self._busy_task), self._handle_quit_confirm)

    def clear_log(self) -> None:
        self.query_one("#log-panel", RichLog).clear()

    def _set_async_buttons_disabled(self, disabled: bool) -> None:
        for btn_id in ASYNC_BUTTON_IDS:
            self.query_one(f"#{btn_id}", Button).disabled = disabled

    def _begin_task(self, task_name: str, *, expand_log: bool = False) -> bool:
        if self._busy_task is not None:
            self.log_msg(
                "warning",
                f"当前正在执行「{self._busy_task}」，请等待完成后再操作。",
            )
            return False
        self._busy_task = task_name
        self._set_async_buttons_disabled(True)
        self.query_one("#task-status", Static).update(f"⏳ 正在执行：{task_name}...")
        self.log_msg("info", f"▶ 正在执行：{task_name}...")
        if expand_log:
            self.set_log_expanded(True)
        return True

    def _end_task(self, task_name: str) -> None:
        self._busy_task = None
        self._set_async_buttons_disabled(False)
        self.query_one("#task-status", Static).update(f"✓ 就绪（上次完成：{task_name}）")

    @on(ListView.Selected, "#sidebar")
    def handle_nav_selected(self, event: ListView.Selected) -> None:
        item_id = event.item.id or ""
        if item_id.startswith("nav-"):
            self.action_switch_panel(item_id.removeprefix("nav-"))

    def log_msg(self, level: str, message: str) -> None:
        color = {
            "info": "white",
            "warning": "yellow",
            "error": "red",
            "success": "green",
        }.get(level, "white")
        self.query_one("#log-panel", RichLog).write(f"[{color}]{message}[/{color}]")

    def log_error_list(
        self,
        errors: list[str],
        *,
        title: str = "失败明细（可按以下清单手工处理）",
    ) -> None:
        if not errors:
            return
        self.log_msg("error", f"━━ {title}（共 {len(errors)} 项）━━")
        for idx, err in enumerate(errors, start=1):
            self.log_msg("error", f"  {idx}. {err}")

    def _emit_from_worker(self, event: ProgressEvent) -> None:
        self.call_from_thread(self.log_msg, event.level, event.message)

    def _parse_opt_int(self, raw: str) -> int | None:
        text = raw.strip()
        if not text:
            return None
        return int(text)

    def _resolve_audio_dir(self, dir_raw: str) -> Path | None:
        """解析音频目录输入：相对子目录统一相对于 config.audio_path 解析。"""
        raw = dir_raw.strip()
        if not raw:
            return None
        p = Path(raw).expanduser()
        if not p.is_absolute():
            return self.ctx.config.audio_path / p
        return p

    # ---- 按钮事件路由 ----

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-log-toggle":
            self.action_toggle_log()
        elif bid == "btn-log-clear":
            self.clear_log()
        elif bid == "btn-auth-status":
            if self._begin_task("查看认证状态"):
                self._worker_auth_status()
        elif bid == "btn-auth-login":
            if self._begin_task("扫码登录"):
                self._worker_auth_login()
        elif bid == "btn-auth-refresh":
            if self._begin_task("刷新登录态"):
                self._worker_auth_refresh()
        elif bid == "btn-fav-list":
            if self._begin_task("拉取收藏夹列表"):
                self._worker_fav_list()
        elif bid == "btn-fav-sync":
            fav = self.query_one("#fav-input", Input).value.strip()
            height_raw = self.query_one("#fav-height", Input).value.strip()
            dry_run = self.query_one("#fav-dry-run", Checkbox).value
            audio_only = self.query_one("#fav-audio-only", Checkbox).value
            dm = self.query_one("#fav-danmaku", Checkbox).value
            ext_audio = self.query_one("#fav-extract-audio", Checkbox).value
            if not fav:
                self.log_msg("warning", "请先输入收藏夹名称或 ID。")
                return
            if self._begin_task(f"同步收藏夹「{fav}」", expand_log=True):
                self._worker_fav_sync(fav, height_raw, dry_run, audio_only, dm, ext_audio)
        elif bid == "btn-dl-run":
            target = self.query_one("#dl-target", Input).value.strip()
            pages = self.query_one("#dl-pages", Input).value.strip()
            height_raw = self.query_one("#dl-height", Input).value.strip()
            subdir = self.query_one("#dl-subdir", Input).value.strip()
            dry_run = self.query_one("#dl-dry-run", Checkbox).value
            audio_only = self.query_one("#dl-audio-only", Checkbox).value
            dm = self.query_one("#dl-danmaku", Checkbox).value
            ext_audio = self.query_one("#dl-extract-audio", Checkbox).value
            if not target:
                self.log_msg("warning", "请输入 BVID 或视频链接。")
                return
            if self._begin_task(f"下载 {target}", expand_log=True):
                self._worker_dl_run(
                    target, pages, height_raw, subdir, dry_run, audio_only, dm, ext_audio
                )
        elif bid == "btn-audio-extract":
            dir_raw = self.query_one("#audio-dir", Input).value.strip()
            target_dir = self._resolve_audio_dir(dir_raw)
            if target_dir is None or target_dir.resolve() == self.ctx.config.audio_path.resolve():
                self.log_msg(
                    "warning",
                    "请先在目录框中指定具体的子目录名（如 经典歌曲），"
                    "避免在 audio/ 根目录误扫全库。",
                )
                return
            fmt_val = str(self.query_one("#audio-format", Select).value)
            if self._begin_task("批量提取音频", expand_log=True):
                self._worker_audio_extract(target_dir, fmt_val)
        elif bid == "btn-audio-rename-preview":
            dir_raw = self.query_one("#audio-dir", Input).value.strip()
            regex_raw = self.query_one("#audio-regex", Input).value.strip()
            if self._begin_task("预览音频重命名"):
                self._worker_audio_rename_preview(dir_raw, regex_raw)
        elif bid == "btn-audio-rename-apply":
            if self._begin_task("执行音频重命名"):
                self._worker_audio_rename_apply()
        elif bid == "btn-audio-tag-preview":
            dir_raw = self.query_one("#audio-dir", Input).value.strip()
            offline = self.query_one("#audio-tag-offline", Checkbox).value
            if self._begin_task("预览音频标签", expand_log=True):
                self._worker_audio_tag_preview(dir_raw, offline)
        elif bid == "btn-audio-tag-apply":
            if not self._last_tag_plan:
                self.log_msg("warning", "请先点击“预览音频标签”并核对识别结果。")
                return
            if self._begin_task("写入音频标签", expand_log=True):
                self._worker_audio_tag_apply()
        elif bid == "btn-dm-fetch":
            target = self.query_one("#dm-target", Input).value.strip()
            page_raw = self.query_one("#dm-page", Input).value.strip() or "1"
            mode = str(self.query_one("#dm-mode", Select).value)
            date_from = self.query_one("#dm-from", Input).value.strip() or None
            date_to = self.query_one("#dm-to", Input).value.strip() or None
            if not target:
                self.log_msg("warning", "请输入 BVID 或视频链接。")
                return
            if self._begin_task(f"抓取弹幕 {target}", expand_log=True):
                self._worker_dm_fetch(target, page_raw, mode, date_from, date_to)
        elif bid == "btn-lib-query":
            self.run_lib_query()
        elif bid == "btn-lib-export":
            self.run_lib_export()
        elif bid == "btn-lib-ignore":
            self.run_lib_ignore()
        elif bid == "btn-lib-relink-preview":
            if self._begin_task("扫描断链路径", expand_log=True):
                self._worker_relink_preview()
        elif bid == "btn-lib-relink-apply":
            self.run_relink_apply()
        elif bid == "btn-mig-import":
            self.run_mig_import()
        elif bid == "btn-mig-claim-preview":
            fav = self.query_one("#mig-fav", Input).value.strip()
            scan_raw = self.query_one("#mig-scan-dir", Input).value.strip()
            if not fav:
                self.log_msg("warning", "请输入要对账认领的收藏夹名称或 ID。")
                return
            if self._begin_task(f"预览存量认领「{fav}」"):
                self._worker_claim_preview(fav, scan_raw)
        elif bid == "btn-mig-claim-apply":
            self.run_claim_apply()
        elif bid == "btn-cfg-refresh":
            self.refresh_config_summary()
        elif bid == "btn-cfg-init":
            self.run_cfg_init()

    # ---- 同步轻量操作（直接更新 UI，方便交互与测试） ----

    def refresh_config_summary(self) -> None:
        cfg = self.ctx.config
        ffmpeg = shutil.which("ffmpeg") or "未检测到"
        st = self.ctx.db.stats()
        summary = "\n".join(
            [
                f"配置文件路径: {cfg.config_path or '（未指定，使用默认值）'}",
                f"存储根目录: {cfg.storage_root}",
                f"数据库路径: {cfg.db_path}",
                f"视频默认上限: {cfg.download.video.max_height}p | "
                f"编码优先级: {list(cfg.download.video.codec_preference)} | "
                f"容器: {cfg.download.video.container}",
                f"音频默认格式: {cfg.audio.output_format} | "
                f"MP3 音质: {cfg.audio.mp3_quality} | "
                f"loudnorm: {cfg.audio.loudnorm_i} LUFS / TP={cfg.audio.loudnorm_tp}",
                f"弹幕样式: {cfg.danmaku.ass.font_name} {cfg.danmaku.ass.font_size}pt "
                f"alpha={cfg.danmaku.ass.alpha}",
                f"ffmpeg: {ffmpeg}",
                f"TUI 皮肤: {self.theme}（Ctrl+P 可切换并自动保存）",
                f"索引统计: 总计 {st['total']} | 视频完成 {st['video_done']} | "
                f"音频完成 {st['audio_done']} | 弹幕 {st['with_ass']} | "
                f"失效 {st['invalid']} | 忽略 {st['ignored']}",
            ]
        )
        self.query_one("#config-summary", Static).update(summary)
        self.log_msg("info", "已刷新配置与环境总览。")

    def run_cfg_init(self) -> None:
        cfg_path = resolve_config_path(self.ctx.config.config_path)
        try:
            written = write_example_config(cfg_path, storage_root=self.ctx.config.storage_root)
            self.log_msg("success", f"已生成配置模板：{written}")
        except BiliError as exc:
            self.log_msg("warning", str(exc))

    def run_lib_query(self) -> None:
        keyword = self.query_one("#lib-keyword", Input).value.strip()
        uploader = self.query_one("#lib-uploader", Input).value.strip()
        fav = self.query_one("#lib-fav", Input).value.strip()
        items = self.ctx.db.query_items(keyword=keyword, uploader=uploader, fav=fav, limit=100)
        table = self.query_one("#lib-table", DataTable)
        table.clear()
        for item in items:
            table.add_row(
                item.bvid,
                str(item.page),
                item.video_status,
                item.audio_status,
                "有" if item.ass_rel_path else "-",
                item.uploader,
                item.title[:40],
            )
        self.log_msg("info", f"索引查询完成，匹配 {len(items)} 条记录。")

    def run_lib_export(self) -> None:
        out_raw = self.query_one("#lib-export-path", Input).value.strip() or "export.txt"
        count = export_library(self.ctx.db, Path(out_raw))
        self.log_msg("success", f"已导出 {count} 条记录至：{out_raw}")

    def run_lib_ignore(self) -> None:
        bvid = self.query_one("#lib-ignore-bvid", Input).value.strip()
        if not bvid:
            self.log_msg("warning", "请先输入要忽略的 BVID。")
            return
        mark_ignored(self.ctx.db, bvid, 1, note="TUI 手动忽略")
        self.log_msg("success", f"已标记忽略：{bvid}")
        self.run_lib_query()

    def run_mig_import(self) -> None:
        path_raw = self.query_one("#mig-downfav-path", Input).value.strip()
        try:
            parsed, inserted, skipped = import_downfav(self.ctx.db, path_raw)
            self.log_msg(
                "success",
                f"导入完成：解析 {parsed} 条，新增 {inserted} 条，已存在跳过 {skipped} 条。",
            )
            self.refresh_config_summary()
        except BiliError as exc:
            self.log_msg("error", f"导入失败：{exc}")

    def run_claim_apply(self) -> None:
        if not self._last_claim_plan:
            self.log_msg("warning", "请先点击“预览存量认领”查看匹配结果。")
            return
        applied = apply_claim_plan(self.ctx.db, self._last_claim_plan)
        self.log_msg("success", f"已认领入库 {applied} 条记录。")
        self._last_claim_plan = None

    def run_relink_apply(self) -> None:
        if not self._last_relink_plan:
            self.log_msg("warning", "请先点击“预览路径重连”扫描断链路径。")
            return
        clean_missing = self.query_one("#lib-relink-clean-missing", Checkbox).value
        missing = sum(1 for e in self._last_relink_plan.entries if e.status == "missing")
        try:
            relinked, reset_count = apply_relink_plan(
                self.ctx.db,
                self._last_relink_plan,
                config=self.ctx.config,
                clean_missing=clean_missing,
            )
        except BiliError as exc:
            self.log_msg("error", f"路径重连失败：{exc}")
            return
        self.log_msg(
            "success",
            f"已重连更新 {relinked} 条，已重置缺失记录 {reset_count} 条。",
        )
        if not clean_missing and missing > 0:
            self.log_msg(
                "warning",
                f"另有 {missing} 条缺失记录未处理，如需允许重下请勾选复选框后再确认。",
            )
        self._last_relink_plan = None
        self.run_lib_query()

    # ---- 后台异步 Workers（耗时任务不阻塞界面） ----

    @work(thread=True)
    def _worker_auth_status(self) -> None:
        task_name = "查看认证状态"
        try:
            st = self.ctx.auth.status()
            text = (
                f"模式：{st.mode} | 状态：{'已登录' if st.logged_in else '未登录/失效'}\n"
                f"账号：{st.username or '-'} (UID: {st.mid or '-'}) | 会员：{st.vip_label or '-'}\n"
                f"说明：{st.message}"
            )
            self.call_from_thread(self.query_one("#auth-summary", Static).update, text)
            self.call_from_thread(self.log_msg, "info", f"认证检查：{st.message}")
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"认证检查失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_auth_login(self) -> None:
        task_name = "扫码登录"
        try:
            self.ctx.auth.login_qrcode(
                on_qrcode=lambda url, art: (
                    self.call_from_thread(self.query_one("#qr-view", Static).update, art),
                    self.call_from_thread(self.log_msg, "info", f"请扫码登录：{url}"),
                ),
                on_status=lambda msg: self.call_from_thread(self.log_msg, "info", msg),
            )
            self.call_from_thread(self.log_msg, "success", "扫码登录成功！")
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"扫码登录失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_auth_refresh(self) -> None:
        task_name = "刷新登录态"
        try:
            self.ctx.auth.refresh()
            self.call_from_thread(self.log_msg, "success", "登录态检查/续期完成。")
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"刷新失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_fav_list(self) -> None:
        task_name = "拉取收藏夹列表"
        try:
            folders = self.ctx.downloader.list_favorites()

            def _update() -> None:
                tbl = self.query_one("#fav-table", DataTable)
                tbl.clear()
                for f in folders:
                    tbl.add_row(f.media_id, f.title, str(f.media_count))
                self.log_msg("success", f"已拉取 {len(folders)} 个收藏夹。")

            self.call_from_thread(_update)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"拉取收藏夹失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_fav_sync(
        self,
        fav: str,
        height_raw: str,
        dry_run: bool,
        audio_only: bool,
        dm: bool,
        ext_audio: bool,
    ) -> None:
        task_name = f"同步收藏夹「{fav}」"
        try:
            max_h = self._parse_opt_int(height_raw)
            summary = self.ctx.downloader.sync_favorite(
                fav,
                dry_run=dry_run,
                audio_only=audio_only,
                max_height=max_h,
                write_danmaku=dm or None,
                extract_audio=ext_audio or None,
                on_progress=self._emit_from_worker,
            )
            level = "warning" if summary.errors else "success"
            msg = (
                f"同步完成：下载={summary.downloaded} 跳过={summary.skipped} "
                f"失败={summary.failed}"
            )
            if summary.errors and summary.failed == 0:
                msg += f"（另有 {len(summary.errors)} 项联动异常）"
            self.call_from_thread(self.log_msg, level, msg)
            self.call_from_thread(self.log_error_list, summary.errors)
        except (BiliError, ValueError) as exc:
            self.call_from_thread(self.log_msg, "error", f"同步失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_dl_run(
        self,
        target: str,
        pages: str,
        height_raw: str,
        subdir: str,
        dry_run: bool,
        audio_only: bool,
        dm: bool,
        ext_audio: bool,
    ) -> None:
        task_name = f"下载 {target}"
        try:
            max_h = self._parse_opt_int(height_raw)
            summary = self.ctx.downloader.download_target(
                target,
                pages_spec=pages,
                dry_run=dry_run,
                audio_only=audio_only,
                max_height=max_h,
                write_danmaku=dm or None,
                extract_audio=ext_audio or None,
                out_subdir=subdir,
                on_progress=self._emit_from_worker,
            )
            level = "warning" if summary.errors else "success"
            msg = (
                f"任务完成：下载={summary.downloaded} 跳过={summary.skipped} "
                f"失败={summary.failed}"
            )
            if summary.errors and summary.failed == 0:
                msg += f"（另有 {len(summary.errors)} 项联动异常）"
            self.call_from_thread(self.log_msg, level, msg)
            self.call_from_thread(self.log_error_list, summary.errors)
        except (BiliError, ValueError) as exc:
            self.call_from_thread(self.log_msg, "error", f"下载失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_audio_extract(self, target_dir: Path, fmt_val: str) -> None:
        task_name = "批量提取音频"
        fmt = None if fmt_val == "default" else fmt_val
        try:
            res = self.ctx.audio.batch_extract(
                target_dir=target_dir,
                missing_only=False,
                output_format=fmt,
                on_progress=self._emit_from_worker,
            )
            self.call_from_thread(
                self.log_msg,
                "warning" if res.errors else "success",
                f"音频提取完成：成功={res.processed} 跳过={res.skipped} 失败={res.failed}",
            )
            self.call_from_thread(self.log_error_list, res.errors)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"音频提取失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_audio_rename_preview(self, dir_raw: str, regex_raw: str) -> None:
        task_name = "预览音频重命名"
        try:
            target_dir = self._resolve_audio_dir(dir_raw)
            plan = self.ctx.audio.plan_rename(
                target_dir=target_dir,
                custom_regex=regex_raw or None,
            )
            self._last_rename_plan = plan

            def _update() -> None:
                tbl = self.query_one("#audio-rename-table", DataTable)
                tbl.clear(columns=True)
                tbl.add_columns("状态", "原路径", "新路径", "说明")
                for e in plan.entries:
                    tbl.add_row(e.status, e.old_rel_path, e.new_rel_path, e.reason)
                ok = sum(1 for e in plan.entries if e.status == "ok")
                self.log_msg(
                    "info",
                    f"重命名预览完成：可重命名 {ok} 项，请核对后点击“确认执行重命名”。",
                )

            self.call_from_thread(_update)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"重命名预览失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_audio_rename_apply(self) -> None:
        task_name = "执行音频重命名"
        try:
            if not self._last_rename_plan:
                self.call_from_thread(self.log_msg, "warning", "请先点击“预览重命名”。")
                return
            renamed = self.ctx.audio.apply_rename(self._last_rename_plan)
            self._last_rename_plan = None
            self.call_from_thread(
                self.log_msg, "success", f"已重命名 {renamed} 个文件并同步 SQLite。"
            )
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"重命名执行失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_audio_tag_preview(self, dir_raw: str, offline: bool) -> None:
        task_name = "预览音频标签"
        try:
            target_dir = self._resolve_audio_dir(dir_raw)
            plan = self.ctx.tagger.plan_tags(
                target_dir=target_dir,
                offline=offline,
                on_progress=self._emit_from_worker,
            )
            self._last_tag_plan = plan

            def _update() -> None:
                tbl = self.query_one("#audio-rename-table", DataTable)
                tbl.clear(columns=True)
                tbl.add_columns("状态", "文件", "当前标签", "识别歌名", "识别歌手", "来源/说明")
                for e in plan.entries:
                    cur = f"{e.current_title or '-'} / {e.current_artist or '-'}"
                    src_desc = f"{e.source}: {e.reason}" if e.source else e.reason
                    tbl.add_row(
                        e.status,
                        e.rel_path,
                        cur,
                        e.new_title or "-",
                        e.new_artist or "-",
                        src_desc,
                    )
                matched = sum(1 for e in plan.entries if e.status == "matched")
                unchanged = sum(1 for e in plan.entries if e.status == "unchanged")
                unmatched = sum(1 for e in plan.entries if e.status == "unmatched")
                self.log_msg(
                    "info",
                    f"标签预览完成：扫描 {plan.scanned}，待写入 {matched}，"
                    f"已一致 {unchanged}，未匹配 {unmatched}；核对后点击“确认写入标签”。",
                )
                for warn in plan.warnings:
                    self.log_msg("warning", f"联网告警：{warn}")

            self.call_from_thread(_update)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"标签预览失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_audio_tag_apply(self) -> None:
        task_name = "写入音频标签"
        try:
            plan = self._last_tag_plan
            if not plan:
                self.call_from_thread(self.log_msg, "warning", "请先点击“预览音频标签”。")
                return
            res = self.ctx.tagger.apply_tags(plan, on_progress=self._emit_from_worker)
            self._last_tag_plan = None
            self.call_from_thread(
                self.log_msg,
                "warning" if res.errors else "success",
                f"标签写入完成（ID3v2.3）：成功 {res.updated}，失败 {res.failed}",
            )
            self.call_from_thread(self.log_error_list, res.errors)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"标签写入失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_dm_fetch(
        self,
        target: str,
        page_raw: str,
        mode: str,
        date_from: str | None,
        date_to: str | None,
    ) -> None:
        task_name = f"抓取弹幕 {target}"
        try:
            page_num = int(page_raw)
            if mode == "history":
                res = self.ctx.danmaku.fetch_history_ass(
                    target,
                    page=page_num,
                    date_from=date_from,
                    date_to=date_to,
                    on_progress=self._emit_from_worker,
                )
            else:
                res = self.ctx.danmaku.fetch_current_ass(
                    target,
                    page=page_num,
                    on_progress=self._emit_from_worker,
                )
            self.call_from_thread(
                self.log_msg,
                "success",
                f"弹幕 ASS 生成成功（{res.event_count} 条）：{res.ass_rel_path}",
            )
        except (BiliError, ValueError) as exc:
            self.call_from_thread(self.log_msg, "error", f"弹幕抓取失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_claim_preview(self, fav: str, scan_raw: str) -> None:
        task_name = f"预览存量认领「{fav}」"
        try:
            media_type: Literal["video", "audio"] = "video"
            plan = plan_claim_existing(
                self.ctx.db,
                self.ctx.api,
                self.ctx.config,
                self.ctx.downloader,
                fav,
                scan_dir=scan_raw or None,
                media_type=media_type,
            )
            self._last_claim_plan = plan

            def _update() -> None:
                tbl = self.query_one("#claim-table", DataTable)
                tbl.clear()
                for entry in plan.entries:
                    tbl.add_row(
                        entry.bvid, entry.match_type, entry.title[:32], entry.rel_path or "-"
                    )
                ok = sum(1 for e in plan.entries if e.match_type in {"exact", "prefix"})
                self.log_msg(
                    "info",
                    f"存量对账预览完成：可认领 {ok} 条，确认后点击“确认认领入库”。",
                )

            self.call_from_thread(_update)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"对账预览失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)

    @work(thread=True)
    def _worker_relink_preview(self) -> None:
        task_name = "扫描断链路径"
        try:
            plan = plan_relink_paths(self.ctx.db, self.ctx.config)
            self._last_relink_plan = plan

            def _update() -> None:
                if not plan.entries:
                    self.log_msg("success", "未发现断链路径，所有索引路径均有效。")
                    return
                for e in plan.entries:
                    target = e.new_rel_path or "-"
                    level = "success" if e.status == "matched" else "warning"
                    self.log_msg(
                        level,
                        f"[{e.status}] {e.bvid} P{e.page} ({e.media_type}): "
                        f"{e.old_rel_path} -> {target}（{e.reason}）",
                    )
                matched = sum(1 for e in plan.entries if e.status == "matched")
                missing = sum(1 for e in plan.entries if e.status == "missing")
                self.log_msg(
                    "info",
                    f"扫描完成：发现 {len(plan.entries)} 条断链"
                    f"（可重连 {matched} 条，缺失 {missing} 条）；"
                    "如需同时重置缺失记录请先勾选复选框，再点击“确认重连路径”。",
                )

            self.call_from_thread(_update)
        except BiliError as exc:
            self.call_from_thread(self.log_msg, "error", f"扫描断链路径失败：{exc}")
        finally:
            self.call_from_thread(self._end_task, task_name)


def launch_tui(config_path: Path | None = None) -> None:
    cfg = load_config(config_path)
    ctx = AppContext.create(cfg)
    BiliApp(ctx).run()
