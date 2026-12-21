"""CLI 命令基础测试（init / lib / migrate）。"""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from bili.cli import app

runner = CliRunner()


def test_cli_init_import_query_export(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    storage = tmp_path / "storage"

    res = runner.invoke(app, ["--config", str(cfg_path), "init", "--storage-root", str(storage)])
    assert res.exit_code == 0
    assert cfg_path.exists()

    downfav = Path(__file__).resolve().parent.parent / "legacy" / "downfav.list"
    res2 = runner.invoke(
        app, ["--config", str(cfg_path), "migrate", "import-downfav", str(downfav)]
    )
    assert res2.exit_code == 0
    assert "新增 160 条" in res2.stdout

    res3 = runner.invoke(app, ["--config", str(cfg_path), "lib", "ls", "-n", "5"])
    assert res3.exit_code == 0
    assert "总计 160" in res3.stdout

    export_file = tmp_path / "backup.txt"
    res4 = runner.invoke(app, ["--config", str(cfg_path), "lib", "export", str(export_file)])
    assert res4.exit_code == 0
    assert export_file.exists()
    assert len(export_file.read_text(encoding="utf-8").splitlines()) == 160
