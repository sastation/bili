"""音频标签智能识别引擎：Vsinger 规则优先 + QQ音乐/网易云/iTunes 联网查验。"""

from __future__ import annotations

import difflib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx

from bili.audio import read_audio_tag_state, write_audio_tags
from bili.config import AppConfig
from bili.db import MediaDatabase
from bili.models import (
    ConfigError,
    ProgressCallback,
    ProgressEvent,
    TagApplyResult,
    TagEntry,
    TagPlan,
)

TAGGABLE_EXTS = {".mp3", ".m4a"}

# Vsinger 与 B 站常见虚拟歌姬标准名（按出现顺序输出）
VIRTUAL_SINGERS: tuple[str, ...] = (
    "洛天依",
    "言和",
    "乐正绫",
    "乐正龙牙",
    "徵羽摩柯",
    "墨清弦",
    "星尘",
    "海伊",
    "诗岸",
    "苍穹",
    "赤羽",
    "永夜Minus",
    "心华",
    "初音未来",
    "镜音铃",
    "镜音连",
    "巡音流歌",
    "重音Teto",
)

# 别名 -> 标准名（避免短英文词误伤普通流行歌）
VIRTUAL_SINGER_ALIASES: tuple[tuple[str, str], ...] = (
    ("luo tianyi", "洛天依"),
    ("luotianyi", "洛天依"),
    ("yanhe", "言和"),
    ("yuezheng ling", "乐正绫"),
    ("yuezhengling", "乐正绫"),
    ("yuezheng longya", "乐正龙牙"),
    ("zhiyu moke", "徵羽摩柯"),
    ("mo qingxian", "墨清弦"),
    ("stardust", "星尘"),
    ("xinhua", "心华"),
    ("hatsune miku", "初音未来"),
    ("初音ミク", "初音未来"),
    ("miku", "初音未来"),
    ("镜音リン", "镜音铃"),
    ("kagamine rin", "镜音铃"),
    ("镜音レン", "镜音连"),
    ("kagamine len", "镜音连"),
    ("megurine luka", "巡音流歌"),
    ("巡音ルカ", "巡音流歌"),
    ("重音テト", "重音Teto"),
    ("kasane teto", "重音Teto"),
)

_NOISE_KEYWORDS: tuple[str, ...] = (
    "4k",
    "8k",
    "1080p",
    "720p",
    "60fps",
    "hi-res",
    "hires",
    "flac",
    "无损",
    "高清",
    "修复",
    "超清",
    "官方",
    "official",
    "mv",
    "pv",
    "pv付",
    "完整版",
    "纯享版",
    "纯享",
    "歌词版",
    "动态歌词",
    "字幕",
    "原创",
    "原创曲",
    "翻唱",
    "现场",
    "live",
    "演唱会",
    "bgm",
    "vocaloid",
    "vsinger",
    "synthv",
    "sv",
    "中文",
    "神曲",
    "殿堂",
    "传说",
    "合集",
    "精选",
    "高音质",
    "音质",
    "重制",
    "hd",
    "hq",
    "audio",
    "lyric",
    "lyrics",
    "ver",
    "version",
)

_SPECIAL_VERSION_WORDS: tuple[str, ...] = (
    "伴奏",
    "instrumental",
    "off vocal",
    "ktv",
    "karaoke",
    "dj",
    "remix",
    "铃声",
    "纯音乐",
    "翻唱",
    "cover",
    "live",
    "现场",
)

_LEADING_INDEX_RE = re.compile(
    r"^(?:"
    r"第\s*\d{1,3}\s*[pP期集话][\.\-_\s、:：]*"
    r"|P\s*0*\d{1,3}[\.\-_\s、:：]+"
    r"|0\d{1,4}[\.\-_\s、:：]+"
    r"|\d{1,3}[\._、:：]+\s*"
    r"|\d{1,3}\s*[-–—－]\s*"
    r")",
    re.IGNORECASE,
)
_BRACKET_BLOCK_RE = re.compile(r"([\[【(（][^\]】)）]*[\]】)）])")
_BOOK_TITLE_RE = re.compile(r"《([^《》]+)》")
_SQUARE_TITLE_RE = re.compile(r"【([^【】]+)】")
_COPY_OR_PART_SUFFIX_RE = re.compile(r"\s*[\(（](?:P\d+|\d+)[\)）]\s*$", re.IGNORECASE)
_TRUNCATED_OPEN_BRACKET_RE = re.compile(r"\s*[\[\(【（][^\]\)】）]*$")
_TRAILING_PARENS_RE = re.compile(r"\s*[\(（][^\)）]*[\)）]\s*$")
_DASH_SPLIT_RE = re.compile(r"\s*[-–—－]\s*")
_ENGLISH_WITH_CN_SUFFIX_RE = re.compile(
    r"^([A-Za-z0-9'’\s,\.&!\?\-]+?)\s+([\u4e00-\u9fff].*)$"
)
POP_ARTIST_ALIASES: dict[str, str] = {
    "a妹": "Ariana Grande",
    "a神": "Avicii",
    "霉霉": "Taylor Swift",
    "断眉": "Charlie Puth",
    "黄老板": "Ed Sheeran",
    "火星哥": "Bruno Mars",
    "大烟鬼": "The Chainsmokers",
    "烟鬼": "The Chainsmokers",
    "盆栽": "The Weeknd",
    "棉花糖": "Marshmello",
    "梦龙": "Imagine Dragons",
    "魔力红": "Maroon 5",
    "马老五": "Maroon 5",
    "阿呆": "Adele",
    "艾薇儿": "Avril Lavigne",
    "水果姐": "Katy Perry",
    "果姐": "Katy Perry",
    "姆爷": "Eminem",
    "小破团": "One Direction",
    "酷玩": "Coldplay",
    "萌德": "Shawn Mendes",
    "傻脸娜": "Selena Gomez",
    "钱婆": "Kesha",
    "凯莎": "Kesha",
    "骚姆": "Sam Smith",
    "骚当": "Adam Levine",
    "麦粒": "Miley Cyrus",
    "麻辣鸡": "Nicki Minaj",
    "结石姐": "Jessie J",
    "海狸": "Justin Bieber",
    "比伯": "Justin Bieber",
    "粉妈": "P!nk",
    "蛇叔": "DJ Snake",
    "五美": "Fifth Harmony",
    "共和": "OneRepublic",
    "传奇哥": "John Legend",
    "西装老婆": "Camila Cabello",
    "卡妹": "Camila Cabello",
    "马龙": "Post Malone",
    "飞行员": "Twenty One Pilots",
    "p叔": "Pitbull",
    "大卤肉": "Jason Derulo",
    "萌猴": "Zedd",
    "绵羊": "Ellie Goulding",
    "奶儿": "Niall Horan",
    "胖妹": "Meghan Trainor",
    "肉男": "Ronan Keating",
    "大牙": "Daya",
    "碧梨": "Billie Eilish",
    "打雷姐": "Lana Del Rey",
    "啪姐": "Dua Lipa",
    "戳爷": "Troye Sivan",
    "小马丁": "Martin Garrix",
    "train乐队": "Train",
    "大评论家": "The Script",
    "小牛牛": "Ariana Grande",
}

