"""音频标签智能识别引擎测试（Vsinger 规则 + 网易云/iTunes Mock + 真实 MP3 ID3v2.3）。"""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from mutagen.id3 import ID3
from typer.testing import CliRunner

from bili.audio import read_audio_tags, write_audio_tags
from bili.cli import app
from bili.config import AppConfig
from bili.db import MediaDatabase
from bili.tagger import (
    MusicLookupClient,
    SongCandidate,
    TagService,
    parse_local_hint,
    resolve_file_tag,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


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
            "sine=frequency=440:duration=1.0",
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


def _mock_lookup(
    netease_map: dict[str, list[dict]] | None = None,
    itunes_map: dict[str, list[dict]] | None = None,
    qq_map: dict[str, list[dict]] | None = None,
) -> MusicLookupClient:
    from urllib.parse import parse_qs

    qq_data = qq_map or {}
    ne_data = netease_map or {}
    itunes_data = itunes_map or {}

    def _handler(request: httpx.Request) -> httpx.Response:
        if "c.y.qq.com" in request.url.host:
            q = request.url.params.get("w", "")
            songs = qq_data.get(q)
            if songs is None:
                for k, v in qq_data.items():
                    if k and k in q:
                        songs = v
                        break
            return httpx.Response(200, json={"data": {"song": {"list": songs or []}}})
        if "music.163.com" in request.url.host:
            if request.method == "POST":
                body = parse_qs(request.content.decode("utf-8"))
                q = body.get("s", [""])[0]
            else:
                q = request.url.params.get("s", "")
            songs = ne_data.get(q)
            if songs is None:
                for k, v in ne_data.items():
                    if k and k in q:
                        songs = v
                        break
            return httpx.Response(200, json={"code": 200, "result": {"songs": songs or []}})
        if "itunes.apple.com" in request.url.host:
            q = request.url.params.get("term", "")
            results = itunes_data.get(q)
            if results is None:
                for k, v in itunes_data.items():
                    if k and k in q:
                        results = v
                        break
            return httpx.Response(200, json={"results": results or []})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    return MusicLookupClient(client=client, min_interval_sec=0)


def test_parse_local_hint_vsinger_and_pop() -> None:
    h1 = parse_local_hint("【洛天依原创】权御天下【ilem】")
    assert h1.virtual_singers == ("洛天依",)
    assert h1.song_hint == "权御天下"

    h2 = parse_local_hint("01. 洛天依&言和 - 普通DISCO (4K修复)")
    assert h2.virtual_singers == ("洛天依", "言和")
    assert h2.song_hint == "普通DISCO"

    # 合集子目录场景：主文件名无歌姬名，从父目录继承
    h3 = parse_local_hint("02. 霜雪千年", parent_name="【洛天依】精选合集")
    assert h3.virtual_singers == ("洛天依",)
    assert h3.song_hint == "霜雪千年"

    # 流行歌 A - B（保留 pair 给联网校验）
    h4 = parse_local_hint("晴天 - 周杰伦 [Hi-Res]")
    assert h4.virtual_singers == ()
    assert h4.pair == ("晴天", "周杰伦")

    # 4 位年份不被当作序号截断
    h5 = parse_local_hint("1973 - James Blunt")
    assert h5.pair == ("1973", "James Blunt")

    # 推荐语/感叹句绝不误判为歌手名
    h6 = parse_local_hint("“一听这首歌就有心痛的感觉”《Love Is Gone》")
    assert h6.song_hint == "Love Is Gone"
    assert h6.artist_hint == ""

    h7 = parse_local_hint("1986年发表的热门单曲《Because I Love You 因为我爱你》很经典")
    assert h7.song_hint == "Because I Love You 因为我爱你"
    assert h7.artist_hint == ""

    # 书名号内的 歌手&组合-歌名
    h8 = parse_local_hint("《391&Mangoo-Play》")
    assert h8.pair == ("391&Mangoo", "Play")

    # 截断未闭合括号与【歌名】推荐语
    h9 = parse_local_hint("Imagine Dragons&Broiler-Shots (feat. Broiler) [Bro")
    assert h9.pair == ("Imagine Dragons&Broiler", "Shots (feat. Broiler)")

    h10 = parse_local_hint("【In The Shadow Of The Sun】这是一首直击心灵的歌曲！")
    assert h10.song_hint == "In The Shadow Of The Sun"
    assert h10.artist_hint == ""

    # 书名号内前置编号剥离，同时保护数字开头真实歌名
    assert parse_local_hint("《001.隐形的翅膀》").song_hint == "隐形的翅膀"
    assert (
        parse_local_hint("《009.同桌的你(95年红星版)》").song_hint == "同桌的你(95年红星版)"
    )
    assert parse_local_hint("《100.一万次悲伤》").song_hint == "一万次悲伤"
    assert parse_local_hint("《7 Years》").song_hint == "7 Years"
    assert parse_local_hint("《21 Guns》").song_hint == "21 Guns"
    assert parse_local_hint("《10,000 Hours》").song_hint == "10,000 Hours"

    # 欧美常见格式：保护末尾 x、清字幕组与纯英文后的中文制作人括号、护栏保护华语括号
    assert parse_local_hint("Ava Max - Sweet But Psycho娃子字幕组").pair == (
        "Ava Max",
        "Sweet But Psycho",
    )
    assert parse_local_hint(
        "David Guetta,Jamie Scott,Martin Garrix - So Far Away"
    ).pair == ("David Guetta,Jamie Scott,Martin Garrix", "So Far Away")
    assert parse_local_hint("Anne-Marie&David Guetta - Don-t Leave Me Alone").pair == (
        "Anne-Marie&David Guetta",
        "Don-t Leave Me Alone",
    )
    assert parse_local_hint("Alessia Cara - Scars To Your Beautiful（杰特尔·DK）").pair == (
        "Alessia Cara",
        "Scars To Your Beautiful",
    )
    assert parse_local_hint("Alan Walker - Faded (柚子制)").pair == ("Alan Walker", "Faded")
    assert parse_local_hint("A神（鸽子王） - Wake Me Up (Fang1169制)").pair == (
        "A神（鸽子王）",
        "Wake Me Up",
    )
    assert parse_local_hint("Sia- Elastic Heart").pair == ("Sia", "Elastic Heart")
    assert parse_local_hint("大烟鬼 大牙-Don_-t Let Me Down @柚子木字幕组").pair == (
        "大烟鬼 大牙",
        "Don_-t Let Me Down",
    )
    assert parse_local_hint("NF— Let You Down (青柠字幕组)").pair == ("NF", "Let You Down")


def test_western_pop_aliases_and_feat_lookup() -> None:
    qq_map = {
        "Ariana Grande Break Free": [
            {"songname": "Break Free", "singer": [{"name": "Ariana Grande"}]}
        ],
        "The Chainsmokers & Daya Don't Let Me Down": [
            {
                "songname": "Don't Let Me Down",
                "singer": [{"name": "The Chainsmokers"}, {"name": "Daya"}],
            }
        ],
        "Alan Walker Darkside": [
            {
                "songname": "Darkside",
                "singer": [{"name": "Alan Walker"}, {"name": "Au/Ra"}],
            }
        ],
        "Sweet But Psycho": [
            {"songname": "Sweet but Psycho", "singer": [{"name": "Ava Max"}]}
        ],
    }
    lookup = _mock_lookup(qq_map=qq_map)
    try:
        e1 = resolve_file_tag(
            rel_path="audio/A妹 - Break Free  (迪幻字幕组).mp3",
            primary_name="A妹 - Break Free  (迪幻字幕组)",
            lookup=lookup,
        )
        assert (e1.status, e1.new_title, e1.new_artist) == (
            "matched",
            "Break Free",
            "Ariana Grande",
        )

        e2 = resolve_file_tag(
            rel_path="audio/大烟鬼 大牙-Don_-t Let Me Down @柚子木字幕组.mp3",
            primary_name="大烟鬼 大牙-Don_-t Let Me Down @柚子木字幕组",
            lookup=lookup,
        )
        assert (e2.status, e2.new_title, e2.new_artist) == (
            "matched",
            "Don't Let Me Down",
            "The Chainsmokers / Daya",
        )

        e3 = resolve_file_tag(
            rel_path="audio/Alan Walker - Darkside  ft. Au_Ra and Tomine Harket @柚子木字幕组.mp3",
            primary_name="Alan Walker - Darkside  ft. Au_Ra and Tomine Harket @柚子木字幕组",
            lookup=lookup,
        )
        assert (e3.status, e3.new_title, e3.new_artist) == (
            "matched",
            "Darkside",
            "Alan Walker / Au/Ra",
        )

        e4 = resolve_file_tag(
            rel_path="audio/Ava Max - Sweet But Psycho娃子字幕组.mp3",
            primary_name="Ava Max - Sweet But Psycho娃子字幕组",
            lookup=lookup,
        )
        assert (e4.status, e4.new_title, e4.new_artist) == (
            "matched",
            "Sweet but Psycho",
            "Ava Max",
        )
    finally:
        lookup.close()


def test_real_classic_pop_variants_and_provider_circuit_breaker() -> None:
    qq_map = {
        "Love Is Gone": [
            {
                "songname": "Love Is Gone (Acoustic)",
                "singer": [{"name": "SLANDER"}, {"name": "Dylan Matthew"}],
            }
        ],
        "Because I Love You": [
            {"songname": "Because I Love You", "singer": [{"name": "Shakin' Stevens"}]}
        ],
        "Please Don't Go": [
            {"songname": "Please Don't Go", "singer": [{"name": "Mike Posner"}]}
        ],
    }
    lookup = _mock_lookup(qq_map=qq_map)
    try:
        # 1. 推荐语被过滤，Acoustic 良性后缀匹配成功（即使旧标签被误写成推荐语也能重新修复）
        e1 = resolve_file_tag(
            rel_path="audio/“一听这首歌就有心痛的感觉”《Love Is Gone》.mp3",
            primary_name="“一听这首歌就有心痛的感觉”《Love Is Gone》",
            current_title="Love Is Gone",
            current_artist="“一听这首歌就有心痛的感觉”",
            lookup=lookup,
        )
        assert e1.status == "matched"
        assert e1.new_title == "Love Is Gone (Acoustic)"
        assert e1.new_artist == "SLANDER / Dylan Matthew"
        assert e1.source == "QQ音乐"

        # 2. 中英双语书名号通过纯英文变体命中
        e2 = resolve_file_tag(
            rel_path="audio/1986年发表的热门单曲《Because I Love You 因为我爱你》很经典.mp3",
            primary_name="1986年发表的热门单曲《Because I Love You 因为我爱你》很经典",
            lookup=lookup,
        )
        assert e2.status == "matched"
        assert e2.new_title == "Because I Love You"
        assert e2.new_artist == "Shakin' Stevens"

        # 3. 缩写连字符 Don-t 自动还原 Don't 后命中
        e3 = resolve_file_tag(
            rel_path="audio/《Please Don-t Go》.mp3",
            primary_name="《Please Don-t Go》",
            lookup=lookup,
        )
        assert e3.status == "matched"
        assert e3.new_title == "Please Don't Go"
        assert e3.new_artist == "Mike Posner"
    finally:
        lookup.close()

    # 4. 限流/403 自动熔断并写入 warnings，不重复请求
    calls = {"netease": 0, "itunes": 0}

    def _rate_limited(request: httpx.Request) -> httpx.Response:
        if "c.y.qq.com" in request.url.host:
            return httpx.Response(200, json={"data": {"song": {"list": []}}})
        if "music.163.com" in request.url.host:
            calls["netease"] += 1
            return httpx.Response(200, json={"code": 405, "msg": "操作频繁"})
        if "itunes.apple.com" in request.url.host:
            calls["itunes"] += 1
            return httpx.Response(403)
        return httpx.Response(404)

    cb_client = httpx.Client(transport=httpx.MockTransport(_rate_limited))
    cb_lookup = MusicLookupClient(client=cb_client, min_interval_sec=0)
    try:
        assert cb_lookup.search_netease("a") == []
        assert cb_lookup.search_netease("b") == []
        assert cb_lookup.search_itunes("a") == []
        assert cb_lookup.search_itunes("b") == []
        assert calls == {"netease": 1, "itunes": 1}
        assert len(cb_lookup.warnings) == 2
    finally:
        cb_lookup.close()


def test_resolve_vsinger_rules_and_online_fallback() -> None:
    lookup = _mock_lookup(
        {
            "权御天下": [{"name": "权御天下", "artists": [{"name": "洛天依"}]}],
            "普通DISCO": [
                {"name": "普通DISCO (伴奏)", "artists": [{"name": "洛天依"}]},
                {"name": "普通DISCO", "artists": [{"name": "洛天依"}, {"name": "言和"}]},
            ],
            "达拉崩吧": [
                {
                    "name": "达拉崩吧",
                    "artists": [{"name": "洛天依"}, {"name": "言和"}, {"name": "ilem"}],
                }
            ],
            "Tell Your World": [
                {"name": "Tell Your World", "artists": [{"name": "初音未来"}]}
            ],
        }
    )
    try:
        # 1. 本地已提取干净歌名与虚拟歌姬：直接本地出结果，零联网请求
        e1 = resolve_file_tag(
            rel_path="audio/【洛天依原创】权御天下【ilem】.mp3",
            primary_name="【洛天依原创】权御天下【ilem】",
            lookup=lookup,
        )
        assert e1.status == "matched"
        assert e1.new_title == "权御天下"
        assert e1.new_artist == "洛天依"
        assert e1.source == "Vsinger规则"
        assert lookup._cache == {}

        # 1b. 多歌姬且歌名干净：同样零联网直出
        e1b = resolve_file_tag(
            rel_path="audio/01. 洛天依&言和 - 普通DISCO (4K修复).mp3",
            primary_name="01. 洛天依&言和 - 普通DISCO (4K修复)",
            lookup=lookup,
        )
        assert e1b.status == "matched"
        assert e1b.new_title == "普通DISCO"
        assert e1b.new_artist == "洛天依 / 言和"
        assert e1b.source == "Vsinger规则"
        assert lookup._cache == {}

        # 1b'. 纯外文中等长度歌名（> 18 且 <= 36 字符）：零联网直出
        e1en = resolve_file_tag(
            rel_path="audio/【初音未来】World is Mine (Original).mp3",
            primary_name="【初音未来】World is Mine (Original)",
            lookup=lookup,
        )
        assert e1en.status == "matched"
        assert e1en.new_title == "World is Mine (Original)"
        assert e1en.new_artist == "初音未来"
        assert e1en.source == "Vsinger规则"
        assert lookup._cache == {}

        # 1c. 歌名疑似残留长文案杂讯：触发联网核对捞回干净歌名
        e1c = resolve_file_tag(
            rel_path="audio/【洛天依】权御天下 十周年官方纪念完整版现场.mp3",
            primary_name="【洛天依】权御天下 十周年官方纪念完整版现场",
            lookup=lookup,
        )
        assert e1c.status == "matched"
        assert e1c.new_title == "权御天下"
        assert e1c.new_artist == "洛天依"
        assert e1c.source == "Vsinger+网易云"

        # 1d. 纯外文超长杂讯歌名（> 36 字符）：触发联网回捞干净歌名
        e1d = resolve_file_tag(
            rel_path="audio/【初音未来】Tell Your World 10th Anniversary Special Edition.mp3",
            primary_name="【初音未来】Tell Your World 10th Anniversary Special Edition",
            lookup=lookup,
        )
        assert e1d.status == "matched"
        assert e1d.new_title == "Tell Your World"
        assert e1d.new_artist == "初音未来"
        assert e1d.source == "Vsinger+网易云"

        # 2. 本地无歌姬名（纯歌名），经网易云兜底认出多歌姬并剔除 P 主名
        e2 = resolve_file_tag(
            rel_path="audio/达拉崩吧.mp3",
            primary_name="达拉崩吧",
            lookup=lookup,
        )
        assert e2.status == "matched"
        assert e2.new_title == "达拉崩吧"
        assert e2.new_artist == "洛天依 / 言和"
        assert e2.source == "网易云(歌姬)"

        # 3. 离线模式：明确含歌姬名仍可本地提取
        e3 = resolve_file_tag(
            rel_path="audio/洛天依 - 霜雪千年.mp3",
            primary_name="洛天依 - 霜雪千年",
            offline=True,
        )
        assert e3.status == "matched"
        assert e3.new_title == "霜雪千年"
        assert e3.new_artist == "洛天依"
        assert e3.source == "Vsinger规则"
    finally:
        lookup.close()


def test_resolve_pop_reversed_order_itunes_fallback_and_unmatched() -> None:
    lookup = _mock_lookup(
        netease_map={
            "晴天 周杰伦": [
                {"name": "晴天 (DJ版)", "artists": [{"name": "周杰伦"}]},
                {"name": "晴天", "artists": [{"name": "周杰伦"}]},
            ],
            "后来": [
                {"name": "后来 (伴奏)", "artists": [{"name": "刘若英"}]},
                {"name": "后来", "artists": [{"name": "刘若英"}]},
            ],
            "完全不存在的曲子xyz": [],
        },
        itunes_map={
            "周杰伦 七里香": [{"trackName": "七里香", "artistName": "周杰伦"}],
        },
    )
    try:
        # 1. 写反顺序 `歌名 - 歌手` 自动纠正并过滤 DJ 版
        e1 = resolve_file_tag(
            rel_path="audio/晴天 - 周杰伦.mp3",
            primary_name="晴天 - 周杰伦",
            lookup=lookup,
        )
        assert e1.status == "matched"
        assert e1.new_title == "晴天"
        assert e1.new_artist == "周杰伦"
        assert e1.source == "网易云"

        # 2. 网易云无结果时降级 iTunes
        e2 = resolve_file_tag(
            rel_path="audio/周杰伦 - 七里香.mp3",
            primary_name="周杰伦 - 七里香",
            lookup=lookup,
        )
        assert e2.status == "matched"
        assert e2.new_title == "七里香"
        assert e2.new_artist == "周杰伦"
        assert e2.source == "iTunes"

        # 3. 仅歌名补全原唱歌手并过滤伴奏
        e3 = resolve_file_tag(
            rel_path="audio/后来.mp3",
            primary_name="后来",
            lookup=lookup,
        )
        assert e3.status == "matched"
        assert e3.new_title == "后来"
        assert e3.new_artist == "刘若英"

        # 4. 无高置信度结果时返回 unmatched，不乱覆盖
        e4 = resolve_file_tag(
            rel_path="audio/完全不存在的曲子xyz.mp3",
            primary_name="完全不存在的曲子xyz",
            lookup=lookup,
        )
        assert e4.status == "unmatched"

        # 5. 离线模式下 `A - B` 无法确定方向，标为 unmatched
        e5 = resolve_file_tag(
            rel_path="audio/晴天 - 周杰伦.mp3",
            primary_name="晴天 - 周杰伦",
            offline=True,
        )
        assert e5.status == "unmatched"
    finally:
        lookup.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_tag_service_e2e_cleans_to_id3v23_and_preserves_bvid(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    mp3 = _make_sample_mp3(app_config.audio_path / "经典歌曲" / "晴天 - 周杰伦.mp3")
    # 预写入含专辑、封面与 BVID 的完整旧标签
    write_audio_tags(
        mp3,
        title="旧视频合集标题",
        artist="搬运UP主",
        album="旧专辑",
        bvid="BV1keepBvid12",
        cover_bytes=TINY_PNG,
        clean=False,
    )
    old_id3 = ID3(mp3)
    assert len(old_id3.getall("TALB")) == 1
    assert len(old_id3.getall("APIC")) == 1

    lookup = _mock_lookup(
        {"晴天 周杰伦": [{"name": "晴天", "artists": [{"name": "周杰伦"}]}]}
    )
    try:
        svc = TagService(app_config, db, lookup_client=lookup)
        # 1. 预览不改盘
        plan = svc.plan_tags()
        assert plan.scanned == 1
        assert plan.entries[0].status == "matched"
        assert plan.entries[0].new_title == "晴天"
        assert plan.entries[0].new_artist == "周杰伦"
        cur_t, cur_a, cur_b = read_audio_tags(mp3)
        assert cur_t == "旧视频合集标题"
        assert cur_a == "搬运UP主"
        assert cur_b == "BV1keepBvid12"

        # 2. 确认写入后变为精简 ID3v2.3：仅 TIT2 + TPE1 + 保留 TXXX:BVID，无 TALB / APIC
        res = svc.apply_tags(plan)
        assert (res.updated, res.failed, res.errors) == (1, 0, [])
        new_id3 = ID3(mp3)
        assert new_id3.version == (2, 3, 0)
        assert str(new_id3["TIT2"]) == "晴天"
        assert str(new_id3["TPE1"]) == "周杰伦"
        assert str(new_id3["TXXX:BVID"]) == "BV1keepBvid12"
        assert new_id3.getall("TALB") == []
        assert new_id3.getall("APIC") == []

        # 3. 再次预览自动识别为 unchanged（幂等）
        plan2 = svc.plan_tags()
        assert plan2.entries[0].status == "unchanged"

        # 4. 混合存在/缺失条目时跳过失败项并收集 errors 明细
        from bili.models import TagEntry, TagPlan

        mixed_plan = TagPlan(
            scanned=2,
            entries=[
                TagEntry(
                    rel_path="audio/经典歌曲/不存在.mp3",
                    new_title="不存在",
                    new_artist="歌手",
                    status="matched",
                ),
                TagEntry(
                    rel_path=app_config.to_rel_path(mp3),
                    new_title="晴天",
                    new_artist="周杰伦",
                    status="matched",
                ),
            ],
        )
        res_mixed = svc.apply_tags(mixed_plan)
        assert res_mixed.updated == 1
        assert res_mixed.failed == 1
        assert len(res_mixed.errors) == 1
        assert "不存在.mp3" in res_mixed.errors[0]
    finally:
        lookup.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_tag_service_incremental_skip_stamp_and_force(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    from bili.audio import read_audio_tag_state, write_audio_tags

    audio_dir = app_config.audio_path / "经典歌曲"
    # 1. 新下载歌曲：虽有初始占位标签，但无 BILI_TAGGED 标记
    mp3_first = _make_sample_mp3(audio_dir / "周杰伦 - 晴天.mp3")
    write_audio_tags(
        mp3_first,
        title="周杰伦 - 晴天",
        artist="某UP主",
        bvid="BV1incFirst01",
        clean=True,
        mark_tagged=False,
    )

    queried: list[str] = []

    class _SpyLookup(MusicLookupClient):
        def search_qq(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
            queried.append(query)
            if "晴天" in query:
                return [SongCandidate(title="晴天", artists=("周杰伦",), source="QQ音乐")]
            if "后来" in query:
                return [SongCandidate(title="后来", artists=("刘若英",), source="QQ音乐")]
            return []

        def search_netease(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
            queried.append(query)
            return []

        def search_itunes(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
            queried.append(query)
            return []

    lookup = _SpyLookup(min_interval_sec=0)
    try:
        svc = TagService(app_config, db, lookup_client=lookup)
        plan1 = svc.plan_tags(target_dir=audio_dir)
        assert len(plan1.entries) == 1
        assert plan1.entries[0].status == "matched"
        assert any("晴天" in q for q in queried)

        res1 = svc.apply_tags(plan1)
        assert res1.updated == 1
        assert read_audio_tag_state(mp3_first) == ("晴天", "周杰伦", "BV1incFirst01", True)
        id3_first = ID3(mp3_first)
        assert id3_first.version == (2, 3, 0)
        assert str(id3_first["TXXX:BILI_TAGGED"]) == "1"
        assert id3_first.getall("TALB") == []
        assert id3_first.getall("APIC") == []

        # 2. 补入第二首新歌 + 一首升级前已写好但无标记的老歌
        mp3_new = _make_sample_mp3(audio_dir / "刘若英 - 后来.mp3")
        write_audio_tags(mp3_new, title="刘若英 - 后来", artist="搬运UP", clean=True)
        mp3_legacy = _make_sample_mp3(audio_dir / "晴天.mp3")
        write_audio_tags(
            mp3_legacy,
            title="晴天",
            artist="周杰伦",
            bvid="BV1oldStamp1",
            clean=True,
            mark_tagged=False,
        )

        queried.clear()
        plan2 = svc.plan_tags(target_dir=audio_dir)
        by_name = {Path(e.rel_path).name: e for e in plan2.entries}
        # 已处理的第一首直接跳过，零联网
        assert by_name["周杰伦 - 晴天.mp3"].status == "unchanged"
        assert by_name["周杰伦 - 晴天.mp3"].source == "已标记"
        assert by_name["刘若英 - 后来.mp3"].status == "matched"
        assert by_name["晴天.mp3"].status == "unchanged"
        assert by_name["晴天.mp3"].source != "已标记"
        assert any("后来" in q for q in queried)
        assert all("周杰伦" not in q for q in queried)

        # 确认写入时给新歌写标签，并给原已一致老歌顺手补打标记
        svc.apply_tags(plan2)
        assert read_audio_tag_state(mp3_new)[3] is True
        assert read_audio_tag_state(mp3_legacy) == ("晴天", "周杰伦", "BV1oldStamp1", True)

        # 3. 第三次扫描：三首全部带标记，严格零联网
        queried.clear()
        plan3 = svc.plan_tags(target_dir=audio_dir)
        assert len(plan3.entries) == 3
        assert all(e.source == "已标记" for e in plan3.entries)
        assert queried == []

        # 4. 开启 force=True：忽略标记全量重扫
        plan4 = svc.plan_tags(target_dir=audio_dir, force=True)
        assert len(plan4.entries) == 3
        assert all(e.source != "已标记" for e in plan4.entries)
        assert len(queried) > 0
    finally:
        lookup.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_cli_audio_tag_offline_preview_and_apply(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    storage = tmp_path / "store"
    audio_dir = storage / "audio"
    mp3 = _make_sample_mp3(audio_dir / "【洛天依】《星夜》.mp3")
    cfg_path.write_text(
        f'[storage]\nroot = "{storage}"\n',
        encoding="utf-8",
    )

    runner = CliRunner()
    # 预览不改盘
    r1 = runner.invoke(
        app,
        ["-c", str(cfg_path), "audio", "tag", "--dir", str(audio_dir), "--offline"],
    )
    assert r1.exit_code == 0, r1.output
    assert "星夜" in r1.output
    assert "洛天依" in r1.output
    assert read_audio_tags(mp3) == ("", "", "")

    # 确认写入
    r2 = runner.invoke(
        app,
        ["-c", str(cfg_path), "audio", "tag", "--dir", str(audio_dir), "--offline", "--apply"],
    )
    assert r2.exit_code == 0, r2.output
    assert "成功 1" in r2.output
    t, a, _ = read_audio_tags(mp3)
    assert (t, a) == ("星夜", "洛天依")
    assert ID3(mp3).version == (2, 3, 0)
