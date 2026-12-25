"""统一 CLI 入口（阶段 2：接入 fav / dl / lib / migrate 命令）。"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from bili import __version__
from bili.api import BiliApiClient
from bili.audio import AudioService
from bili.auth import AuthManager
from bili.config import AppConfig, load_config, resolve_config_path, write_example_config
from bili.danmaku import DanmakuService
from bili.db import MediaDatabase
from bili.downloader import Downloader
from bili.migration import (
    apply_claim_plan,
    apply_relink_plan,
    export_library,
    import_downfav,
    mark_ignored,
    plan_claim_existing,
    plan_relink_paths,
)
from bili.models import BiliError, DownloadSummary, ProgressEvent
from bili.tagger import TagService

app = typer.Typer(
    name="bili",
    help="Bilibili 视频内容下载、音频处理、弹幕直出 ASS 与本地索引管理工具",
)
auth_app = typer.Typer(help="账号认证与登录态管理")
fav_app = typer.Typer(help="收藏夹列表与增量同步")
audio_app = typer.Typer(help="音频提取、响度均衡与文件名规整")
danmaku_app = typer.Typer(help="当前/历史弹幕直出 ASS 字幕")
lib_app = typer.Typer(help="本地 SQLite 索引查询、导出与忽略标记")
migrate_app = typer.Typer(help="存量迁移与防重复下载工具")

app.add_typer(auth_app, name="auth")
app.add_typer(fav_app, name="fav")
app.add_typer(audio_app, name="audio")
app.add_typer(danmaku_app, name="danmaku")
app.add_typer(lib_app, name="lib")
app.add_typer(migrate_app, name="migrate")

console = Console()


def _load_app_config(ctx: typer.Context) -> AppConfig:
    cfg_path = ctx.obj.get("config") if isinstance(ctx.obj, dict) else None
    return load_config(cfg_path)


def _print_progress(event: ProgressEvent) -> None:
    color = {
        "info": "white",
        "warning": "yellow",
        "error": "red",
        "success": "green",
    }.get(event.level, "white")
    console.print(f"[{color}]{event.message}[/{color}]")


def _print_error_list(
    errors: list[str],
    *,
    title: str = "失败明细（可按以下清单手工处理）",
) -> None:
    if not errors:
        return
    console.print(f"[bold red]{title}（共 {len(errors)} 项）：[/bold red]")
    for idx, err in enumerate(errors, start=1):
        console.print(f"[red]  {idx}. {err}[/red]")


def _print_download_summary(summary: DownloadSummary) -> None:
    title = "下载计划预览（dry-run）" if summary.dry_run else "下载任务完成"
    table = Table(title=title)
    table.add_column("BVID", style="cyan")
    table.add_column("P", justify="right")
    table.add_column("动作")
    table.add_column("标题")
    table.add_column("说明 / 目标路径")
    for item in summary.items:
        detail = item.target_rel_path or item.reason
        if item.reason and item.target_rel_path:
            detail = f"{item.reason} | {item.target_rel_path}"
        table.add_row(item.bvid, str(item.page), item.action, item.title[:36], detail)
    console.print(table)
    console.print(
        f"汇总：下载={summary.downloaded}，跳过={summary.skipped}"
        f"（失效={summary.invalid}），失败={summary.failed}"
    )
    _print_error_list(summary.errors)


@app.callback(invoke_without_command=True)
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
    if ctx.invoked_subcommand is None:
        from bili.tui import launch_tui

        launch_tui(config)


@app.command("init")
def cmd_init(
    ctx: typer.Context,
    storage_root: Annotated[str, typer.Option("--storage-root", help="默认存储根目录")] = "./data",
    force: Annotated[bool, typer.Option("--force", help="如配置文件已存在则覆盖")] = False,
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


@fav_app.command("list")
def cmd_fav_list(ctx: typer.Context) -> None:
    """列出登录账号下的全部收藏夹。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            auth = AuthManager(cfg, api)
            folders = Downloader(cfg, db, api, auth).list_favorites()
    except BiliError as exc:
        console.print(f"[red]获取收藏夹失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title="B 站收藏夹列表")
    table.add_column("ID", style="cyan")
    table.add_column("名称")
    table.add_column("视频数", justify="right")
    for folder in folders:
        table.add_row(folder.media_id, folder.title, str(folder.media_count))
    console.print(table)


def _make_downloader(
    cfg: AppConfig, db: MediaDatabase, api: BiliApiClient
) -> Downloader:
    auth = AuthManager(cfg, api)
    audio_svc = AudioService(cfg, db, api)
    dm_svc = DanmakuService(cfg, db, api, auth)
    return Downloader(
        cfg,
        db,
        api,
        auth,
        post_audio_hook=audio_svc.process_from_hook,
        audio_pipeline=audio_svc,
        post_danmaku_hook=lambda bvid, page, cb: dm_svc.fetch_current_ass(
            bvid, page=page, on_progress=cb
        ),
    )


@fav_app.command("sync")
def cmd_fav_sync(
    ctx: typer.Context,
    fav: Annotated[str, typer.Argument(help="收藏夹名称或 ID")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="仅预览待下载列表")] = False,
    audio_only: Annotated[bool, typer.Option("--audio-only", help="仅下载纯音频流")] = False,
    max_height: Annotated[
        int | None, typer.Option("--max-height", help="单次覆盖默认最高清晰度（如 1080）")
    ] = None,
    danmaku: Annotated[bool, typer.Option("--danmaku", help="下载后联动拉取当前弹幕")] = False,
    extract_audio: Annotated[
        bool, typer.Option("--extract-audio", help="下载视频后联动提取音频")
    ] = False,
) -> None:
    """增量同步指定收藏夹。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            dl = _make_downloader(cfg, db, api)
            summary = dl.sync_favorite(
                fav,
                dry_run=dry_run,
                audio_only=audio_only,
                max_height=max_height,
                write_danmaku=danmaku or None,
                extract_audio=extract_audio or None,
                on_progress=_print_progress,
            )
    except BiliError as exc:
        console.print(f"[red]同步失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc
    _print_download_summary(summary)


@app.command("dl")
def cmd_dl(
    ctx: typer.Context,
    target: Annotated[str, typer.Argument(help="视频 BVID 或 URL")],
    pages: Annotated[str, typer.Option("--pages", help="分 P 范围，如 1-3,5")] = "",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="仅预览待下载列表")] = False,
    audio_only: Annotated[bool, typer.Option("--audio-only", help="仅下载纯音频流")] = False,
    max_height: Annotated[
        int | None, typer.Option("--max-height", help="单次覆盖默认最高清晰度（如 1080）")
    ] = None,
    danmaku: Annotated[bool, typer.Option("--danmaku", help="下载后联动拉取当前弹幕")] = False,
    extract_audio: Annotated[
        bool, typer.Option("--extract-audio", help="下载视频后联动提取音频")
    ] = False,
    subdir: Annotated[str, typer.Option("--subdir", help="输出子目录")] = "",
) -> None:
    """下载单个视频、指定分 P 或合集。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            dl = _make_downloader(cfg, db, api)
            summary = dl.download_target(
                target,
                pages_spec=pages,
                dry_run=dry_run,
                audio_only=audio_only,
                max_height=max_height,
                write_danmaku=danmaku or None,
                extract_audio=extract_audio or None,
                out_subdir=subdir,
                on_progress=_print_progress,
            )
    except BiliError as exc:
        console.print(f"[red]下载失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc
    _print_download_summary(summary)


@audio_app.command("extract")
def cmd_audio_extract(
    ctx: typer.Context,
    target_dir: Annotated[Path | None, typer.Option("--dir", help="从指定目录批量提取")] = None,
    fav: Annotated[str, typer.Option("--fav", help="仅处理指定收藏夹记录")] = "",
    missing: Annotated[
        bool, typer.Option("--missing", help="自动提取库中尚未生成音频的视频")
    ] = False,
    output_format: Annotated[
        Literal["mp3", "m4a"] | None,
        typer.Option("--format", help="临时覆盖输出格式：mp3 / m4a"),
    ] = None,
) -> None:
    """从本地视频提取音频（默认高质量 MP3 + 2-pass loudnorm，可选无损 m4a）。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            svc = AudioService(cfg, db, api)
            result = svc.batch_extract(
                target_dir=target_dir,
                fav=fav,
                missing_only=missing or (target_dir is None and not fav),
                output_format=output_format,
                on_progress=_print_progress,
            )
    except BiliError as exc:
        console.print(f"[red]音频提取失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]提取完成：[/green]成功 {result.processed}，跳过 {result.skipped}，"
        f"失败 {result.failed}"
    )
    _print_error_list(result.errors)


@audio_app.command("rename")
def cmd_audio_rename(
    ctx: typer.Context,
    target_dir: Annotated[Path | None, typer.Option("--dir", help="指定待规整音频目录")] = None,
    rule: Annotated[
        list[str] | None,
        typer.Option("--rule", help="可多次指定规则：book_title / brackets / regex"),
    ] = None,
    custom_regex: Annotated[str, typer.Option("--regex", help="自定义正则（可用 ?P<name>）")] = "",
    apply: Annotated[bool, typer.Option("--apply", help="确认执行重命名（默认仅预览）")] = False,
) -> None:
    """规整音频文件名并同步更新 SQLite 相对路径（默认仅预览）。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        svc = AudioService(cfg, db)
        plan = svc.plan_rename(
            target_dir=target_dir,
            rules=tuple(rule) if rule else None,
            custom_regex=custom_regex or None,
        )
        table = Table(title="音频文件名规整预览")
        table.add_column("状态")
        table.add_column("原路径")
        table.add_column("新路径")
        table.add_column("说明")
        for entry in plan.entries:
            table.add_row(entry.status, entry.old_rel_path, entry.new_rel_path, entry.reason)
        console.print(table)
        ok_count = sum(1 for e in plan.entries if e.status == "ok")
        if apply:
            renamed = svc.apply_rename(plan)
            console.print(f"[green]已重命名 {renamed} 个文件，并同步更新索引。[/green]")
        else:
            console.print(
                f"[yellow]预览模式未改动磁盘：[/yellow]可重命名 {ok_count} 个，确认后请加 --apply。"
            )


@audio_app.command("tag")
def cmd_audio_tag(
    ctx: typer.Context,
    target_dir: Annotated[Path | None, typer.Option("--dir", help="指定待补标签音频目录")] = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="仅使用本地规则，不联网查验")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="即使当前歌名/歌手已一致也重写精简 ID3v2.3 标签")
    ] = False,
    apply: Annotated[
        bool, typer.Option("--apply", help="确认写入精简 ID3v2.3 标签（默认仅预览）")
    ] = False,
) -> None:
    """智能识别歌名与歌手，预览或写入精简 ID3v2.3 标签（保留隐藏 BVID）。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        svc = TagService(cfg, db)
        plan = svc.plan_tags(
            target_dir=target_dir,
            offline=offline,
            force=force,
            on_progress=_print_progress,
        )
        table = Table(title="音频标签识别预览（ID3v2.3：仅歌名 + 歌手 + 隐藏 BVID）")
        table.add_column("状态")
        table.add_column("文件")
        table.add_column("当前标签")
        table.add_column("识别歌名")
        table.add_column("识别歌手")
        table.add_column("来源 / 说明")
        for e in plan.entries:
            cur = f"{e.current_title or '-'} / {e.current_artist or '-'}"
            src_desc = f"{e.source}: {e.reason}" if e.source else e.reason
            table.add_row(
                e.status,
                e.rel_path,
                cur,
                e.new_title or "-",
                e.new_artist or "-",
                src_desc,
            )
        console.print(table)
        matched = sum(1 for e in plan.entries if e.status == "matched")
        unchanged = sum(1 for e in plan.entries if e.status == "unchanged")
        unmatched = sum(1 for e in plan.entries if e.status == "unmatched")
        console.print(
            f"统计：扫描 {plan.scanned}，待写入 {matched}，"
            f"已一致 {unchanged}，未匹配 {unmatched}"
        )
        for warn in plan.warnings:
            console.print(f"[yellow]联网告警：[/yellow]{warn}")
        if apply:
            res = svc.apply_tags(plan, force=force, on_progress=_print_progress)
            console.print(f"[green]写入完成：[/green]成功 {res.updated}，失败 {res.failed}")
            _print_error_list(res.errors)
        else:
            console.print(
                f"[yellow]预览模式未改动磁盘：[/yellow]待写入 {matched} 个，确认后请加 --apply。"
            )


@danmaku_app.command("fetch")
def cmd_danmaku_fetch(
    ctx: typer.Context,
    target: Annotated[str, typer.Argument(help="视频 BVID 或 URL")],
    page: Annotated[int, typer.Option("--page", "-p", help="分 P 序号")] = 1,
    mode: Annotated[
        Literal["current", "history"],
        typer.Option("--mode", help="弹幕模式：current / history"),
    ] = "current",
    date_from: Annotated[
        str | None, typer.Option("--from", help="历史弹幕起始日期 YYYY-MM-DD")
    ] = None,
    date_to: Annotated[
        str | None, typer.Option("--to", help="历史弹幕结束日期 YYYY-MM-DD")
    ] = None,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="自定义 ASS 输出路径")
    ] = None,
) -> None:
    """拉取当前或历史弹幕并直接输出 ASS 字幕（零 XML 落盘）。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            auth = AuthManager(cfg, api)
            svc = DanmakuService(cfg, db, api, auth)
            if mode == "history":
                res = svc.fetch_history_ass(
                    target,
                    page=page,
                    date_from=date_from,
                    date_to=date_to,
                    output_ass_path=output,
                    on_progress=_print_progress,
                )
            else:
                res = svc.fetch_current_ass(
                    target,
                    page=page,
                    output_ass_path=output,
                    on_progress=_print_progress,
                )
    except BiliError as exc:
        console.print(f"[red]弹幕获取失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]弹幕处理完成：[/green]mode={res.mode}，条数={res.event_count}，"
        f"输出={res.ass_rel_path}"
    )


