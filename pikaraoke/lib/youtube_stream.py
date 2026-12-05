"""Direct YouTube streaming resolver with strict max-resolution cap.

Allows Palco Livre to queue and play YouTube karaoke tracks via live FFmpeg HLS
streaming without downloading permanent files to the local `musicas/` folder,
while keeping pitch transposition, volume, pause/resume/skip, and zero ads.

Strategy for guaranteed Full HD (1080p or closest below):
1. Runs a single `yt-dlp -j` extraction to inspect ALL available formats.
2. First tries direct HTTPS DASH (`height <= max_height`, preferring H.264 `avc1`).
3. If YouTube blocks HTTPS DASH with HTTP 403 (SABR), immediately falls back to
   YouTube's native HLS (`m3u8`) 1080p `avc1` + high-bitrate audio from the SAME
   extraction — zero extra yt-dlp calls and never downgrades to 360p!
4. Only falls back to progressive muxed streams if neither DASH nor HLS works.

Virtual queue entries use the URI format:
    ytstream://<11-char-video-id>/<url-encoded-display-title>
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import requests

from pikaraoke.lib.youtube_dl import YOUTUBE_ID_PATTERN, _js_runtime_args
from pikaraoke.lib.ytdlp_binary import ytdlp_command

YT_STREAM_SCHEME = "ytstream://"
ALLOWED_RESOLUTIONS = (1080, 720, 480, 360)
DEFAULT_MAX_RESOLUTION = 1080

_RESOLVE_TIMEOUT_S = 25
_VERIFY_TIMEOUT_S = 6
_STREAM_CACHE_TTL_S = 900.0  # 15 min (YouTube signed stream URLs stay valid ~6h)

_CACHE_LOCK = threading.Lock()
_STREAM_CACHE: dict[tuple[str, int], tuple[float, ResolvedYouTubeStream]] = {}
_INFLIGHT: dict[tuple[str, int], threading.Event] = {}


def clear_stream_cache() -> None:
    """Clear the in-memory resolved YouTube stream cache (used by tests)."""
    with _CACHE_LOCK:
        _STREAM_CACHE.clear()
        _INFLIGHT.clear()


def get_cached_youtube_stream(
    video_id: str, max_height: int = DEFAULT_MAX_RESOLUTION
) -> ResolvedYouTubeStream | None:
    """Return a fresh cached stream for `(video_id, max_height)` if available."""
    cap = normalize_max_resolution(max_height)
    key = (video_id, cap)
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _STREAM_CACHE.get(key)
        if entry and (now - entry[0]) < _STREAM_CACHE_TTL_S:
            return entry[1]
        if entry:
            _STREAM_CACHE.pop(key, None)
    return None


@dataclass
class ResolvedYouTubeStream:
    """Resolved direct media URLs and metadata for one YouTube video."""

    video_id: str
    video_url: str
    audio_url: str | None = None
    vcodec: str = ""
    acodec: str = ""
    height: int | None = None
    duration: float | None = None
    title: str | None = None
    protocol: str = "https"
    http_headers: dict[str, str] = field(default_factory=dict)

    @property
    def can_copy_video(self) -> bool:
        """True when video is H.264/AVC and can be stream-copied into fMP4 HLS."""
        vc = (self.vcodec or "").lower()
        return vc.startswith("avc1") or vc.startswith("h264")

    @property
    def is_hls_input(self) -> bool:
        """True when source URL(s) are HLS (.m3u8) playlists."""
        proto = (self.protocol or "").lower()
        return "m3u8" in proto or ".m3u8" in (self.video_url or "")


def is_yt_stream_uri(path: str | None) -> bool:
    """Return True if `path` is a virtual direct-stream YouTube URI."""
    return bool(path and isinstance(path, str) and path.startswith(YT_STREAM_SCHEME))


def make_yt_stream_uri(video_id: str, title: str = "") -> str:
    """Build a canonical `ytstream://<id>/<encoded_title>` URI."""
    clean_id = (video_id or "").strip()
    if not YOUTUBE_ID_PATTERN.fullmatch(clean_id):
        raise ValueError(f"Invalid YouTube video ID: {video_id}")
    clean_title = (title or "").strip()
    if clean_title:
        return f"{YT_STREAM_SCHEME}{clean_id}/{quote(clean_title, safe='')}"
    return f"{YT_STREAM_SCHEME}{clean_id}"


def parse_yt_stream_uri(uri: str) -> tuple[str, str]:
    """Extract `(video_id, display_title)` from a `ytstream://` URI."""
    if not is_yt_stream_uri(uri):
        raise ValueError(f"Not a ytstream URI: {uri}")
    body = uri[len(YT_STREAM_SCHEME) :]
    if "/" in body:
        video_id, encoded_title = body.split("/", 1)
        title = unquote(encoded_title).strip()
    else:
        video_id, title = body, ""
    if not title:
        title = f"YouTube ({video_id})"
    return video_id, title


def normalize_max_resolution(value: int | str | None) -> int:
    """Clamp user-supplied max resolution to a safe integer height (default 1080)."""
    try:
        parsed = int(value) if value is not None else DEFAULT_MAX_RESOLUTION
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESOLUTION
    if parsed <= 0:
        return DEFAULT_MAX_RESOLUTION
    return min(parsed, 1080)


def build_stream_format_selector(max_height: int = DEFAULT_MAX_RESOLUTION) -> str:
    """Build a yt-dlp format selector capped strictly at `<= max_height`.

    Always selects `max_height` (e.g. 1080p Full HD) when available, or the
    closest resolution below it (720p -> 480p -> 360p) — never exceeding the cap.
    """
    cap = normalize_max_resolution(max_height)
    return (
        f"bestvideo[vcodec^=avc1][height<={cap}]+bestaudio[ext!=webm]"
        f"/bestvideo[vcodec^=avc1][height<={cap}]+bestaudio"
        f"/bestvideo[height<={cap}]+bestaudio"
        f"/best[height<={cap}][acodec!=none][vcodec!=none]"
    )


def _is_avc(fmt: dict) -> bool:
    vc = str(fmt.get("vcodec") or "").lower()
    return vc.startswith("avc1") or vc.startswith("h264")


def _fmt_height(fmt: dict) -> int:
    h = fmt.get("height")
    return int(h) if isinstance(h, (int, float)) else 0


def _fmt_bitrate(fmt: dict) -> float:
    for key in ("tbr", "abr", "vbr"):
        val = fmt.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0


def _is_hls_fmt(fmt: dict) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or "")
    return "m3u8" in proto or ".m3u8" in url


def _is_direct_http_fmt(fmt: dict) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    return proto in ("http", "https")


def _is_audio_only(fmt: dict) -> bool:
    vc = str(fmt.get("vcodec") or "none").lower()
    ac = str(fmt.get("acodec") or "").lower()
    # Note: YouTube HLS audio formats (233, 234) sometimes report acodec=None with vcodec='none'
    if vc != "none":
        return False
    if _fmt_height(fmt) > 0:
        return False
    if ac == "none" and not _is_hls_fmt(fmt):
        return False
    return bool(fmt.get("url"))


def _is_video_only(fmt: dict, cap: int) -> bool:
    vc = str(fmt.get("vcodec") or "none").lower()
    ac = str(fmt.get("acodec") or "none").lower()
    h = _fmt_height(fmt)
    if vc == "none" or h <= 0 or h > cap:
        return False
    if ac != "none":
        return False
    return bool(fmt.get("url"))


def _is_muxed(fmt: dict, cap: int) -> bool:
    vc = str(fmt.get("vcodec") or "none").lower()
    ac = str(fmt.get("acodec") or "none").lower()
    h = _fmt_height(fmt)
    return vc != "none" and ac != "none" and 0 < h <= cap and bool(fmt.get("url"))


def _select_candidates_from_info(
    video_id: str, info: dict, max_height: int
) -> list[ResolvedYouTubeStream]:
    """Build ordered stream candidates (highest resolution <= cap first) from yt-dlp JSON."""
    cap = normalize_max_resolution(max_height)
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")]
    duration_raw = info.get("duration")
    duration = float(duration_raw) if isinstance(duration_raw, (int, float)) else None
    title = (info.get("title") or "").strip() or None
    base_headers = dict(info.get("http_headers") or {})

    # Exclude storyboard/mhtml and Premium-only bitrate streams that may fail
    formats = [f for f in formats if f.get("ext") != "mhtml"]

    def _video_sort_key(f: dict) -> tuple:
        # Strict priority: highest height <= cap, then avc1 H.264 (zero-CPU copy), then bitrate
        note = str(f.get("format_note") or "").lower()
        is_premium = "premium" in note
        return (not is_premium, _fmt_height(f), _is_avc(f), _fmt_bitrate(f))

    def _audio_sort_key(f: dict) -> tuple:
        ext_m4a = str(f.get("ext") or "").lower() in ("m4a", "mp4")
        note = str(f.get("format_note") or "").lower()
        is_high = "high" in note or "medium" in note
        return (is_high, ext_m4a, _fmt_bitrate(f))

    candidates: list[ResolvedYouTubeStream] = []

    # 1. Direct HTTPS DASH (video + audio) at highest height <= cap
    http_videos = sorted(
        [f for f in formats if _is_direct_http_fmt(f) and _is_video_only(f, cap)],
        key=_video_sort_key,
        reverse=True,
    )
    http_audios = sorted(
        [f for f in formats if _is_direct_http_fmt(f) and _is_audio_only(f)],
        key=_audio_sort_key,
        reverse=True,
    )
    if http_videos and http_audios:
        v, a = http_videos[0], http_audios[0]
        candidates.append(
            ResolvedYouTubeStream(
                video_id=video_id,
                video_url=v["url"],
                audio_url=a["url"],
                vcodec=str(v.get("vcodec") or ""),
                acodec=str(a.get("acodec") or ""),
                height=_fmt_height(v),
                duration=duration,
                title=title,
                protocol="https",
                http_headers=dict(v.get("http_headers") or base_headers),
            )
        )

    # 2. YouTube Native HLS (m3u8) video + audio at highest height <= cap
    #    Bypass YouTube SABR 403 while still delivering native 1080p avc1 H.264!
    hls_videos = sorted(
        [f for f in formats if _is_hls_fmt(f) and _is_video_only(f, cap)],
        key=_video_sort_key,
        reverse=True,
    )
    hls_audios = sorted(
        [f for f in formats if _is_hls_fmt(f) and _is_audio_only(f)],
        key=_audio_sort_key,
        reverse=True,
    )
    if hls_videos and (hls_audios or http_audios):
        v = hls_videos[0]
        a = hls_audios[0] if hls_audios else http_audios[0]
        candidates.append(
            ResolvedYouTubeStream(
                video_id=video_id,
                video_url=v["url"],
                audio_url=a["url"],
                vcodec=str(v.get("vcodec") or ""),
                acodec=str(a.get("acodec") or "aac"),
                height=_fmt_height(v),
                duration=duration,
                title=title,
                protocol="m3u8",
                http_headers=dict(v.get("http_headers") or base_headers),
            )
        )

    # 3. Muxed HLS or progressive HTTP fallback (still <= cap)
    muxed = sorted(
        [f for f in formats if (_is_direct_http_fmt(f) or _is_hls_fmt(f)) and _is_muxed(f, cap)],
        key=_video_sort_key,
        reverse=True,
    )
    for m in muxed[:2]:
        candidates.append(
            ResolvedYouTubeStream(
                video_id=video_id,
                video_url=m["url"],
                audio_url=None,
                vcodec=str(m.get("vcodec") or ""),
                acodec=str(m.get("acodec") or ""),
                height=_fmt_height(m),
                duration=duration,
                title=title,
                protocol="m3u8" if _is_hls_fmt(m) else "https",
                http_headers=dict(m.get("http_headers") or base_headers),
            )
        )

    return candidates


def _url_serves_ok(url: str, headers: dict[str, str], is_hls: bool) -> bool:
    """Verify a direct stream or m3u8 playlist responds 200/206 (not 403)."""
    req_headers = dict(headers or {})
    if not is_hls:
        req_headers["Range"] = "bytes=0-1023"
    try:
        resp = requests.get(url, headers=req_headers, stream=not is_hls, timeout=_VERIFY_TIMEOUT_S)
        try:
            if resp.status_code not in (200, 206):
                return False
            if is_hls:
                return "#EXTM3U" in resp.text[:256]
            return True
        finally:
            resp.close()
    except requests.RequestException:
        return False


def _stream_is_reachable(stream: ResolvedYouTubeStream) -> bool:
    """Verify the resolved video (and audio) URLs actually serve bytes (not 403)."""
    v_hls = ".m3u8" in stream.video_url or stream.is_hls_input
    if not _url_serves_ok(stream.video_url, stream.http_headers, is_hls=v_hls):
        return False
    if stream.audio_url:
        a_hls = ".m3u8" in stream.audio_url or stream.is_hls_input
        if not _url_serves_ok(stream.audio_url, stream.http_headers, is_hls=a_hls):
            return False
    return True


def _extract_video_info(
    video_id: str,
    player_client: str | None = None,
    youtubedl_proxy: str | None = None,
    additional_ytdl_args: str | None = None,
) -> dict | None:
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = ytdlp_command() + [
        "-j",
        "--no-playlist",
        "--skip-download",
    ]
    if player_client:
        cmd += ["--extractor-args", f"youtube:player_client={player_client}"]
    cmd += _js_runtime_args()
    if youtubedl_proxy:
        cmd += ["--proxy", youtubedl_proxy]
    if additional_ytdl_args:
        cmd += shlex.split(additional_ytdl_args)
    cmd += ["--", watch_url]

    logging.debug(f"Extracting YouTube formats for {video_id}: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_RESOLVE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logging.warning(f"yt-dlp format extraction timed out for {video_id}")
        return None
    except (FileNotFoundError, PermissionError, OSError) as exc:
        logging.error(f"Could not run yt-dlp for direct stream: {exc}")
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        logging.warning(
            f"yt-dlp format extraction failed for {video_id}: {proc.stderr.strip()[:400]}"
        )
        return None

    try:
        return json.loads(proc.stdout.strip().splitlines()[0])
    except json.JSONDecodeError as exc:
        logging.warning(f"Invalid JSON from yt-dlp for {video_id}: {exc}")
        return None


def resolve_youtube_stream(
    video_id: str,
    max_height: int = DEFAULT_MAX_RESOLUTION,
    youtubedl_proxy: str | None = None,
    additional_ytdl_args: str | None = None,
    use_cache: bool = True,
) -> ResolvedYouTubeStream | None:
    """Resolve verified direct stream URL(s) for `video_id` at `<= max_height`.

    Uses a thread-safe TTL cache and in-flight deduplication so background
    pre-fetching of the next queued song makes song transitions instantaneous.
    """
    cap = normalize_max_resolution(max_height)
    key = (video_id, cap)

    if use_cache:
        cached = get_cached_youtube_stream(video_id, cap)
        if cached is not None:
            logging.info(
                f"YouTube stream cache hit for {video_id} ({cached.height or '?'}p, proto={cached.protocol})"
            )
            return cached

        # If a background pre-resolver is already extracting this exact video, wait for it
        wait_event = None
        with _CACHE_LOCK:
            existing_ev = _INFLIGHT.get(key)
            if existing_ev is not None:
                wait_event = existing_ev
            else:
                my_ev = threading.Event()
                _INFLIGHT[key] = my_ev
        if wait_event is not None:
            wait_event.wait(timeout=_RESOLVE_TIMEOUT_S + 2)
            cached = get_cached_youtube_stream(video_id, cap)
            if cached is not None:
                logging.info(f"YouTube stream ready via in-flight prefetch for {video_id}")
                return cached
            # Previous attempt failed; take ownership to retry once
            with _CACHE_LOCK:
                my_ev = threading.Event()
                _INFLIGHT[key] = my_ev
    else:
        my_ev = None

    resolved: ResolvedYouTubeStream | None = None
    try:
        # First try default client (provides BOTH 1080p HTTPS DASH AND 1080p HLS m3u8 in one JSON!).
        # Only fall back to android client if default extraction completely failed.
        for client in (None, "android"):
            info = _extract_video_info(
                video_id,
                player_client=client,
                youtubedl_proxy=youtubedl_proxy,
                additional_ytdl_args=additional_ytdl_args,
            )
            if not info:
                continue

            candidates = _select_candidates_from_info(video_id, info, max_height=cap)
            for cand in candidates:
                if _stream_is_reachable(cand):
                    logging.info(
                        f"Resolved YouTube stream {video_id}: {cand.height or '?'}p "
                        f"(cap {cap}p, proto={cand.protocol}, vcodec={cand.vcodec or '?'}, "
                        f"split_audio={cand.audio_url is not None})"
                    )
                    resolved = cand
                    break
                logging.debug(
                    f"Stream candidate refused ({cand.height}p {cand.protocol}) for {video_id}, trying next..."
                )
            if resolved is not None:
                break

        if resolved is not None and use_cache:
            with _CACHE_LOCK:
                _STREAM_CACHE[key] = (time.monotonic(), resolved)
        return resolved
    finally:
        if my_ev is not None:
            with _CACHE_LOCK:
                if _INFLIGHT.get(key) is my_ev:
                    _INFLIGHT.pop(key, None)
            my_ev.set()


def prefetch_youtube_stream(
    uri_or_id: str,
    max_height: int = DEFAULT_MAX_RESOLUTION,
    youtubedl_proxy: str | None = None,
    additional_ytdl_args: str | None = None,
) -> None:
    """Start a background daemon thread to pre-resolve a queued `ytstream://` video."""
    if is_yt_stream_uri(uri_or_id):
        video_id, _ = parse_yt_stream_uri(uri_or_id)
    elif YOUTUBE_ID_PATTERN.fullmatch((uri_or_id or "").strip()):
        video_id = uri_or_id.strip()
    else:
        return

    cap = normalize_max_resolution(max_height)
    if get_cached_youtube_stream(video_id, cap) is not None:
        return
    with _CACHE_LOCK:
        if (video_id, cap) in _INFLIGHT:
            return

    def _worker() -> None:
        try:
            resolve_youtube_stream(
                video_id,
                max_height=cap,
                youtubedl_proxy=youtubedl_proxy,
                additional_ytdl_args=additional_ytdl_args,
                use_cache=True,
            )
        except Exception as exc:
            logging.debug(f"Background YouTube prefetch failed for {video_id}: {exc}")

    threading.Thread(target=_worker, name=f"yt-prefetch-{video_id}", daemon=True).start()
