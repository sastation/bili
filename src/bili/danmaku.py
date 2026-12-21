"""弹幕引擎：纯 Python Protobuf 解码、当前/历史断点续抓、内存直出 ASS（零 XML 落盘）。"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Literal

from bili.api import BiliApiClient
from bili.auth import AuthManager
from bili.config import AppConfig, AssConfig
from bili.db import MediaDatabase
from bili.downloader import extract_bvid, sanitize_filename
from bili.models import (
    BiliError,
    DanmakuEvent,
    DanmakuResult,
    ProgressCallback,
    ProgressEvent,
)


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


# ---- 纯 Python Protobuf Wire 解码器（解析 B 站 DmSegMobileReply） ----


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise BiliError("Protobuf varint 数据损坏")
    raise BiliError("Protobuf varint 数据意外截断")


def _skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _read_varint(buf, pos)
        return pos
    if wire_type == 1:
        return pos + 8
    if wire_type == 2:
        size, pos = _read_varint(buf, pos)
        return pos + size
    if wire_type == 5:
        return pos + 4
    raise BiliError(f"不支持的 Protobuf wire_type：{wire_type}")


def _decode_danmaku_elem(raw: bytes) -> DanmakuEvent | None:
    pos = 0
    length = len(raw)
    dmid = 0
    progress_ms = 0
    mode = 1
    font_size = 25
    color = 0xFFFFFF
    ctime = 0
    content = ""

    while pos < length:
        tag, pos = _read_varint(raw, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07

        if field_num == 1 and wire_type == 0:
            dmid, pos = _read_varint(raw, pos)
        elif field_num == 2 and wire_type == 0:
            progress_ms, pos = _read_varint(raw, pos)
        elif field_num == 3 and wire_type == 0:
            mode, pos = _read_varint(raw, pos)
        elif field_num == 4 and wire_type == 0:
            font_size, pos = _read_varint(raw, pos)
        elif field_num == 5 and wire_type == 0:
            color, pos = _read_varint(raw, pos)
        elif field_num == 7 and wire_type == 2:
            size, pos = _read_varint(raw, pos)
            content = raw[pos : pos + size].decode("utf-8", errors="replace")
            pos += size
        elif field_num == 8 and wire_type == 0:
            ctime, pos = _read_varint(raw, pos)
        else:
            pos = _skip_field(raw, pos, wire_type)

    if dmid == 0 and not content:
        return None
    return DanmakuEvent(
        dmid=dmid,
        progress_ms=progress_ms,
        mode=mode,
        font_size=font_size,
        color=color,
        ctime=ctime,
        content=content,
    )


def decode_dm_seg_reply(data: bytes) -> list[DanmakuEvent]:
    """解码 B 站 DmSegMobileReply Protobuf 字节流。"""
    if not data:
        return []
    pos = 0
    length = len(data)
    events: list[DanmakuEvent] = []
    while pos < length:
        tag, pos = _read_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 1 and wire_type == 2:
            size, pos = _read_varint(data, pos)
            ev = _decode_danmaku_elem(data[pos : pos + size])
            if ev is not None:
                events.append(ev)
            pos += size
        else:
            pos = _skip_field(data, pos, wire_type)
    return events


# ---- ASS 渲染器 ----


def _format_ass_time(ms: int) -> str:
    if ms < 0:
        ms = 0
    total_cs = ms // 10
    cs = total_cs % 100
    total_s = total_cs // 100
    sec = total_s % 60
    total_m = total_s // 60
    minute = total_m % 60
    hour = total_m // 60
    return f"{hour}:{minute:02d}:{sec:02d}.{cs:02d}"


def _rgb_to_ass_bgr(color: int) -> str:
    r = (color >> 16) & 0xFF
    g = (color >> 8) & 0xFF
    b = color & 0xFF
    return f"{b:02X}{g:02X}{r:02X}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", " ")


def render_ass(events: list[DanmakuEvent], ass_cfg: AssConfig, *, title: str = "") -> str:
    """将弹幕事件列表直接渲染为 ASS 字幕文本。"""
    alpha_byte = max(0, min(255, int(round((1.0 - ass_cfg.alpha) * 255))))
    primary_color = f"&H{alpha_byte:02X}FFFFFF"
    outline_color = f"&H{alpha_byte:02X}000000"

    header = [
        "[Script Info]",
        f"Title: {title or 'Bilibili Danmaku'}",
        "ScriptType: v4.00+",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {ass_cfg.width}",
        f"PlayResY: {ass_cfg.height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{ass_cfg.font_name},{ass_cfg.font_size},{primary_color},"
        f"&H00FFFFFF,{outline_color},&H80000000,0,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    line_height = max(ass_cfg.font_size + 8, 24)
    usable_height = int(ass_cfg.height * ass_cfg.display_area)
    max_tracks = max(1, usable_height // line_height)
    scroll_end_ms: list[int] = [0] * max_tracks
    top_end_ms: list[int] = [0] * max_tracks
    bottom_end_ms: list[int] = [0] * max_tracks

    sorted_events = sorted(events, key=lambda e: (e.progress_ms, e.dmid))
    scroll_ms = int(ass_cfg.scroll_duration * 1000)
    static_ms = int(ass_cfg.static_duration * 1000)

    lines = list(header)
    for ev in sorted_events:
        text = _escape_ass_text(ev.content.strip())
        if not text:
            continue
        start_ms = max(0, ev.progress_ms)
        color_tag = f"\\c&H{_rgb_to_ass_bgr(ev.color)}&" if ev.color != 0xFFFFFF else ""

        # 估计文本像素宽度
        est_width = max(ass_cfg.font_size, int(len(text) * ass_cfg.font_size * 0.9))

        if ev.mode == 5:  # 顶部固定
            track = _pick_track(top_end_ms, start_ms)
            end_ms = start_ms + static_ms
            top_end_ms[track] = end_ms
            y = track * line_height + 4
            pos_tag = f"\\an8\\pos({ass_cfg.width // 2},{y})"
        elif ev.mode == 4:  # 底部固定
            track = _pick_track(bottom_end_ms, start_ms)
            end_ms = start_ms + static_ms
            bottom_end_ms[track] = end_ms
            y = ass_cfg.height - (track * line_height) - 8
            pos_tag = f"\\an2\\pos({ass_cfg.width // 2},{y})"
        else:  # 滚动弹幕
            track = _pick_track(scroll_end_ms, start_ms)
            end_ms = start_ms + scroll_ms
            # 粗略占位时间：避免同轨密集重叠
            occupy_ms = int(scroll_ms * (est_width / max(ass_cfg.width, 1))) + 300
            scroll_end_ms[track] = start_ms + occupy_ms
            y = track * line_height + 4
            x_start = ass_cfg.width + est_width // 2
            x_end = -est_width // 2
            pos_tag = f"\\move({x_start},{y},{x_end},{y})"

        start_str = _format_ass_time(start_ms)
        end_str = _format_ass_time(end_ms)
        override = f"{{{pos_tag}{color_tag}}}"
        lines.append(f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{override}{text}")

    return "\n".join(lines) + "\n"


def _pick_track(tracks: list[int], start_ms: int) -> int:
    for idx, busy_until in enumerate(tracks):
        if start_ms >= busy_until:
            return idx
    # 全部繁忙时选取最早空闲的轨道
    return min(range(len(tracks)), key=lambda i: tracks[i])


def _iter_months(date_from: str, date_to: str) -> list[str]:
    start = date.fromisoformat(date_from)
    end = date.fromisoformat(date_to)
    if start > end:
        raise BiliError(f"起止日期顺序错误：{date_from} > {date_to}")
    months: list[str] = []
    cur_year, cur_month = start.year, start.month
    while (cur_year, cur_month) <= (end.year, end.month):
        months.append(f"{cur_year:04d}-{cur_month:02d}")
        if cur_month == 12:
            cur_year += 1
            cur_month = 1
        else:
            cur_month += 1
    return months


class DanmakuService:
    """管理当前弹幕与历史弹幕拉取、断点续抓及直出 ASS。"""

    def __init__(
        self,
        config: AppConfig,
        db: MediaDatabase,
        api: BiliApiClient,
        auth: AuthManager,
    ) -> None:
        self.config = config
        self.db = db
        self.api = api
        self.auth = auth

    def _resolve_target_meta(self, target: str, page: int) -> tuple[str, int, str, int]:
        bvid = extract_bvid(target)
        if not bvid:
            raise BiliError(f"无法从目标中识别 BVID：{target}")
        item = self.db.get_item(bvid, page)
        if item and item.cid:
            return bvid, item.cid, item.title or bvid, item.duration_sec or 360

        detail = self.api.get_video_detail(bvid)
        page_map = {p.page: p for p in detail.pages}
        pinfo = page_map.get(page)
        if pinfo is None:
            raise BiliError(f"{bvid} 不存在分 P：{page}")
        self.db.upsert_metadata(
            bvid=bvid,
            page=page,
            cid=pinfo.cid,
            title=detail.title,
            part_title=pinfo.part_title,
            uploader=detail.uploader,
            duration_sec=pinfo.duration_sec or detail.duration_sec,
            cover_url=detail.cover_url,
        )
        return bvid, pinfo.cid, detail.title, pinfo.duration_sec or detail.duration_sec or 360

    def _default_ass_path(self, bvid: str, page: int, title: str) -> Path:
        item = self.db.get_item(bvid, page)
        if item and item.video_rel_path:
            video_abs = self.config.resolve_rel_path(item.video_rel_path)
            return video_abs.with_suffix(".ass")
        return self.config.video_path / f"{sanitize_filename(title)}.ass"

    def fetch_current_ass(
        self,
        target: str,
        *,
        page: int = 1,
        output_ass_path: Path | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> DanmakuResult:
        bvid, cid, title, duration_sec = self._resolve_target_meta(target, page)
        seg_count = max(1, math.ceil(duration_sec / 360))
        dedup: dict[int, DanmakuEvent] = {}

        for seg_idx in range(1, seg_count + 1):
            _emit(
                on_progress,
                "danmaku",
                f"抓取当前弹幕 {bvid} (P{page}) 分段 {seg_idx}/{seg_count}",
                current=seg_idx,
                total=seg_count,
            )
            raw = self.api.fetch_current_danmaku_seg(cid, seg_idx)
            for ev in decode_dm_seg_reply(raw):
                dedup.setdefault(ev.dmid, ev)

        events = sorted(dedup.values(), key=lambda e: (e.progress_ms, e.dmid))
        ass_path = output_ass_path or self._default_ass_path(bvid, page, title)
        ass_path.parent.mkdir(parents=True, exist_ok=True)
        ass_path.write_text(
            render_ass(events, self.config.danmaku.ass, title=title), encoding="utf-8"
        )

        rel: str | None = None
        try:
            rel = self.config.to_rel_path(ass_path)
            self.db.update_ass_path(bvid, page, rel, "current")
        except Exception:
            rel = str(ass_path)

        _emit(
            on_progress,
            "danmaku",
            f"ASS 字幕已生成（{len(events)} 条）：{ass_path.name}",
            level="success",
        )
        return DanmakuResult(
            bvid=bvid,
            page=page,
            cid=cid,
            mode="current",
            event_count=len(events),
            ass_rel_path=rel,
        )

    def fetch_history_ass(
        self,
        target: str,
        *,
        page: int = 1,
        date_from: str | None = None,
        date_to: str | None = None,
        output_ass_path: Path | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> DanmakuResult:
        self.auth.ensure_valid_auth()
        bvid, cid, title, _ = self._resolve_target_meta(target, page)

        today_str = date.today().isoformat()
        end_date = date_to or today_str
        start_date = date_from or f"{end_date[:7]}-01"
        months = _iter_months(start_date, end_date)

        already_fetched = self.db.get_fetched_danmaku_dates(cid)
        target_dates: list[str] = []
        for month in months:
            for d_str in self.api.fetch_history_danmaku_index(cid, month):
                if start_date <= d_str <= end_date:
                    target_dates.append(d_str)
        target_dates = sorted(set(target_dates))

        fetched_dates: list[str] = []
        skipped_dates: list[str] = []
        try:
            for idx, dm_date in enumerate(target_dates, start=1):
                if dm_date in already_fetched:
                    skipped_dates.append(dm_date)
                    continue
                _emit(
                    on_progress,
                    "danmaku",
                    f"抓取历史弹幕 {bvid} (P{page})：{dm_date} ({idx}/{len(target_dates)})",
                    current=idx,
                    total=len(target_dates),
                )
                raw = self.api.fetch_history_danmaku_seg(
                    cid, dm_date, self.config.danmaku.history_rate_limit_sec
                )
                evs = decode_dm_seg_reply(raw)
                self.db.save_danmaku_history_batch(cid, dm_date, evs)
                fetched_dates.append(dm_date)
        except Exception as exc:
            _emit(
                on_progress,
                "danmaku",
                f"历史弹幕抓取中断（已完成 {len(fetched_dates)} 天进度已保存）：{exc}",
                level="warning",
            )
            raise

        events = self.db.get_danmaku_events(cid)
        ass_path = output_ass_path or self._default_ass_path(bvid, page, title)
        ass_path.parent.mkdir(parents=True, exist_ok=True)
        ass_path.write_text(
            render_ass(events, self.config.danmaku.ass, title=title), encoding="utf-8"
        )

        rel: str | None = None
        try:
            rel = self.config.to_rel_path(ass_path)
            self.db.update_ass_path(bvid, page, rel, "history")
        except Exception:
            rel = str(ass_path)

        _emit(
            on_progress,
            "danmaku",
            f"历史弹幕 ASS 字幕已生成（去重后 {len(events)} 条）：{ass_path.name}",
            level="success",
        )
        return DanmakuResult(
            bvid=bvid,
            page=page,
            cid=cid,
            mode="history",
            event_count=len(events),
            ass_rel_path=rel,
            fetched_dates=fetched_dates,
            skipped_dates=skipped_dates,
        )