_APOSTROPHE_HYPHEN_RE = re.compile(
    r"\b(don|can|won|isn|aren|wasn|weren|didn|doesn|haven|hasn|hadn|wouldn|couldn|shouldn|ain)_?-t\b"
    r"|\b(i)_?-m\b"
    r"|\b(it|that|what|there|here|he|she|let|who|everyone|someone)_?-s\b"
    r"|\b(you|we|they)_?-re\b"
    r"|\b(i|you|we|they)_?-ve\b"
    r"|\b(i|you|we|they|he|she|it)_?-ll\b"
    r"|\b(i|you|we|they|he|she)_?-d\b",
    re.IGNORECASE,
)
_SUB_HANDLE_RE = re.compile(r"\s*@\S+.*$")
_SUB_GROUP_SUFFIX_RE = re.compile(r"[\u4e00-\u9fff]{1,8}字幕组\s*$")
_SUB_BRACKET_RE = re.compile(
    r"\s*[\(（][^\)）]*(?:字幕组?|制|音乐|压制|翻译)[\)）]\s*$"
)
_CN_PARENS_TAIL_RE = re.compile(r"\s*[\(（][^\)）]*[\u4e00-\u9fff][^\)）]*[\)）]\s*$")
_FEAT_TAIL_RE = re.compile(
    r"\s*(?:ft\.?|feat\.?|featuring)\s+.*$", re.IGNORECASE
)
_EN_WORD_RE = re.compile(r"[A-Za-z]")
_SPACE_DASH_SPLIT_RE = re.compile(r"\s+[-–—－]\s+")
_ONE_SIDE_SPACE_DASH_RE = re.compile(r"(?:\s+[-–—－]|[-–—－]\s+)")
_ANY_DASH_RE = re.compile(r"[-–—－]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_YEAR_DESC_RE = re.compile(r"(?:19|20)\d{2}\s*年")
_PROSE_PUNCT_RE = re.compile(r"[“”\"!！?？。，,~～%：:;；]")
_PROSE_KEYWORDS: tuple[str, ...] = (
    "这首歌",
    "一首",
    "单曲",
    "热门",
    "经典",
    "神曲",
    "天籁",
    "听过",
    "好听",
    "喜欢",
    "循环",
    "结婚",
    "开车",
    "跑步",
    "夏天",
    "悲伤",
    "心痛",
    "温柔",
    "嗓音",
    "感觉",
    "治愈",
    "释怀",
    "直击",
    "宝藏",
    "音乐",
    "发表",
    "年代",
    "英文歌",
    "老歌",
    "流行",
    "合集",
    "精选",
    "推荐",
    "必听",
    "永远",
    "收藏",
    "开场",
    "嗨起来",
    "满是",
    "沉迷",
    "典藏",
    "建议",
    "真藏",
    "超好听",
    "爱了",
    "心灵",
    "歌曲",
    "旋律",
    "前奏",
)
_NORM_STRIP_RE = re.compile(r"[\s\-–—－_·•'\"‘’“”`~!！?？,，.。:：;；/\\|()（）\[\]【】《》<>]+")
_CONNECTOR_TRIM_RE = re.compile(
    r"^[\s&＆、×/+＋,，:：\-–—－_]+|[\s&＆、×/+＋,，:：\-–—－_]+$"
)
_FEAT_NOISE_RE = re.compile(
    r"(?:feat\.?|ft\.?|with|原创曲?|中文|v家|vocaloid|vsinger|synthv)", re.IGNORECASE
)
_TRAILING_NOISE_RE = re.compile(
    r"\s*(?:official\s*(?:mv|pv|video|audio)|mv|pv|pv付|完整版|纯享版|歌词版|动态歌词|hi-?res|4k修复|4k|无损|高清版?)\s*$",
    re.IGNORECASE,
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


def _norm(text: str) -> str:
    return _NORM_STRIP_RE.sub("", text.lower())


def _similarity(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def _detect_singers_in_text(text: str) -> list[str]:
    """在单段文本中按首次出现位置提取虚拟歌姬标准名。"""
    if not text:
        return []
    hits: list[tuple[int, str]] = []
    lower = text.lower()
    for name in VIRTUAL_SINGERS:
        idx = lower.find(name.lower())
        if idx != -1:
            hits.append((idx, name))
    for alias, canonical in VIRTUAL_SINGER_ALIASES:
        # 英文别名加词边界防止误伤普通单词
        if alias.isascii():
            match = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lower)
            if match:
                hits.append((match.start(), canonical))
        else:
            idx = lower.find(alias.lower())
            if idx != -1:
                hits.append((idx, canonical))
    hits.sort(key=lambda pair: pair[0])
    ordered: list[str] = []
    for _, canonical in hits:
        if canonical not in ordered:
            ordered.append(canonical)
    return ordered


def detect_virtual_singers(*texts: str) -> list[str]:
    """按优先级依次从文本中识别虚拟歌姬；主文本命中即返回。"""
    for text in texts:
        found = _detect_singers_in_text(text)
        if found:
            return found
    return []


def _extract_special_flags(text: str) -> bool:
    lower = text.lower()
    return any(word in lower for word in _SPECIAL_VERSION_WORDS)


def _is_noise_bracket(inner: str) -> bool:
    lower = inner.lower().strip()
    if not lower:
        return True
    if any(kw in lower for kw in _NOISE_KEYWORDS):
        return True
    # 纯数字或分 P 标记
    if re.fullmatch(r"p?\d{1,3}", lower):
        return True
    return False


def _strip_singers_and_connectors(text: str) -> str:
    """剔除文本中的虚拟歌姬名、别名和常见连接词，留出干净歌名。"""
    cleaned = text
    for name in sorted(VIRTUAL_SINGERS, key=len, reverse=True):
        cleaned = re.sub(re.escape(name), " ", cleaned, flags=re.IGNORECASE)
    for alias, _ in sorted(VIRTUAL_SINGER_ALIASES, key=lambda p: len(p[0]), reverse=True):
        if alias.isascii():
            cleaned = re.sub(
                rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])",
                " ",
                cleaned,
                flags=re.IGNORECASE,
            )
        else:
            cleaned = re.sub(re.escape(alias), " ", cleaned, flags=re.IGNORECASE)
    cleaned = _FEAT_NOISE_RE.sub(" ", cleaned)
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _CONNECTOR_TRIM_RE.sub("", cleaned).strip()
    return cleaned


