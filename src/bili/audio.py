"""音频处理模块：双路径获取、快速响度均衡（ebur128+volume）支持 mp3/m4a、标签与规整。"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TXXX, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover

from bili.api import BiliApiClient
from bili.config import AppConfig, AudioConfig
from bili.db import MediaDatabase
from bili.downloader import (
    find_duplicate_part_stems,
    resolve_page_output_location,
    sanitize_filename,
)
from bili.models import (
    AudioTaskResult,
    ExternalToolError,
    MediaItem,
    ProgressCallback,
    ProgressEvent,
    RenameEntry,
    RenamePlan,
    VideoDetail,
)

EBUR128_SUMMARY_RE = re.compile(
    r"Summary:.*?Integrated loudness:.*?I:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS"
    r".*?Sample peak:.*?Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS",
    re.DOTALL,
)
BOOK_TITLE_RE = re.compile(r"《([^《》]+)》")
BRACKETS_RE = re.compile(r"[（(]([^（）()]+)[)）]")
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".opus"}
VIDEO_EXTS = {".mp4", ".mkv", ".flv", ".webm"}


def _emit(
    callback: ProgressCallback | None,
    stage: str,
    message: str,
    *,
    level: Literal["info", "warning", "error", "success"] = "info",
    current: int | None = None,
    total: int | None = None,
) -> None:
    if callback:
        callback(
            ProgressEvent(
                stage=stage,
                message=message,
                level=level,
                current=current,
                total=total,
            )
        )


def check_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise ExternalToolError("未在 PATH 中找到 ffmpeg，请先安装后再执行音频提取/转码。")
    return path


def parse_mp3_quality_args(mp3_quality: str) -> list[str]:
    q = mp3_quality.strip().lower()
    if q.startswith("vbr") and q[3:].isdigit():
        level = int(q[3:])
        if 0 <= level <= 9:
            return ["-c:a", "libmp3lame", "-q:a", str(level), "-compression_level", "7"]
    if q.endswith("k") and q[:-1].isdigit():
        return ["-c:a", "libmp3lame", "-b:a", q, "-compression_level", "7"]
    return ["-c:a", "libmp3lame", "-q:a", "2", "-compression_level", "7"]


def parse_ebur128_summary(stderr_text: str) -> tuple[float, float] | None:
    """从 ffmpeg ebur128=peak=sample 的 Summary 输出中解析 (I_LUFS, Peak_dBFS)。"""
    matches = EBUR128_SUMMARY_RE.findall(stderr_text)
    if not matches:
        return None
    raw_i, raw_peak = matches[-1]
    try:
        measured_i = float(raw_i)
        peak_dbfs = float(raw_peak)
    except ValueError:
        return None
    if not (math.isfinite(measured_i) and math.isfinite(peak_dbfs)):
        return None
    return measured_i, peak_dbfs


def build_fast_loudness_filter(
    measured_i: float,
    peak_dbfs: float,
    *,
    target_i: float = -14.0,
    target_tp: float = -1.5,
    max_gain_db: float = 24.0,
) -> str | None:
    """根据 ebur128 测量值构建快速 volume (+ 必要时轻度 alimiter) 滤镜表达式。"""
    if not (math.isfinite(measured_i) and math.isfinite(peak_dbfs)) or measured_i <= -70.0:
        return None
    gain_db = max(-max_gain_db, min(max_gain_db, target_i - measured_i))
    if abs(gain_db) < 0.1 and peak_dbfs <= target_tp:
        return None
    if peak_dbfs + gain_db > target_tp:
        limit_linear = max(0.0625, min(1.0, 10 ** (target_tp / 20.0)))
        if abs(gain_db) >= 0.1:
            return f"volume={gain_db:.2f}dB,alimiter=limit={limit_linear:.4f}:level=false"
        return f"alimiter=limit={limit_linear:.4f}:level=false"
    return f"volume={gain_db:.2f}dB"


def _run_ffmpeg(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ExternalToolError(f"执行 ffmpeg 失败：{exc}") from exc


def convert_audio_file(
    src_path: Path,
    dst_path: Path,
    audio_cfg: AudioConfig,
    *,
    output_format_override: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> Path:
    """将源音视频文件提取/转换为 MP3 或 M4A；开启 loudnorm 时两者均做快速响度均衡。"""
    ffmpeg = check_ffmpeg()
    fmt = (output_format_override or audio_cfg.output_format).lower()
    if fmt not in {"mp3", "m4a"}:
        raise ExternalToolError(f"不支持的音频输出格式：{fmt}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_path.with_name(f".{dst_path.name}.part.{fmt}")

    try:
        if fmt == "m4a" and not audio_cfg.loudnorm_enabled:
            # 关闭响度均衡时，M4A 保持零重编码无损直拷
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-i",
                str(src_path),
                "-vn",
                "-c:a",
                "copy",
                str(tmp_dst),
            ]
            proc = _run_ffmpeg(cmd)
            if proc.returncode != 0:
                if "does not contain any stream" in proc.stderr.lower():
                    raise ExternalToolError(
                        f"源文件不含音频轨（可能为无音轨/静音分 P）：{src_path.name}"
                    )
                raise ExternalToolError(f"ffmpeg 封装 m4a 失败：{proc.stderr.strip()[-400:]}")
        else:
            af_expr: str | None = None
            if audio_cfg.loudnorm_enabled:
                pass1_cmd = [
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
                p1 = _run_ffmpeg(pass1_cmd)
                if p1.returncode != 0 and "does not contain any stream" in p1.stderr.lower():
                    raise ExternalToolError(
                        f"源文件不含音频轨（可能为无音轨/静音分 P）：{src_path.name}"
                    )
                measured = parse_ebur128_summary(p1.stderr) if p1.returncode == 0 else None
                if measured is None or measured[0] <= -70.0:
                    _emit(
                        on_progress,
                        "audio",
                        f"响度测量值异常（如纯静音），跳过响度调整：{src_path.name}",
                        level="warning",
                    )
                else:
                    af_expr = build_fast_loudness_filter(
                        measured[0],
                        measured[1],
                        target_i=audio_cfg.loudnorm_i,
                        target_tp=audio_cfg.loudnorm_tp,
                    )

            if fmt == "mp3":
                codec_args = parse_mp3_quality_args(audio_cfg.mp3_quality)
            else:
                codec_args = ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]

            pass2_cmd = [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-i",
                str(src_path),
                "-vn",
            ]
            if af_expr:
                pass2_cmd.extend(["-af", af_expr])
            pass2_cmd.extend([*codec_args, str(tmp_dst)])

            p2 = _run_ffmpeg(pass2_cmd)
            if p2.returncode != 0:
                if "does not contain any stream" in p2.stderr.lower():
                    raise ExternalToolError(
                        f"源文件不含音频轨（可能为无音轨/静音分 P）：{src_path.name}"
                    )
                raise ExternalToolError(f"ffmpeg 转换 {fmt} 失败：{p2.stderr.strip()[-400:]}")

        tmp_dst.replace(dst_path)
    finally:
        if tmp_dst.exists():
            tmp_dst.unlink(missing_ok=True)

    return dst_path


def _detect_image_mime(image_bytes: bytes) -> tuple[str, int]:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", MP4Cover.FORMAT_PNG
    return "image/jpeg", MP4Cover.FORMAT_JPEG


def write_audio_tags(
    audio_path: Path,
    *,
    title: str,
    artist: str = "",
    album: str = "",
    bvid: str = "",
    cover_bytes: bytes | None = None,
    clean: bool = False,
) -> None:
    """使用 mutagen 为 MP3（ID3v2.3 / UTF-16）或 M4A（MP4 atoms）写入标签。

    当 clean=True 时，仅保留 TIT2（歌曲名）、TPE1（歌手名）和隐藏 TXXX:BVID，
    清除原有专辑/封面等冗余字段（若未传 bvid，则自动保留文件原有的 BVID）。
    """
    ext = audio_path.suffix.lower()
    if ext == ".mp3":
        effective_bvid = bvid or (read_audio_bvid(audio_path) or "" if clean else "")
        if clean:
            tags = ID3()
        else:
            try:
                tags = ID3(audio_path)
            except ID3NoHeaderError:
                tags = ID3()
        if title:
            tags.setall("TIT2", [TIT2(encoding=1, text=title)])
        if artist:
            tags.setall("TPE1", [TPE1(encoding=1, text=artist)])
        if not clean and album:
            tags.setall("TALB", [TALB(encoding=1, text=album)])
        if effective_bvid:
            tags.setall("TXXX:BVID", [TXXX(encoding=1, desc="BVID", text=effective_bvid)])
        if not clean and cover_bytes:
            mime, _ = _detect_image_mime(cover_bytes)
            tags.setall(
                "APIC",
                [APIC(encoding=1, mime=mime, type=3, desc="Cover", data=cover_bytes)],
            )
        tags.save(audio_path, v2_version=3)
    elif ext == ".m4a":
        effective_bvid = bvid or (read_audio_bvid(audio_path) or "" if clean else "")
        mp4 = MP4(audio_path)
        if mp4.tags is None:
            mp4.add_tags()
        assert mp4.tags is not None
        if clean:
            mp4.tags.clear()
        if title:
            mp4.tags["\xa9nam"] = [title]
        if artist:
            mp4.tags["\xa9ART"] = [artist]
        if not clean and album:
            mp4.tags["\xa9alb"] = [album]
        if effective_bvid:
            mp4.tags["----:com.bili:bvid"] = [effective_bvid.encode("utf-8")]
        if not clean and cover_bytes:
            _, img_fmt = _detect_image_mime(cover_bytes)
            mp4.tags["covr"] = [MP4Cover(cover_bytes, imageformat=img_fmt)]
        mp4.save()


def read_audio_tags(audio_path: Path) -> tuple[str, str, str]:
    """读取 MP3 / M4A 当前的 (title, artist, bvid)；缺失或异常时返回空串。"""
    ext = audio_path.suffix.lower()
    title = ""
    artist = ""
    bvid = ""
    try:
        if ext == ".mp3":
            tags = ID3(audio_path)
            tit2 = tags.getall("TIT2")
            if tit2 and tit2[0].text:
                title = str(tit2[0].text[0]).strip()
            tpe1 = tags.getall("TPE1")
            if tpe1 and tpe1[0].text:
                artist = str(tpe1[0].text[0]).strip()
            for frame in tags.getall("TXXX"):
                if frame.desc == "BVID" and frame.text:
                    value = str(frame.text[0]).strip()
                    if value:
                        bvid = value
                        break
        elif ext == ".m4a":
            mp4 = MP4(audio_path)
            if mp4.tags is not None:
                nam = mp4.tags.get("\xa9nam")
                if nam:
                    title = str(nam[0]).strip()
                art = mp4.tags.get("\xa9ART")
                if art:
                    artist = str(art[0]).strip()
                raw_vals = mp4.tags.get("----:com.bili:bvid")
                if raw_vals:
                    bvid = bytes(raw_vals[0]).decode("utf-8", errors="ignore").strip()
    except Exception:
        return "", "", ""
    return title, artist, bvid


def read_audio_bvid(audio_path: Path) -> str | None:
    """从 MP3（ID3 TXXX:BVID）或 M4A（MP4 ----:com.bili:bvid）回读 BVID。"""
    ext = audio_path.suffix.lower()
    try:
        if ext == ".mp3":
            tags = ID3(audio_path)
            for frame in tags.getall("TXXX"):
                if frame.desc == "BVID" and frame.text:
                    value = str(frame.text[0]).strip()
                    if value:
                        return value
        elif ext == ".m4a":
            mp4 = MP4(audio_path)
            if mp4.tags is not None:
                raw_vals = mp4.tags.get("----:com.bili:bvid")
                if raw_vals:
                    value = bytes(raw_vals[0]).decode("utf-8", errors="ignore").strip()
                    if value:
                        return value
    except Exception:
        return None
    return None


def extract_song_name(
    stem: str,
    *,
    rules: tuple[str, ...] = ("book_title", "brackets"),
    custom_regex: str = "",
) -> str | None:
    """按配置规则依次尝试从文件名提取歌名。"""
    for rule in rules:
        if rule == "book_title":
            match = BOOK_TITLE_RE.search(stem)
            if match:
                return sanitize_filename(match.group(1))
        elif rule == "brackets":
            matches = BRACKETS_RE.findall(stem)
            if matches:
                # 优先选择非纯数字/标签的括号内容
                for candidate in matches:
                    cleaned = candidate.strip()
                    if cleaned:
                        return sanitize_filename(cleaned)
        elif rule == "regex" and custom_regex:
            match = re.search(custom_regex, stem)
            if match:
                value = match.groupdict().get("name") or (
                    match.group(1) if match.groups() else match.group(0)
                )
                if value and value.strip():
                    return sanitize_filename(value)
    return None


@dataclass(slots=True)
class AudioTranscodeJob:
    """线程安全的纯文件转码与写标签任务描述（不包含 SQLite 连接）。"""

    bvid: str
    page: int
    src_path: Path
    dst_path: Path
    fmt: str
    title: str
    artist: str = ""
    delete_src: bool = False
    status_on_done: Literal["downloaded", "extracted"] = "downloaded"
    display_title: str = ""
    uploader: str = ""
    write_db: bool = True
    clean_tags: bool = True


class AudioService:
    """整合音频双路径提取、标签封面写入、批量处理与可预览文件名规整。"""

    def __init__(
        self,
        config: AppConfig,
        db: MediaDatabase,
        api: BiliApiClient | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.api = api

    def _fetch_cover(self, cover_url: str) -> bytes | None:
        if not self.config.audio.embed_cover or not cover_url or not self.api:
            return None
        try:
            return self.api.download_bytes(cover_url)
        except Exception:
            return None

    def _apply_tags_and_cover(
        self, audio_path: Path, item: MediaItem | None, detail: VideoDetail | None
    ) -> None:
        if not self.config.audio.embed_metadata:
            return
        title = (
            (item.part_title if item and item.part_title else "")
            or (detail.title if detail else "")
            or (item.title if item else audio_path.stem)
        )
        artist = (detail.uploader if detail else "") or (item.uploader if item else "")
        bvid = (detail.bvid if detail else "") or (item.bvid if item else "")
        write_audio_tags(
            audio_path,
            title=title,
            artist=artist,
            bvid=bvid,
            clean=True,
        )

    def _build_job_for_item(
        self,
        item: MediaItem,
        *,
        output_format: str | None = None,
    ) -> AudioTranscodeJob:
        if not item.video_rel_path:
            raise ExternalToolError(f"{item.bvid} (P{item.page}) 缺少本地视频路径")
        src_path = self.config.resolve_rel_path(item.video_rel_path)
        if not src_path.exists():
            raise ExternalToolError(f"本地视频文件不存在：{src_path}")

        fmt = (output_format or self.config.audio.output_format).lower()
        try:
            rel_parent = src_path.relative_to(self.config.video_path).parent
            out_dir = self.config.audio_path / rel_parent
        except ValueError:
            fav_sub = (
                sanitize_filename(item.source_fav_name, max_len=80) if item.source_fav_name else ""
            )
            out_dir = self.config.audio_path / fav_sub if fav_sub else self.config.audio_path
        dst_path = out_dir / f"{src_path.stem}.{fmt}"
        valid_title = item.title if item.title and "已失效视频" not in item.title else ""
        title = (item.part_title if item.part_title else "") or valid_title or dst_path.stem
        return AudioTranscodeJob(
            bvid=item.bvid,
            page=item.page,
            src_path=src_path,
            dst_path=dst_path,
            fmt=fmt,
            title=title,
            artist=item.uploader,
            delete_src=False,
            status_on_done="extracted",
            display_title=item.title or item.bvid,
            uploader=item.uploader,
        )

    def prepare_hook_job(
        self,
        bvid: str,
        page: int,
        downloaded_audio_path: Path | None,
        detail: VideoDetail | None,
    ) -> AudioTranscodeJob | None:
        """主线程调用：读取 SQLite 信息并构建纯文件级转码任务。"""
        item = self.db.get_item(bvid, page)
        fmt = self.config.audio.output_format
        fav_sub = (
            sanitize_filename(item.source_fav_name, max_len=80)
            if item and item.source_fav_name
            else ""
        )
        base_out_dir = self.config.audio_path / fav_sub if fav_sub else self.config.audio_path

        if downloaded_audio_path is not None:
            if detail and detail.pages:
                total_pages = len(detail.pages)
                dup_stems = find_duplicate_part_stems(detail.pages)
            else:
                same_bvid_items = self.db.query_items(keyword=bvid)
                total_pages = sum(1 for it in same_bvid_items if it.bvid == bvid) or 1
                dup_stems = None

            title = (detail.title if detail else "") or (item.title if item else bvid)
            part_title = item.part_title if item else ""
            if detail and detail.pages and not part_title:
                for pinfo in detail.pages:
                    if pinfo.page == page:
                        part_title = pinfo.part_title
                        break

            target_dir, stem = resolve_page_output_location(
                base_out_dir,
                bvid=bvid,
                title=title,
                page=page,
                part_title=part_title,
                total_pages=total_pages,
                multipart_subdir_above=self.config.download.multipart_subdir_above,
                duplicate_part_stems=dup_stems,
            )
            dst_path = target_dir / f"{stem}.{fmt}"
            tag_title = part_title or (detail.title if detail else "") or (
                item.title if item else dst_path.stem
            )
            artist = (detail.uploader if detail else "") or (item.uploader if item else "")
            return AudioTranscodeJob(
                bvid=bvid,
                page=page,
                src_path=downloaded_audio_path,
                dst_path=dst_path,
                fmt=fmt,
                title=tag_title,
                artist=artist,
                delete_src=True,
                status_on_done="downloaded",
                display_title=part_title or title or bvid,
                uploader=artist,
            )

        if item and item.video_rel_path:
            return self._build_job_for_item(item, output_format=fmt)
        return None

    def run_transcode_job(
        self,
        job: AudioTranscodeJob,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[str, float]:
        """线程安全执行：纯 ffmpeg 转码、写入标签并按需清理临时源（零 SQLite 访问）。"""
        t0 = time.perf_counter()
        try:
            convert_audio_file(
                job.src_path,
                job.dst_path,
                self.config.audio,
                output_format_override=job.fmt,
                on_progress=on_progress,
            )
            if self.config.audio.embed_metadata:
                write_audio_tags(
                    job.dst_path,
                    title=job.title,
                    artist=job.artist,
                    bvid=job.bvid,
                    clean=job.clean_tags,
                )
        finally:
            if job.delete_src:
                job.src_path.unlink(missing_ok=True)
        elapsed = time.perf_counter() - t0
        if job.write_db:
            return self.config.to_rel_path(job.dst_path), elapsed
        return str(job.dst_path), elapsed

    def commit_transcode_result(
        self,
        job: AudioTranscodeJob,
        rel_or_abs_path: str,
        elapsed_sec: float,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        """主线程调用：统一写入 SQLite 状态并播报含耗时的完成日志。"""
        if job.write_db:
            self.db.update_audio_status(
                job.bvid, job.page, job.status_on_done, rel_or_abs_path, job.fmt
            )
        prefix = "提取音频完成" if job.status_on_done == "extracted" else "音频处理完成"
        _emit(
            on_progress,
            "audio",
            f"{prefix}：{rel_or_abs_path}（耗时 {elapsed_sec:.1f}s）",
            level="success",
        )

    def process_from_hook(
        self,
        bvid: str,
        page: int,
        downloaded_audio_path: Path | None,
        detail: VideoDetail | None,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        """供 Downloader 同步回调：准备 -> 转码写标签 -> 主线程落库。"""
        job = self.prepare_hook_job(bvid, page, downloaded_audio_path, detail)
        if job is None:
            return
        rel, elapsed = self.run_transcode_job(job, on_progress=on_progress)
        self.commit_transcode_result(job, rel, elapsed, on_progress=on_progress)

    def extract_for_item(
        self,
        item: MediaItem,
        *,
        output_format: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> Path:
        job = self._build_job_for_item(item, output_format=output_format)
        rel, elapsed = self.run_transcode_job(job, on_progress=on_progress)
        self.commit_transcode_result(job, rel, elapsed, on_progress=on_progress)
        return job.dst_path

    def _resolve_extract_source_dir(self, target_dir: Path) -> tuple[Path, bool]:
        """解析提取源目录；传入音频子目录时自动反查对应的 video/ 目录。"""
        raw = target_dir.expanduser()
        audio_root = self.config.audio_path.resolve()
        resolved = raw.resolve()
        if resolved == audio_root:
            raise ExternalToolError(
                "请先指定具体的子目录名（如 经典歌曲），避免在 audio/ 根目录误扫全库。"
            )
        if resolved.is_relative_to(audio_root):
            rel_sub = resolved.relative_to(audio_root)
            scan = self.config.video_path / rel_sub
            if not scan.exists():
                raise ExternalToolError(f"未找到对应的视频源目录：{scan}")
            return scan, True
        if not raw.exists():
            raise ExternalToolError(f"指定目录不存在：{raw}")
        return raw, False

    def batch_extract(
        self,
        *,
        target_dir: Path | None = None,
        fav: str = "",
        missing_only: bool = False,
        output_format: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AudioTaskResult:
        result = AudioTaskResult()
        fmt = (output_format or self.config.audio.output_format).lower()
        workers = max(1, self.config.audio.transcode_workers)
        jobs: list[AudioTranscodeJob] = []

        if target_dir is not None:
            scan, from_audio_mirror = self._resolve_extract_source_dir(target_dir)
            if from_audio_mirror:
                _emit(on_progress, "audio", f"已由音频目录反查对应视频目录：{scan}")
            videos = sorted(
                p for p in scan.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS
            )
            video_root = self.config.video_path.resolve()
            scan_resolved = scan.resolve()
            _emit(
                on_progress,
                "audio",
                f"准备提取音频（共 {len(videos)} 个视频，并发 {workers}）",
                total=len(videos),
            )
            for idx, vfile in enumerate(videos, start=1):
                vfile_resolved = vfile.resolve()
                if vfile_resolved.is_relative_to(video_root):
                    rel_parent = vfile_resolved.relative_to(video_root).parent
                else:
                    rel_parent = vfile_resolved.relative_to(scan_resolved).parent
                dst_path = self.config.audio_path / rel_parent / f"{vfile.stem}.{fmt}"

                linked_item: MediaItem | None = None
                try:
                    video_rel = self.config.to_rel_path(vfile)
                except ValueError:
                    video_rel = ""
                if video_rel:
                    linked_item = self.db.find_by_video_rel_path(video_rel)

                if linked_item and linked_item.audio_rel_path:
                    existing_audio = self.config.resolve_rel_path(linked_item.audio_rel_path)
                    if existing_audio.exists():
                        result.skipped += 1
                        _emit(
                            on_progress,
                            "audio",
                            f"已存在跳过（库记录）：{linked_item.audio_rel_path}",
                            current=idx,
                            total=len(videos),
                        )
                        continue

                if dst_path.exists():
                    result.skipped += 1
                    _emit(
                        on_progress,
                        "audio",
                        f"已存在跳过：{dst_path.name}",
                        current=idx,
                        total=len(videos),
                    )
                    continue
                _emit(
                    on_progress,
                    "audio",
                    f"正在提取音频第 {idx} 个，共 {len(videos)} 个：{vfile.name}",
                    current=idx,
                    total=len(videos),
                )
                if linked_item is not None:
                    valid_title = (
                        linked_item.title
                        if linked_item.title and "已失效视频" not in linked_item.title
                        else ""
                    )
                    tag_title = linked_item.part_title or valid_title or vfile.stem
                    jobs.append(
                        AudioTranscodeJob(
                            bvid=linked_item.bvid,
                            page=linked_item.page,
                            src_path=vfile,
                            dst_path=dst_path,
                            fmt=fmt,
                            title=tag_title,
                            artist=linked_item.uploader,
                            delete_src=False,
                            status_on_done="extracted",
                            display_title=vfile.name,
                            write_db=True,
                            clean_tags=True,
                        )
                    )
                else:
                    jobs.append(
                        AudioTranscodeJob(
                            bvid="",
                            page=1,
                            src_path=vfile,
                            dst_path=dst_path,
                            fmt=fmt,
                            title=vfile.stem,
                            artist="",
                            delete_src=False,
                            status_on_done="extracted",
                            display_title=vfile.name,
                            write_db=False,
                            clean_tags=True,
                        )
                    )
        else:
            items = self.db.query_items(fav=fav, missing_audio=missing_only or not fav)
            candidates = [i for i in items if i.video_rel_path]
            _emit(
                on_progress,
                "audio",
                f"准备批量提取音频（共 {len(candidates)} 个视频，并发 {workers}）",
                total=len(candidates),
            )
            for idx, item in enumerate(candidates, start=1):
                if missing_only and item.audio_rel_path:
                    result.skipped += 1
                    continue
                _emit(
                    on_progress,
                    "audio",
                    f"正在提取音频第 {idx} 个，共 {len(candidates)} 个："
                    f"{item.title or item.bvid} (P{item.page})",
                    current=idx,
                    total=len(candidates),
                )
                try:
                    jobs.append(self._build_job_for_item(item, output_format=fmt))
                except Exception as exc:
                    result.failed += 1
                    result.errors.append(f"{item.bvid} (P{item.page}): {exc}")
                    _emit(on_progress, "audio", f"提取失败 {item.bvid}：{exc}", level="error")

        if not jobs:
            return result

        if workers <= 1 or len(jobs) == 1:
            for job in jobs:
                try:
                    rel_or_abs, elapsed = self.run_transcode_job(job, on_progress=on_progress)
                    self.commit_transcode_result(job, rel_or_abs, elapsed, on_progress=on_progress)
                    result.processed += 1
                    result.outputs.append(rel_or_abs)
                except Exception as exc:
                    result.failed += 1
                    err_key = f"{job.bvid} (P{job.page})" if job.bvid else job.display_title
                    result.errors.append(f"{err_key}: {exc}")
                    _emit(on_progress, "audio", f"提取失败 {err_key}：{exc}", level="error")
            return result

        with ThreadPoolExecutor(max_workers=workers) as executor:
            fut_map = {
                executor.submit(self.run_transcode_job, job, on_progress=on_progress): job
                for job in jobs
            }
            for fut in as_completed(fut_map):
                job = fut_map[fut]
                try:
                    rel_or_abs, elapsed = fut.result()
                    self.commit_transcode_result(job, rel_or_abs, elapsed, on_progress=on_progress)
                    result.processed += 1
                    result.outputs.append(rel_or_abs)
                except Exception as exc:
                    result.failed += 1
                    err_key = f"{job.bvid} (P{job.page})" if job.bvid else job.display_title
                    result.errors.append(f"{err_key}: {exc}")
                    _emit(on_progress, "audio", f"提取失败 {err_key}：{exc}", level="error")
        return result

    def plan_rename(
        self,
        *,
        target_dir: Path | None = None,
        rules: tuple[str, ...] | None = None,
        custom_regex: str | None = None,
    ) -> RenamePlan:
        """生成音频文件名规整预览计划（检测磁盘与批内冲突，不修改文件）。"""
        scan = (target_dir or self.config.audio_path).expanduser()
        use_rules = rules if rules is not None else self.config.audio.rename.rules
        use_regex = (
            custom_regex if custom_regex is not None else self.config.audio.rename.custom_regex
        )

        plan = RenamePlan()
        if not scan.exists():
            return plan

        files = sorted(
            p for p in scan.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        )
        claimed_targets: set[Path] = set()
        for fp in files:
            old_rel = self.config.to_rel_path(fp)
            linked = self.db.find_by_audio_rel_path(old_rel)
            bvid = linked.bvid if linked else None
            page = linked.page if linked else None

            new_stem = extract_song_name(fp.stem, rules=use_rules, custom_regex=use_regex)
            if not new_stem or new_stem == fp.stem:
                plan.entries.append(
                    RenameEntry(
                        old_rel_path=old_rel,
                        new_rel_path=old_rel,
                        status="unchanged",
                        reason="未匹配规则或名称无变化",
                        bvid=bvid,
                        page=page,
                    )
                )
                continue

            new_fp = fp.with_name(f"{new_stem}{fp.suffix}")
            new_rel = self.config.to_rel_path(new_fp)
            if new_fp.exists() or new_fp in claimed_targets:
                plan.entries.append(
                    RenameEntry(
                        old_rel_path=old_rel,
                        new_rel_path=new_rel,
                        status="conflict",
                        reason="目标文件名已存在或与其他项冲突",
                        bvid=bvid,
                        page=page,
                    )
                )
                continue

            claimed_targets.add(new_fp)
            plan.entries.append(
                RenameEntry(
                    old_rel_path=old_rel,
                    new_rel_path=new_rel,
                    status="ok",
                    reason="可重命名",
                    bvid=bvid,
                    page=page,
                )
            )
        return plan

    def apply_rename(self, plan: RenamePlan) -> int:
        """执行预览计划中的无冲突项，并同步更新 SQLite 中 audio_rel_path。"""
        renamed = 0
        for entry in plan.entries:
            if entry.status != "ok":
                continue
            old_abs = self.config.resolve_rel_path(entry.old_rel_path)
            new_abs = self.config.resolve_rel_path(entry.new_rel_path)
            if not old_abs.exists() or new_abs.exists():
                continue
            old_abs.rename(new_abs)
            self.db.update_audio_rel_path_by_old(entry.old_rel_path, entry.new_rel_path)
            renamed += 1
        return renamed
