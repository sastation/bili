"""单文件 SQLite 索引层（纯参数化 SQL、音视频状态正交独立、相对路径存储）。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bili.models import DanmakuEvent, MediaItem

SCHEMA_VERSION = "1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_items (
    bvid                TEXT NOT NULL,
    page                INTEGER NOT NULL DEFAULT 1,
    cid                 INTEGER,
    title               TEXT NOT NULL DEFAULT '',
    part_title          TEXT NOT NULL DEFAULT '',
    uploader            TEXT NOT NULL DEFAULT '',
    duration_sec        INTEGER,
    cover_url           TEXT NOT NULL DEFAULT '',
    source_fav_id       TEXT NOT NULL DEFAULT '',
    source_fav_name     TEXT NOT NULL DEFAULT '',

    video_status        TEXT NOT NULL DEFAULT 'none',
    video_rel_path      TEXT,
    video_downloaded_at TEXT,

    audio_status        TEXT NOT NULL DEFAULT 'none',
    audio_rel_path      TEXT,
    audio_format        TEXT,
    audio_processed_at  TEXT,

    ass_rel_path        TEXT,
    ass_mode            TEXT,
    ass_updated_at      TEXT,

    note                TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (bvid, page)
);

CREATE INDEX IF NOT EXISTS idx_media_fav ON media_items (source_fav_id);
CREATE INDEX IF NOT EXISTS idx_media_uploader ON media_items (uploader);
CREATE INDEX IF NOT EXISTS idx_media_status ON media_items (video_status, audio_status);

CREATE TABLE IF NOT EXISTS danmaku_history_progress (
    cid         INTEGER NOT NULL,
    dm_date     TEXT NOT NULL,
    event_count INTEGER NOT NULL DEFAULT 0,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (cid, dm_date)
);

CREATE TABLE IF NOT EXISTS danmaku_events (
    cid         INTEGER NOT NULL,
    dmid        INTEGER NOT NULL,
    progress_ms INTEGER NOT NULL,
    mode        INTEGER NOT NULL,
    font_size   INTEGER NOT NULL,
    color       INTEGER NOT NULL,
    ctime       INTEGER NOT NULL,
    content     TEXT NOT NULL,
    PRIMARY KEY (cid, dmid)
);

CREATE INDEX IF NOT EXISTS idx_dm_cid_time ON danmaku_events (cid, progress_ms);
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _assert_relative_posix(rel_path: str | None) -> str | None:
    if rel_path is None:
        return None
    if Path(rel_path).is_absolute():
        raise ValueError(f"SQLite 中仅允许存储相对路径，收到绝对路径：{rel_path}")
    return Path(rel_path).as_posix()


def _row_to_media_item(row: sqlite3.Row) -> MediaItem:
    return MediaItem(
        bvid=row["bvid"],
        page=row["page"],
        cid=row["cid"],
        title=row["title"],
        part_title=row["part_title"],
        uploader=row["uploader"],
        duration_sec=row["duration_sec"],
        cover_url=row["cover_url"],
        source_fav_id=row["source_fav_id"],
        source_fav_name=row["source_fav_name"],
        video_status=row["video_status"],
        video_rel_path=row["video_rel_path"],
        video_downloaded_at=row["video_downloaded_at"],
        audio_status=row["audio_status"],
        audio_rel_path=row["audio_rel_path"],
        audio_format=row["audio_format"],
        audio_processed_at=row["audio_processed_at"],
        ass_rel_path=row["ass_rel_path"],
        ass_mode=row["ass_mode"],
        ass_updated_at=row["ass_updated_at"],
        note=row["note"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MediaDatabase:
    """随存储盘迁移的单文件 SQLite 数据库封装。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        self.init_schema()

    def init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA_SQL)
            self.conn.execute(
                """
                INSERT INTO schema_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("schema_version", SCHEMA_VERSION),
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> MediaDatabase:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def get_schema_version(self) -> str:
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?", ("schema_version",)
        ).fetchone()
        return str(row["value"]) if row else ""

    def get_item(self, bvid: str, page: int = 1) -> MediaItem | None:
        row = self.conn.execute(
            "SELECT * FROM media_items WHERE bvid = ? AND page = ?",
            (bvid, page),
        ).fetchone()
        return _row_to_media_item(row) if row else None

    def upsert_metadata(
        self,
        *,
        bvid: str,
        page: int = 1,
        cid: int | None = None,
        title: str = "",
        part_title: str = "",
        uploader: str = "",
        duration_sec: int | None = None,
        cover_url: str = "",
        source_fav_id: str = "",
        source_fav_name: str = "",
    ) -> None:
        """创建或更新条目元数据，不覆盖已有音视频/字幕状态。"""
        now = utc_now_iso()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO media_items (
                    bvid, page, cid, title, part_title, uploader, duration_sec,
                    cover_url, source_fav_id, source_fav_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bvid, page) DO UPDATE SET
                    cid = COALESCE(excluded.cid, media_items.cid),
                    title = CASE WHEN excluded.title != '' THEN excluded.title
                                 ELSE media_items.title END,
                    part_title = CASE WHEN excluded.part_title != '' THEN excluded.part_title
                                      ELSE media_items.part_title END,
                    uploader = CASE WHEN excluded.uploader != '' THEN excluded.uploader
                                    ELSE media_items.uploader END,
                    duration_sec = COALESCE(excluded.duration_sec, media_items.duration_sec),
                    cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url
                                     ELSE media_items.cover_url END,
                    source_fav_id = CASE WHEN excluded.source_fav_id != ''
                                         THEN excluded.source_fav_id
                                         ELSE media_items.source_fav_id END,
                    source_fav_name = CASE WHEN excluded.source_fav_name != ''
                                           THEN excluded.source_fav_name
                                           ELSE media_items.source_fav_name END,
                    updated_at = excluded.updated_at
                """,
                (
                    bvid,
                    page,
                    cid,
                    title,
                    part_title,
                    uploader,
                    duration_sec,
                    cover_url,
                    source_fav_id,
                    source_fav_name,
                    now,
                    now,
                ),
            )

    def insert_legacy_if_absent(self, bvid: str, page: int = 1, note: str = "downfav.list") -> bool:
        """幂等导入历史记录；若已存在任何记录则保持原样并返回 False。"""
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO media_items (
                    bvid, page, video_status, note, created_at, updated_at
                ) VALUES (?, ?, 'legacy_imported', ?, ?, ?)
                ON CONFLICT(bvid, page) DO NOTHING
                """,
                (bvid, page, note, now, now),
            )
            return cur.rowcount > 0

    def update_video_status(
        self,
        bvid: str,
        page: int,
        status: str,
        rel_path: str | None = None,
        note: str | None = None,
    ) -> None:
        norm_rel = _assert_relative_posix(rel_path)
        now = utc_now_iso()
        self.upsert_metadata(bvid=bvid, page=page)
        with self.conn:
            if note is not None:
                self.conn.execute(
                    """
                    UPDATE media_items
                    SET video_status = ?,
                        video_rel_path = COALESCE(?, video_rel_path),
                        video_downloaded_at = CASE WHEN ? IN ('downloaded', 'claimed')
                                                   THEN ? ELSE video_downloaded_at END,
                        note = ?,
                        updated_at = ?
                    WHERE bvid = ? AND page = ?
                    """,
                    (status, norm_rel, status, now, note, now, bvid, page),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE media_items
                    SET video_status = ?,
                        video_rel_path = COALESCE(?, video_rel_path),
                        video_downloaded_at = CASE WHEN ? IN ('downloaded', 'claimed')
                                                   THEN ? ELSE video_downloaded_at END,
                        updated_at = ?
                    WHERE bvid = ? AND page = ?
                    """,
                    (status, norm_rel, status, now, now, bvid, page),
                )

    def update_note(self, bvid: str, page: int, note: str) -> int:
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE media_items SET note = ?, updated_at = ? WHERE bvid = ? AND page = ?",
                (note, now, bvid, page),
            )
            return cur.rowcount

    def update_audio_status(
        self,
        bvid: str,
        page: int,
        status: str,
        rel_path: str | None = None,
        audio_format: str | None = None,
    ) -> None:
        norm_rel = _assert_relative_posix(rel_path)
        now = utc_now_iso()
        self.upsert_metadata(bvid=bvid, page=page)
        with self.conn:
            self.conn.execute(
                """
                UPDATE media_items
                SET audio_status = ?,
                    audio_rel_path = COALESCE(?, audio_rel_path),
                    audio_format = COALESCE(?, audio_format),
                    audio_processed_at = CASE WHEN ? IN ('extracted', 'downloaded', 'claimed')
                                              THEN ? ELSE audio_processed_at END,
                    updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (status, norm_rel, audio_format, status, now, now, bvid, page),
            )

    def update_video_rel_path(self, bvid: str, page: int, new_rel_path: str) -> int:
        new_norm = _assert_relative_posix(new_rel_path)
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET video_rel_path = ?, updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (new_norm, now, bvid, page),
            )
            return cur.rowcount

    def update_audio_rel_path(self, bvid: str, page: int, new_rel_path: str) -> int:
        new_norm = _assert_relative_posix(new_rel_path)
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET audio_rel_path = ?, updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (new_norm, now, bvid, page),
            )
            return cur.rowcount

    def update_ass_rel_path(self, bvid: str, page: int, new_rel_path: str) -> int:
        new_norm = _assert_relative_posix(new_rel_path)
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET ass_rel_path = ?, updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (new_norm, now, bvid, page),
            )
            return cur.rowcount

    def reset_video_missing(self, bvid: str, page: int) -> int:
        """单侧重置缺失的视频记录为未下载，不影响同条目音频与字幕。"""
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET video_status = 'none',
                    video_rel_path = NULL,
                    video_downloaded_at = NULL,
                    updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (now, bvid, page),
            )
            return cur.rowcount

    def reset_audio_missing(self, bvid: str, page: int) -> int:
        """单侧重置缺失的音频记录为未下载，不影响同条目视频与字幕。"""
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET audio_status = 'none',
                    audio_rel_path = NULL,
                    audio_format = NULL,
                    audio_processed_at = NULL,
                    updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (now, bvid, page),
            )
            return cur.rowcount

    def reset_ass_missing(self, bvid: str, page: int) -> int:
        """单侧清空缺失的 ASS 字幕路径，不影响同条目音视频。"""
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET ass_rel_path = NULL,
                    ass_mode = NULL,
                    ass_updated_at = NULL,
                    updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (now, bvid, page),
            )
            return cur.rowcount

    def delete_if_empty(self, bvid: str, page: int) -> bool:
        """当某条记录音视频均为 none 且无任何本地路径映射时，清除该空壳行。"""
        with self.conn:
            cur = self.conn.execute(
                """
                DELETE FROM media_items
                WHERE bvid = ? AND page = ?
                  AND video_status = 'none'
                  AND audio_status = 'none'
                  AND video_rel_path IS NULL
                  AND audio_rel_path IS NULL
                  AND ass_rel_path IS NULL
                """,
                (bvid, page),
            )
            return cur.rowcount > 0

    def update_audio_rel_path_by_old(self, old_rel_path: str, new_rel_path: str) -> int:
        old_norm = _assert_relative_posix(old_rel_path)
        new_norm = _assert_relative_posix(new_rel_path)
        now = utc_now_iso()
        with self.conn:
            cur = self.conn.execute(
                """
                UPDATE media_items
                SET audio_rel_path = ?, updated_at = ?
                WHERE audio_rel_path = ?
                """,
                (new_norm, now, old_norm),
            )
            return cur.rowcount

    def update_ass_path(self, bvid: str, page: int, rel_path: str, mode: str) -> None:
        norm_rel = _assert_relative_posix(rel_path)
        now = utc_now_iso()
        self.upsert_metadata(bvid=bvid, page=page)
        with self.conn:
            self.conn.execute(
                """
                UPDATE media_items
                SET ass_rel_path = ?, ass_mode = ?, ass_updated_at = ?, updated_at = ?
                WHERE bvid = ? AND page = ?
                """,
                (norm_rel, mode, now, now, bvid, page),
            )

    def find_by_audio_rel_path(self, rel_path: str) -> MediaItem | None:
        norm = _assert_relative_posix(rel_path)
        row = self.conn.execute(
            "SELECT * FROM media_items WHERE audio_rel_path = ?", (norm,)
        ).fetchone()
        return _row_to_media_item(row) if row else None

    def find_by_video_rel_path(self, rel_path: str) -> MediaItem | None:
        norm = _assert_relative_posix(rel_path)
        row = self.conn.execute(
            "SELECT * FROM media_items WHERE video_rel_path = ?", (norm,)
        ).fetchone()
        return _row_to_media_item(row) if row else None

    def query_items(
        self,
        *,
        keyword: str = "",
        uploader: str = "",
        fav: str = "",
        status: str = "",
        missing_audio: bool = False,
        limit: int | None = None,
    ) -> list[MediaItem]:
        clauses: list[str] = []
        params: list[Any] = []

        if keyword:
            like = f"%{keyword}%"
            clauses.append("(bvid LIKE ? OR title LIKE ? OR part_title LIKE ? OR note LIKE ?)")
            params.extend([like, like, like, like])
        if uploader:
            clauses.append("uploader LIKE ?")
            params.append(f"%{uploader}%")
        if fav:
            clauses.append("(source_fav_id = ? OR source_fav_name LIKE ?)")
            params.extend([fav, f"%{fav}%"])
        if status:
            clauses.append("(video_status = ? OR audio_status = ?)")
            params.extend([status, status])
        if missing_audio:
            clauses.append("video_rel_path IS NOT NULL AND audio_rel_path IS NULL")

        sql = "SELECT * FROM media_items"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, bvid ASC, page ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_media_item(row) for row in rows]

    def export_downloaded_lines(self) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT bvid, page, video_status, audio_status, title
            FROM media_items
            WHERE video_status IN ('downloaded', 'claimed', 'legacy_imported')
               OR audio_status IN ('extracted', 'downloaded', 'claimed')
            ORDER BY bvid ASC, page ASC
            """
        ).fetchall()
        lines: list[str] = []
        for row in rows:
            suffix = f"_p{row['page']}" if row["page"] > 1 else ""
            title = f"  # {row['title']}" if row["title"] else ""
            lines.append(
                f"bilibili {row['bvid']}{suffix}"
                f"  [v={row['video_status']},a={row['audio_status']}]{title}"
            )
        return lines

    def stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN video_status IN ('downloaded', 'claimed', 'legacy_imported')
                         THEN 1 ELSE 0 END) AS video_done,
                SUM(CASE WHEN audio_status IN ('extracted', 'downloaded', 'claimed')
                         THEN 1 ELSE 0 END) AS audio_done,
                SUM(CASE WHEN video_status = 'invalid' THEN 1 ELSE 0 END) AS invalid,
                SUM(CASE WHEN video_status = 'ignored' THEN 1 ELSE 0 END) AS ignored,
                SUM(CASE WHEN ass_rel_path IS NOT NULL THEN 1 ELSE 0 END) AS with_ass
            FROM media_items
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "video_done": int(row["video_done"] or 0),
            "audio_done": int(row["audio_done"] or 0),
            "invalid": int(row["invalid"] or 0),
            "ignored": int(row["ignored"] or 0),
            "with_ass": int(row["with_ass"] or 0),
        }

    # ---- 历史弹幕断点续抓与 dmid 去重 ----

    def get_fetched_danmaku_dates(self, cid: int) -> set[str]:
        rows = self.conn.execute(
            "SELECT dm_date FROM danmaku_history_progress WHERE cid = ?", (cid,)
        ).fetchall()
        return {str(row["dm_date"]) for row in rows}

    def save_danmaku_history_batch(
        self, cid: int, dm_date: str, events: Iterable[DanmakuEvent]
    ) -> int:
        event_list = list(events)
        now = utc_now_iso()
        with self.conn:
            if event_list:
                self.conn.executemany(
                    """
                    INSERT OR IGNORE INTO danmaku_events (
                        cid, dmid, progress_ms, mode, font_size, color, ctime, content
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            cid,
                            ev.dmid,
                            ev.progress_ms,
                            ev.mode,
                            ev.font_size,
                            ev.color,
                            ev.ctime,
                            ev.content,
                        )
                        for ev in event_list
                    ],
                )
            self.conn.execute(
                """
                INSERT INTO danmaku_history_progress (cid, dm_date, event_count, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cid, dm_date) DO UPDATE SET
                    event_count = excluded.event_count,
                    fetched_at = excluded.fetched_at
                """,
                (cid, dm_date, len(event_list), now),
            )
        return len(event_list)

    def get_danmaku_events(self, cid: int) -> list[DanmakuEvent]:
        rows = self.conn.execute(
            """
            SELECT dmid, progress_ms, mode, font_size, color, ctime, content
            FROM danmaku_events
            WHERE cid = ?
            ORDER BY progress_ms ASC, dmid ASC
            """,
            (cid,),
        ).fetchall()
        return [
            DanmakuEvent(
                dmid=int(row["dmid"]),
                progress_ms=int(row["progress_ms"]),
                mode=int(row["mode"]),
                font_size=int(row["font_size"]),
                color=int(row["color"]),
                ctime=int(row["ctime"]),
                content=str(row["content"]),
            )
            for row in rows
        ]