def _strip_noise_brackets(text: str, *, drop_all_trailing_bracket: bool = False) -> str:
    """清理括号里的杂讯；命中虚拟歌姬时还会丢掉仅含歌姬/P主的方括号。"""
    def _replace(match: re.Match[str]) -> str:
        full = match.group(1)
        inner = full[1:-1].strip()
        if _is_noise_bracket(inner):
            return " "
        if _detect_singers_in_text(inner):
            rem = _strip_singers_and_connectors(inner)
            if not rem or _is_noise_bracket(rem):
                return " "
            # 形如【洛天依原创】 -> 保留剩余无效词则去掉
            return " " if len(rem) <= 2 else f" {rem} "
        return full

    cleaned = _BRACKET_BLOCK_RE.sub(_replace, text)
    if drop_all_trailing_bracket:
        # 去掉末尾的 P 主署名括号，如 `权御天下【ilem】`
        cleaned = re.sub(r"\s*[【\[][^】\]]{1,24}[】\]]\s*$", "", cleaned)
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _clean_song_token(text: str) -> str:
    cleaned = _COPY_OR_PART_SUFFIX_RE.sub("", text).strip()
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned).strip()
    cleaned = _CONNECTOR_TRIM_RE.sub("", cleaned).strip()
    return re.sub(r"\s+", " ", cleaned)


def _strip_truncated_bracket(text: str) -> str:
    """移除下载截断产生的未闭合括号尾部（如 `Shots (feat. Broiler) [Bro`）。"""
    out = text
    while True:
        match = _TRUNCATED_OPEN_BRACKET_RE.search(out)
        if not match:
            break
        frag = match.group(0)
        if any(ch in frag for ch in "])】）"):
            break
        out = out[: match.start()].strip()
    return out


def _looks_like_artist(text: str) -> bool:
    """判断 `《》` 外侧文本是否像真实歌手名，严格过滤推荐语与感叹句。"""
    t = text.strip()
    if not t or len(t) > 24:
        return False
    if _is_noise_bracket(t):
        return False
    if _PROSE_PUNCT_RE.search(t) or _YEAR_DESC_RE.search(t):
        return False
    if re.match(r"^\d{1,5}[\.\s、]", t):
        return False
    if any(kw in t for kw in _PROSE_KEYWORDS):
        return False
    if _CJK_RE.search(t) and len(t) > 12:
        return False
    return True


def _restore_apostrophes(text: str) -> str:
    """还原下载文件名清洗时将 `'` 转成 `-` / `_-` 的常见英文缩写（如 Don_-t -> Don't）。"""

    def _repl(match: re.Match[str]) -> str:
        full = match.group(0)
        head, tail = full.rsplit("-", 1)
        return f"{head.rstrip('_')}'{tail}"

    return _APOSTROPHE_HYPHEN_RE.sub(_repl, text)


def _strip_subtitle_credits(text: str) -> str:
    """移除末尾 @字幕组、无括号粘连 XX字幕组 以及含 制/字幕/音乐 的署名括号。"""
    out = _SUB_HANDLE_RE.sub("", text).strip()
    out = _SUB_BRACKET_RE.sub("", out).strip()
    # 循环清理可能叠加的制作人括号（如 `(迪幻字幕组)` 后还有别的尾巴）
    while True:
        nxt = _SUB_GROUP_SUFFIX_RE.sub("", out).strip()
        nxt = _SUB_BRACKET_RE.sub("", nxt).strip()
        if nxt == out:
            break
        out = nxt
    return out


def _strip_cn_credit_parens_from_english(text: str) -> str:
    """护栏 1：仅当主体纯英文无中文时，才剥离末尾含中文的制作人括号。"""
    out = text
    while True:
        match = _CN_PARENS_TAIL_RE.search(out)
        if not match:
            break
        stem = out[: match.start()].strip()
        if stem and not _CJK_RE.search(stem) and _EN_WORD_RE.search(stem):
            out = stem
        else:
            break
    return out


def _strip_feat_suffix(text: str) -> str:
    """剥离歌名里的 ft./feat./featuring 及合作者尾巴，避免拉低歌名相似度。"""
    stripped = _FEAT_TAIL_RE.sub("", text).strip()
    return stripped if stripped else text


def _split_artist_title_pair(text: str) -> tuple[str, str] | None:
    """分级拆分 `歌手 - 歌名`：优先两侧空白、其次单侧空白、最后紧贴连字符。"""
    for pat in (_SPACE_DASH_SPLIT_RE, _ONE_SIDE_SPACE_DASH_RE):
        parts = [p.strip() for p in pat.split(text) if p.strip()]
        if len(parts) == 2:
            left, right = _clean_song_token(parts[0]), _clean_song_token(parts[1])
            if left and right:
                return left, right
    # 若存在多个带空格的 `-`，不要误切到紧贴的连字符（如 Anne-Marie、K-391）
    if len(_SPACE_DASH_SPLIT_RE.split(text)) > 2:
        return None
    # 保护英文缩写 `Don-t` / `Don_-t` 不被当成歌手-歌名分隔符
    masked = _APOSTROPHE_HYPHEN_RE.sub(lambda m: m.group(0).replace("-", "\x00"), text)
    parts = [p.strip().replace("\x00", "-") for p in _ANY_DASH_RE.split(masked) if p.strip()]
    if len(parts) == 2:
        left, right = _clean_song_token(parts[0]), _clean_song_token(parts[1])
        if left and right:
            return left, right
    return None


def _resolve_pop_artist_aliases(artist_hint: str) -> str:
    """按独立词元把 B 站欧美歌手中文外号映射为标准英文名（不破坏普通中文名）。"""
    cleaned = re.sub(r"[\(（][^\)）]*[\)）]", " ", artist_hint)
    cleaned = cleaned.replace("阿 呆", "阿呆")
    split_pat = r"[\s,，、&＆/]|(?:\bvs\.?\b)|(?:\bft\.?\b)|(?:\bfeat\.?\b)"
    tokens = [
        t.strip()
        for t in re.split(split_pat, cleaned, flags=re.IGNORECASE)
        if t.strip()
    ]
    mapped: list[str] = []
    changed = False
    for tok in tokens:
        std = POP_ARTIST_ALIASES.get(tok.lower())
        if std:
            changed = True
            if std not in mapped:
                mapped.append(std)
        else:
            # 处理连写如 `梦龙Lil` 或 `A妹-结石姐-麻辣鸡`
            sub_parts = [p.strip() for p in re.split(r"[-–—－]", tok) if p.strip()]
            if len(sub_parts) > 1:
                for sp in sub_parts:
                    sub_std = POP_ARTIST_ALIASES.get(sp.lower())
                    if sub_std:
                        changed = True
                        if sub_std not in mapped:
                            mapped.append(sub_std)
                    elif sp not in mapped:
                        mapped.append(sp)
            elif tok not in mapped:
                mapped.append(tok)
    if changed and mapped:
        return " & ".join(mapped)
    return artist_hint


