"""单 P 音频下载与转码全链路分段耗时诊断脚本（不碰 bili.db 与正式 audio/ 目录）。"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import yt_dlp
from rich.console import Console
from rich.table import Table

from bili.api import BiliApiClient
from bili.audio import (
    build_fast_loudness_filter,
    check_ffmpeg,
    parse_ebur128_summary,
    parse_mp3_quality_args,
    write_audio_tags,
)
from bili.auth import AuthManager
from bili.config import AudioConfig, load_config
from bili.downloader import (
    _extract_downloaded_path,
    build_video_format_options,
    extract_bvid,
)
from bili.models import BiliError, ExternalToolError

console = Console()


@dataclass(slots=True)
class StageRecord:
    """单个诊断环节的耗时记录。"""

    name: str
    elapsed_sec: float
    detail: str = ""


def _parse_page_from_target(target: str, explicit_page: int | None) -> int:
    if explicit_page is not None:
        return max(1, explicit_page)
    parsed = urlparse(target)
    qs = parse_qs(parsed.query)
    raw_p = qs.get("p", [""])[0].strip()
    if raw_p.isdigit() and int(raw_p) >= 1:
        return int(raw_p)
    return 1


def _run_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def run_transcode_benchmark(
    src_path: Path,
    work_dir: Path,
    audio_cfg: AudioConfig,
    *,
    fmt: str,
    title: str,
    artist: str,
    bvid: str,
    compare_fast: bool = False,
) -> tuple[list[StageRecord], list[StageRecord], Path]:
    """对本地源音频执行分段计时的响度测量、编码、原子落盘与写标签流程。"""
    ffmpeg = check_ffmpeg()
    records: list[StageRecord] = []
    comparisons: list[StageRecord] = []

    dst_path = work_dir / f"bench_out.{fmt}"
    tmp_dst = work_dir / f".bench_out.part.{fmt}"

    af_expr: str | None = None
    if fmt == "m4a" and not audio_cfg.loudnorm_enabled:
        records.append(
            StageRecord("6. ffmpeg Pass 1 响度测量 (ebur128)", 0.0, "loudnorm 关闭，跳过")
        )
        t0 = time.perf_counter()
        proc = _run_cmd(
            [ffmpeg, "-hide_banner", "-y", "-i", str(src_path), "-vn", "-c:a", "copy", str(tmp_dst)]
        )
        t_enc = time.perf_counter() - t0
        if proc.returncode != 0:
            if "does not contain any stream" in proc.stderr.lower():
                raise ExternalToolError(f"源文件不含音频轨：{src_path.name}")
            raise ExternalToolError(f"ffmpeg 封装 m4a 失败：{proc.stderr.strip()[-300:]}")
        records.append(
            StageRecord("7. ffmpeg Pass 2 编码转码", t_enc, "m4a 无损直拷 (-c:a copy)")
        )
    else:
        if audio_cfg.loudnorm_enabled:
            t0 = time.perf_counter()
            p1 = _run_cmd(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-i",
                    str(src_path),
                    "-vn",
                    "-af",
                    "ebur128=peak=sample",
                    "-f",
                    "null",
                    "-",
                ]
            )
            t_p1 = time.perf_counter() - t0
            if p1.returncode != 0 and "does not contain any stream" in p1.stderr.lower():
                raise ExternalToolError(f"源文件不含音频轨：{src_path.name}")
            measured = parse_ebur128_summary(p1.stderr) if p1.returncode == 0 else None
            if measured is None or measured[0] <= -70.0:
                detail = "异常/纯静音，跳过响度调整"
            else:
                af_expr = build_fast_loudness_filter(
                    measured[0],
                    measured[1],
                    target_i=audio_cfg.loudnorm_i,
                    target_tp=audio_cfg.loudnorm_tp,
                )
                detail = (
                    f"I={measured[0]:.1f} LUFS, Peak={measured[1]:.1f} dBFS"
                    f" -> {af_expr or '无需调整'}"
                )
            records.append(StageRecord("6. ffmpeg Pass 1 响度测量 (ebur128)", t_p1, detail))
        else:
            records.append(
                StageRecord("6. ffmpeg Pass 1 响度测量 (ebur128)", 0.0, "loudnorm 关闭，跳过")
            )

        if fmt == "mp3":
            codec_args = parse_mp3_quality_args(audio_cfg.mp3_quality)
            enc_desc = f"mp3 {audio_cfg.mp3_quality} ({' '.join(codec_args)})"
        else:
            codec_args = ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
            enc_desc = "m4a AAC 192k (+faststart)"

        p2_cmd = [ffmpeg, "-hide_banner", "-y", "-i", str(src_path), "-vn"]
        if af_expr:
            p2_cmd.extend(["-af", af_expr])
        p2_cmd.extend([*codec_args, str(tmp_dst)])

        t0 = time.perf_counter()
        p2 = _run_cmd(p2_cmd)
        t_p2 = time.perf_counter() - t0
        if p2.returncode != 0:
            if "does not contain any stream" in p2.stderr.lower():
                raise ExternalToolError(f"源文件不含音频轨：{src_path.name}")
            raise ExternalToolError(f"ffmpeg 转换 {fmt} 失败：{p2.stderr.strip()[-300:]}")
        out_size = _format_mb(tmp_dst.stat().st_size) if tmp_dst.exists() else "-"
        records.append(StageRecord("7. ffmpeg Pass 2 编码转码", t_p2, f"{enc_desc}, {out_size}"))

    t0 = time.perf_counter()
    tmp_dst.replace(dst_path)
    t_mv = time.perf_counter() - t0
    records.append(StageRecord("8. 原子落盘替换 (.part -> 正式文件)", t_mv, dst_path.name))

    if audio_cfg.embed_metadata:
        t0 = time.perf_counter()
        write_audio_tags(dst_path, title=title, artist=artist, bvid=bvid, clean=True)
        t_tag = time.perf_counter() - t0
        records.append(
            StageRecord("9. mutagen 写入精简 ID3v2.3 标签", t_tag, f"{title} / {artist}")
        )
    else:
        records.append(StageRecord("9. mutagen 写入精简 ID3v2.3 标签", 0.0, "配置已关闭，跳过"))

    if compare_fast:
        cmp_cases: list[tuple[str, list[str], str]] = [
            (
                "对照: mp3 vbr2 (-compression_level 7)",
                [*parse_mp3_quality_args("vbr2"), "-compression_level", "7"],
                ".cmp_fast.mp3",
            ),
            (
                "对照: m4a (AAC 192k + loudnorm)",
                ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"],
                ".cmp_aac.m4a",
            ),
        ]
        for label, cargs, out_name in cmp_cases:
            cmp_dst = work_dir / out_name
            cmd = [ffmpeg, "-hide_banner", "-y", "-i", str(src_path), "-vn"]
            if af_expr:
                cmd.extend(["-af", af_expr])
            cmd.extend([*cargs, str(cmp_dst)])
            t0 = time.perf_counter()
            proc = _run_cmd(cmd)
            elapsed = time.perf_counter() - t0
            if proc.returncode == 0 and cmp_dst.exists():
                size_txt = _format_mb(cmp_dst.stat().st_size)
                comparisons.append(StageRecord(label, elapsed, f"输出 {size_txt}"))
            else:
                comparisons.append(
                    StageRecord(label, elapsed, f"失败: {proc.stderr.strip()[-120:]}")
                )

    return records, comparisons, dst_path


def _print_report(records: list[StageRecord], comparisons: list[StageRecord]) -> None:
    total = sum(r.elapsed_sec for r in records)
    table = Table(title="单 P 音频下载与转码全链路耗时拆解")
    table.add_column("阶段", style="cyan")
    table.add_column("耗时 (s)", justify="right")
    table.add_column("占比", justify="right")
    table.add_column("说明")
    for rec in records:
        pct = (rec.elapsed_sec / total * 100.0) if total > 0 else 0.0
        table.add_row(rec.name, f"{rec.elapsed_sec:.3f}", f"{pct:.1f}%", rec.detail)
    console.print(table)

    slowest = max(records, key=lambda r: r.elapsed_sec, default=None)
    console.print(f"[bold green]总耗时：{total:.3f} s[/bold green]")
    if slowest is not None:
        pct = (slowest.elapsed_sec / total * 100.0) if total > 0 else 0.0
        console.print(
            f"[bold yellow]TOP 1 瓶颈环节：{slowest.name}"
            f"（{slowest.elapsed_sec:.3f} s，占 {pct:.1f}%）[/bold yellow]"
        )

    if comparisons:
        cmp_table = Table(title="同一份源音频编码方案对照（仅 Pass 2 编码耗时）")
        cmp_table.add_column("方案", style="magenta")
        cmp_table.add_column("耗时 (s)", justify="right")
        cmp_table.add_column("说明")
        for rec in comparisons:
            cmp_table.add_row(rec.name, f"{rec.elapsed_sec:.3f}", rec.detail)
        console.print(cmp_table)


def _run_full_pipeline(args: argparse.Namespace) -> int:
    bvid = extract_bvid(args.target)
    if not bvid:
        console.print(f"[red]无法从参数中识别 BVID：[/red]{args.target}")
        return 1
    page = _parse_page_from_target(args.target, args.page)
    records: list[StageRecord] = []

    # 1. 配置与认证准备
    t0 = time.perf_counter()
    cfg = load_config(args.config)
    fmt = (args.format or cfg.audio.output_format).lower()
    if fmt not in {"mp3", "m4a"}:
        console.print(f"[red]不支持的输出格式：[/red]{fmt}")
        return 1
    bench_root = cfg.storage_root / ".bench_audio"
    work_dir = bench_root / f"run_{int(time.time())}"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        with BiliApiClient(cfg.network) as api:
            auth = AuthManager(cfg, api)
            cookie_opts = auth.get_ytdlp_cookie_options()
            records.append(
                StageRecord(
                    "1. 配置与认证准备",
                    time.perf_counter() - t0,
                    f"format={fmt}, loudnorm={cfg.audio.loudnorm_enabled}",
                )
            )

            # 2. B 站 API 获取视频元数据
            t0 = time.perf_counter()
            detail = api.get_video_detail(bvid)
            part_title = ""
            duration_sec = detail.duration_sec
            for pinfo in detail.pages:
                if pinfo.page == page:
                    part_title = pinfo.part_title
                    duration_sec = pinfo.duration_sec or duration_sec
                    break
            title = part_title or detail.title or bvid
            records.append(
                StageRecord(
                    "2. B 站 API 获取视频元数据",
                    time.perf_counter() - t0,
                    f"{bvid} P{page} ({len(detail.pages) or 1}P), 时长 {duration_sec}s: {title}",
                )
            )

            # 3/4/5. yt-dlp 解析、纯网络下载与本地封装
            url = f"https://www.bilibili.com/video/{bvid}"
            if page > 1:
                url = f"{url}?p={page}"
            outtmpl = str(work_dir / f"{bvid}_p{page}.%(ext)s")
            fmt_opts = build_video_format_options(cfg.download.video, audio_only=True)

            t_start = time.perf_counter()
            t_first_byte: float | None = None
            t_finished: float | None = None
            downloaded_bytes = 0

            def _hook(data: dict[str, Any]) -> None:
                nonlocal t_first_byte, t_finished, downloaded_bytes
                now = time.perf_counter()
                status = data.get("status")
                if status == "downloading" and t_first_byte is None:
                    t_first_byte = now
                elif status == "finished" and t_finished is None:
                    t_finished = now
                    downloaded_bytes = int(data.get("downloaded_bytes") or 0)

            ydl_opts: dict[str, Any] = {
                "outtmpl": outtmpl,
                "retries": cfg.download.retries,
                "concurrent_fragment_downloads": cfg.download.concurrent_fragments,
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "overwrites": True,
                "writethumbnail": False,
                "progress_hooks": [_hook],
            }
            ydl_opts.update(fmt_opts)
            ydl_opts.update(cookie_opts)
            if cfg.download.rate_limit_kbps > 0:
                ydl_opts["ratelimit"] = cfg.download.rate_limit_kbps * 1024

            console.print(
                f"[cyan]开始测试：[/cyan]{bvid} P{page}「{title}」（目标目录：{work_dir}）"
            )
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
            t_end = time.perf_counter()

            src_path = _extract_downloaded_path(info)
            if src_path is None or not src_path.exists():
                raise BiliError("yt-dlp 未返回有效本地文件路径")

            file_size = src_path.stat().st_size or downloaded_bytes
            t_fb = t_first_byte or t_finished or t_end
            t_fin = t_finished or t_end
            t_parse = max(0.0, t_fb - t_start)
            t_dl = max(0.0, t_fin - t_fb)
            t_mux = max(0.0, t_end - t_fin)
            avg_speed = (file_size / (1024 * 1024)) / t_dl if t_dl > 0 else 0.0

            records.append(
                StageRecord("3. yt-dlp 网页抓取与选流解析", t_parse, f"format={fmt_opts['format']}")
            )
            records.append(
                StageRecord(
                    "4. 纯网络音频流下载",
                    t_dl,
                    f"{src_path.name}, {_format_mb(file_size)}, 均速 {avg_speed:.2f} MB/s",
                )
            )
            records.append(StageRecord("5. yt-dlp 本地封装收尾", t_mux, f"ext={src_path.suffix}"))

            # 6/7/8/9. 转码、原子落盘、写标签（可选对比）
            trans_records, comparisons, _ = run_transcode_benchmark(
                src_path,
                work_dir,
                cfg.audio,
                fmt=fmt,
                title=title,
                artist=detail.uploader,
                bvid=bvid,
                compare_fast=args.compare_fast,
            )
            records.extend(trans_records)
            _print_report(records, comparisons)
            if args.keep:
                console.print(f"[green]已保留测试产物：[/green]{work_dir}")
        return 0
    except (BiliError, Exception) as exc:
        console.print(f"[red]诊断测试失败：[/red]{exc}")
        return 1
    finally:
        if not args.keep:
            shutil.rmtree(work_dir, ignore_errors=True)
            if bench_root.exists() and not any(bench_root.iterdir()):
                bench_root.rmdir()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="单 P 音频下载与转码全链路分段耗时诊断脚本（不修改 bili.db 和正式 audio/）"
    )
    parser.add_argument("target", help="BVID 或 B 站视频 URL（支持 ?p=N）")
    parser.add_argument("-p", "--page", type=int, default=None, help="指定分 P 序号（默认 1）")
    parser.add_argument("-c", "--config", type=Path, default=None, help="指定 config.toml 路径")
    parser.add_argument(
        "--format",
        choices=["mp3", "m4a"],
        default=None,
        help="临时覆盖输出格式（默认读取 config.toml）",
    )
    parser.add_argument(
        "--compare-fast",
        action="store_true",
        help="利用同一份源音频对照测试 mp3 -compression_level 7 与 m4a AAC 192k 耗时",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="保留 <storage_root>/.bench_audio/ 中的临时测试产物",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    raise SystemExit(_run_full_pipeline(args))


if __name__ == "__main__":
    main()
