"""三层防重与存量迁移：downfav.list 幂等导入、存量目录对账认领、忽略标记与清单导出。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from bili.api import BiliApiClient
from bili.config import AppConfig
from bili.db import MediaDatabase
from bili.downloader import DONE_AUDIO_STATUSES, DONE_VIDEO_STATUSES, Downloader
from bili.models import BiliError, ClaimEntry, ClaimPlan

DOWNFAV_LINE_RE = re.compile(r"^\s*bilibili\s+(BV[0-9A-Za-z]{10})(?:_p(\d+))?\s*$")
VIDEO_EXTS = {".mp4", ".mkv", ".flv", ".webm"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".opus"}
LEGACY_REPLACE_TABLE = str.maketrans({c: "-" for c in "\"'/|:?*"})


def sanitize_legacy_title(title: str) -> str:
    """兼容旧版 legacy/bb_favlist.py 的特殊字符替换规则。"""
    return title.translate(LEGACY_REPLACE_TABLE).strip()


def _normalize_for_match(text: str) -> str:
    return re.sub(r"\s+", " ", sanitize_legacy_title(text)).strip().lower()


def import_downfav(db: MediaDatabase, list_path: str | Path) -> tuple[int, int, int]:
    """幂等导入旧版 downfav.list。

    返回：(总解析条数, 新导入条数, 已存在跳过条数)。
    """
    path = Path(list_path).expanduser()
    if not path.exists():
        raise BiliError(f"找不到 downfav.list 文件：{path}")

    parsed = 0
    inserted = 0
    skipped = 0
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = DOWNFAV_LINE_RE.match(line)
        if not match:
            continue
        parsed += 1
        bvid = match.group(1)
        page = int(match.group(2)) if match.group(2) else 1
        if db.insert_legacy_if_absent(bvid, page, note=f"imported:{path.name}"):
            inserted += 1
        else:
            skipped += 1
    return parsed, inserted, skipped


def _match_local_file(
    title: str, candidates: list[tuple[Path, str]]
) -> tuple[Path | None, Literal["exact", "prefix", "unmatched"]]:
    """按精确匹配与旧版截断前缀（兼容 80/255 字符截断）比对本地文件。"""
    norm_title = _normalize_for_match(title)
    if not norm_title:
        return None, "unmatched"

    for fp, norm_stem in candidates:
        if norm_stem == norm_title:
            return fp, "exact"

    # 兼容 you-get 早期截断至 80 字符与常规截断前缀
    for prefix_len in (80, 50, 30):
        if len(norm_title) >= prefix_len:
            prefix = norm_title[:prefix_len]
            for fp, norm_stem in candidates:
                if norm_stem.startswith(prefix):
                    return fp, "prefix"

    for fp, norm_stem in candidates:
        if len(norm_stem) >= 20 and norm_title.startswith(norm_stem):
            return fp, "prefix"

    return None, "unmatched"


def plan_claim_existing(
    db: MediaDatabase,
    api: BiliApiClient,
    config: AppConfig,
    downloader: Downloader,
    fav_name_or_id: str,
    *,
    scan_dir: str | Path | None = None,
    media_type: Literal["video", "audio"] = "video",
) -> ClaimPlan:
    """生成存量目录对账认领预览计划（绝不写入数据库或修改磁盘）。"""
    folder = downloader.resolve_favorite(fav_name_or_id)
    medias = api.get_favorite_medias(folder.media_id)

    base_dir = config.video_path if media_type == "video" else config.audio_path
    target_dir = Path(scan_dir).expanduser() if scan_dir else base_dir / folder.title
    exts = VIDEO_EXTS if media_type == "video" else AUDIO_EXTS

    candidates: list[tuple[Path, str]] = []
    if target_dir.exists():
        for entry in sorted(target_dir.rglob("*")):
            if entry.is_file() and entry.suffix.lower() in exts:
                candidates.append((entry, _normalize_for_match(entry.stem)))

    plan = ClaimPlan(fav_id=folder.media_id, fav_name=folder.title, media_type=media_type)
    done_statuses = DONE_VIDEO_STATUSES if media_type == "video" else DONE_AUDIO_STATUSES

    for media in medias:
        bvid = str(media.get("bvid") or "")
        if not bvid:
            continue
        title = str(media.get("title") or "")
        uploader = str((media.get("upper") or {}).get("name") or "")

        existing = db.get_item(bvid, 1)
        if existing:
            cur_status = existing.video_status if media_type == "video" else existing.audio_status
            cur_path = existing.video_rel_path if media_type == "video" else existing.audio_rel_path
            if cur_status in done_statuses:
                plan.entries.append(
                    ClaimEntry(
                        bvid=bvid,
                        page=1,
                        title=title,
                        uploader=uploader,
                        rel_path=cur_path,
                        match_type="already_recorded",
                        media_type=media_type,
                        fav_id=folder.media_id,
                        fav_name=folder.title,
                    )
                )
                continue

        matched_file, match_type = _match_local_file(title, candidates)
        rel_path = config.to_rel_path(matched_file) if matched_file is not None else None
        plan.entries.append(
            ClaimEntry(
                bvid=bvid,
                page=1,
                title=title,
                uploader=uploader,
                rel_path=rel_path,
                match_type=match_type,
                media_type=media_type,
                fav_id=folder.media_id,
                fav_name=folder.title,
            )
        )
    return plan


def apply_claim_plan(db: MediaDatabase, plan: ClaimPlan) -> int:
    """将预览确认后的认领条目写入 SQLite，返回实际入库条数。"""
    applied = 0
    for entry in plan.entries:
        if entry.match_type not in {"exact", "prefix"} or not entry.rel_path:
            continue
        db.upsert_metadata(
            bvid=entry.bvid,
            page=entry.page,
            title=entry.title,
            uploader=entry.uploader,
            source_fav_id=entry.fav_id,
            source_fav_name=entry.fav_name,
        )
        if entry.media_type == "video":
            db.update_video_status(
                entry.bvid,
                entry.page,
                "claimed",
                entry.rel_path,
                note=f"claimed:{entry.match_type}",
            )
        else:
            ext = Path(entry.rel_path).suffix.lstrip(".").lower() or None
            db.update_audio_status(entry.bvid, entry.page, "claimed", entry.rel_path, ext)
        applied += 1
    return applied


def mark_ignored(db: MediaDatabase, bvid: str, page: int = 1, note: str = "") -> None:
    db.update_video_status(bvid, page, "ignored", note=note or "手动标记忽略")


def export_library(db: MediaDatabase, output_path: str | Path) -> int:
    lines = db.export_downloaded_lines()
    dest = Path(output_path).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(lines) + ("\n" if lines else "")
    dest.write_text(content, encoding="utf-8")
    return len(lines)
