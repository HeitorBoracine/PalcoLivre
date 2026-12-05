from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from pikaraoke.lib.get_platform import get_installed_js_runtime
from pikaraoke.lib.ytdlp_binary import ensure_ytdlp_binary, ytdlp_command

# YouTube video IDs are always exactly 11 characters
YOUTUBE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")


@dataclass
class SearchResult:
    """One YouTube search hit. Channel and duration may be empty."""

    title: str
    url: str
    video_id: str
    channel: str
    duration: str  # formatted M:SS, not seconds


def _js_runtime_args() -> list[str]:
    """Return yt-dlp args to select the preferred JS runtime, if any."""
    runtime = get_installed_js_runtime()
    if runtime and runtime != "deno":
        # Deno is automatically assumed by yt-dlp, and does not need specification here
        return ["--js-runtimes", runtime]
    return []


def get_youtubedl_version() -> str:
    """Get the installed yt-dlp version.

    Returns:
        Version string of the installed yt-dlp or an error message.
    """
    try:
        cmd = ytdlp_command() + ["--version"]
        return subprocess.check_output(cmd).strip().decode("utf8")
    except (subprocess.CalledProcessError, FileNotFoundError, PermissionError) as e:
        logging.warning(f"Could not get yt-dlp version: {e}")
        return "Not found"
    except Exception as e:
        logging.error(f"Unexpected error getting yt-dlp version: {e}")
        return "Error"


