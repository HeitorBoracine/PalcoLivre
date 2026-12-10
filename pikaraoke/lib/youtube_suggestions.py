"""Keeps the queue going with YouTube's own recommendations.

When the last song in the queue starts playing, the next one is picked from the
YouTube "Mix" of that video (the list YouTube autoplays from) and queued as a
suggestion, so the singer can see it, remove it, or let it play.
"""

import logging
import subprocess
import threading
from typing import Any, Callable

from gevent import spawn

from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.queue_manager import QueueManager, SUGGESTION_SINGER
from pikaraoke.lib.title_formatter import standardize_song_identity
from pikaraoke.lib.youtube_dl import YOUTUBE_ID_PATTERN, _js_runtime_args
from pikaraoke.lib.youtube_stream import (
    is_yt_stream_uri,
    make_yt_stream_uri,
    parse_yt_stream_uri,
)
from pikaraoke.lib.ytdlp_binary import ytdlp_command

MIX_SIZE = 25
_MIX_TIMEOUT_S = 40


def fetch_mix(video_id: str, proxy: str | None = None) -> list[tuple[str, str]]:
    """The (video id, title) pairs of the YouTube Mix started by `video_id`.

    The Mix is the closest public stand-in for the video YouTube would autoplay
    next. Empty when yt-dlp fails: a suggestion is never worth an error.
    """
    url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
    cmd = ytdlp_command() + [
        "--flat-playlist",
        "--playlist-end",
        str(MIX_SIZE),
        "--print",
        "%(id)s\t%(title)s",
        "--no-warnings",
    ]
    cmd += _js_runtime_args()
    if proxy:
        cmd += ["--proxy", proxy]
    cmd += ["--", url]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_MIX_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logging.warning(f"YouTube suggestions: could not read the Mix of {video_id}: {exc}")
        return []
    if proc.returncode != 0:
        logging.warning(f"YouTube suggestions: yt-dlp failed for {video_id}: {proc.stderr[:300]}")
        return []

    pairs = []
    for line in proc.stdout.splitlines():
        found_id, _, title = line.partition("\t")
        if YOUTUBE_ID_PATTERN.fullmatch(found_id):
            pairs.append((found_id, title.strip() or f"YouTube ({found_id})"))
    return pairs


