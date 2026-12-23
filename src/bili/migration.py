"""三层防重与存量迁移：downfav.list 幂等导入、存量目录对账认领、忽略标记与清单导出。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from bili.api import BiliApiClient
from bili.audio import read_audio_bvid
from bili.config import AppConfig
from bili.db import MediaDatabase
from bili.downloader import DONE_AUDIO_STATUSES, DONE_VIDEO_STATUSES, Downloader
from bili.models import BiliError, ClaimEntry, ClaimPlan, RelinkEntry, RelinkPlan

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


def _choose_candidate(
    candidates: list[Path],
    claimed: set[Path],
) -> tuple[Path | None, Literal["matched", "ambiguous", "missing"]]:
    available = [p for p in candidates if p not in claimed]
    if len(available) == 1:
        return available[0], "matched"
    if len(available) > 1:
        return None, "ambiguous"
    return None, "missing"


def plan_relink_paths(db: MediaDatabase, config: AppConfig) -> RelinkPlan:
    """扫描 SQLite 中已断链的相对路径，生成只读重连预览计划。"""
    items = db.query_items()
    active_video: set[str] = set()
    active_audio: set[str] = set()
    active_ass: set[str] = set()
    for item in items:
        if item.video_rel_path and config.resolve_rel_path(item.video_rel_path).exists():
            active_video.add(item.video_rel_path)
        if item.audio_rel_path and config.resolve_rel_path(item.audio_rel_path).exists():
            active_audio.add(item.audio_rel_path)
        if item.ass_rel_path and config.resolve_rel_path(item.ass_rel_path).exists():
            active_ass.add(item.ass_rel_path)

    audio_by_name: dict[str, list[Path]] = {}
    audio_bvid_cache: dict[Path, str | None] = {}
    if config.audio_path.exists():
        for fp in sorted(config.audio_path.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in AUDIO_EXTS:
                continue
            rel = config.to_rel_path(fp)
            if rel in active_audio:
                continue
            audio_by_name.setdefault(fp.name, []).append(fp)

    video_by_name: dict[str, list[Path]] = {}
    ass_by_name: dict[str, list[Path]] = {}
    if config.video_path.exists():
        for fp in sorted(config.video_path.rglob("*")):
            if not fp.is_file():
                continue
            suffix = fp.suffix.lower()
            rel = config.to_rel_path(fp)
            if suffix in VIDEO_EXTS and rel not in active_video:
                video_by_name.setdefault(fp.name, []).append(fp)
            elif suffix == ".ass" and rel not in active_ass:
                ass_by_name.setdefault(fp.name, []).append(fp)

    plan = RelinkPlan()
    claimed_audio: set[Path] = set()
    claimed_video: set[Path] = set()
    claimed_ass: set[Path] = set()

    def _get_audio_bvid(fp: Path) -> str | None:
        if fp not in audio_bvid_cache:
            audio_bvid_cache[fp] = read_audio_bvid(fp)
        return audio_bvid_cache[fp]

    def _match_video(
        old_rel: str,
    ) -> tuple[Path | None, Literal["matched", "ambiguous", "missing"], str]:
        old_path = Path(old_rel)
        name_hits = video_by_name.get(old_path.name, [])
        old_parent = old_path.parent.name
        if old_parent and old_parent != config.storage.video_dir:
            dir_hits = [p for p in name_hits if p.parent.name == old_parent]
            if dir_hits:
                cand, st = _choose_candidate(dir_hits, claimed_video)
                reason = (
                    "父目录与文件名一致" if st == "matched" else "存在多个同目录同名候选"
                )
                return cand, st, reason
        cand, st = _choose_candidate(name_hits, claimed_video)
        if st == "matched":
            return cand, st, "唯一同名文件"
        if st == "ambiguous":
            return None, st, "存在多个同名视频候选，无法自动确定"
        return None, "missing", "未在存储目录找到对应视频文件"

    def _match_audio(
        bvid: str, old_rel: str
    ) -> tuple[Path | None, Literal["matched", "ambiguous", "missing"], str]:
        old_path = Path(old_rel)
        name_hits = audio_by_name.get(old_path.name, [])
        # 1. 优先按音频标签 BVID + 文件名精确匹配
        bvid_hits = [p for p in name_hits if _get_audio_bvid(p) == bvid]
        if bvid_hits:
            cand, st = _choose_candidate(bvid_hits, claimed_audio)
            reason = (
                "标签 BVID 与文件名一致" if st == "matched" else "存在多个同 BVID 同名候选"
            )
            return cand, st, reason
        # 2. 次优按父目录名 + 文件名匹配（如 audio/xyz/a.m4a -> audio/经典歌曲/xyz/a.m4a）
        old_parent = old_path.parent.name
        if old_parent and old_parent != config.storage.audio_dir:
            dir_hits = [p for p in name_hits if p.parent.name == old_parent]
            if dir_hits:
                cand, st = _choose_candidate(dir_hits, claimed_audio)
                reason = (
                    "父目录与文件名一致" if st == "matched" else "存在多个同目录同名候选"
                )
                return cand, st, reason
        # 3. 兜底：唯一同名文件
        cand, st = _choose_candidate(name_hits, claimed_audio)
        if st == "matched":
            return cand, st, "唯一同名文件"
        if st == "ambiguous":
            return None, st, "存在多个同名音频候选，无法自动确定"
        return None, "missing", "未在存储目录找到对应音频文件"

    for item in items:
        resolved_video_abs: Path | None = None
        if item.video_rel_path:
            if item.video_rel_path in active_video:
                resolved_video_abs = config.resolve_rel_path(item.video_rel_path)
            else:
                cand, st, reason = _match_video(item.video_rel_path)
                if cand is not None:
                    claimed_video.add(cand)
                    resolved_video_abs = cand
                    new_rel = config.to_rel_path(cand)
                else:
                    new_rel = None
                plan.entries.append(
                    RelinkEntry(
                        bvid=item.bvid,
                        page=item.page,
                        media_type="video",
                        old_rel_path=item.video_rel_path,
                        new_rel_path=new_rel,
                        status=st,
                        reason=reason,
                    )
                )

        if item.audio_rel_path and item.audio_rel_path not in active_audio:
            cand, st, reason = _match_audio(item.bvid, item.audio_rel_path)
            if cand is not None:
                claimed_audio.add(cand)
                new_rel = config.to_rel_path(cand)
            else:
                new_rel = None
            plan.entries.append(
                RelinkEntry(
                    bvid=item.bvid,
                    page=item.page,
                    media_type="audio",
                    old_rel_path=item.audio_rel_path,
                    new_rel_path=new_rel,
                    status=st,
                    reason=reason,
                )
            )

        if item.ass_rel_path and item.ass_rel_path not in active_ass:
            ass_cand: Path | None = None
            ass_status: Literal["matched", "ambiguous", "missing"] = "missing"
            ass_reason = "未在存储目录找到对应 ASS 字幕"
            if resolved_video_abs is not None:
                companion = resolved_video_abs.with_suffix(".ass")
                if companion.exists() and companion not in claimed_ass:
                    rel_comp = config.to_rel_path(companion)
                    if rel_comp not in active_ass:
                        ass_cand = companion
                        ass_status = "matched"
                        ass_reason = "跟随视频同目录同名匹配"

            if ass_cand is None:
                old_ass = Path(item.ass_rel_path)
                name_hits = ass_by_name.get(old_ass.name, [])
                old_parent = old_ass.parent.name
                if old_parent and old_parent != config.storage.video_dir:
                    dir_hits = [p for p in name_hits if p.parent.name == old_parent]
                    if dir_hits:
                        ass_cand, ass_status = _choose_candidate(dir_hits, claimed_ass)
                        ass_reason = (
                            "父目录与文件名一致"
                            if ass_status == "matched"
                            else "存在多个同目录同名 ASS 候选"
                        )
                if ass_cand is None and ass_status == "missing":
                    ass_cand, ass_status = _choose_candidate(name_hits, claimed_ass)
                    if ass_status == "matched":
                        ass_reason = "唯一同名 ASS 文件"
                    elif ass_status == "ambiguous":
                        ass_reason = "存在多个同名 ASS 候选，无法自动确定"

            if ass_cand is not None:
                claimed_ass.add(ass_cand)
                new_ass_rel: str | None = config.to_rel_path(ass_cand)
            else:
                new_ass_rel = None
            plan.entries.append(
                RelinkEntry(
                    bvid=item.bvid,
                    page=item.page,
                    media_type="ass",
                    old_rel_path=item.ass_rel_path,
                    new_rel_path=new_ass_rel,
                    status=ass_status,
                    reason=ass_reason,
                )
            )

    return plan


def _has_any_media_files(config: AppConfig) -> bool:
    """检查存储根目录下是否存在至少一个媒体文件（用于防止外接盘未挂载时误清全库）。"""
    if not config.storage_root.exists():
        return False
    for directory in (config.video_path, config.audio_path):
        if not directory.exists():
            continue
        for entry in directory.rglob("*"):
            if entry.is_file():
                return True
    return False


def apply_relink_plan(
    db: MediaDatabase,
    plan: RelinkPlan,
    *,
    config: AppConfig | None = None,
    clean_missing: bool = False,
) -> tuple[int, int]:
    """将预览确认后的重连路径写入 SQLite，并按需重置缺失记录。

    返回：(重连更新条数, 重置缺失条数)。
    """
    has_missing = any(entry.status == "missing" for entry in plan.entries)
    if clean_missing and has_missing and config is not None and not _has_any_media_files(config):
        raise BiliError(
            "安全保护：未在存储目录中检测到任何本地媒体文件（可能外接盘未挂载），"
            "已拒绝重置缺失记录。"
        )

    relinked = 0
    reset_count = 0
    touched_missing: set[tuple[str, int]] = set()
    for entry in plan.entries:
        if entry.status == "matched" and entry.new_rel_path:
            if entry.media_type == "video":
                relinked += db.update_video_rel_path(entry.bvid, entry.page, entry.new_rel_path)
            elif entry.media_type == "audio":
                relinked += db.update_audio_rel_path(entry.bvid, entry.page, entry.new_rel_path)
            elif entry.media_type == "ass":
                relinked += db.update_ass_rel_path(entry.bvid, entry.page, entry.new_rel_path)
        elif clean_missing and entry.status == "missing":
            if entry.media_type == "video":
                reset_count += db.reset_video_missing(entry.bvid, entry.page)
            elif entry.media_type == "audio":
                reset_count += db.reset_audio_missing(entry.bvid, entry.page)
            elif entry.media_type == "ass":
                reset_count += db.reset_ass_missing(entry.bvid, entry.page)
            touched_missing.add((entry.bvid, entry.page))

    for bvid, page in touched_missing:
        db.delete_if_empty(bvid, page)
    return relinked, reset_count