@lib_app.command("ls")
def cmd_lib_ls(
    ctx: typer.Context,
    keyword: Annotated[str, typer.Option("--keyword", "-k", help="按标题/BVID 关键词筛选")] = "",
    uploader: Annotated[str, typer.Option("--uploader", "-u", help="按 UP 主筛选")] = "",
    fav: Annotated[str, typer.Option("--fav", "-f", help="按收藏夹名称或 ID 筛选")] = "",
    status: Annotated[str, typer.Option("--status", "-s", help="按状态筛选")] = "",
    missing_audio: Annotated[
        bool, typer.Option("--missing-audio", help="仅显示已有视频但未提取音频的记录")
    ] = False,
    limit: Annotated[int, typer.Option("--limit", "-n", help="最多显示条数")] = 50,
) -> None:
    """查询本地 SQLite 媒体索引。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        items = db.query_items(
            keyword=keyword,
            uploader=uploader,
            fav=fav,
            status=status,
            missing_audio=missing_audio,
            limit=limit,
        )
        st = db.stats()

    table = Table(title=f"本地媒体索引（总计 {st['total']}，匹配 {len(items)}）")
    table.add_column("BVID", style="cyan")
    table.add_column("P", justify="right")
    table.add_column("视频状态")
    table.add_column("音频状态")
    table.add_column("弹幕")
    table.add_column("UP 主")
    table.add_column("标题")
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
    console.print(table)


@lib_app.command("export")
def cmd_lib_export(
    ctx: typer.Context,
    output: Annotated[Path, typer.Argument(help="导出文本文件路径")],
) -> None:
    """导出纯文本已下载备份清单。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        count = export_library(db, output)
    console.print(f"[green]已导出 {count} 条记录至：[/green]{output}")