class SuggestionManager:
    """Keeps one YouTube recommendation waiting at the end of the queue."""

    def __init__(
        self,
        queue_manager: QueueManager,
        preferences: PreferenceManager,
        events: EventSystem,
        get_proxy: Callable[[], str | None] = lambda: None,
        fetch: Callable[[str, str | None], list[tuple[str, str]]] = fetch_mix,
        run_async: Callable[..., Any] = spawn,
    ) -> None:
        self._queue = queue_manager
        self._preferences = preferences
        self._get_proxy = get_proxy
        self._fetch = fetch
        self._run_async = run_async
        # Re-entrant: queueing a suggestion announces a queue update that lands back here.
        self._lock = threading.RLock()
        self._busy = False
        # Unused recommendations per seed video; an empty list means the Mix ran out.
        self._mixes: dict[str, list[tuple[str, str]]] = {}
        self._seen_ids: set[str] = set()
        self._playing_id: str | None = None
        self._prefetching: set[str] = set()
        events.on("queue_update", self.ensure_suggestion)
        events.on("skip_requested", self._on_queue_cleared)
        events.on("song_ended", lambda *_: self._on_song_ended())

    def on_song_started(self, song_path: str) -> None:
        """Called when a song starts playing."""
        with self._lock:
            if is_yt_stream_uri(song_path):
                self._playing_id = parse_yt_stream_uri(song_path)[0]
                self._seen_ids.add(self._playing_id)
            else:
                self._playing_id = None
        self.ensure_suggestion()

    def on_preference_changed(self) -> None:
        """The singer switched suggestions on (queue one now) or off (take it back)."""
        if self._enabled():
            self.ensure_suggestion()
        else:
            self._queue.remove_suggested()

    def ensure_suggestion(self, *_args: Any) -> None:
        """Keep one suggestion waiting last in the queue; a waiting one is never replaced."""
        if not self._enabled():
            return
        with self._lock:
            if self._busy:
                return
            waiting = [item for item in self._queue.queue if item.get("suggested")]
            if waiting:
                if not self._queue.queue[-1].get("suggested"):
                    self._busy = True
                    try:
                        self._queue.move_to_bottom(waiting[0]["file"])
                    finally:
                        self._busy = False
                return
            seed = self._seed_id()
            if seed is None or self._mixes.get(seed) == []:
                return  # nothing to follow, or the Mix of this song has nothing left to offer
            self._busy = True
        self._run_async(self._refresh, seed)

    def _enabled(self) -> bool:
        return bool(self._preferences.get_or_default("youtube_suggestions"))

    def _seed_id(self) -> str | None:
        """The video recommendations follow: the last YouTube song queued, else the one playing."""
        for item in reversed(self._queue.queue):
            if not item.get("suggested") and is_yt_stream_uri(item["file"]):
                return parse_yt_stream_uri(item["file"])[0]
        return self._playing_id

    def _on_song_ended(self) -> None:
        with self._lock:
            self._playing_id = None

    def _on_queue_cleared(self) -> None:
        with self._lock:
            self._playing_id = None

    def _refresh(self, seed: str) -> None:
        """Queue the next recommendation for `seed`."""
        try:
            with self._lock:
                needs_mix = seed not in self._mixes
            # Outside the lock: reading the Mix takes seconds and must not stall playback.
            mix = self._fetch(seed, self._get_proxy()) if needs_mix else []
            if needs_mix:
                with self._lock:
                    self._mixes[seed] = [pair for pair in mix if pair[0] not in self._seen_ids]
            self._queue_next(seed)
        finally:
            with self._lock:
                self._busy = False
        # A song may have been queued while this ran.
        self.ensure_suggestion()

    def _prefetch(self, video_id: str) -> None:
        """Read the Mix of a suggestion ahead of time so the one after it appears instantly."""
        with self._lock:
            if video_id in self._mixes or video_id in self._prefetching:
                return
            self._prefetching.add(video_id)
        try:
            mix = self._fetch(video_id, self._get_proxy())
            with self._lock:
                self._mixes.setdefault(video_id, mix)
        finally:
            with self._lock:
                self._prefetching.discard(video_id)

    def _pick_candidate(self, seed: str) -> tuple[str, str] | None:
        """Take the next unplayed, unqueued recommendation of the Mix of `seed`."""
        with self._lock:
            if seed != self._seed_id():
                return None
            candidates = self._mixes[seed]
            # The Mix starts with the seed itself, and a song still waiting in the queue
            # has not been played yet, so neither is in the seen set.
            queued_ids = {
                parse_yt_stream_uri(item["file"])[0]
                for item in self._queue.queue
                if is_yt_stream_uri(item["file"])
            }
            while candidates:
                video_id, title = candidates.pop(0)
                if video_id == seed or video_id in queued_ids or video_id in self._seen_ids:
                    continue
                self._seen_ids.add(video_id)
                return video_id, title
        return None

    def _queue_next(self, seed: str) -> None:
        picked = self._pick_candidate(seed)
        if picked is None:
            return
        video_id, raw_title = picked
        # Same catalog clean-up the search results get, outside the lock: it is a network call.
        title = standardize_song_identity(raw_title)[0] or raw_title
        result = self._queue.enqueue(
            make_yt_stream_uri(video_id, title),
            SUGGESTION_SINGER,
            log_action=False,
            suggested=True,
        )
        if result[0]:
            logging.info(f"YouTube suggestion queued: {title}")
            self._run_async(self._prefetch, video_id)
