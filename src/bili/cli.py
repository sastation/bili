"""统一 CLI 入口（阶段 1：init 与 auth 子命令骨架）。"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from bili import __version__
from bili.api import BiliApiClient
from bili.auth import AuthManager
from bili.config import AppConfig, load_config, resolve_config_path, write_example_config
from bili.models import BiliError

app = typer.Typer(
    name="bili",
    help="Bilibili 视频内容下载、音频处理、弹幕直出 ASS 与本地索引管理工具",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="账号认证与登录态管理")
app.add_typer(auth_app, name="auth")

console = Console()


def _load_app_config(ctx: typer.Context) -> AppConfig:
    cfg_path = ctx.obj.get("config") if isinstance(ctx.obj, dict) else None
    return load_config(cfg_path)


@app.callback()
def root_callback(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="指定 config.toml 路径（优先级高于 BILI_CONFIG 与默认路径）",
        ),
    ] = None,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-v",
            help="显示版本号并退出",
            is_eager=True,
        ),
    ] = False,
) -> None:
    if version:
        console.print(f"bili-manager {__version__}")
        raise typer.Exit()
    ctx.ensure_object(dict)
    ctx.obj["config"] = config


@app.command("init")
def cmd_init(
    ctx: typer.Context,
    storage_root: str = typer.Option("./data", "--storage-root", help="默认存储根目录"),
    force: bool = typer.Option(False, "--force", help="如配置文件已存在则覆盖"),
) -> None:
    """初始化 config.toml 配置模板并检查运行环境。"""
    cfg_path = resolve_config_path(ctx.obj.get("config"))
    try:
        written = write_example_config(cfg_path, storage_root=storage_root, force=force)
    except BiliError as exc:
        console.print(f"[red]初始化失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]已生成配置文件：[/green]{written}")
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        console.print(f"[green]检测到 ffmpeg：[/green]{ffmpeg_path}")
    else:
        console.print("[yellow]提示：未在 PATH 中检测到 ffmpeg，音频提取/转码前请先安装。[/yellow]")


@auth_app.command("login")
def cmd_auth_login(ctx: typer.Context) -> None:
    """使用终端二维码扫码登录 B 站。"""
    cfg = _load_app_config(ctx)
    if cfg.auth.mode != "qr":
        console.print(
            f"[yellow]提示：当前 auth.mode={cfg.auth.mode}，本次扫码将写入 qr 凭证文件。[/yellow]"
        )
    try:
        with BiliApiClient(cfg.network) as api:
            manager = AuthManager(cfg, api)
            manager.login_qrcode(
                on_qrcode=lambda url, art: (
                    console.print("[bold]请使用手机 B 站 App 扫描下方二维码登录：[/bold]"),
                    console.print(art, soft_wrap=True),
                    console.print(f"[dim]登录链接：{url}[/dim]"),
                ),
                on_status=lambda msg: console.print(msg),
            )
            st = manager.status()
            if st.logged_in:
                console.print(
                    f"[green]登录成功：[/green]{st.username} (UID: {st.mid}, {st.vip_label})"
                )
    except BiliError as exc:
        console.print(f"[red]登录失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc


@auth_app.command("status")
def cmd_auth_status(ctx: typer.Context) -> None:
    """查看当前登录态、账号昵称与大会员状态。"""
    cfg = _load_app_config(ctx)
    with BiliApiClient(cfg.network) as api:
        st = AuthManager(cfg, api).status()

    table = Table(title="认证状态")
    table.add_column("项目", style="cyan")
    table.add_column("值")
    table.add_row("认证模式", st.mode)
    table.add_row("登录状态", "已登录" if st.logged_in else "未登录 / 失效")
    if st.username:
        table.add_row("昵称", st.username)
    if st.mid:
        table.add_row("UID", st.mid)
    if st.vip_label:
        table.add_row("会员状态", st.vip_label)
    if st.need_refresh:
        table.add_row("续期提示", "建议刷新或重新扫码")
    table.add_row("说明", st.message)
    console.print(table)


@auth_app.command("refresh")
def cmd_auth_refresh(ctx: typer.Context) -> None:
    """检查并尝试刷新当前登录态。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api:
            AuthManager(cfg, api).refresh()
        console.print("[green]当前登录态无需刷新或已成功续期。[/green]")
    except BiliError as exc:
        console.print(f"[red]刷新失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc


def main() -> None:
    app()