@lib_app.command("mark-ignored")
def cmd_lib_mark_ignored(
    ctx: typer.Context,
    bvid: Annotated[str, typer.Argument(help="视频 BVID")],
    page: Annotated[int, typer.Option("--page", "-p", help="分 P 序号")] = 1,
    note: Annotated[str, typer.Option("--note", help="备注原因")] = "",
) -> None:
    """手动标记指定视频为已拥有/忽略。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        mark_ignored(db, bvid, page, note)
    console.print(f"[green]已标记忽略：[/green]{bvid} (P{page})")


@lib_app.command("relink")
def cmd_lib_relink(
    ctx: typer.Context,
    apply: Annotated[bool, typer.Option("--apply", help="确认写入 SQLite（默认仅预览）")] = False,
    clean_missing: Annotated[
        bool,
        typer.Option(
            "--clean-missing",
            help="将磁盘已删除(missing)记录重置为未下载（需配合 --apply）",
        ),
    ] = False,
) -> None:
    """扫描手工移动后断链的本地路径并重新关联（默认仅预览）。"""
    cfg = _load_app_config(ctx)
    with MediaDatabase(cfg.db_path) as db:
        plan = plan_relink_paths(db, cfg)
        if not plan.entries:
            console.print("[green]未发现断链路径，所有索引路径均有效。[/green]")
            return
        table = Table(title="断链路径重连预览")
        table.add_column("BVID", style="cyan")
        table.add_column("P", justify="right")
        table.add_column("类型")
        table.add_column("状态")
        table.add_column("旧路径")
        table.add_column("新路径")
        table.add_column("说明")
        for entry in plan.entries:
            table.add_row(
                entry.bvid,
                str(entry.page),
                entry.media_type,
                entry.status,
                entry.old_rel_path,
                entry.new_rel_path or "-",
                entry.reason,
            )
        console.print(table)
        matched = sum(1 for e in plan.entries if e.status == "matched")
        missing = sum(1 for e in plan.entries if e.status == "missing")
        if apply:
            try:
                relinked, reset_count = apply_relink_plan(
                    db, plan, config=cfg, clean_missing=clean_missing
                )
            except BiliError as exc:
                console.print(f"[red]重连失败：[/red]{exc}")
                raise typer.Exit(code=1) from exc
            console.print(
                f"[green]已重连更新 {relinked} 条，已重置缺失记录 {reset_count} 条。[/green]"
            )
            if not clean_missing and missing > 0:
                console.print(
                    f"[yellow]另有 {missing} 条缺失记录未处理，"
                    "如需允许重新下载请加 --apply --clean-missing。[/yellow]"
                )
        else:
            console.print(
                f"[yellow]预览模式未写入数据库：[/yellow]可重连 {matched} 条，缺失 {missing} 条；"
                "确认重连请加 --apply，如需同时将缺失记录重置为未下载请加 --apply --clean-missing。"
            )


@migrate_app.command("import-downfav")
def cmd_migrate_import_downfav(
    ctx: typer.Context,
    list_path: Annotated[Path, typer.Argument(help="legacy/downfav.list 文件路径")],
) -> None:
    """幂等导入旧版 downfav.list 至 SQLite 基线。"""
    cfg = _load_app_config(ctx)
    try:
        with MediaDatabase(cfg.db_path) as db:
            parsed, inserted, skipped = import_downfav(db, list_path)
    except BiliError as exc:
        console.print(f"[red]导入失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]导入完成：[/green]解析 {parsed} 条，新增 {inserted} 条，已存在跳过 {skipped} 条。"
    )


@migrate_app.command("claim-existing")
def cmd_migrate_claim_existing(
    ctx: typer.Context,
    fav: Annotated[str, typer.Argument(help="收藏夹名称或 ID")],
    scan_dir: Annotated[Path | None, typer.Option("--dir", help="指定存量目录路径")] = None,
    media_type: Annotated[
        Literal["video", "audio"], typer.Option("--type", help="认领媒体类型：video / audio")
    ] = "video",
    apply: Annotated[bool, typer.Option("--apply", help="确认写入 SQLite（默认仅预览）")] = False,
) -> None:
    """对账认领存量目录文件（默认仅预览，加 --apply 后入库）。"""
    cfg = _load_app_config(ctx)
    try:
        with BiliApiClient(cfg.network) as api, MediaDatabase(cfg.db_path) as db:
            auth = AuthManager(cfg, api)
            dl = Downloader(cfg, db, api, auth)
            plan = plan_claim_existing(
                db, api, cfg, dl, fav, scan_dir=scan_dir, media_type=media_type
            )
            table = Table(title=f"存量对账预览：{plan.fav_name} ({plan.media_type})")
            table.add_column("BVID", style="cyan")
            table.add_column("匹配方式")
            table.add_column("标题")
            table.add_column("本地相对路径")
            for entry in plan.entries:
                table.add_row(
                    entry.bvid,
                    entry.match_type,
                    entry.title[:32],
                    entry.rel_path or "-",
                )
            console.print(table)
            matchable = sum(1 for e in plan.entries if e.match_type in {"exact", "prefix"})
            if apply:
                applied = apply_claim_plan(db, plan)
                console.print(f"[green]已认领入库 {applied} 条记录。[/green]")
            else:
                console.print(
                    f"[yellow]预览模式未写入数据库：[/yellow]可认领 {matchable} 条，"
                    "确认无误后请加 --apply 执行。"
                )
    except BiliError as exc:
        console.print(f"[red]认领失败：[/red]{exc}")
        raise typer.Exit(code=1) from exc


@app.command("tui")
def cmd_tui(ctx: typer.Context) -> None:
    """启动统一 Textual 终端交互菜单。"""
    from bili.tui import launch_tui

    cfg_path = ctx.obj.get("config") if isinstance(ctx.obj, dict) else None
    launch_tui(cfg_path)


def main() -> None:
    app()