def _build_song_queries(song_hint: str) -> list[str]:
    """生成高命中率歌名查询变体（去重保序）。"""
    queries: list[str] = []

    def _add(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", q).strip()
        if cleaned and cleaned.lower() not in {x.lower() for x in queries}:
            queries.append(cleaned)

    restored = _restore_apostrophes(song_hint)
    _add(restored)
    no_paren = _TRAILING_PARENS_RE.sub("", restored).strip()
    if no_paren and no_paren != restored:
        _add(no_paren)
    en_match = _ENGLISH_WITH_CN_SUFFIX_RE.match(no_paren or restored)
    if en_match:
        _add(en_match.group(1))
    return queries


def _split_inner_book_pair(song: str) -> tuple[str, str] | None:
    """识别 `《391&Mangoo-Play》` 或 `《歌手 - 歌名》` 这种写在书名号里的组合。"""
    if " - " in song or " – " in song or " — " in song:
        parts = [p.strip() for p in _DASH_SPLIT_RE.split(song) if p.strip()]
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0], parts[1]
    if "-" in song and "&" in song:
        left, right = song.split("-", 1)
        left, right = left.strip(), right.strip()
        if left and right and "&" in left:
            return left, right
    return None


def _base_title_similarity(cand_title: str, target_title: str) -> float:
    """比较歌名相似度，兼容 `(Acoustic)` / `(Radio Edit)` 与 `ft./feat.` 后缀。"""
    cand_norm = _restore_apostrophes(cand_title)
    target_norm = _restore_apostrophes(target_title)
    s_full = _similarity(cand_norm, target_norm)
    cand_base = _TRAILING_PARENS_RE.sub("", cand_norm).strip()
    target_base = _TRAILING_PARENS_RE.sub("", target_norm).strip()
    target_no_feat = _TRAILING_PARENS_RE.sub("", _strip_feat_suffix(target_norm)).strip()
    s_base = _similarity(cand_base, target_base) if (cand_base and target_base) else 0.0
    s_feat = (
        _similarity(cand_base, target_no_feat)
        if (cand_base and target_no_feat and target_no_feat != target_base)
        else 0.0
    )
    # 若目标是“英文 中文翻译”，允许纯英文主体高分匹配
    en_match = _ENGLISH_WITH_CN_SUFFIX_RE.match(target_base)
    s_en = _similarity(cand_base, en_match.group(1)) if (en_match and cand_base) else 0.0
    return max(s_full, s_base, s_feat, s_en)


@dataclass(slots=True)
class ParsedHint:
    """本地文件名与上下文解析得到的歌名/歌手线索。"""

    raw_title: str
    song_hint: str = ""
    artist_hint: str = ""
    pair: tuple[str, str] | None = None
    virtual_singers: tuple[str, ...] = ()
    wants_special_version: bool = False


def parse_local_hint(
    primary_name: str,
    *,
    parent_name: str = "",
    db_title: str = "",
) -> ParsedHint:
    """清洗文件名/分 P 名，提取歌名、歌手候选、A-B 候选对及虚拟歌姬信息。"""
    raw = primary_name.strip()
    wants_special = _extract_special_flags(raw)

    # 先去除前置序号（避免 01. / 00001. 干扰，同时保留 1973 这类无分隔符的 4 位数字）
    base = _LEADING_INDEX_RE.sub("", raw).strip()
    base = _COPY_OR_PART_SUFFIX_RE.sub("", base).strip()

    # 虚拟歌姬优先从主文本检测，其次才看父目录 / 视频主标题
    singers = detect_virtual_singers(base, db_title, parent_name)

    # 1. 若含书名号《歌名》，优先提取歌名，并严格判断外侧是否为歌手名（过滤推荐文案）
    book_match = _BOOK_TITLE_RE.search(base)
    if book_match:
        raw_book_song = _LEADING_INDEX_RE.sub("", book_match.group(1).strip()).strip()
        song = _clean_song_token(raw_book_song)
        outside = (base[: book_match.start()] + " " + base[book_match.end() :]).strip()
        outside_clean = _strip_noise_brackets(outside, drop_all_trailing_bracket=bool(singers))
        outside_clean = _CONNECTOR_TRIM_RE.sub("", outside_clean).strip()
        if singers:
            return ParsedHint(
                raw_title=raw,
                song_hint=song,
                artist_hint=" / ".join(singers),
                virtual_singers=tuple(singers),
                wants_special_version=wants_special,
            )
        inner_pair = _split_inner_book_pair(song)
        if inner_pair is not None:
            return ParsedHint(
                raw_title=raw,
                pair=inner_pair,
                wants_special_version=wants_special,
            )
        artist_clean = _clean_song_token(outside_clean)
        if _looks_like_artist(artist_clean):
            return ParsedHint(
                raw_title=raw,
                song_hint=song,
                artist_hint=artist_clean,
                wants_special_version=wants_special,
            )
        return ParsedHint(
            raw_title=raw,
            song_hint=song,
            wants_special_version=wants_special,
        )

    # 1b. 若无《》但含非杂讯【歌名】且外侧为推荐语（如【In The Shadow Of The Sun】这是一首...）
    if not singers:
        sq_match = _SQUARE_TITLE_RE.search(base)
        if sq_match:
            raw_sq_song = _LEADING_INDEX_RE.sub("", sq_match.group(1).strip()).strip()
            inner = _clean_song_token(raw_sq_song)
            outside = (base[: sq_match.start()] + " " + base[sq_match.end() :]).strip()
            if (
                inner
                and not _is_noise_bracket(inner)
                and outside
                and not _looks_like_artist(outside)
            ):
                return ParsedHint(
                    raw_title=raw,
                    song_hint=inner,
                    wants_special_version=wants_special,
                )

    # 2. 清理杂讯括号与截断的未闭合括号
    cleaned = _strip_noise_brackets(base, drop_all_trailing_bracket=bool(singers))
    cleaned = _strip_truncated_bracket(cleaned)

    # 3. 命中虚拟歌姬：以本地清洗为主，保留干净歌名
    if singers:
        parts = [p.strip() for p in _DASH_SPLIT_RE.split(cleaned) if p.strip()]
        if len(parts) >= 2:
            meaningful: list[str] = []
            for p in parts:
                rem = _strip_singers_and_connectors(p)
                if rem and not _is_noise_bracket(rem):
                    meaningful.append(rem)
            song_candidate = meaningful[0] if meaningful else _strip_singers_and_connectors(cleaned)
        else:
            song_candidate = _strip_singers_and_connectors(cleaned)
        song_candidate = _clean_song_token(song_candidate)
        return ParsedHint(
            raw_title=raw,
            song_hint=song_candidate,
            artist_hint=" / ".join(singers),
            virtual_singers=tuple(singers),
            wants_special_version=wants_special,
        )

    # 4. 流行歌：分级拆分 `歌手 - 歌名`（先清字幕组署名、再对纯英文主体清中文制作人括号）
    cleaned_no_brackets = re.sub(r"[【\[][^】\]]*[】\]]", " ", cleaned)
    cleaned_no_brackets = re.sub(r"\s+", " ", cleaned_no_brackets).strip()
    cleaned_no_brackets = _strip_truncated_bracket(cleaned_no_brackets)
    cleaned_no_brackets = _strip_subtitle_credits(cleaned_no_brackets)
    pair = _split_artist_title_pair(cleaned_no_brackets)
    if pair is not None:
        left, right = pair
        left = _strip_cn_credit_parens_from_english(_strip_subtitle_credits(left))
        right = _strip_cn_credit_parens_from_english(_strip_subtitle_credits(right))
        left = _clean_song_token(left)
        right = _clean_song_token(right)
        if left and right:
            return ParsedHint(
                raw_title=raw,
                pair=(left, right),
                wants_special_version=wants_special,
            )

    # 5. 仅剩单段文本作为歌名候选
    song_only = _clean_song_token(cleaned_no_brackets)
    song_only = re.sub(r"[()（）]\s*[)）]?", "", song_only).strip()
    return ParsedHint(
        raw_title=raw,
        song_hint=song_only,
        wants_special_version=wants_special,
    )


