"""一次性离线补打已处理标记脚本测试。"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
from mutagen.id3 import ID3

from bili.audio import read_audio_tag_state, write_audio_tags
from bili.config import write_example_config
from bili.db import MediaDatabase
from bili.tagger import MusicLookupClient, SongCandidate, TagService


def _load_stamp_module() -> ModuleType:
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "stamp_tagged_audio.py"
    spec = importlib.util.spec_from_file_location("stamp_tagged_audio", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_sample_mp3(dest: Path) -> Path:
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
            "sine=frequency=440:duration=0.5",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "4",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dest


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_stamp_script_preview_apply_protect_suspect_and_zero_network(tmp_path: Path) -> None:
    mod = _load_stamp_module()
    cfg_path = tmp_path / "config.toml"
    storage = tmp_path / "storage"
    write_example_config(cfg_path, storage_root=storage)

    from bili.config import load_config

    cfg = load_config(cfg_path)
    subdir = cfg.audio_path / "经典歌曲"

    # 1. ready: 已处理干净歌名/歌手 + BVID（无 BILI_TAGGED）
    ready_fp = _make_sample_mp3(subdir / "晴天_raw.mp3")
    write_audio_tags(
        ready_fp,
        title="晴天",
        artist="周杰伦",
        album="旧专辑",
        bvid="BV1ready00001",
        clean=False,
        mark_tagged=False,
    )

    # 2. already_stamped: 已有标记
    done_fp = _make_sample_mp3(subdir / "星夜.mp3")
    write_audio_tags(
        done_fp,
        title="星夜",
        artist="洛天依",
        bvid="BV1done000001",
        clean=True,
        mark_tagged=True,
    )

    # 3. missing_tag: 缺歌手
    miss_fp = _make_sample_mp3(subdir / "孤儿歌.mp3")
    write_audio_tags(miss_fp, title="孤儿歌", artist="", clean=True, mark_tagged=False)

    # 4. suspect #1: 歌名与含编号/连字符原文件名完全一致
    sus1_fp = _make_sample_mp3(subdir / "039. 老狼-同桌的你.mp3")
    write_audio_tags(
        sus1_fp,
        title="039. 老狼-同桌的你",
        artist="怀旧搬运号",
        clean=True,
        mark_tagged=False,
    )

    # 5. suspect #2: 歌手与 bili.db 内搬运 UP 主同名
    sus2_fp = _make_sample_mp3(subdir / "测试曲.mp3")
    write_audio_tags(
        sus2_fp,
        title="测试曲",
        artist="搬运UP",
        bvid="BV1susDb00001",
        clean=True,
        mark_tagged=False,
    )

    with MediaDatabase(cfg.db_path) as db:
        db.upsert_metadata(bvid="BV1susDb00001", page=1, title="测试曲", uploader="搬运UP")
        db.update_audio_status(
            "BV1susDb00001", 1, "downloaded", cfg.to_rel_path(sus2_fp), "mp3"
        )

        # 1. 默认预览不改盘
        rc_preview = mod.main(["经典歌曲", "--config", str(cfg_path)])
        assert rc_preview == 0
        assert read_audio_tag_state(ready_fp)[3] is False
        assert read_audio_tag_state(sus1_fp)[3] is False
        assert read_audio_tag_state(sus2_fp)[3] is False
        assert read_audio_tag_state(miss_fp)[3] is False

        # 2. --apply 默认只补标 ready，保留原标签/BVID 且为精简 ID3v2.3
        rc_apply = mod.main(["经典歌曲", "--config", str(cfg_path), "--apply"])
        assert rc_apply == 0
        assert read_audio_tag_state(ready_fp) == ("晴天", "周杰伦", "BV1ready00001", True)
        ready_id3 = ID3(ready_fp)
        assert ready_id3.version == (2, 3, 0)
        assert str(ready_id3["TXXX:BILI_TAGGED"]) == "1"
        assert ready_id3.getall("TALB") == []
        assert read_audio_tag_state(miss_fp)[3] is False
        assert read_audio_tag_state(sus1_fp)[3] is False
        assert read_audio_tag_state(sus2_fp)[3] is False

        # 3. 验证 TagService.plan_tags 对已补标文件严格零联网跳过
        queried: list[str] = []

        class _SpyLookup(MusicLookupClient):
            def search_qq(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
                queried.append(query)
                return []

            def search_netease(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
                queried.append(query)
                return []

            def search_itunes(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
                queried.append(query)
                return []

        lookup = _SpyLookup(min_interval_sec=0)
        try:
            svc = TagService(cfg, db, lookup_client=lookup)
            plan = svc.plan_tags(target_dir=subdir)
            by_name = {Path(e.rel_path).name: e for e in plan.entries}
            assert by_name["晴天_raw.mp3"].source == "已标记"
            assert by_name["星夜.mp3"].source == "已标记"
            assert all("晴天" not in q and "星夜" not in q for q in queried)
            assert any("同桌的你" in q or "测试曲" in q for q in queried)
        finally:
            lookup.close()

        # 4. 加 --include-suspect 后可一并补标疑似项，仍跳过缺标签项
        rc_sus = mod.main(
            ["经典歌曲", "--config", str(cfg_path), "--apply", "--include-suspect"]
        )
        assert rc_sus == 0
        assert read_audio_tag_state(sus1_fp)[3] is True
        assert read_audio_tag_state(sus2_fp)[3] is True
        assert read_audio_tag_state(miss_fp)[3] is False