def get_youtube_id_from_url(url: str) -> str | None:
    """Extract the YouTube video ID from a URL.

    Supports youtube.com/watch?v=, m.youtube.com/?v=, youtube.com/v/,
    youtube.com/shorts/, and youtu.be/ formats.

    The ID is validated against the canonical 11-character shape so tracking
    params (&pp=, &t=, &si=) can never leak into the ID and silently break
    lookups of the downloaded file.

    Args:
        url: YouTube video URL.

    Returns:
        The video ID string, or None if parsing failed.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    video_id = ""
    if host == "youtu.be" or host.endswith(".youtu.be"):
        video_id = parsed.path.lstrip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com") or host.endswith(
        (".youtube.com", ".youtube-nocookie.com")
    ):
        video_id = parse_qs(parsed.query).get("v", [""])[0]
        if not video_id:
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("v", "shorts", "embed", "live"):
                video_id = parts[1]

    if not YOUTUBE_ID_PATTERN.fullmatch(video_id):
        logging.error(f"Error parsing youtube id from url: {url}")
        return None
    return video_id


def canonical_youtube_url(url_or_id: str) -> str | None:
    """Validate a YouTube URL or 11-char video ID and return the canonical watch URL.

    Returns:
        Canonical 'https://www.youtube.com/watch?v=<id>' URL, or None if invalid.
    """
    if YOUTUBE_ID_PATTERN.fullmatch(url_or_id):
        video_id = url_or_id
    else:
        video_id = get_youtube_id_from_url(url_or_id)
    if video_id is None:
        return None
    return f"https://www.youtube.com/watch?v={video_id}"


def upgrade_youtubedl() -> str:
    """Upgrade yt-dlp to the latest version.

    Acquires the self-updating standalone binary when this platform has one, so
    the upgrade survives a uv.lock re-sync. Then runs the binary's own `-U`
    self-update, falling back to pip only when running from the pinned module.

    Returns:
        The new version string after upgrade.
    """
    binary, downloaded = ensure_ytdlp_binary()

    if binary is not None and downloaded:
        # The binary was just fetched at the latest release, so it is already
        # current. Running `-U` now would be a redundant network check that
        # logs a confusing "already up to date" right after the install.
        version = get_youtubedl_version()
        logging.info(f"Installed yt-dlp {version} at {binary}")
        return version

    try:
        output = (
            subprocess.check_output(ytdlp_command() + ["-U"], stderr=subprocess.STDOUT)
            .decode("utf8")
            .strip()
        )
        logging.debug(output)
    except subprocess.CalledProcessError as e:
        output = e.output.decode("utf8")
        # The standalone binary self-updates in place, so a non-zero exit is a
        # genuine failure. The module always exits non-zero to point at pip, so
        # there its error output is expected and parsed below.
        if binary is not None:
            logging.error(f"yt-dlp self-update failed: {output.strip()}")
            return get_youtubedl_version()
    except (FileNotFoundError, PermissionError) as e:
        logging.warning(f"Could not run yt-dlp for upgrade: {e}")
        return get_youtubedl_version()

    if "is up to date" in output.lower():
        version = get_youtubedl_version()
        source = "binary" if binary is not None else "module"
        logging.info(f"yt-dlp {source} is already up to date (version {version})")
        return version

    if binary is not None:
        # `-U` on the standalone binary already downloaded and replaced itself.
        version = get_youtubedl_version()
        logging.info(f"Upgraded yt-dlp binary to version {version}")
        return version

    # Pinned module: `-U` cannot replace a pip install, so it reports back to pip.
    upgrade_success = False
    if "pip" in output.lower():
        pip_cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"]

        # Outside a venv, pip requires --break-system-packages on modern Python
        if sys.prefix == sys.base_prefix:
            pip_cmd.append("--break-system-packages")

        try:
            logging.info(f"yt-dlp is outdated! Attempting upgrade via {pip_cmd}...")
            subprocess.check_output(pip_cmd, stderr=subprocess.STDOUT)
            upgrade_success = True
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            logging.error(f"Failed to upgrade yt-dlp using pip: {e}")

    youtubedl_version = get_youtubedl_version()
    if upgrade_success:
        logging.info(f"Done. Installed version: {youtubedl_version}")
    else:
        logging.error(f"Failed to upgrade yt-dlp. Current version: {youtubedl_version}")
    return youtubedl_version


# Prefixes on the lines the templates below produce, read back by DownloadManager.
PROGRESS_PREFIX = "[pk]|"
POSTPROCESS_PREFIX = "[pk-post]|"
SIZE_PREFIX = "[pk-size]|"
PATH_PREFIX = "[pk-path]|"

# Pipe-delimited: speed and ETA render as "Unknown B/s" when yt-dlp has no estimate, so
# whitespace splitting breaks exactly when the download is struggling.
_DOWNLOAD_PROGRESS_TEMPLATE = (
    f"download:{PROGRESS_PREFIX}%(progress._percent_str)s|%(progress._speed_str)s"
    "|%(progress._eta_str)s|%(info.vcodec)s"
)
_POSTPROCESS_PROGRESS_TEMPLATE = f"postprocess:{POSTPROCESS_PREFIX}%(progress.postprocessor)s"
# Both formats' sizes, emitted once before the first byte.
_SIZE_PRINT_TEMPLATE = f"before_dl:{SIZE_PREFIX}%(requested_formats.:.filesize,filesize_approx)s"
# after_move fires past the merge, so it names the final playable file, not a fragment.
_PATH_PRINT_TEMPLATE = f"after_move:{PATH_PREFIX}%(filepath)s"


def build_ytdl_download_command(
    video_url: str,
    download_path: str,
    high_quality: bool = False,
    youtubedl_proxy: str | None = None,
    additional_args: str | None = None,
    max_height: int | None = None,
) -> list[str]:
    """Build the yt-dlp command line for downloading a video.

    Args:
        video_url: URL of the video to download.
        download_path: Directory path where videos will be saved.
        high_quality: If True, cap the download at 1080p; otherwise cap it at 720p.
        youtubedl_proxy: Optional proxy server URL.
        additional_args: Optional additional command-line arguments as a string.
        max_height: Explicit vertical resolution cap (overrides high_quality when set).

    Returns:
        List of command-line arguments for subprocess execution.
    """
    dl_path = os.path.join(download_path, "%(title)s---%(id)s.%(ext)s")
    # AV1 ships in an mp4 container, so ext!=webm admits it and -S only sorts. Filtering
    # on the codec is what keeps playback a stream copy instead of a libx264 transcode.
    # Both branches must be DASH: "mp4" selects the best pre-merged format, and YouTube
    # refuses those far more often than it refuses the separate streams.
    if max_height is not None:
        height = max(144, min(int(max_height), 1080))
    else:
        height = 1080 if high_quality else 720
    # The capped fallback matters because -S sorts on resolution: without it, a video with
    # no avc1 DASH pair lands on a 1080p HLS variant no matter what the cap says.
    # Every fallback needs acodec!=none: a video-only format otherwise satisfies
    # best[...], downloads, exits 0, then fails at -map 0:a -- a "successful"
    # download that cannot play. The bare +bestaudio pair covers opus-in-webm-only.
    file_quality = (
        f"bestvideo[vcodec^=avc1][height<={height}]+bestaudio[ext!=webm]"
        f"/bestvideo[vcodec^=avc1][height<={height}]+bestaudio"
        f"/best[ext!=webm][height<={height}][acodec!=none]"
        "/best[ext!=webm][acodec!=none]"
    )
    args = [
        "-f",
        file_quality,
        "--newline",
        "--progress-template",
        _DOWNLOAD_PROGRESS_TEMPLATE,
        "--progress-template",
        _POSTPROCESS_PROGRESS_TEMPLATE,
        "--print",
        _SIZE_PRINT_TEMPLATE,
        "--print",
        _PATH_PRINT_TEMPLATE,
        # --print implies --quiet, which would silence the progress lines above.
        "--no-quiet",
        "-o",
        dl_path,
        "-S",
        "vcodec:h264",
        "--compat-options",
        "filename-sanitization",
    ]
    cmd = ytdlp_command() + args + _js_runtime_args()
    if youtubedl_proxy:
        cmd += ["--proxy", youtubedl_proxy]
    if additional_args:
        cmd += shlex.split(additional_args)
    cmd += ["--", video_url]
    return cmd


def get_search_results(query: str, num_results: int = 10) -> list[SearchResult]:
    """Search YouTube for videos matching the query.

    Args:
        query: Search query string, passed to YouTube verbatim. Quoting is the
            caller's, and reaches YouTube as part of the query text.
        num_results: Maximum number of results to request (1..50, default 10).

    Returns:
        One SearchResult per hit, in the order yt-dlp reported them.
    """
    clamped = max(1, min(int(num_results), 50))
    logging.info(f"Searching YouTube for: {query} (limit={clamped})")
    yt_search = f"ytsearch{clamped}:{query}"
    cmd = ytdlp_command() + ["-j", "--no-playlist", "--flat-playlist", yt_search]
    logging.debug(f"yt-dlp search command: {' '.join(cmd)}")
    try:
        output = subprocess.check_output(cmd).decode("utf-8", "ignore")
        logging.debug(f"Search results: {output}")
        results = []
        for line in output.split("\n"):
            if len(line) <= 2:
                continue
            j = json.loads(line)
            if "title" not in j or "url" not in j:
                continue
            channel = j.get("channel") or j.get("uploader") or ""
            duration_raw = j.get("duration")
            duration_str = ""
            if isinstance(duration_raw, (int, float)):
                seconds = int(duration_raw)
                duration_str = f"{seconds // 60}:{seconds % 60:02d}"
            results.append(SearchResult(j["title"], j["url"], j["id"], channel, duration_str))
        return results
    except subprocess.CalledProcessError as e:
        logging.debug(f"Error while executing search: {e}")
        raise


_KARAOKE_POSITIVE = (
    "karaoke",
    "karaokê",
    "videoke",
    "videokê",
    "instrumental",
    "playback",
    "sing along",
    "sing-along",
    "minus one",
    "backing track",
)
_KARAOKE_NEGATIVE = (
    "official video",
    "official music video",
    "clipe oficial",
    "vídeo oficial",
    "ao vivo",
    "live performance",
    "reaction",
    "react",
    "tutorial",
    "full album",
    "álbum completo",
    "compilation",
)
_KARAOKE_CHANNELS = (
    "karaoke",
    "karaokê",
    "videoke",
    "videokê",
    "sing king",
    "karafun",
    "canta",
    "playback",
)


def rank_karaoke_results(results: list[SearchResult], query: str = "") -> list[SearchResult]:
    """Re-rank YouTube results so genuine karaoke/videoke cuts float to the top.

    Inspired by PWA Karaoke's ranking heuristics. Uses Python's stable sort so
    results with identical scores keep YouTube's original order.
    """
    tokens = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 1]

    def _score(item: SearchResult) -> float:
        title = item.title.lower()
        channel = item.channel.lower()
        score = 0.0
        if tokens:
            score += 4.0 * (sum(1 for t in tokens if t in title) / len(tokens))
        score += 3.0 * sum(1 for m in _KARAOKE_POSITIVE if m in title)
        score -= 3.5 * sum(1 for m in _KARAOKE_NEGATIVE if m in title)
        if any(m in channel for m in _KARAOKE_CHANNELS):
            score += 2.5
        return score

    return sorted(results, key=_score, reverse=True)


# yt-dlp reports HLS variants as ext=mp4 even though their URL is an .m3u8 playlist
# that only Safari can play, so protocol=https is what keeps the preview progressive.
PREVIEW_FORMAT = (
    "worst[ext=mp4][protocol=https][vcodec!=none][acodec!=none]"
    "/worst[protocol=https][vcodec!=none][acodec!=none]"
)

# The SABR rollout is session-dependent, so even a good client is occasionally refused,
# and a <video> element gets one attempt at a bad URL.
_PREVIEW_ATTEMPTS = 3
_VERIFY_TIMEOUT_SECONDS = 5


def _resolve_stream_url(video_url: str) -> str | None:
    """Ask yt-dlp for a progressive stream URL. No guarantee it will serve bytes."""
    # YouTube refuses the stream URLs yt-dlp's default client resolves, but serves android's.
    cmd = ytdlp_command() + [
        "-g",
        "-f",
        PREVIEW_FORMAT,
        "--extractor-args",
        "youtube:player_client=android",
    ]
    cmd += _js_runtime_args()
    cmd += ["--", video_url]
    logging.debug(f"yt-dlp get stream URL command: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode != 0:
            logging.warning(
                f"yt-dlp stream URL failed for {video_url}: {result.stderr.decode('utf-8', 'ignore')}"
            )
            return None
        output = result.stdout.decode("utf-8").strip()
        if not output:
            logging.warning(f"yt-dlp returned empty output for: {video_url}")
            return None
        stream_url = output.splitlines()[0]
        # Available formats vary between calls, so a manifest can still slip through.
        if ".m3u8" in stream_url or "/manifest/" in stream_url:
            logging.warning(f"yt-dlp returned a manifest, not a stream, for: {video_url}")
            return None
        return stream_url
    except subprocess.TimeoutExpired:
        logging.error(f"yt-dlp stream URL timed out for: {video_url}")
        return None
    except (FileNotFoundError, PermissionError) as e:
        logging.error(f"Could not run yt-dlp: {e}")
        return None


def _serves_bytes(stream_url: str) -> bool:
    """Check the stream answers a browser, asking for one block so nothing downloads."""
    # Lazy so importing this module never pulls requests in ahead of gevent's patching.
    import requests

    try:
        response = requests.get(
            stream_url,
            headers={"Range": "bytes=0-1023"},
            timeout=_VERIFY_TIMEOUT_SECONDS,
            stream=True,
        )
        response.close()
        return response.status_code in (200, 206)
    except requests.RequestException as e:
        logging.warning(f"Preview stream check failed: {e}")
        return False


def get_stream_url(video_url: str) -> str | None:
    """Get a browser-playable stream URL for a YouTube video, without downloading it.

    Args:
        video_url: YouTube video URL or 11-character video ID.

    Returns:
        A stream URL confirmed to serve bytes, or None if invalid or every attempt was refused.
    """
    canonical_url = canonical_youtube_url(video_url)
    if canonical_url is None:
        return None
    for attempt in range(_PREVIEW_ATTEMPTS):
        stream_url = _resolve_stream_url(canonical_url)
        if stream_url is None:
            return None
        if _serves_bytes(stream_url):
            return stream_url
        logging.info(
            f"Preview stream refused for {canonical_url}, re-resolving "
            f"(attempt {attempt + 1}/{_PREVIEW_ATTEMPTS})"
        )
    return None


_ALLOWED_YT_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


def extract_youtube_url_or_playlist(
    url_or_id: str,
    youtubedl_proxy: str | None = None,
    max_items: int = 100,
) -> dict:
    """Extract one video or all videos from a YouTube playlist URL without downloading.

    Returns:
        {"ok": bool, "is_playlist": bool, "playlist_title": str,
         "items": [{"youtube_id": str, "title": str}, ...], "error": str}
    """
    from pikaraoke.lib.title_formatter import clean_karaoke_title

    raw = (url_or_id or "").strip()
    if not raw:
        return {"ok": False, "is_playlist": False, "playlist_title": "", "items": [], "error": "Informe um link do YouTube."}

    is_playlist_url = False
    target_url = ""
    fallback_id: str | None = None

    if YOUTUBE_ID_PATTERN.fullmatch(raw):
        fallback_id = raw
        target_url = f"https://www.youtube.com/watch?v={raw}"
    else:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or host not in _ALLOWED_YT_HOSTS:
            return {
                "ok": False,
                "is_playlist": False,
                "playlist_title": "",
                "items": [],
                "error": "Cole um link válido de vídeo ou playlist do YouTube.",
            }
        qs = parse_qs(parsed.query)
        list_id = (qs.get("list") or [""])[0].strip()
        if list_id:
            is_playlist_url = True
            target_url = f"https://www.youtube.com/playlist?list={list_id}"
        else:
            fallback_id = get_youtube_id_from_url(raw)
            if not fallback_id:
                return {
                    "ok": False,
                    "is_playlist": False,
                    "playlist_title": "",
                    "items": [],
                    "error": "Link do YouTube inválido. Use um link de vídeo ou playlist.",
                }
            target_url = f"https://www.youtube.com/watch?v={fallback_id}"

    cmd = ytdlp_command() + [
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end",
        str(max(1, min(int(max_items), 200))),
    ]
    if is_playlist_url:
        cmd.append("--yes-playlist")
    else:
        cmd.append("--no-playlist")
    if youtubedl_proxy:
        cmd += ["--proxy", youtubedl_proxy]
    cmd += _js_runtime_args()
    cmd += ["--", target_url]

    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=35)
        raw_out = proc.stdout.decode("utf-8", errors="ignore").strip()
        if not raw_out:
            if fallback_id:
                return {
                    "ok": True,
                    "is_playlist": False,
                    "playlist_title": "",
                    "items": [{"youtube_id": fallback_id, "title": f"YouTube {fallback_id}"}],
                    "error": "",
                }
            return {
                "ok": False,
                "is_playlist": is_playlist_url,
                "playlist_title": "",
                "items": [],
                "error": "Não foi possível ler os vídeos desse link do YouTube.",
            }
        info = json.loads(raw_out.splitlines()[0])
    except Exception as exc:
        logging.warning(f"extract_youtube_url_or_playlist failed for {target_url}: {exc}")
        if fallback_id:
            return {
                "ok": True,
                "is_playlist": False,
                "playlist_title": "",
                "items": [{"youtube_id": fallback_id, "title": f"YouTube {fallback_id}"}],
                "error": "",
            }
        return {
            "ok": False,
            "is_playlist": is_playlist_url,
            "playlist_title": "",
            "items": [],
            "error": "Falha ao importar do YouTube. Verifique se a playlist é pública ou não listada.",
        }

    entries = info.get("entries")
    items: list[dict[str, str]] = []
    seen: set[str] = set()

    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            vid = str(entry.get("id") or "").strip()
            if not YOUTUBE_ID_PATTERN.fullmatch(vid) or vid in seen:
                continue
            raw_title = str(entry.get("title") or "").strip()
            if raw_title in ("[Private video]", "[Deleted video]", "Private video", "Deleted video"):
                continue
            title = clean_karaoke_title(raw_title) if raw_title else f"YouTube {vid}"
            seen.add(vid)
            items.append({"youtube_id": vid, "title": title or raw_title or f"YouTube {vid}"})
        if not items:
            return {
                "ok": False,
                "is_playlist": True,
                "playlist_title": str(info.get("title") or ""),
                "items": [],
                "error": "Nenhum vídeo público encontrado nessa playlist.",
            }
        return {
            "ok": True,
            "is_playlist": True,
            "playlist_title": str(info.get("title") or ""),
            "items": items,
            "error": "",
        }

    vid = str(info.get("id") or fallback_id or "").strip()
    if not YOUTUBE_ID_PATTERN.fullmatch(vid):
        return {
            "ok": False,
            "is_playlist": False,
            "playlist_title": "",
            "items": [],
            "error": "Não foi possível identificar o vídeo do YouTube.",
        }
    raw_title = str(info.get("title") or "").strip()
    title = clean_karaoke_title(raw_title) if raw_title else f"YouTube {vid}"
    return {
        "ok": True,
        "is_playlist": False,
        "playlist_title": "",
        "items": [{"youtube_id": vid, "title": title or raw_title or f"YouTube {vid}"}],
        "error": "",
    }