@dataclass(slots=True)
class SongCandidate:
    """联网曲库返回的歌曲候选。"""

    title: str
    artists: tuple[str, ...]
    source: str  # 网易云 | iTunes

    @property
    def artist_display(self) -> str:
        return " / ".join(a for a in self.artists if a)


def _candidate_penalty(title: str, wants_special_version: bool) -> float:
    if wants_special_version:
        return 0.0
    lower = title.lower()
    if any(word in lower for word in _SPECIAL_VERSION_WORDS):
        return 0.45
    return 0.0


def _clean_remote_title_for_vsinger(remote_title: str, local_song: str) -> str:
    """若网易云标题干净且高度一致则返回规范拼写，否则保留本地歌名。"""
    stripped = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", remote_title).strip()
    if not stripped:
        return local_song
    if _similarity(stripped, local_song) >= 0.88:
        return stripped
    return local_song


class MusicLookupClient:
    """联网曲库查验客户端（QQ音乐主源 + 网易云 POST+Cookie 备源 + iTunes 熔断备源）。"""

    QQ_URL = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
    NETEASE_URL = "https://music.163.com/api/search/get"
    ITUNES_URL = "https://itunes.apple.com/search"

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        timeout_sec: float = 10.0,
        min_interval_sec: float = 0.2,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout_sec, follow_redirects=True)
        self._timeout_sec = timeout_sec
        self._min_interval_sec = min_interval_sec
        self._last_req_ts = 0.0
        self._cache: dict[tuple[str, str], list[SongCandidate]] = {}
        self._disabled_providers: set[str] = set()
        self.warnings: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> MusicLookupClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _warn_once(self, provider: str, message: str) -> None:
        if provider not in self._disabled_providers:
            self._disabled_providers.add(provider)
            self.warnings.append(message)

    def _throttle(self) -> None:
        if self._min_interval_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self._min_interval_sec:
            time.sleep(self._min_interval_sec - elapsed)
        self._last_req_ts = time.monotonic()

    def search_qq(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
        q = query.strip()
        if not q or "QQ音乐" in self._disabled_providers:
            return []
        key = ("qq", q.lower())
        if key in self._cache:
            return self._cache[key]
        self._throttle()
        try:
            resp = self._client.get(
                self.QQ_URL,
                params={"w": q, "format": "json", "n": limit, "p": 1},
                headers={
                    "Referer": "https://y.qq.com/",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                    ),
                },
                timeout=self._timeout_sec,
            )
            if resp.status_code in {403, 429}:
                self._warn_once("QQ音乐", f"QQ音乐返回 HTTP {resp.status_code}，本轮已暂停该源")
                self._cache[key] = []
                return []
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            self._cache[key] = []
            return []
        songs = ((payload.get("data") or {}).get("song") or {}).get("list") or []
        results: list[SongCandidate] = []
        for s in songs:
            if not isinstance(s, dict):
                continue
            name = str(s.get("songname") or "").strip()
            raw_singers = s.get("singer") or []
            artists = tuple(
                str(a.get("name") or "").strip()
                for a in raw_singers
                if isinstance(a, dict) and str(a.get("name") or "").strip()
            )
            if name and artists:
                results.append(SongCandidate(title=name, artists=artists, source="QQ音乐"))
        self._cache[key] = results
        return results

    def search_netease(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
        q = query.strip()
        if not q or "网易云" in self._disabled_providers:
            return []
        key = ("netease", q.lower())
        if key in self._cache:
            return self._cache[key]
        self._throttle()
        try:
            resp = self._client.post(
                self.NETEASE_URL,
                data={"s": q, "type": 1, "limit": limit, "offset": 0},
                headers={
                    "Referer": "https://music.163.com/",
                    "Cookie": "appver=1.5.0.75771",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                    ),
                },
                timeout=self._timeout_sec,
            )
            if resp.status_code in {403, 429}:
                self._warn_once("网易云", f"网易云返回 HTTP {resp.status_code}，本轮已暂停该源")
                self._cache[key] = []
                return []
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            self._cache[key] = []
            return []
        if payload.get("code") == 405:
            self._warn_once("网易云", "网易云触发限流（code=405），本轮已暂停该源")
            self._cache[key] = []
            return []
        songs = (payload.get("result") or {}).get("songs") or []
        results: list[SongCandidate] = []
        for s in songs:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name") or "").strip()
            raw_artists = s.get("artists") or s.get("ar") or []
            artists = tuple(
                str(a.get("name") or "").strip()
                for a in raw_artists
                if isinstance(a, dict) and str(a.get("name") or "").strip()
            )
            if name and artists:
                results.append(SongCandidate(title=name, artists=artists, source="网易云"))
        self._cache[key] = results
        return results

    def search_itunes(self, query: str, *, limit: int = 5) -> list[SongCandidate]:
        q = query.strip()
        if not q or "iTunes" in self._disabled_providers:
            return []
        key = ("itunes", q.lower())
        if key in self._cache:
            return self._cache[key]
        self._throttle()
        try:
            resp = self._client.get(
                self.ITUNES_URL,
                params={
                    "term": q,
                    "media": "music",
                    "entity": "song",
                    "country": "CN",
                    "lang": "zh_cn",
                    "limit": limit,
                },
                headers={
                    "Accept": "application/json",
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                    ),
                },
                timeout=self._timeout_sec,
            )
            if resp.status_code in {403, 429}:
                self._warn_once("iTunes", f"iTunes 返回 HTTP {resp.status_code}，本轮已暂停该源")
                self._cache[key] = []
                return []
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            self._cache[key] = []
            return []
        items = payload.get("results") or []
        results: list[SongCandidate] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("trackName") or "").strip()
            artist = str(it.get("artistName") or "").strip()
            if name and artist:
                results.append(SongCandidate(title=name, artists=(artist,), source="iTunes"))
        self._cache[key] = results
        return results


