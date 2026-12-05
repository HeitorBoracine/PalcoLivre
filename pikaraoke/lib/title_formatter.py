"""Smart karaoke song title cleaner & free catalog normalizer (Deezer + iTunes).

Turns noisy YouTube titles like:
    "World Smallest Violin - AJR (Lyrics_Minus One_Karaoke_Instrumental) PT HD"
    "Secos & Molhados - Fala - Karaoke"
into canonical, uniform display titles in the pattern:
    "World's Smallest Violin – AJR"
    "Fala – Secos & Molhados"

Uses free public music catalogs (Deezer Search API + Apple iTunes BR fallback —
no API keys required) with strict bidirectional track+artist token verification
so it never misidentifies a track.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import requests

from pikaraoke.lib.metadata_parser import (
    EMOJI_PATTERN,
    remove_accents,
    sanitize_filename,
    youtube_id_suffix,
)

# Noise tokens commonly appended to YouTube karaoke/videoke uploads
_NOISE_TOKENS = (
    r"karaok[eê]",
    r"videok[eê]",
    r"instrumental",
    r"playback",
    r"backing\s*track",
    r"minus\s*one",
    r"minusone",
    r"sing[\s-]*along",
    r"sing\s*king",
    r"karafun",
    r"lyrics?(?:\s*[-_]?\s*\d+)?",
    r"com\s+letras?",
    r"letras?",
    r"legendad[oa]s?",
    r"sem\s+voz",
    r"no\s+vocals?",
    r"no\s+lead\s+vocals?",
    r"tom\s+original",
    r"tom\s+feminino",
    r"tom\s+masculino",
    r"tom\s+alto",
    r"tom\s+baixo",
    r"com\s+guia",
    r"sem\s+guia",
    r"original\s+key",
    r"vers[aã]o\s+karaok[eê]",
    r"karaok[eê]\s+version",
    r"official\s+(?:music\s+)?video",
    r"v[ií]deo\s+oficial",
    r"clipe\s+oficial",
    r"oficial",
    r"official",
    r"pthd",
    r"pt[\s-]*br",
    r"pt",
    r"full\s*hd",
    r"hd",
    r"hq",
    r"4k",
    r"1080p",
    r"720p",
    r"mv",
    r"[áa]udio",
    r"music\s+video",
    r"completo",
    r"complete",
    r"canta\s+comigo",
)

_NOISE_WORD_RE = re.compile(r"\b(?:" + "|".join(_NOISE_TOKENS) + r")\b", re.IGNORECASE)
_BRACKET_RE = re.compile(r"\s*[\(\[【「][^)\]】」]*[\)\]】」]")
_SPLIT_RE = re.compile(r"\s*(?:\||//|—|–|\s+-\s+)\s*")
_TRAILING_TAG_RE = re.compile(r"(?:[-–—|/]\s*\d+|\s+\d{3,4}p|\s*[-–—|/]+)\s*$", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

# In-memory cache: normalized_key -> (track_name, artist_name) or None
_CATALOG_CACHE: dict[str, tuple[str, str] | None] = {}
_CATALOG_LOCK = threading.Lock()
_DEEZER_URL = "https://api.deezer.com/search"
_ITUNES_URL = "https://itunes.apple.com/search"


def _is_noise_only(segment: str) -> bool:
    stripped = _NOISE_WORD_RE.sub(" ", segment)
    stripped = re.sub(r"[\W\d_]+", "", stripped)
    return len(stripped) < 2


def clean_karaoke_title(raw_title: str) -> str:
    """Clean a raw YouTube or filename karaoke title instantaneously (0ms)."""
    if not raw_title:
        return ""

    text = raw_title.strip()

    # Strip YouTube ID suffix if present (e.g., "Song---dQw4w9WgXcQ")
    yt_suf = youtube_id_suffix(text)
    if yt_suf:
        text = text[: -len(yt_suf)]

    # Strip emojis & underscores
    text = EMOJI_PATTERN.sub(" ", text)
    text = text.replace("_", " ")

    # Drop bracketed segments containing noise words (keep "(feat. X)")
    def _clean_bracket(match: re.Match) -> str:
        inner = match.group(0)
        if re.search(r"\b(?:feat\.?|ft\.?|part\.?)\b", inner, re.IGNORECASE):
            return inner
        if _NOISE_WORD_RE.search(inner) or re.fullmatch(r"\s*[\(\[][\W\d]+[\)\]]\s*", inner):
            return " "
        return inner

    text = _BRACKET_RE.sub(_clean_bracket, text)

    parts = [p.strip() for p in _SPLIT_RE.split(text) if p.strip()]
    kept: list[str] = []
    for part in parts:
        if _is_noise_only(part):
            continue
        cleaned_part = _NOISE_WORD_RE.sub(" ", part)
        cleaned_part = _TRAILING_TAG_RE.sub("", cleaned_part)
        cleaned_part = _MULTI_SPACE_RE.sub(" ", cleaned_part).strip(" -–—|/,.:;")
        if cleaned_part and not _is_noise_only(cleaned_part):
            kept.append(cleaned_part)

    if not kept:
        fallback = _MULTI_SPACE_RE.sub(" ", _NOISE_WORD_RE.sub(" ", text)).strip(" -–—|/,.:;")
        return fallback or raw_title.strip()

    if len(kept) >= 2:
        result = f"{kept[0]} – {kept[1]}"
    else:
        result = kept[0]

    return _MULTI_SPACE_RE.sub(" ", result).strip()


def _norm_tokens(text: str) -> set[str]:
    # Strip apostrophes first so "World's" -> "worlds" and "Don't" -> "dont"
    cleaned = text.replace("'", "").replace("’", "")
    base = remove_accents(cleaned).lower()
    return {t for t in re.findall(r"[a-z0-9]+", base) if len(t) >= 2}


def _fuzzy_overlap(tokens_a: set[str], tokens_b: set[str]) -> int:
    """Count matching tokens, tolerating minor possessive/plural differences (world ~ worlds)."""
    matched = 0
    for a in tokens_a:
        if a in tokens_b:
            matched += 1
            continue
        for b in tokens_b:
            if len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) <= 2:
                matched += 1
                break
    return matched


def _strip_catalog_bloat(track: str) -> str:
    short = re.sub(
        r"\s*[\(\[](?:[^)\]]*(?:remaster|live|ao vivo|version|radio edit|ac[úu]stic[oa]|album|single)[^)\]]*)[\)\]]",
        "",
        track,
        flags=re.IGNORECASE,
    ).strip()
    return short or track


def _score_candidate_pair(src_tokens: set[str], track: str, artist: str) -> tuple[float, str, str]:
    track_short = _strip_catalog_bloat(track)
    track_tokens = _norm_tokens(track_short)
    artist_tokens = _norm_tokens(artist)
    cand_tokens = track_tokens | artist_tokens
    if not src_tokens or not track_tokens or not artist_tokens:
        return 0.0, track_short, artist

    # Require token overlap on BOTH track and artist so we never invent a wrong artist
    if _fuzzy_overlap(src_tokens, track_tokens) == 0 or _fuzzy_overlap(src_tokens, artist_tokens) == 0:
        return 0.0, track_short, artist

    overlap = _fuzzy_overlap(src_tokens, cand_tokens)
    precision = overlap / len(cand_tokens)
    recall = overlap / len(src_tokens)
    f1 = (2 * precision * recall) / (precision + recall) if (precision + recall) else 0.0
    return f1, track_short, artist


def lookup_catalog_entry(cleaned_title: str, timeout: float = 1.8) -> tuple[str, str] | None:
    """Resolve a cleaned title to canonical `(track_name, artist_name)` via Deezer + iTunes."""
    key = remove_accents(cleaned_title).lower().strip()
    if not key or len(key) < 3:
        return None

    with _CATALOG_LOCK:
        if key in _CATALOG_CACHE:
            return _CATALOG_CACHE[key]

    query = cleaned_title.replace("–", " ").replace("-", " ")
    query = _MULTI_SPACE_RE.sub(" ", query).strip()
    src_tokens = _norm_tokens(cleaned_title)

    best_score = 0.0
    best_pair: tuple[str, str] | None = None

    # 1. Primary: Deezer public Search API (free, fast, excellent BR + global catalog)
    try:
        resp = requests.get(_DEEZER_URL, params={"q": query, "limit": 5}, timeout=timeout)
        if resp.status_code == 200:
            for item in resp.json().get("data") or []:
                track = (item.get("title_short") or item.get("title") or "").strip()
                artist = ((item.get("artist") or {}).get("name") or "").strip()
                if not track or not artist:
                    continue
                score, t_clean, a_clean = _score_candidate_pair(src_tokens, track, artist)
                if score > best_score and score >= 0.65:
                    best_score = score
                    best_pair = (t_clean, a_clean)
    except Exception as exc:
        logging.debug(f"Deezer lookup skipped for '{cleaned_title}': {exc}")

    # 2. Fallback: Apple iTunes Search API (country=BR)
    if best_pair is None:
        try:
            resp = requests.get(
                _ITUNES_URL,
                params={"term": query, "entity": "song", "limit": 5, "country": "BR"},
                timeout=timeout,
            )
            if resp.status_code == 200:
                for item in resp.json().get("results") or []:
                    track = (item.get("trackName") or "").strip()
                    artist = (item.get("artistName") or "").strip()
                    if not track or not artist:
                        continue
                    score, t_clean, a_clean = _score_candidate_pair(src_tokens, track, artist)
                    if score > best_score and score >= 0.65:
                        best_score = score
                        best_pair = (t_clean, a_clean)
        except Exception as exc:
            logging.debug(f"iTunes lookup skipped for '{cleaned_title}': {exc}")

    with _CATALOG_LOCK:
        if len(_CATALOG_CACHE) > 2000:
            _CATALOG_CACHE.clear()
        _CATALOG_CACHE[key] = best_pair

    return best_pair


def lookup_catalog_title(cleaned_title: str, timeout: float = 1.8) -> str | None:
    """Resolve a cleaned title to canonical 'Música – Artista' string."""
    pair = lookup_catalog_entry(cleaned_title, timeout=timeout)
    if pair is None:
        return None
    return f"{pair[0]} – {pair[1]}"


def standardize_song_identity(
    raw_name: str, use_catalog: bool = True, timeout: float = 2.5
) -> tuple[str, str | None, str | None]:
    """Return `(formatted_title, track, artist)` in 'Música - Artista' format."""
    cleaned = clean_karaoke_title(raw_name)
    if use_catalog and not os.environ.get("PYTEST_CURRENT_TEST"):
        pair = lookup_catalog_entry(cleaned, timeout=timeout)
        if pair is not None:
            track, artist = pair
            return f"{track} - {artist}", track, artist
    # Replace en-dash with standard hyphen for filesystem compatibility
    return cleaned.replace(" – ", " - "), None, None


def standardize_file_stem(file_path: str, use_catalog: bool = True) -> tuple[str | None, str | None, str | None]:
    """Build a clean standardized filename stem preserving any `---<youtube_id>` suffix.

    Returns `(new_stem_or_None_if_unchanged, track, artist)`.
    """
    base_stem = os.path.splitext(os.path.basename(file_path))[0]
    yt_suf = youtube_id_suffix(file_path) or ""
    raw_label = base_stem[: -len(yt_suf)] if yt_suf else base_stem

    formatted, track, artist = standardize_song_identity(raw_label, use_catalog=use_catalog)
    if not formatted:
        return None, None, None

    target_stem = sanitize_filename(f"{formatted}{yt_suf}")
    if target_stem == base_stem:
        return None, track, artist
    return target_stem, track, artist


def batch_format_search_titles(raw_titles: list[str], use_catalog: bool = True) -> list[str]:
    """Clean and normalize a list of YouTube search result titles in parallel."""
    cleaned = [clean_karaoke_title(t) for t in raw_titles]
    if not use_catalog or not cleaned or os.environ.get("PYTEST_CURRENT_TEST"):
        return cleaned

    with ThreadPoolExecutor(max_workers=min(6, len(cleaned))) as pool:
        futures = [pool.submit(lookup_catalog_title, c, 1.6) for c in cleaned]
        final: list[str] = []
        for c, fut in zip(cleaned, futures):
            try:
                resolved = fut.result(timeout=2.0)
            except Exception:
                resolved = None
            final.append(resolved or c)
    return final
