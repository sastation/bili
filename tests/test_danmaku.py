"""弹幕引擎测试：Protobuf 解码、dmid 去重排序、ASS 样式生效、断点续抓与零 XML 落盘。"""

from __future__ import annotations

import pytest

from bili.config import AppConfig, AssConfig
from bili.danmaku import DanmakuService, decode_dm_seg_reply, render_ass
from bili.db import MediaDatabase
from bili.models import (
    AuthStatus,
    DanmakuEvent,
    PermissionDeniedError,
    VideoDetail,
    VideoPageInfo,
)


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _encode_dm_elem(
    dmid: int,
    progress_ms: int,
    content: str,
    *,
    mode: int = 1,
    font_size: int = 25,
    color: int = 0xFFFFFF,
    ctime: int = 1700000000,
) -> bytes:
    raw = bytearray()
    raw += b"\x08" + _encode_varint(dmid)  # field 1: id
    raw += b"\x10" + _encode_varint(progress_ms)  # field 2: progress
    raw += b"\x18" + _encode_varint(mode)  # field 3: mode
    raw += b"\x20" + _encode_varint(font_size)  # field 4: fontsize
    raw += b"\x28" + _encode_varint(color)  # field 5: color
    content_bytes = content.encode("utf-8")
    raw += b"\x3a" + _encode_varint(len(content_bytes)) + content_bytes  # field 7: content
    raw += b"\x40" + _encode_varint(ctime)  # field 8: ctime
    return bytes(raw)


def _encode_dm_seg_reply(elems: list[bytes]) -> bytes:
    out = bytearray()
    for elem in elems:
        out += b"\x0a" + _encode_varint(len(elem)) + elem  # field 1: repeated DanmakuElem
    return bytes(out)


class _FakeAuth:
    def ensure_valid_auth(self, *, require_mid: bool = False) -> AuthStatus:
        return AuthStatus(logged_in=True, mode="qr", mid="123", username="大王")


class _FakeApi:
    def __init__(self, fail_on_date: str | None = None) -> None:
        self.fail_on_date = fail_on_date
        self.requested_dates: list[str] = []

    def get_video_detail(self, bvid: str) -> VideoDetail:
        return VideoDetail(
            bvid=bvid,
            title="弹幕测试视频",
            uploader="UP主",
            duration_sec=120,
            pages=[VideoPageInfo(page=1, cid=8888, part_title="P1", duration_sec=120)],
        )

    def fetch_current_danmaku_seg(self, cid: int, segment_index: int) -> bytes:
        return _encode_dm_seg_reply(
            [
                _encode_dm_elem(1, 5000, "晚出现的弹幕"),
                _encode_dm_elem(2, 1000, "先出现的弹幕", color=0xFF0000, mode=5),
                _encode_dm_elem(2, 1000, "重复弹幕"),
            ]
        )

    def fetch_history_danmaku_index(self, cid: int, month: str) -> list[str]:
        return ["2024-01-01", "2024-01-02"]

    def fetch_history_danmaku_seg(self, cid: int, dm_date: str, min_interval: float) -> bytes:
        self.requested_dates.append(dm_date)
        if self.fail_on_date == dm_date:
            raise PermissionDeniedError("历史弹幕受权限限制")
        if dm_date == "2024-01-01":
            return _encode_dm_seg_reply(
                [_encode_dm_elem(10, 2000, "第一天弹幕"), _encode_dm_elem(11, 4000, "共有弹幕")]
            )
        return _encode_dm_seg_reply(
            [_encode_dm_elem(11, 4000, "共有弹幕-重复"), _encode_dm_elem(12, 1000, "第二天弹幕")]
        )


def test_protobuf_decode_and_ass_style() -> None:
    payload = _encode_dm_seg_reply(
        [_encode_dm_elem(42, 3500, "洛天依最棒", mode=4, color=0x66CCFF)]
    )
    events = decode_dm_seg_reply(payload)
    assert len(events) == 1
    assert events[0].dmid == 42
    assert events[0].content == "洛天依最棒"

    ass_cfg = AssConfig(font_name="微软雅黑", font_size=52, alpha=0.5, width=1280, height=720)
    ass_text = render_ass(events, ass_cfg, title="测试")
    assert "PlayResX: 1280" in ass_text
    assert "Style: Default,微软雅黑,52," in ass_text
    assert "&H80FFFFFF" in ass_text  # alpha 0.5 -> ~128 (0x80)
    assert "\\c&HFFCC66&" in ass_text  # RGB 66CCFF -> BGR FFCC66
    assert "洛天依最棒" in ass_text


def test_current_danmaku_generates_ass_without_xml(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    svc = DanmakuService(
        app_config,
        db,
        _FakeApi(),  # type: ignore[arg-type]
        _FakeAuth(),  # type: ignore[arg-type]
    )
    res = svc.fetch_current_ass("BV1dm0000001")
    assert res.event_count == 2
    assert res.ass_rel_path is not None
    ass_path = app_config.resolve_rel_path(res.ass_rel_path)
    assert ass_path.exists()
    content = ass_path.read_text(encoding="utf-8")
    assert content.index("先出现的弹幕") < content.index("晚出现的弹幕")
    assert list(app_config.storage_root.rglob("*.xml")) == []


def test_history_danmaku_resume_and_permission_error(
    app_config: AppConfig, db: MediaDatabase
) -> None:
    # 第一次抓取：第 2 天模拟权限异常中断
    api1 = _FakeApi(fail_on_date="2024-01-02")
    svc1 = DanmakuService(app_config, db, api1, _FakeAuth())  # type: ignore[arg-type]
    with pytest.raises(PermissionDeniedError):
        svc1.fetch_history_ass("BV1dmhist001", date_from="2024-01-01", date_to="2024-01-02")
    assert db.get_fetched_danmaku_dates(8888) == {"2024-01-01"}

    # 第二次抓取：断点续抓自动跳过已完成的第一天，并按 dmid 去重直出 ASS
    api2 = _FakeApi()
    svc2 = DanmakuService(app_config, db, api2, _FakeAuth())  # type: ignore[arg-type]
    res = svc2.fetch_history_ass("BV1dmhist001", date_from="2024-01-01", date_to="2024-01-02")
    assert api2.requested_dates == ["2024-01-02"]
    assert res.skipped_dates == ["2024-01-01"]
    assert res.fetched_dates == ["2024-01-02"]
    assert res.event_count == 3  # dmid 10, 11, 12 去重后 3 条
    assert list(app_config.storage_root.rglob("*.xml")) == []

    # 校验排序与无重复
    evs: list[DanmakuEvent] = db.get_danmaku_events(8888)
    assert [e.dmid for e in evs] == [12, 10, 11]
    assert len(list(app_config.storage_root.rglob("*.ass"))) == 1


def test_render_ass_handles_empty_events() -> None:
    text = render_ass([], AssConfig(), title="空")
    assert "[Events]" in text
    assert "Dialogue:" not in text