def _extract_virtual_singers_from_artists(artists: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for artist in artists:
        for singer in _detect_singers_in_text(artist):
            if singer not in found:
                found.append(singer)
    return found


def _artist_match_score(cand: SongCandidate, hint_artist: str) -> float:
    resolved = _resolve_pop_artist_aliases(hint_artist)
    parts = [
        p.strip()
        for p in re.split(r"\s*[&＆/,，]\s*|\s+vs\.?\s+", resolved, flags=re.IGNORECASE)
        if p.strip()
    ]
    targets = [resolved, hint_artist, *parts]
    best = _similarity(cand.artist_display, resolved)
    for t in targets:
        for a in cand.artists:
            best = max(best, _similarity(a, t))
    return best


def _is_ambiguous_artist_side(text: str) -> bool:
    """判断一侧是否为含中文外号、多人合写或无空格拼写的歌手线索（用于护栏 2）。"""
    if _CJK_RE.search(text):
        return True
    if any(sep in text for sep in ("&", ",", "，", "、", "_")):
        return True
    if re.search(r"\bvs\.?\b", text, re.IGNORECASE):
        return True
    return False


def _is_clean_english_song(text: str) -> bool:
    t = _strip_feat_suffix(_TRAILING_PARENS_RE.sub("", _restore_apostrophes(text)).strip()).strip()
    return bool(t) and len(t) >= 4 and not _CJK_RE.search(t) and bool(_EN_WORD_RE.search(t))


def _score_pair_candidate(
    cand: SongCandidate,
    left: str,
    right: str,
    wants_special: bool,
) -> float:
    penalty = _candidate_penalty(cand.title, wants_special)
    # 方向 1：artist=left, title=right
    t1 = _base_title_similarity(cand.title, right)
    a1 = _artist_match_score(cand, left)
    s1 = (0.55 * t1 + 0.45 * a1 - penalty) if (t1 >= 0.75 and a1 >= 0.70) else 0.0
    # 方向 2：artist=right, title=left（自动纠正写反顺序）
    t2 = _base_title_similarity(cand.title, left)
    a2 = _artist_match_score(cand, right)
    s2 = (0.55 * t2 + 0.45 * a2 - penalty) if (t2 >= 0.75 and a2 >= 0.70) else 0.0
    return max(s1, s2)


def _score_song_only_candidate(
    cand: SongCandidate,
    song_hint: str,
    wants_special: bool,
) -> float:
    penalty = _candidate_penalty(cand.title, wants_special)
    if penalty > 0:
        return 0.0
    sim = _base_title_similarity(cand.title, song_hint)
    if sim < 0.85:
        return 0.0
    # 若候选是虚拟歌姬原曲且标题完全一致，给予微弱优先权重
    bonus = 0.02 if _extract_virtual_singers_from_artists(cand.artists) else 0.0
    return sim + bonus


def _pick_best_pair(
    candidates: list[SongCandidate],
    left: str,
    right: str,
    wants_special: bool,
) -> tuple[SongCandidate | None, float]:
    best: SongCandidate | None = None
    best_score = 0.0
    for cand in candidates:
        score = _score_pair_candidate(cand, left, right, wants_special)
        if score > best_score:
            best_score = score
            best = cand
    return best, best_score


def _pick_best_song_only(
    candidates: list[SongCandidate],
    song_hint: str,
    wants_special: bool,
) -> tuple[SongCandidate | None, float]:
    best: SongCandidate | None = None
    best_score = 0.0
    for cand in candidates:
        score = _score_song_only_candidate(cand, song_hint, wants_special)
        if score > best_score:
            best_score = score
            best = cand
    return best, best_score


def _lookup_pair(
    lookup: MusicLookupClient,
    left: str,
    right: str,
    wants_special: bool,
) -> SongCandidate | None:
    clean_l = _restore_apostrophes(left)
    clean_r = _restore_apostrophes(right)
    alias_l = _resolve_pop_artist_aliases(clean_l)
    alias_r = _resolve_pop_artist_aliases(clean_r)

    queries: list[str] = []

    def _add_q(q: str) -> None:
        norm_q = re.sub(r"\s+", " ", q).strip()
        if norm_q and norm_q.lower() not in {x.lower() for x in queries}:
            queries.append(norm_q)

    _add_q(f"{alias_l} {_strip_feat_suffix(alias_r)}")
    _add_q(f"{_strip_feat_suffix(alias_l)} {alias_r}")
    base_l = _TRAILING_PARENS_RE.sub("", _strip_feat_suffix(alias_l)).strip()
    base_r = _TRAILING_PARENS_RE.sub("", _strip_feat_suffix(alias_r)).strip()
    _add_q(f"{base_l} {base_r}")
    # 若存在外号映射后仍查不到，补充原始组合
    if alias_l != clean_l or alias_r != clean_r:
        _add_q(f"{clean_l} {clean_r}")

    for fn in (lookup.search_qq, lookup.search_netease, lookup.search_itunes):
        for q in queries:
            best, _ = _pick_best_pair(fn(q, limit=5), clean_l, clean_r, wants_special)
            if best is not None:
                return best

    # 护栏 2：仅当一侧含未收录外号/多人合写、另一侧为干净纯英文歌名时，高阈值 (>=0.90) 兜底
    fallback_song = ""
    if _is_ambiguous_artist_side(clean_l) and _is_clean_english_song(clean_r):
        fallback_song = _strip_feat_suffix(_TRAILING_PARENS_RE.sub("", clean_r).strip()).strip()
    elif _is_ambiguous_artist_side(clean_r) and _is_clean_english_song(clean_l):
        fallback_song = _strip_feat_suffix(_TRAILING_PARENS_RE.sub("", clean_l).strip()).strip()
    if fallback_song:
        for fn in (lookup.search_qq, lookup.search_netease, lookup.search_itunes):
            best, score = _pick_best_song_only(
                fn(fallback_song, limit=5), fallback_song, wants_special
            )
            if best is not None and score >= 0.90:
                return best
    return None


def _lookup_song_only(
    lookup: MusicLookupClient,
    song_hint: str,
    wants_special: bool,
) -> SongCandidate | None:
    queries = _build_song_queries(song_hint)
    for fn in (lookup.search_qq, lookup.search_netease, lookup.search_itunes):
        for q in queries:
            best, _ = _pick_best_song_only(fn(q, limit=5), song_hint, wants_special)
            if best is not None:
                return best
    return None


_VSINGER_PROSE_NOISE_WORDS: tuple[str, ...] = (
    "周年",
    "纪念",
    "投稿",
    "翻唱",
    "现场",
    "完整版",
    "高清",
    "合集",
    "精选",
    "试听",
    "首唱",
    "官方",
    "超清",
    "无损",
)


def _vsinger_song_needs_online_check(song_hint: str) -> bool:
    """判断虚拟歌姬本地提取的歌名是否疑似残留长文案杂讯，需联网兜底。"""
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in song_hint)
    if has_cjk:
        if len(song_hint) > 18 or len(song_hint.split()) >= 3:
            return True
    elif len(song_hint) > 36:
        return True
    return any(w in song_hint for w in _VSINGER_PROSE_NOISE_WORDS)


