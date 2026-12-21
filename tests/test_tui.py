"""TUI 交互菜单无头自动化测试与 CLI 入口路由测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from textual.widgets import ContentSwitcher, DataTable, Input, Static
from typer.testing import CliRunner

from bili.api import BiliApiClient
from bili.audio import AudioService
from bili.auth import AuthManager
from bili.cli import app
from bili.config import AppConfig, NetworkConfig
from bili.danmaku import DanmakuService
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.tui.app import BiliApp
from bili.tui.context import AppContext

runner = CliRunner()


def _make_ctx(app_config: AppConfig, db: MediaDatabase) -> AppContext:
    api = BiliApiClient(NetworkConfig(min_interval_sec=0))
    auth = AuthManager(app_config, api)
    audio = AudioService(app_config, db, api)
    danmaku = DanmakuService(app_config, db, api, auth)
    dl = Downloader(app_config, db, api, auth)
    return AppContext(
        config=app_config,
        db=db,
        api=api,
        auth=auth,
        downloader=dl,
        audio=audio,
        danmaku=danmaku,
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

            # 数字快捷键切换全部关键面板
            await pilot.press("7")
            assert switcher.current == "panel-migrate"

            # 在 TUI 中触发 downfav.list 导入
            tui.query_one("#mig-downfav-path", Input).value = str(downfav)
            tui.run_mig_import()
            assert db.stats()["total"] == 160

            # 切换至本地索引面板并执行查询
            await pilot.press("6")
            assert switcher.current == "panel-lib"
            tui.run_lib_query()
            lib_table = tui.query_one("#lib-table", DataTable)
            assert lib_table.row_count == 100

            # 切换至音频面板执行重命名预览
            await pilot.press("4")
            assert switcher.current == "panel-audio"
            await pilot.click("#btn-audio-rename-preview")
            await tui.workers.wait_for_complete()
            await pilot.pause(0.1)
            rename_table = tui.query_one("#audio-rename-table", DataTable)
            assert rename_table.row_count == 1

            # 切换至配置面板检查总览信息
            await pilot.press("8")
            assert switcher.current == "panel-config"
            tui.refresh_config_summary()
            summary = str(tui.query_one("#config-summary", Static).render())
            assert "720p" in summary
            assert "总计 160" in summary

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
