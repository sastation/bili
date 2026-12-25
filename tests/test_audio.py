"""音频处理与文件名规整测试（含本机真实 ffmpeg 端到端测试）。"""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from bili.audio import (
    AudioService,
    build_fast_loudness_filter,
    convert_audio_file,
    extract_song_name,
    parse_ebur128_summary,
    parse_mp3_quality_args,
    write_audio_tags,
)
from bili.config import AppConfig, AudioConfig
from bili.db import MediaDatabase
from bili.models import ProgressEvent, VideoDetail, VideoPageInfo

# 1x1 像素有效 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _make_sample_mp4(dest: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.5",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dest


def test_parse_mp3_quality_args() -> None:
    assert parse_mp3_quality_args("vbr2") == [
        "-c:a",
        "libmp3lame",
        "-q:a",
        "2",
        "-compression_level",
        "7",
    ]
    assert parse_mp3_quality_args("192k") == [
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        "-compression_level",
        "7",
    ]


def test_parse_ebur128_summary_and_build_fast_loudness_filter() -> None:
    sample = """
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -21.6 LUFS
    Threshold: -31.6 LUFS

  Sample peak:
    Peak:      -20.0 dBFS
"""
    assert parse_ebur128_summary(sample) == (-21.6, -20.0)
    assert parse_ebur128_summary("no summary here") is None

    # 1. 不超峰值 -> 纯线性 volume
    assert build_fast_loudness_filter(-21.6, -20.0, target_i=-14.0, target_tp=-1.5) == (
        "volume=7.60dB"
    )
    # 2. 放大后超峰值 -> volume + 轻度 alimiter 防破音
    flt = build_fast_loudness_filter(-20.0, -3.0, target_i=-14.0, target_tp=-1.5)
    assert flt is not None
    assert flt.startswith("volume=6.00dB,alimiter=limit=")
    assert flt.endswith(":level=false")
    # 3. 纯静音 -> 返回 None，不拉爆底噪
    assert build_fast_loudness_filter(-70.5, -90.0) is None