def resolve_file_tag(
    *,
    rel_path: str,
    primary_name: str,
    parent_name: str = "",
    db_title: str = "",
    current_title: str = "",
    current_artist: str = "",
    bvid: str = "",
    lookup: MusicLookupClient | None = None,
    offline: bool = False,
    force: bool = False,
) -> TagEntry:
    """结合本地规则与联网查验，生成单首音频的标签预览项。"""
    hint = parse_local_hint(primary_name, parent_name=parent_name, db_title=db_title)
    new_title = ""
    new_artist = ""
    source = ""
    reason = ""

    # 分支 A：本地已命中虚拟歌姬（本地为主，联网为辅）
    if hint.virtual_singers:
        if not hint.song_hint:
            return TagEntry(
                rel_path=rel_path,
                current_title=current_title,
                current_artist=current_artist,
                bvid=bvid,
                status="unmatched",
                source="Vsinger规则",
                reason="识别到虚拟歌姬但未能提取干净歌名",
            )
        new_title = hint.song_hint
        new_artist = " / ".join(hint.virtual_singers)
        source = "Vsinger规则"
        reason = "虚拟歌姬规则识别"
        if (
            not offline
            and lookup is not None
            and _vsinger_song_needs_online_check(hint.song_hint)
        ):
            query = f"{hint.song_hint} {hint.virtual_singers[0]}"
            primary_vs = hint.virtual_singers[0]
            norm_hint = _norm(hint.song_hint)
            for fn in (lookup.search_qq, lookup.search_netease):
                cands = fn(query, limit=5)
                best, score = _pick_best_song_only(
                    cands, hint.song_hint, hint.wants_special_version
                )
                if best is not None and score >= 0.85:
                    new_title = _clean_remote_title_for_vsinger(best.title, hint.song_hint)
                    source = f"Vsinger+{best.source}"
                    reason = f"虚拟歌姬规则识别并经{best.source}核对歌名"
                    break
                matched_short: tuple[float, SongCandidate, str] | None = None
                for cand in cands:
                    cand_vs = _extract_virtual_singers_from_artists(cand.artists)
                    if primary_vs not in cand_vs:
                        continue
                    stripped = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", cand.title).strip()
                    norm_cand = _norm(stripped)
                    if (
                        len(norm_cand) >= 2
                        and norm_cand in norm_hint
                        and len(norm_cand) < len(norm_hint)
                    ):
                        penalty = _candidate_penalty(cand.title, hint.wants_special_version)
                        rank = len(norm_cand) / len(norm_hint) - penalty
                        if matched_short is None or rank > matched_short[0]:
                            matched_short = (rank, cand, stripped)
                if matched_short is not None and matched_short[0] > 0:
                    _, best_cand, clean_name = matched_short
                    new_title = clean_name
                    source = f"Vsinger+{best_cand.source}"
                    reason = f"虚拟歌姬规则识别并经{best_cand.source}核对歌名"
                    break

    # 分支 B：流行歌 `A - B`（联网查验方向，纠正写反）
    elif hint.pair is not None:
        left, right = hint.pair
        if offline or lookup is None:
            return TagEntry(
                rel_path=rel_path,
                current_title=current_title,
                current_artist=current_artist,
                bvid=bvid,
                status="unmatched",
                source="离线",
                reason="离线模式无法确认“歌名/歌手”顺序，已跳过",
            )
        best = _lookup_pair(lookup, left, right, hint.wants_special_version)
        if best is None:
            return TagEntry(
                rel_path=rel_path,
                current_title=current_title,
                current_artist=current_artist,
                bvid=bvid,
                status="unmatched",
                reason="联网未匹配到高置信度歌曲",
            )
        new_title = best.title
        vs_found = _extract_virtual_singers_from_artists(best.artists)
        new_artist = " / ".join(vs_found) if vs_found else best.artist_display
        source = best.source
        reason = "联网核对歌名与歌手"

    # 分支 C：明确 `歌手《歌名》`（联网核对优先，离线/未果回退本地）
    elif hint.artist_hint and hint.song_hint:
        if not offline and lookup is not None:
            best = _lookup_pair(
                lookup, hint.artist_hint, hint.song_hint, hint.wants_special_version
            )
            if best is not None:
                new_title = best.title
                vs_found = _extract_virtual_singers_from_artists(best.artists)
                new_artist = " / ".join(vs_found) if vs_found else best.artist_display
                source = best.source
                reason = "联网核对歌名与歌手"
        if not new_title:
            new_title = hint.song_hint
            new_artist = hint.artist_hint
            source = "本地规则"
            reason = "按本地“歌手《歌名》”规则提取"

    # 分支 D：仅歌名（联网查验为主，支持曲库兜底认出未写歌姬名的虚拟歌姬曲目）
    elif hint.song_hint:
        if offline or lookup is None:
            return TagEntry(
                rel_path=rel_path,
                current_title=current_title,
                current_artist=current_artist,
                bvid=bvid,
                status="unmatched",
                source="离线",
                reason="仅含歌名且处于离线模式，未覆盖",
            )
        best = _lookup_song_only(lookup, hint.song_hint, hint.wants_special_version)
        if best is None:
            return TagEntry(
                rel_path=rel_path,
                current_title=current_title,
                current_artist=current_artist,
                bvid=bvid,
                status="unmatched",
                reason="联网未匹配到高置信度歌曲",
            )
        new_title = best.title
        vs_found = _extract_virtual_singers_from_artists(best.artists)
        if vs_found:
            new_artist = " / ".join(vs_found)
            source = f"{best.source}(歌姬)"
            reason = "经联网曲库识别为虚拟歌姬歌曲"
        else:
            new_artist = best.artist_display
            source = best.source
            reason = "经联网曲库补全原唱歌手"
    else:
        return TagEntry(
            rel_path=rel_path,
            current_title=current_title,
            current_artist=current_artist,
            bvid=bvid,
            status="unmatched",
            reason="无法从文件名提取有效歌名线索",
        )

    if not force and current_title == new_title and current_artist == new_artist:
        return TagEntry(
            rel_path=rel_path,
            current_title=current_title,
            current_artist=current_artist,
            new_title=new_title,
            new_artist=new_artist,
            bvid=bvid,
            status="unchanged",
            source=source,
            reason="当前标签已一致，跳过",
        )

    return TagEntry(
        rel_path=rel_path,
        current_title=current_title,
        current_artist=current_artist,
        new_title=new_title,
        new_artist=new_artist,
        bvid=bvid,
        status="matched",
        source=source,
        reason=reason,
    )


