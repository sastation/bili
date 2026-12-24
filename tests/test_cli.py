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


def test_cli_lib_relink_preview_and_apply(tmp_path: Path) -> None:
    from bili.config import load_config
    from bili.db import MediaDatabase

    cfg_path = tmp_path / "config.toml"
    storage = tmp_path / "storage"
    res_init = runner.invoke(
        app, ["--config", str(cfg_path), "init", "--storage-root", str(storage)]
    )
    assert res_init.exit_code == 0

    cfg = load_config(cfg_path)
    moved = cfg.audio_path / "经典歌曲" / "xyz" / "曲目.mp3"
    moved.parent.mkdir(parents=True, exist_ok=True)
    moved.write_bytes(b"mp3")
    with MediaDatabase(cfg.db_path) as db:
        db.update_audio_status("BV1cliRelink1", 1, "downloaded", "audio/xyz/曲目.mp3", "mp3")
        db.update_audio_status("BV1cliMissing", 1, "downloaded", "audio/gone/已删.mp3", "mp3")

    res_preview = runner.invoke(app, ["--config", str(cfg_path), "lib", "relink"])
    assert res_preview.exit_code == 0
    assert "可重连 1 条" in res_preview.stdout
    assert "缺失 1 条" in res_preview.stdout
    with MediaDatabase(cfg.db_path) as db:
        assert db.get_item("BV1cliRelink1", 1).audio_rel_path == "audio/xyz/曲目.mp3"  # type: ignore[union-attr]

    # 默认 --apply 只重连 matched，不重置 missing（防误操作）
    res_apply = runner.invoke(app, ["--config", str(cfg_path), "lib", "relink", "--apply"])
    assert res_apply.exit_code == 0
    assert "已重连更新 1 条" in res_apply.stdout
    with MediaDatabase(cfg.db_path) as db:
        assert db.get_item("BV1cliRelink1", 1).audio_rel_path == "audio/经典歌曲/xyz/曲目.mp3"  # type: ignore[union-attr]
        assert db.get_item("BV1cliMissing", 1).audio_status == "downloaded"  # type: ignore[union-attr]

    # 显式加 --clean-missing 后，因该条目全侧皆空，空壳行自动清除
    res_clean = runner.invoke(
        app, ["--config", str(cfg_path), "lib", "relink", "--apply", "--clean-missing"]
    )
    assert res_clean.exit_code == 0
    assert "已重置缺失记录 1 条" in res_clean.stdout
    with MediaDatabase(cfg.db_path) as db:
        assert db.get_item("BV1cliMissing", 1) is None


def test_cli_print_download_summary_lists_errors(capsys: object) -> None:
    from bili.cli import _print_download_summary
    from bili.models import DownloadSummary

    # 无失败项时不输出“失败明细”
    _print_download_summary(DownloadSummary(downloaded=2, skipped=1, failed=0, errors=[]))
    out_ok = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "失败明细" not in out_ok

    # 有失败项时按编号列出全部明细
    _print_download_summary(
        DownloadSummary(
            downloaded=1,
            failed=1,
            errors=["BV1abc (P3) 示例曲目：源文件不含音频轨"],
        )
    )
    out_err = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "失败明细" in out_err
    assert "1. BV1abc (P3) 示例曲目：源文件不含音频轨" in out_err