def test_extract_song_name_rules() -> None:
    assert extract_song_name("【洛天依】《星夜》Official MV") == "星夜"
    assert extract_song_name("经典合集(P1. 后来)") == "P1. 后来"
    assert (
        extract_song_name(
            "01 - 晴天 - 周杰伦",
            rules=("regex",),
            custom_regex=r"^\d+\s*-\s*(?P<name>[^-]+?)\s*-",
        )
        == "晴天"
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_real_ffmpeg_2pass_loudnorm_mp3_and_lossless_m4a_with_tags(tmp_path: Path) -> None:
    src = _make_sample_mp4(tmp_path / "sample.mp4")

    # 1. MP3 + 2-pass loudnorm (-14 LUFS / TP=-1.5)
    mp3_out = tmp_path / "out.mp3"
    convert_audio_file(src, mp3_out, AudioConfig(output_format="mp3", mp3_quality="vbr2"))
    assert mp3_out.exists() and mp3_out.stat().st_size > 1000
    write_audio_tags(
        mp3_out,
        title="测试歌名",
        artist="洛天依",
        album="VC.02",
        bvid="BV1test12345",
        cover_bytes=TINY_PNG,
    )
    id3 = ID3(mp3_out)
    assert id3.version == (2, 3, 0)
    assert str(id3["TIT2"]) == "测试歌名"
    assert str(id3["TPE1"]) == "洛天依"
    assert str(id3["TXXX:BVID"]) == "BV1test12345"
    assert len(id3.getall("APIC")) == 1

    # clean=True 应清除专辑与封面，同时自动保留原有隐藏 BVID 并保持 ID3v2.3
    write_audio_tags(mp3_out, title="纯净歌名", artist="洛天依", clean=True)
    clean_id3 = ID3(mp3_out)
    assert clean_id3.version == (2, 3, 0)
    assert str(clean_id3["TIT2"]) == "纯净歌名"
    assert str(clean_id3["TPE1"]) == "洛天依"
    assert str(clean_id3["TXXX:BVID"]) == "BV1test12345"
    assert clean_id3.getall("TALB") == []
    assert clean_id3.getall("APIC") == []

    # 2. M4A 零重编码无损封装 + 标签与封面
    m4a_out = tmp_path / "out.m4a"
    convert_audio_file(src, m4a_out, AudioConfig(output_format="m4a"))
    assert m4a_out.exists() and m4a_out.stat().st_size > 500
    write_audio_tags(
        m4a_out,
        title="无损测试",
        artist="初音未来",
        album="Ai",
        bvid="BV1test67890",
        cover_bytes=TINY_PNG,
    )
    mp4 = MP4(m4a_out)
    assert mp4.tags is not None
    assert mp4.tags["\xa9nam"] == ["无损测试"]
    assert mp4.tags["\xa9ART"] == ["初音未来"]
    assert mp4.tags["----:com.bili:bvid"] == [b"BV1test67890"]
    assert len(mp4.tags["covr"]) == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_audio_service_extract_and_rename_preview_conflict_db_sync(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    src = _make_sample_mp4(app_config.video_path / "Ai" / "【合集】《你好》.mp4")
    db.upsert_metadata(
        bvid="BV1audio0001",
        page=1,
        title="【合集】《你好》",
        uploader="UP主",
        source_fav_name="Ai",
    )
    db.update_video_status("BV1audio0001", 1, "downloaded", app_config.to_rel_path(src))

    svc = AudioService(app_config, db)
    events: list[ProgressEvent] = []
    res = svc.batch_extract(missing_only=True, output_format="m4a", on_progress=events.append)
    assert res.processed == 1
    msgs = [e.message for e in events]
    start_idx = next(i for i, m in enumerate(msgs) if "正在提取音频第 1 个，共 1 个" in m)
    done_idx = next(i for i, m in enumerate(msgs) if "提取音频完成：" in m)
    assert start_idx < done_idx
    item = db.get_item("BV1audio0001", 1)
    assert item is not None
    assert item.audio_rel_path == "audio/Ai/【合集】《你好》.m4a"

    # 再放一个会冲突的文件
    conflict_file = app_config.audio_path / "Ai" / "《再见》A.m4a"
    conflict_file.write_bytes(b"a")
    (app_config.audio_path / "Ai" / "再见.m4a").write_bytes(b"existing")

    # 1. 预览不改盘
    plan = svc.plan_rename(target_dir=app_config.audio_path / "Ai")
    status_by_old = {e.old_rel_path: e.status for e in plan.entries}
    assert status_by_old["audio/Ai/【合集】《你好》.m4a"] == "ok"
    assert status_by_old["audio/Ai/《再见》A.m4a"] == "conflict"
    assert (app_config.audio_path / "Ai" / "【合集】《你好》.m4a").exists()

    # 2. 执行后重命名并同步更新 SQLite 相对路径
    renamed = svc.apply_rename(plan)
    assert renamed == 1
    assert (app_config.audio_path / "Ai" / "你好.m4a").exists()
    assert conflict_file.exists()  # 冲突项保持不动

    updated = db.get_item("BV1audio0001", 1)
    assert updated is not None
    assert updated.audio_rel_path == "audio/Ai/你好.m4a"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_audio_mirrors_multipart_subdir_for_extract_and_hook(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    app_config.audio.output_format = "m4a"
    svc = AudioService(app_config, db)

    # 1. 本地提取音频自动镜像 <收藏夹>/<视频名>/<分P名>
    src = _make_sample_mp4(app_config.video_path / "Ai" / "经典合集" / "后来.mp4")
    db.upsert_metadata(
        bvid="BV1mpAudio001",
        page=1,
        title="经典合集",
        part_title="后来",
        uploader="UP主",
        source_fav_name="Ai",
    )
    db.update_video_status("BV1mpAudio001", 1, "downloaded", app_config.to_rel_path(src))
    item = db.get_item("BV1mpAudio001", 1)
    assert item is not None
    out = svc.extract_for_item(item, output_format="m4a")
    assert out == app_config.audio_path / "Ai" / "经典合集" / "后来.m4a"
    assert db.get_item("BV1mpAudio001", 1).audio_rel_path == "audio/Ai/经典合集/后来.m4a"  # type: ignore[union-attr]

    # 2. 纯音频直下回调（3P）同样按 <收藏夹>/<视频名>/<纯分P名> 落盘
    tmp_src = _make_sample_mp4(app_config.storage_root / ".tmp_audio" / "BV1mpHook0003_p1.m4a")
    detail = VideoDetail(
        bvid="BV1mpHook0003",
        title="经典合集",
        uploader="UP主",
        duration_sec=180,
        pages=[
            VideoPageInfo(page=1, cid=1, part_title="约定", duration_sec=60),
            VideoPageInfo(page=2, cid=2, part_title="遇见", duration_sec=60),
            VideoPageInfo(page=3, cid=3, part_title="晴天", duration_sec=60),
        ],
    )
    db.upsert_metadata(
        bvid="BV1mpHook0003",
        page=1,
        title="经典合集",
        part_title="约定",
        uploader="UP主",
        source_fav_name="Ai",
    )
    svc.process_from_hook("BV1mpHook0003", 1, tmp_src, detail)
    assert not tmp_src.exists()
    out_hook = app_config.audio_path / "Ai" / "经典合集" / "约定.m4a"
    assert db.get_item("BV1mpHook0003", 1).audio_rel_path == "audio/Ai/经典合集/约定.m4a"  # type: ignore[union-attr]
    # 多分 P 初始标签应优先使用分 P 名作为标题，且不写专辑/封面
    hook_mp4 = MP4(out_hook)
    assert hook_mp4.tags is not None
    assert hook_mp4.tags["\xa9nam"] == ["约定"]
    assert "\xa9alb" not in hook_mp4.tags
    assert "covr" not in hook_mp4.tags


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_convert_audio_file_without_audio_stream_gives_friendly_error(tmp_path: Path) -> None:
    from bili.models import ExternalToolError

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    video_only = tmp_path / "silent_video_only.mp4"
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=0.5",
            "-c:v",
            "libx264",
            "-an",
            str(video_only),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    with pytest.raises(ExternalToolError, match="源文件不含音频轨"):
        convert_audio_file(
            video_only,
            tmp_path / "out.mp3",
            AudioConfig(output_format="mp3", mp3_quality="vbr2"),
        )


def _measure_lufs(audio_path: Path) -> float:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-i",
            str(audio_path),
            "-vn",
            "-af",
            "ebur128=peak=sample",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = parse_ebur128_summary(proc.stderr)
    assert parsed is not None
    return parsed[0]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_fast_loudness_applies_to_both_mp3_and_m4a_when_enabled(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    quiet_src = tmp_path / "quiet.mp4"
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.5",
            "-af",
            "volume=-12dB",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(quiet_src),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    src_i = _measure_lufs(quiet_src)
    assert src_i < -20.0

    # 1. loudnorm_enabled=True 时 MP3 拉近至 -14 LUFS 附近
    mp3_out = tmp_path / "norm.mp3"
    convert_audio_file(
        quiet_src,
        mp3_out,
        AudioConfig(output_format="mp3", mp3_quality="vbr2", loudnorm_enabled=True),
    )
    mp3_i = _measure_lufs(mp3_out)
    assert -16.5 <= mp3_i <= -12.0

    # 2. loudnorm_enabled=True 时 M4A 同样拉近至 -14 LUFS 附近
    m4a_norm = tmp_path / "norm.m4a"
    convert_audio_file(
        quiet_src,
        m4a_norm,
        AudioConfig(output_format="m4a", loudnorm_enabled=True),
    )
    m4a_norm_i = _measure_lufs(m4a_norm)
    assert -16.5 <= m4a_norm_i <= -12.0

    # 3. loudnorm_enabled=False 时 M4A 走无损直拷，保留原低音量
    m4a_copy = tmp_path / "copy.m4a"
    convert_audio_file(
        quiet_src,
        m4a_copy,
        AudioConfig(output_format="m4a", loudnorm_enabled=False),
    )
    m4a_copy_i = _measure_lufs(m4a_copy)
    assert abs(m4a_copy_i - src_i) < 0.8


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_batch_extract_concurrent_workers_updates_db_and_logs_elapsed(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    app_config.audio.output_format = "mp3"
    app_config.audio.transcode_workers = 2
    for idx in (1, 2):
        src = _make_sample_mp4(app_config.video_path / "Ai" / f"并发曲目{idx}.mp4")
        db.upsert_metadata(
            bvid=f"BV1parAudio0{idx}",
            page=1,
            title=f"并发曲目{idx}",
            uploader="UP主",
            source_fav_name="Ai",
        )
        db.update_video_status(
            f"BV1parAudio0{idx}", 1, "downloaded", app_config.to_rel_path(src)
        )

    svc = AudioService(app_config, db)
    events: list[ProgressEvent] = []
    res = svc.batch_extract(missing_only=True, on_progress=events.append)
    assert res.processed == 2
    assert res.failed == 0
    for idx in (1, 2):
        item = db.get_item(f"BV1parAudio0{idx}", 1)
        assert item is not None
        assert item.audio_status == "extracted"
        assert item.audio_rel_path == f"audio/Ai/并发曲目{idx}.mp3"
    done_msgs = [e.message for e in events if "提取音频完成：" in e.message]
    assert len(done_msgs) == 2
    assert all("耗时 " in m and "s）" in m for m in done_msgs)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_batch_extract_from_audio_subdir_mirrors_video_and_dedups(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    from bili.models import ExternalToolError

    app_config.audio.output_format = "mp3"
    app_config.audio.transcode_workers = 1
    svc = AudioService(app_config, db)

    # 1. 音频根目录必须拦截提示指定子目录
    with pytest.raises(ExternalToolError, match="子目录名"):
        svc.batch_extract(target_dir=app_config.audio_path)

    # 2. 对应的 video 子目录不存在时给出明确提示
    with pytest.raises(ExternalToolError, match="未找到对应的视频源目录"):
        svc.batch_extract(target_dir=app_config.audio_path / "不存在的分类")

    # 3. 准备 4 类视频：
    #    - 孤儿嵌套视频（未入库）
    #    - 库中已标记 invalid 且标题被覆盖为“已失效视频”的本地视频
    #    - 镜像目标已存在的视频（应跳过）
    #    - 库中已有改名后音频且磁盘存在的视频（应跳过）
    orphan = _make_sample_mp4(app_config.video_path / "经典歌曲" / "合集A" / "老歌.mp4")
    tracked_invalid = _make_sample_mp4(app_config.video_path / "经典歌曲" / "失效但有文件.mp4")
    db.upsert_metadata(
        bvid="BV1invLocal01",
        page=1,
        title="已失效视频",
        uploader="老歌手",
        source_fav_name="经典歌曲",
    )
    db.update_video_status(
        "BV1invLocal01", 1, "invalid", app_config.to_rel_path(tracked_invalid)
    )

    _make_sample_mp4(app_config.video_path / "经典歌曲" / "已存在同名.mp4")
    mirrored_existing = app_config.audio_path / "经典歌曲" / "已存在同名.mp3"
    mirrored_existing.parent.mkdir(parents=True, exist_ok=True)
    mirrored_existing.write_bytes(b"existing-mp3")

    renamed_src = _make_sample_mp4(app_config.video_path / "经典歌曲" / "【合集】《后来》.mp4")
    renamed_audio = app_config.audio_path / "经典歌曲" / "后来.mp3"
    renamed_audio.write_bytes(b"renamed-mp3")
    db.upsert_metadata(bvid="BV1renamed001", page=1, title="后来", uploader="刘若英")
    db.update_video_status("BV1renamed001", 1, "downloaded", app_config.to_rel_path(renamed_src))
    db.update_audio_status(
        "BV1renamed001", 1, "extracted", app_config.to_rel_path(renamed_audio), "mp3"
    )

    events: list[ProgressEvent] = []
    res = svc.batch_extract(
        target_dir=app_config.audio_path / "经典歌曲",
        output_format="mp3",
        on_progress=events.append,
    )
    assert res.processed == 2
    assert res.skipped == 2
    assert res.failed == 0
    assert any("已由音频目录反查对应视频目录" in e.message for e in events)

    orphan_out = app_config.audio_path / "经典歌曲" / "合集A" / "老歌.mp3"
    assert orphan.exists()
    assert orphan_out.exists()
    assert not (app_config.audio_path / "老歌.mp3").exists()
    orphan_id3 = ID3(orphan_out)
    assert orphan_id3.version == (2, 3, 0)
    assert str(orphan_id3["TIT2"]) == "老歌"

    inv_out = app_config.audio_path / "经典歌曲" / "失效但有文件.mp3"
    assert inv_out.exists()
    inv_id3 = ID3(inv_out)
    assert inv_id3.version == (2, 3, 0)
    assert str(inv_id3["TIT2"]) == "失效但有文件"
    assert str(inv_id3["TPE1"]) == "老歌手"
    assert str(inv_id3["TXXX:BVID"]) == "BV1invLocal01"

    inv_item = db.get_item("BV1invLocal01", 1)
    assert inv_item is not None
    assert inv_item.audio_status == "extracted"
    assert inv_item.audio_rel_path == "audio/经典歌曲/失效但有文件.mp3"
    assert not (app_config.audio_path / "经典歌曲" / "【合集】《后来》.mp3").exists()