class TagService:
    """批量音频标签识别预览与精简 ID3v2.3 写入服务。"""

    def __init__(
        self,
        config: AppConfig,
        db: MediaDatabase,
        lookup_client: MusicLookupClient | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self._lookup_client = lookup_client

    def _display_path(self, fp: Path) -> str:
        try:
            return self.config.to_rel_path(fp)
        except (ConfigError, ValueError):
            return str(fp.resolve())

    def _resolve_target_path(self, entry_path: str) -> Path:
        p = Path(entry_path)
        if p.is_absolute():
            return p
        return self.config.resolve_rel_path(entry_path)

    def plan_tags(
        self,
        *,
        target_dir: Path | None = None,
        offline: bool = False,
        force: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> TagPlan:
        """递归扫描音频并生成标签识别预览计划（零磁盘改动）。"""
        scan = (target_dir or self.config.audio_path).expanduser()
        plan = TagPlan(offline=offline)
        if not scan.exists():
            _emit(on_progress, "tag", f"扫描目录不存在：{scan}", level="warning")
            return plan

        files = sorted(
            p for p in scan.rglob("*") if p.is_file() and p.suffix.lower() in TAGGABLE_EXTS
        )
        plan.scanned = len(files)
        if not files:
            _emit(on_progress, "tag", "未发现可处理的 MP3 / M4A 文件。", level="warning")
            return plan

        owns_lookup = False
        lookup: MusicLookupClient | None = None
        if not offline:
            if self._lookup_client is not None:
                lookup = self._lookup_client
            else:
                lookup = MusicLookupClient()
                owns_lookup = True

        skipped_tagged = 0
        try:
            for idx, fp in enumerate(files, start=1):
                rel = self._display_path(fp)
                cur_title, cur_artist, cur_bvid, is_tagged = read_audio_tag_state(fp)
                if not force and is_tagged and cur_title and cur_artist:
                    skipped_tagged += 1
                    plan.entries.append(
                        TagEntry(
                            rel_path=rel,
                            current_title=cur_title,
                            current_artist=cur_artist,
                            new_title=cur_title,
                            new_artist=cur_artist,
                            bvid=cur_bvid,
                            status="unchanged",
                            source="已标记",
                            reason="已处理过标签，直接跳过",
                        )
                    )
                    continue
                _emit(
                    on_progress,
                    "tag",
                    f"正在识别音频标签第 {idx} 个，共 {len(files)} 个：{fp.name}",
                    current=idx,
                    total=len(files),
                )
                linked = (
                    self.db.find_by_audio_rel_path(rel)
                    if not Path(rel).is_absolute()
                    else None
                )
                primary = (linked.part_title if linked and linked.part_title else "") or fp.stem
                db_title = linked.title if linked else ""
                bvid = cur_bvid or (linked.bvid if linked else "")
                parent_name = fp.parent.name if fp.parent != scan else ""

                entry = resolve_file_tag(
                    rel_path=rel,
                    primary_name=primary,
                    parent_name=parent_name,
                    db_title=db_title,
                    current_title=cur_title,
                    current_artist=cur_artist,
                    bvid=bvid,
                    lookup=lookup,
                    offline=offline,
                    force=force,
                )
                plan.entries.append(entry)
        finally:
            if lookup is not None and lookup.warnings:
                plan.warnings.extend(lookup.warnings)
            if owns_lookup and lookup is not None:
                lookup.close()

        if skipped_tagged > 0:
            _emit(
                on_progress,
                "tag",
                f"已跳过 {skipped_tagged} 首带已处理标记的歌曲（零联网）。",
            )
        return plan

    def apply_tags(
        self,
        plan: TagPlan,
        *,
        force: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> TagApplyResult:
        """按预览计划写入精简 ID3v2.3 标签（仅歌名 + 歌手名 + 保留隐藏 BVID + 已处理标记）。"""
        targets = [
            e
            for e in plan.entries
            if e.status == "matched" or (force and e.status == "unchanged" and e.new_title)
        ]
        result = TagApplyResult()
        for idx, entry in enumerate(targets, start=1):
            fp = self._resolve_target_path(entry.rel_path)
            _emit(
                on_progress,
                "tag",
                f"正在写入标签第 {idx} 个，共 {len(targets)} 个：{fp.name}",
                current=idx,
                total=len(targets),
            )
            if not fp.exists():
                result.failed += 1
                result.errors.append(f"{entry.rel_path}：文件不存在")
                _emit(on_progress, "tag", f"文件不存在，跳过：{fp.name}", level="warning")
                continue
            try:
                write_audio_tags(
                    fp,
                    title=entry.new_title,
                    artist=entry.new_artist,
                    bvid=entry.bvid,
                    clean=True,
                    mark_tagged=True,
                )
                result.updated += 1
            except Exception as exc:
                result.failed += 1
                result.errors.append(f"{entry.rel_path}：{exc}")
                _emit(on_progress, "tag", f"写入标签失败 {fp.name}：{exc}", level="error")

        stamp_only = [
            e
            for e in plan.entries
            if not force
            and e.status == "unchanged"
            and e.source != "已标记"
            and e.new_title
            and e.new_artist
        ]
        stamped = 0
        for entry in stamp_only:
            fp = self._resolve_target_path(entry.rel_path)
            if not fp.exists():
                continue
            try:
                write_audio_tags(
                    fp,
                    title=entry.new_title,
                    artist=entry.new_artist,
                    bvid=entry.bvid,
                    clean=True,
                    mark_tagged=True,
                )
                stamped += 1
            except Exception as exc:
                _emit(
                    on_progress,
                    "tag",
                    f"补打已处理标记失败 {fp.name}：{exc}",
                    level="warning",
                )
        if stamped > 0:
            _emit(
                on_progress,
                "tag",
                f"已为 {stamped} 首原已一致歌曲补打已处理标记，后续将直接跳过。",
            )
        return result
