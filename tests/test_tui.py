"""TUI 交互菜单无头自动化测试与 CLI 入口路由测试。"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

from textual.containers import Vertical
from textual.widgets import Button, Checkbox, ContentSwitcher, DataTable, Input, Static
from typer.testing import CliRunner

from bili.api import BiliApiClient
from bili.audio import AudioService
from bili.auth import AuthManager
from bili.cli import app
from bili.config import AppConfig, NetworkConfig
from bili.danmaku import DanmakuService
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.tagger import TagService
from bili.tui.app import BiliApp, ConfirmQuitModal
from bili.tui.context import AppContext

runner = CliRunner()


def _make_ctx(app_config: AppConfig, db: MediaDatabase) -> AppContext:
    api = BiliApiClient(NetworkConfig(min_interval_sec=0))
    auth = AuthManager(app_config, api)
    audio = AudioService(app_config, db, api)
    danmaku = DanmakuService(app_config, db, api, auth)
    tagger = TagService(app_config, db)
    dl = Downloader(app_config, db, api, auth)
    return AppContext(
        config=app_config,
        db=db,
        api=api,
        auth=auth,
        downloader=dl,
        audio=audio,
        danmaku=danmaku,
        tagger=tagger,
        owns_resources=False,
    )


def test_tui_navigation_and_core_workflows(app_config: AppConfig, db: MediaDatabase) -> None:
    downfav = Path(__file__).resolve().parent.parent / "legacy" / "downfav.list"
    audio_dir = app_config.audio_path
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "【合集】《星夜》.mp3").write_bytes(b"mp3")

    ctx = _make_ctx(app_config, db)
    tui = BiliApp(ctx)

    async def _run() -> None:
        async with tui.run_test(size=(120, 40)) as pilot:
            switcher = tui.query_one("#workspace", ContentSwitcher)
            assert switcher.current == "panel-auth"

            from textual.widgets import ListView

            # 数字键与小写字母均不得误触发面板切换
            await pilot.press("2")
            await pilot.press("4")
            await pilot.press("b")
            await pilot.press("g")
            assert switcher.current == "panel-auth"

            # 大写字母快捷键切换并同步左侧菜单高亮
            await pilot.press("G")
            assert switcher.current == "panel-migrate"
            assert tui.query_one("#sidebar", ListView).index == 6

            # 在 TUI 中触发 downfav.list 导入
            tui.query_one("#mig-downfav-path", Input).value = str(downfav)
            tui.run_mig_import()
            assert db.stats()["total"] == 160

            # 切换至本地索引面板并执行查询与路径重连
            await pilot.press("F")
            assert switcher.current == "panel-lib"
            tui.run_lib_query()
            lib_table = tui.query_one("#lib-table", DataTable)
            assert lib_table.row_count == 100

            moved_audio = app_config.audio_path / "经典歌曲" / "xyz" / "歌1.mp3"
            moved_audio.parent.mkdir(parents=True, exist_ok=True)
            moved_audio.write_bytes(b"mp3")
            db.update_audio_status("BV1tuiRelink", 1, "downloaded", "audio/xyz/歌1.mp3", "mp3")
            db.update_audio_status("BV1tuiMissing", 1, "downloaded", "audio/gone/删掉.mp3", "mp3")
            await pilot.click("#btn-lib-relink-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert db.get_item("BV1tuiRelink", 1).audio_rel_path == "audio/xyz/歌1.mp3"  # type: ignore[union-attr]
            # 预览完成后按 l 还原日志区，默认未勾选时只重连 matched，不重置 missing
            await pilot.press("l")
            await pilot.click("#btn-lib-relink-apply")
            await pilot.pause(0.1)
            assert (
                db.get_item("BV1tuiRelink", 1).audio_rel_path  # type: ignore[union-attr]
                == "audio/经典歌曲/xyz/歌1.mp3"
            )
            assert db.get_item("BV1tuiMissing", 1).audio_status == "downloaded"  # type: ignore[union-attr]

            # 勾选“同时重置缺失记录”后重新预览并确认，全空记录自动清除
            tui.query_one("#lib-relink-clean-missing", Checkbox).value = True
            await pilot.click("#btn-lib-relink-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            await pilot.press("l")
            await pilot.click("#btn-lib-relink-apply")
            await pilot.pause(0.1)
            assert db.get_item("BV1tuiMissing", 1) is None

            # 切换至音频面板执行标签预览/写入流程
            await pilot.press("D")
            assert switcher.current == "panel-audio"
            audio_dir_input = tui.query_one("#audio-dir", Input)
            assert audio_dir_input.value == f"{app_config.audio_path}/"
            assert tui._resolve_audio_dir("") is None
            assert tui._resolve_audio_dir(audio_dir_input.value) == app_config.audio_path
            assert (
                tui._resolve_audio_dir("经典歌曲/合集A")
                == app_config.audio_path / "经典歌曲/合集A"
            )
            assert tui._resolve_audio_dir("/tmp/custom_audio") == Path("/tmp/custom_audio")
            tag_table = tui.query_one("#audio-tag-table", DataTable)

            # 未先预览标签直接点击“确认写入标签”应被拦截
            assert tui._last_tag_plan is None
            await pilot.click("#btn-audio-tag-apply")
            await pilot.pause(0.1)
            assert tui._busy_task is None

            # 勾选“仅本地不联网”后预览标签
            tui.query_one("#audio-tag-offline", Checkbox).value = True
            await pilot.click("#btn-audio-tag-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert tui._last_tag_plan is not None
            assert tag_table.row_count == 2
            await pilot.press("l")
            await pilot.click("#btn-audio-tag-apply")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert tui._last_tag_plan is None

            # 切换至配置面板检查总览信息
            await pilot.press("H")
            assert switcher.current == "panel-config"
            tui.refresh_config_summary()
            summary = str(tui.query_one("#config-summary", Static).render())
            assert "720p" in summary
            assert "总计 161" in summary

            await pilot.press("q")

    asyncio.run(_run())
    ctx.api.close()


def test_tui_log_expand_clear_and_task_lock(app_config: AppConfig, db: MediaDatabase) -> None:
    gate = threading.Event()
    started = threading.Event()
    call_count = {"n": 0}
    should_fail = {"flag": False}

    class _SlowDownloader(Downloader):
        def download_target(self, target: str, **kwargs):  # type: ignore[override]
            call_count["n"] += 1
            started.set()
            gate.wait(timeout=3.0)
            if should_fail["flag"]:
                from bili.models import BiliError

                raise BiliError("模拟异常")
            from bili.models import DownloadSummary

            return DownloadSummary(downloaded=1)

    ctx = _make_ctx(app_config, db)
    ctx.downloader = _SlowDownloader(app_config, db, ctx.api, ctx.auth)
    tui = BiliApp(ctx)

    async def _run() -> None:
        async with tui.run_test(size=(120, 40)) as pilot:
            log_box = tui.query_one("#log-container", Vertical)
            toggle_btn = tui.query_one("#btn-log-toggle", Button)
            dl_btn = tui.query_one("#btn-dl-run", Button)
            status = tui.query_one("#task-status", Static)

            # 1. 手动按 l 快捷键与点击按钮切换放大/还原
            assert not log_box.has_class("expanded")
            await pilot.press("l")
            assert log_box.has_class("expanded")
            assert "还原日志" in str(toggle_btn.label)
            await pilot.click("#btn-log-toggle")
            assert not log_box.has_class("expanded")
            assert "放大日志" in str(toggle_btn.label)

            # 清空日志不报错
            await pilot.click("#btn-log-clear")

            # 2. 启动长任务：自动放大日志、禁用按钮、防重入拦截
            await pilot.press("C")
            tui.query_one("#dl-target", Input).value = "BV1test000001"
            await pilot.click("#btn-dl-run")
            await pilot.pause(0.1)
            assert started.is_set()
            assert log_box.has_class("expanded")
            assert dl_btn.disabled is True
            assert "⏳" in str(status.render())

            # 再次调用 _begin_task 应被拦截，不重入
            assert tui._begin_task("重复任务") is False
            assert call_count["n"] == 1

            # 放行完成：按钮解锁、状态恢复 ✓
            gate.set()
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert dl_btn.disabled is False
            assert "✓" in str(status.render())

            # 空闲时切换左侧菜单，日志区自动还原
            await pilot.press("F")
            assert not log_box.has_class("expanded")

            # 3. 异常任务也必须解锁按钮
            gate.clear()
            started.clear()
            should_fail["flag"] = True
            await pilot.press("C")
            await pilot.click("#btn-dl-run")
            await pilot.pause(0.1)
            assert dl_btn.disabled is True
            gate.set()
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert dl_btn.disabled is False
            assert "✓" in str(status.render())

            await pilot.press("q")

    asyncio.run(_run())
    ctx.api.close()


def test_tui_theme_persistence_and_fallback(app_config: AppConfig, db: MediaDatabase) -> None:
    app_config.tui.theme = "dracula"

    # 1. 首次启动（无 tui_state.json）：使用 config.toml 的 [tui].theme
    ctx1 = _make_ctx(app_config, db)
    app1 = BiliApp(ctx1)

    async def _run1() -> None:
        async with app1.run_test(size=(120, 40)) as pilot:
            assert app1.theme == "dracula"
            # 模拟 Ctrl+P 换肤，自动写入 tui_state.json
            app1.theme = "nord"
            await pilot.pause(0.1)
            assert app_config.tui_state_path.exists()
            assert "nord" in app_config.tui_state_path.read_text(encoding="utf-8")

    asyncio.run(_run1())
    ctx1.api.close()

    # 2. 重新启动：优先恢复 tui_state.json 中的 nord（高于 config.toml 的 dracula）
    ctx2 = _make_ctx(app_config, db)
    app2 = BiliApp(ctx2)

    async def _run2() -> None:
        async with app2.run_test(size=(120, 40)):
            assert app2.theme == "nord"

    asyncio.run(_run2())
    ctx2.api.close()

    # 3. 写入非法主题名：安全回退不崩溃
    app_config.tui_state_path.write_text('{"theme": "not-a-real-theme"}\n', encoding="utf-8")
    ctx3 = _make_ctx(app_config, db)
    app3 = BiliApp(ctx3)

    async def _run3() -> None:
        async with app3.run_test(size=(120, 40)):
            assert app3.theme in app3.available_themes

    asyncio.run(_run3())
    ctx3.api.close()


def test_tui_quit_confirmation_while_task_running(app_config: AppConfig, db: MediaDatabase) -> None:
    gate = threading.Event()
    started = threading.Event()

    class _SlowDownloader(Downloader):
        def download_target(self, target: str, **kwargs):  # type: ignore[override]
            started.set()
            gate.wait(timeout=3.0)
            from bili.models import DownloadSummary

            return DownloadSummary(downloaded=1)

    ctx = _make_ctx(app_config, db)
    ctx.downloader = _SlowDownloader(app_config, db, ctx.api, ctx.auth)
    tui = BiliApp(ctx)

    async def _run() -> None:
        try:
            async with tui.run_test(size=(120, 40)) as pilot:
                dl_btn = tui.query_one("#btn-dl-run", Button)
                await pilot.press("C")
                tui.query_one("#dl-target", Input).value = "BV1quitTest01"
                await pilot.click("#btn-dl-run")
                await pilot.pause(0.1)
                assert started.is_set()

                # 1. 任务运行中按 q：弹出确认框，不直接退出
                await pilot.press("q")
                await pilot.pause(0.1)
                assert tui.is_running
                assert isinstance(tui.screen, ConfirmQuitModal)
                assert len(tui.screen_stack) == 2

                # 2. 弹窗已打开时再按 q：不叠加多个弹窗
                await pilot.press("q")
                await pilot.pause(0.05)
                assert len(tui.screen_stack) == 2

                # 3. 按 Esc 取消退出：关闭弹窗，后台任务继续正常完成
                await pilot.press("escape")
                await pilot.pause(0.1)
                assert not isinstance(tui.screen, ConfirmQuitModal)
                assert tui.is_running
                gate.set()
                await tui.workers.wait_for_complete()
                await pilot.pause(0.1)
                assert dl_btn.disabled is False

                # 4. 还原日志区后再次启动阻塞任务并按 Ctrl+Q：弹窗后点击“确认退出”真正退出
                await pilot.press("l")
                gate.clear()
                started.clear()
                await pilot.click("#btn-dl-run")
                await pilot.pause(0.1)
                assert started.is_set()
                await pilot.press("ctrl+q")
                await pilot.pause(0.1)
                assert isinstance(tui.screen, ConfirmQuitModal)
                await pilot.click("#btn-quit-confirm")
                await pilot.pause(0.1)
                assert not tui.is_running
        finally:
            gate.set()

    asyncio.run(_run())
    ctx.api.close()


def test_tui_fav_sync_logs_error_list_at_end(app_config: AppConfig, db: MediaDatabase) -> None:
    from textual.widgets import RichLog

    from bili.models import DownloadSummary

    class _ErrDownloader(Downloader):
        def sync_favorite(self, fav_name_or_id: str, **kwargs):  # type: ignore[override]
            return DownloadSummary(
                downloaded=2,
                skipped=0,
                failed=1,
                errors=["BV1bad00001 (P3) 坏分P：源文件不含音频轨"],
            )

    ctx = _make_ctx(app_config, db)
    ctx.downloader = _ErrDownloader(app_config, db, ctx.api, ctx.auth)
    tui = BiliApp(ctx)

    async def _run() -> None:
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.press("B")
            tui.query_one("#fav-input", Input).value = "经典歌曲"
            await pilot.click("#btn-fav-sync")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            log_text = "\n".join(line.text for line in tui.query_one("#log-panel", RichLog).lines)
            assert "失败明细" in log_text
            assert "1. BV1bad00001 (P3) 坏分P：源文件不含音频轨" in log_text
            await pilot.press("q")

    asyncio.run(_run())
    ctx.api.close()


def test_tui_audio_extract_requires_subdir_and_passes_resolved_dir(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    from textual.widgets import RichLog

    from bili.audio import AudioService, AudioTaskResult

    calls: list[dict[str, object]] = []

    class _SpyAudioService(AudioService):
        def batch_extract(self, **kwargs):  # type: ignore[override]
            calls.append(kwargs)
            return AudioTaskResult(processed=1, skipped=0, failed=0)

    ctx = _make_ctx(app_config, db)
    ctx.audio = _SpyAudioService(app_config, db, ctx.api)
    tui = BiliApp(ctx)

    async def _run() -> None:
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.press("D")
            dir_input = tui.query_one("#audio-dir", Input)

            # 1. 默认 audio/ 根目录点击提取：拦截提示，不触发扫描
            assert dir_input.value == f"{app_config.audio_path}/"
            await pilot.click("#btn-audio-extract")
            await pilot.pause(0.1)
            assert calls == []
            log_text = "\n".join(line.text for line in tui.query_one("#log-panel", RichLog).lines)
            assert "子目录名" in log_text

            # 2. 留空同样拦截提示
            dir_input.value = ""
            await pilot.click("#btn-audio-extract")
            await pilot.pause(0.1)
            assert calls == []

            # 3. 填入相对子目录名：解析为 audio_path/<子目录> 并调用 batch_extract
            dir_input.value = "经典歌曲"
            await pilot.click("#btn-audio-extract")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert len(calls) == 1
            assert calls[0]["target_dir"] == app_config.audio_path / "经典歌曲"
            assert calls[0]["missing_only"] is False
            await pilot.press("q")

    asyncio.run(_run())
    ctx.api.close()


def test_tui_audio_tag_force_checkbox_passes_flag(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    from bili.models import TagPlan
    from bili.tagger import TagService

    calls: list[dict[str, object]] = []

    class _SpyTagService(TagService):
        def plan_tags(self, **kwargs):  # type: ignore[override]
            calls.append(kwargs)
            return TagPlan(scanned=0, entries=[])

    ctx = _make_ctx(app_config, db)
    ctx.tagger = _SpyTagService(app_config, db)
    tui = BiliApp(ctx)

    async def _run() -> None:
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.press("D")
            force_chk = tui.query_one("#audio-tag-force", Checkbox)
            assert force_chk.value is False
            await pilot.click("#btn-audio-tag-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert calls[-1]["force"] is False

            await pilot.press("l")
            force_chk.value = True
            await pilot.click("#btn-audio-tag-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert calls[-1]["force"] is True
            await pilot.press("q")

    asyncio.run(_run())
    ctx.api.close()


def test_cli_routes_no_args_and_tui_subcommand() -> None:
    with patch("bili.tui.launch_tui") as mock_launch:
        res1 = runner.invoke(app, [])
        assert res1.exit_code == 0
        assert mock_launch.call_count == 1

        res2 = runner.invoke(app, ["tui"])
        assert res2.exit_code == 0
        assert mock_launch.call_count == 2
