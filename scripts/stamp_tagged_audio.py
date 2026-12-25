"""一次性离线为已处理过标签的音频文件补打隐藏标记（BILI_TAGGED=1）。

默认仅预览分类统计与疑似未处理清单，确认后加 --apply 写入；全程零联网。
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rich.console import Console
from rich.table import Table

from bili.audio import read_audio_tag_state, write_audio_tags
from bili.config import AppConfig, load_config
from bili.db import MediaDatabase
from bili.models import ConfigError
from bili.tagger import TAGGABLE_EXTS, VIRTUAL_SINGERS

console = Console()

_RAW_STEM_RE = re.compile(r"^\s*\d{1,3}[\.\-、\s]| - |-")


@dataclass(slots=True)
class StampEntry:
    """单个音频文件的补标分类结果。"""

    path: Path
    rel_path: str
    title: str
    artist: str
    bvid: str
    status: Literal["ready", "already_stamped", "missing_tag", "suspect"]
    reason: str


def detect_suspect_reason(fp: Path, title: str, artist: str, db_uploader: str = "") -> str:
    """识别疑似尚未经过标签清洗/联网核对的初始占位文件，返回原因或空串。"""
    if "已失效视频" in title:
        return "歌名包含「已失效视频」"
    if any(ch in title for ch in ("【", "】", "《", "》")):
        return "歌名含未清洗书名号/方括号"
    if title == fp.stem and _RAW_STEM_RE.search(fp.stem):
        return "歌名与含编号/分隔符的原文件名相同"
    if db_uploader and artist == db_uploader and artist not in VIRTUAL_SINGERS:
        return f"歌手与库内 UP 主同名 ({db_uploader})"
    return ""


def resolve_scan_dirs(raw_dirs: list[str], audio_root: Path) -> list[Path]:
    """解析输入目录列表（支持绝对路径或相对 audio/ 的子目录名）。"""
    resolved: list[Path] = []
    for raw in raw_dirs:
        p = Path(raw).expanduser()
        if not p.is_absolute() and not p.exists():
            p = audio_root / p
        if not p.exists() or not p.is_dir():
            raise FileNotFoundError(f"扫描目录不存在：{p}")
        rp = p.resolve()
        if rp not in resolved:
            resolved.append(rp)
    return resolved


def scan_stamp_targets(
    scan_dirs: list[Path],
    *,
    config: AppConfig,
    db: MediaDatabase | None = None,
) -> list[StampEntry]:
    """递归扫描音频文件并按状态分类（零磁盘改动、零联网）。"""
    seen: set[Path] = set()
    files: list[Path] = []
    for d in scan_dirs:
        for p in sorted(d.rglob("*")):
            if p.is_file() and p.suffix.lower() in TAGGABLE_EXTS:
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    files.append(p)

    entries: list[StampEntry] = []
    for fp in files:
        title, artist, bvid, is_tagged = read_audio_tag_state(fp)
        try:
            rel_path = config.to_rel_path(fp)
        except (ConfigError, ValueError):
            rel_path = str(fp)

        if is_tagged and title and artist:
            entries.append(
                StampEntry(
                    path=fp,
                    rel_path=rel_path,
                    title=title,
                    artist=artist,
                    bvid=bvid,
                    status="already_stamped",
                    reason="已有已处理标记",
                )
            )
            continue

        if not title or not artist:
            entries.append(
                StampEntry(
                    path=fp,
                    rel_path=rel_path,
                    title=title,
                    artist=artist,
                    bvid=bvid,
                    status="missing_tag",
                    reason="缺少歌名或歌手标签",
                )
            )
            continue

        db_uploader = ""
        if db is not None and not Path(rel_path).is_absolute():
            linked = db.find_by_audio_rel_path(rel_path)
            db_uploader = linked.uploader if linked else ""

        suspect_reason = detect_suspect_reason(fp, title, artist, db_uploader)
        if suspect_reason:
            entries.append(
                StampEntry(
                    path=fp,
                    rel_path=rel_path,
                    title=title,
                    artist=artist,
                    bvid=bvid,
                    status="suspect",
                    reason=suspect_reason,
                )
            )
        else:
            entries.append(
                StampEntry(
                    path=fp,
                    rel_path=rel_path,
                    title=title,
                    artist=artist,
                    bvid=bvid,
                    status="ready",
                    reason="可安全补打标记",
                )
            )
    return entries


def apply_stamps(
    entries: list[StampEntry],
    *,
    include_suspect: bool = False,
) -> tuple[int, list[str]]:
    """仅追加写入隐藏已处理标记，保留原歌名、歌手与隐藏 BVID。"""
    allowed = {"ready", "suspect"} if include_suspect else {"ready"}
    targets = [e for e in entries if e.status in allowed]
    stamped = 0
    errors: list[str] = []
    for entry in targets:
        try:
            write_audio_tags(
                entry.path,
                title=entry.title,
                artist=entry.artist,
                bvid=entry.bvid,
                clean=True,
                mark_tagged=True,
            )
            stamped += 1
        except Exception as exc:
            errors.append(f"{entry.rel_path}：{exc}")
    return stamped, errors


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="离线为已处理过标签的音频文件一次性补打隐藏标记（BILI_TAGGED=1）"
    )
    parser.add_argument(
        "dirs",
        nargs="+",
        help="待扫描目录（支持绝对路径，或相对 storage_root/audio/ 的子目录名）",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="可选 config.toml 路径",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="确认写入隐藏已处理标记（默认仅预览不改盘）",
    )
    parser.add_argument(
        "--include-suspect",
        action="store_true",
        help="将疑似未处理项也纳入补标范围（请先预览确认）",
    )
    parser.add_argument(
        "--show-ready",
        action="store_true",
        help="预览时同时列出所有待补标文件明细",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    config = load_config(args.config)
    try:
        scan_dirs = resolve_scan_dirs(args.dirs, config.audio_path)
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1

    if config.db_path.exists():
        with MediaDatabase(config.db_path) as db:
            entries = scan_stamp_targets(scan_dirs, config=config, db=db)
    else:
        entries = scan_stamp_targets(scan_dirs, config=config, db=None)

    ready = sum(1 for e in entries if e.status == "ready")
    already = sum(1 for e in entries if e.status == "already_stamped")
    missing = sum(1 for e in entries if e.status == "missing_tag")
    suspect = sum(1 for e in entries if e.status == "suspect")

    console.print(
        f"扫描完成（共 {len(entries)} 首）："
        f"[green]待补标 {ready}[/green] | "
        f"[cyan]已有标记 {already}[/cyan] | "
        f"[yellow]缺标签 {missing}[/yellow] | "
        f"[magenta]疑似未处理 {suspect}[/magenta]"
    )

    detail_statuses = {"suspect", "missing_tag"}
    if args.show_ready:
        detail_statuses.add("ready")
    detail_rows = [e for e in entries if e.status in detail_statuses]
    if detail_rows:
        table = Table(title="需要关注的文件明细")
        table.add_column("状态")
        table.add_column("文件")
        table.add_column("歌名 / 歌手")
        table.add_column("说明")
        for e in detail_rows:
            table.add_row(
                e.status,
                e.rel_path,
                f"{e.title or '-'} / {e.artist or '-'}",
                e.reason,
            )
        console.print(table)

    if not args.apply:
        console.print(
            "[yellow]预览模式未改动任何文件：[/yellow]"
            "核对无误后请加 --apply 执行补标（如需连疑似项一起补标可再加 --include-suspect）。"
        )
        return 0

    stamped, errors = apply_stamps(entries, include_suspect=args.include_suspect)
    console.print(f"[green]补标完成：[/green]成功写入 {stamped} 首，失败 {len(errors)} 首。")
    if errors:
        console.print("[red]失败明细：[/red]")
        for i, err in enumerate(errors, start=1):
            console.print(f"  {i}. {err}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
