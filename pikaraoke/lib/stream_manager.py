"""Stream manager for handling video transcoding and playback setup."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from queue import Queue
from threading import Lock, Thread
from typing import Any

from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.ffmpeg import build_ffmpeg_cmd
from pikaraoke.lib.file_resolver import FileResolver, is_transcoding_required
from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.url_prefix import normalize_url_base_path
from pikaraoke.lib.youtube_stream import is_yt_stream_uri, normalize_max_resolution


@dataclass
class PlaybackResult:
    """Result of a playback operation.

    Attributes:
        success: Whether playback started successfully.
        stream_url: URL path for the video stream.
        stream_uid: Identifier of this playback, unique per play of a file.
        subtitle_url: URL path for subtitles (if present).
        duration: Video duration in seconds.
        error: Error message if playback failed.
    """

    success: bool
    stream_url: str | None = None
    stream_uid: str | None = None
    subtitle_url: str | None = None
    duration: int | None = None
    error: str | None = None
    resolved_title: str | None = None


def enqueue_output(out: Any, queue: Queue) -> None:
    """Read lines from a stream and put them in a queue without blocking.

    Args:
        out: File-like object to read from (e.g., subprocess stderr).
        queue: Queue to put the read lines into.
    """
    for line in iter(out.readline, b""):
        queue.put(line)
    out.close()


def feed_stdin(process: Any, data: bytes) -> None:
    """Write `data` to a process's stdin, then close it to signal end of input.

    Args:
        process: Subprocess started with a piped stdin.
        data: Bytes to write.
    """
    try:
        process.stdin.write(data)
        process.stdin.close()
    except OSError as e:
        # The song was skipped and ffmpeg killed before it read everything
        logging.debug(f"FFmpeg stdin closed early: {e}")


class StreamManager:
    """Manages video transcoding and stream preparation for playback.

    Handles FFmpeg transcoding, buffering monitoring, and stream URL setup
    for both HLS and progressive MP4 streaming formats.

    Attributes:
        preferences: PreferenceManager for configuration.
        ffmpeg_process: Currently running FFmpeg subprocess.
        ffmpeg_log: Queue for FFmpeg stderr output.
    """

    def __init__(
        self,
        preferences: PreferenceManager,
        streaming_format: str = "hls",
        base_path: str = "",
        youtubedl_proxy: str | None = None,
        additional_ytdl_args: str | None = None,
    ) -> None:
        """Initialize the stream manager.

        Args:
            preferences: PreferenceManager instance for configuration.
            streaming_format: Video streaming format ('hls' or 'mp4').
            base_path: URL path prefix when PiKaraoke is hosted under a subpath.
            youtubedl_proxy: Optional proxy URL for yt-dlp online streams.
            additional_ytdl_args: Optional additional arguments for yt-dlp online streams.
        """
        self.preferences = preferences
        self.streaming_format = streaming_format
        self.ffmpeg_process = None
        self.ffmpeg_log: Queue | None = None
        self.base_path = normalize_url_base_path(base_path)
        self.youtubedl_proxy = youtubedl_proxy
        self.additional_ytdl_args = additional_ytdl_args
        # FileResolver of the transcode currently in flight, so the start
        # watchdog can probe whether FFmpeg is still producing segments.
        self._current_fr: FileResolver | None = None
        # Background pre-buffered next song (instant transition between tracks!)
        self._prefetch_lock = Lock()
        self._prefetch_key: tuple[str, int] | None = None
        self._prefetch_fr: FileResolver | None = None
        self._prefetch_process: Any = None
        self._prefetch_log: Queue | None = None
        self._prefetch_gen: int = 0

    def _cancel_prefetch_locked(self) -> None:
        """Stop any stale background pre-buffer FFmpeg process (caller holds _prefetch_lock)."""
        proc = self._prefetch_process
        self._prefetch_process = None
        self._prefetch_fr = None
        self._prefetch_log = None
        self._prefetch_key = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def cancel_prefetch(self) -> None:
        """Cancel any active next-song pre-buffer."""
        with self._prefetch_lock:
            self._prefetch_gen += 1
            self._cancel_prefetch_locked()

    def _take_prefetch(self, file_path: str, semitones: int) -> tuple[FileResolver, Any, Queue] | None:
        """Adopt a ready/in-progress background pre-buffer if it matches `(file_path, semitones)`."""
        with self._prefetch_lock:
            if (
                self._prefetch_key == (file_path, semitones)
                and self._prefetch_fr is not None
                and self._prefetch_process is not None
            ):
                fr = self._prefetch_fr
                proc = self._prefetch_process
                log_q = self._prefetch_log
                self._prefetch_key = None
                self._prefetch_fr = None
                self._prefetch_process = None
                self._prefetch_log = None
                # Do not adopt a failed FFmpeg process
                if proc.poll() not in (None, 0):
                    return None
                return fr, proc, log_q
        return None

    def prefetch_next(self, file_path: str, semitones: int = 0) -> None:
        """Pre-resolve and pre-buffer the upcoming queued song in a background thread."""
        if not file_path:
            return
        is_remote = is_yt_stream_uri(file_path)
        if not is_remote and not os.path.isfile(file_path):
            return
        if self.streaming_format != "hls":
            return

        key = (file_path, int(semitones or 0))
        with self._prefetch_lock:
            if self._prefetch_key == key:
                return
            self._prefetch_gen += 1
            gen = self._prefetch_gen
            self._cancel_prefetch_locked()
            self._prefetch_key = key

        def _worker() -> None:
            try:
                # Give the newly started current song a brief head start before using CPU/bandwidth
                time.sleep(1.5)
                with self._prefetch_lock:
                    if gen != self._prefetch_gen:
                        return

                if is_remote:
                    max_height = normalize_max_resolution(
                        self.preferences.get_or_default("max_video_resolution")
                    )
                    fr = FileResolver(
                        file_path,
                        self.streaming_format,
                        max_height=max_height,
                        youtubedl_proxy=self.youtubedl_proxy,
                        additional_ytdl_args=self.additional_ytdl_args,
                    )
                else:
                    fr = FileResolver(file_path, self.streaming_format)

                with self._prefetch_lock:
                    if gen != self._prefetch_gen:
                        return

                normalize_audio = self.preferences.get_or_default("normalize_audio")
                complete_transcode = self.preferences.get_or_default(
                    "complete_transcode_before_play"
                )
                avsync = self.preferences.get_or_default("avsync")
                cdg_pixel_scaling = self.preferences.get_or_default("cdg_pixel_scaling")

                ffmpeg_cmd = build_ffmpeg_cmd(
                    fr,
                    key[1],
                    normalize_audio,
                    False,  # HLS
                    complete_transcode,
                    avsync,
                    cdg_pixel_scaling,
                )
                proc = ffmpeg_cmd.run_async(pipe_stderr=True, pipe_stdin=True)
                log_q: Queue = Queue()
                Thread(target=enqueue_output, args=(proc.stderr, log_q), daemon=True).start()
                if fr.cdg_stream is not None:
                    Thread(target=feed_stdin, args=(proc, fr.cdg_stream), daemon=True).start()

                with self._prefetch_lock:
                    if gen != self._prefetch_gen:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        return
                    self._prefetch_fr = fr
                    self._prefetch_process = proc
                    self._prefetch_log = log_q
                logging.info(f"Pre-buffering next song in background: {file_path} (uid={fr.stream_uid})")
            except Exception as exc:
                logging.debug(f"Next-song pre-buffer skipped for {file_path}: {exc}")
                with self._prefetch_lock:
                    if gen == self._prefetch_gen:
                        self._prefetch_key = None

        Thread(target=_worker, name="next-song-prefetch", daemon=True).start()

    def _with_base_path(self, path: str) -> str:
        """Prefix relative app paths when PiKaraoke is mounted under a subpath."""
        return f"{self.base_path}{path}" if self.base_path else path

    def play_file(self, file_path: str, semitones: int = 0) -> PlaybackResult:
        """Start playback of a media file.

        Handles file resolution, transcoding, and stream setup.

        Args:
            file_path: Path to the media file to play.
            semitones: Number of semitones to transpose (0 = no change).

        Returns:
            PlaybackResult with success status and stream information.
        """
        from flask_babel import _

        streaming_format = self.streaming_format
        normalize_audio = self.preferences.get_or_default("normalize_audio")
        avsync = self.preferences.get_or_default("avsync")
        complete_transcode_before_play = self.preferences.get_or_default(
            "complete_transcode_before_play"
        )

        is_hls = streaming_format == "hls"
        is_remote = is_yt_stream_uri(file_path)

        # Fast path: adopt already pre-buffered HLS stream for near-instant song switch!
        adopted = self._take_prefetch(file_path, int(semitones or 0)) if is_hls else None
        if adopted is not None:
            fr, proc, log_q = adopted
            logging.info(f"Instant switch: adopting pre-buffered stream for {file_path} (uid={fr.stream_uid})")
            self.kill_ffmpeg()
            self._current_fr = fr
            self.ffmpeg_process = proc
            self.ffmpeg_log = log_q
            buffer_size = int(self.preferences.get_or_default("buffer_size")) * 1000
            is_transcoding_complete, is_buffering_complete = self._wait_for_stream_ready(
                fr, True, buffer_size
            )
            if is_transcoding_complete or is_buffering_complete:
                stream_url_path = self._with_base_path(f"/stream/{fr.stream_uid}.m3u8")
                subtitle_url = (
                    self._with_base_path(f"/subtitle/{fr.stream_uid}") if fr.ass_file_path else None
                )
                return PlaybackResult(
                    success=True,
                    stream_url=stream_url_path,
                    stream_uid=str(fr.stream_uid),
                    subtitle_url=subtitle_url,
                    duration=fr.duration,
                    resolved_title=getattr(fr, "remote_title", None),
                )
            # Fall through to normal transcode if adopted stream failed
            self.kill_ffmpeg()

        requires_transcoding = (
            is_remote
            or semitones != 0
            or normalize_audio
            or is_transcoding_required(file_path)
            or avsync != 0
            or is_hls
        )

        logging.debug(f"Requires transcoding: {requires_transcoding}")

        try:
            if is_remote:
                max_height = normalize_max_resolution(
                    self.preferences.get_or_default("max_video_resolution")
                )
                fr = FileResolver(
                    file_path,
                    streaming_format,
                    max_height=max_height,
                    youtubedl_proxy=self.youtubedl_proxy,
                    additional_ytdl_args=self.additional_ytdl_args,
                )
            else:
                fr = FileResolver(file_path, streaming_format)
        except Exception as e:
            error_message = _("Error resolving file: %s") % str(e)
            logging.error(error_message)
            return PlaybackResult(success=False, error=error_message)

        # Set stream URL based on format
        if is_hls:
            stream_url_path = self._with_base_path(f"/stream/{fr.stream_uid}.m3u8")
        else:
            if complete_transcode_before_play or not requires_transcoding:
                stream_url_path = self._with_base_path(f"/stream/full/{fr.stream_uid}")
            else:
                stream_url_path = self._with_base_path(f"/stream/{fr.stream_uid}.mp4")

        if not requires_transcoding:
            is_transcoding_complete = self._copy_file(file_path, fr.output_file)
            is_buffering_complete = True
        else:
            is_transcoding_complete, is_buffering_complete = self._transcode_file(
                fr, semitones, is_hls
            )

        subtitle_url = None
        if fr.ass_file_path:
            subtitle_url = self._with_base_path(f"/subtitle/{fr.stream_uid}")
            logging.debug(f"Subtitle file found: {fr.ass_file_path}. URL: {subtitle_url}")

        # Check if the stream is ready to play
        if is_transcoding_complete or is_buffering_complete:
            logging.debug("Stream ready!")
            return PlaybackResult(
                success=True,
                stream_url=stream_url_path,
                stream_uid=str(fr.stream_uid),
                subtitle_url=subtitle_url,
                duration=fr.duration,
                resolved_title=getattr(fr, "remote_title", None),
            )
        else:
            error_message = _("Failed to prepare stream")
            logging.error(error_message)
            return PlaybackResult(success=False, error=error_message)

    def _copy_file(self, src_path: str, dest_path: str) -> bool:
        """Copy a file that doesn't need transcoding.

        Args:
            src_path: Source file path.
            dest_path: Destination file path.

        Returns:
            True if copy succeeded, False otherwise.
        """
        shutil.copy(src_path, dest_path)
        max_retries = 5
        while max_retries > 0:
            if os.path.exists(dest_path):
                return True
            max_retries -= 1
            time.sleep(1)
        logging.debug(f"Copying file failed: {dest_path}")
        return False

    def _transcode_file(self, fr: FileResolver, semitones: int, is_hls: bool) -> tuple[bool, bool]:
        """Transcode a file using FFmpeg.

        Args:
            fr: FileResolver instance with file information.
            semitones: Semitones to transpose.
            is_hls: Whether to use HLS streaming format.

        Returns:
            Tuple of (is_transcoding_complete, is_buffering_complete).
        """
        self.kill_ffmpeg()
        # The old transcode is gone; this one is now the one in flight.
        self._current_fr = fr

        normalize_audio = self.preferences.get_or_default("normalize_audio")
        complete_transcode_before_play = self.preferences.get_or_default(
            "complete_transcode_before_play"
        )
        avsync = self.preferences.get_or_default("avsync")
        cdg_pixel_scaling = self.preferences.get_or_default("cdg_pixel_scaling")
        buffer_size = int(self.preferences.get_or_default("buffer_size")) * 1000

        ffmpeg_cmd = build_ffmpeg_cmd(
            fr,
            semitones,
            normalize_audio,
            not is_hls,  # force mp4 encoding
            complete_transcode_before_play,
            avsync,
            cdg_pixel_scaling,
        )
        self.ffmpeg_process = ffmpeg_cmd.run_async(pipe_stderr=True, pipe_stdin=True)

        # FFmpeg outputs to stderr - prevent blocking reads
        self.ffmpeg_log = Queue()
        t = Thread(
            target=enqueue_output,
            args=(self.ffmpeg_process.stderr, self.ffmpeg_log),
            daemon=True,
        )
        t.start()

        if fr.cdg_stream is not None:
            Thread(
                target=feed_stdin, args=(self.ffmpeg_process, fr.cdg_stream), daemon=True
            ).start()

        return self._wait_for_stream_ready(fr, is_hls, buffer_size)

    def _wait_for_stream_ready(
        self, fr: FileResolver, is_hls: bool, buffer_size: int
    ) -> tuple[bool, bool]:
        """Poll FFmpeg until either transcoding finishes or initial buffer threshold is met."""
        transcode_max_retries = 2500  # ~2 minutes max
        is_transcoding_complete = False
        is_buffering_complete = False

        # Transcoding readiness polling loop
        while True:
            self.log_ffmpeg_output()

            # Check if FFmpeg has exited
            if self.ffmpeg_process.poll() is not None:
                exitcode = self.ffmpeg_process.poll()
                if exitcode != 0:
                    logging.error(f"FFmpeg exited with code {exitcode}")
                    break
                else:
                    is_transcoding_complete = True
                    stream_size = fr.get_current_stream_size()
                    logging.debug(f"Transcoding complete. Output size: {stream_size}")
                    break

            # Check buffering progress based on streaming format
            if is_hls:
                is_buffering_complete = self._check_hls_buffer(fr, buffer_size)
            else:
                is_buffering_complete = self._check_mp4_buffer(fr, buffer_size)

            if is_buffering_complete:
                break

            # Prevent infinite loop
            if transcode_max_retries <= 0:
                logging.error("Max retries reached trying to play song")
                break
            transcode_max_retries -= 1
            time.sleep(0.05)

        return is_transcoding_complete, is_buffering_complete

    def _check_hls_buffer(self, fr: FileResolver, buffer_size: int) -> bool:
        """Check if HLS buffer is ready for playback.

        Counts segment files directly instead of parsing the playlist.
        This works with hls_playlist_type=vod (playlist written at end)
        while still allowing early playback detection.

        Args:
            fr: FileResolver instance.
            buffer_size: Minimum buffer size in bytes.

        Returns:
            True if buffer is ready, False otherwise.
        """
        complete_transcode_before_play = self.preferences.get_or_default(
            "complete_transcode_before_play"
        )
        if complete_transcode_before_play:
            return False

        try:
            # Check if the playlist exists and has content
            if not os.path.exists(fr.output_file):
                return False
            if os.path.getsize(fr.output_file) == 0:
                return False

            # Count segment files directly (works even before playlist is written)
            stream_uid_str = str(fr.stream_uid)
            segment_files = [
                f for f in os.listdir(fr.tmp_dir) if stream_uid_str in f and f.endswith(".m4s")
            ]
            segment_count = len(segment_files)
            min_segments = 3

            if segment_count >= min_segments:
                stream_size = fr.get_current_stream_size()
                if stream_size >= buffer_size:
                    logging.debug(
                        f"Buffering complete. Stream size: {stream_size}, "
                        f"Segments: {segment_count}"
                    )
                    return True
        except FileNotFoundError:
            pass  # Temp dir doesn't exist yet
        except OSError as e:
            logging.warning(f"I/O error checking buffer: {e}")
        except Exception as e:
            logging.error(f"Unexpected error during buffering check: {e}")

        return False

    def transcode_progress(self, playback_id: str | None) -> tuple[int, int] | None:
        """How much of the active transcode has been written so far.

        Returns (segment_count, total_bytes) for the transcode in flight, so the
        start watchdog can tell a stalled FFmpeg from one that is still
        producing. Reports growth in whichever form the transcode writes: HLS
        counts its .m4s segments, progressive MP4 its single .mp4 - so both
        streaming formats show real progress. Returns None when there is no
        transcode for this playback (nothing to watch, or it has ended).
        """
        fr = self._current_fr
        if fr is None or str(fr.stream_uid) != str(playback_id):
            return None
        try:
            stream_uid_str = str(fr.stream_uid)
            if self.streaming_format == "hls":
                names = [
                    f for f in os.listdir(fr.tmp_dir) if stream_uid_str in f and f.endswith(".m4s")
                ]
                total = sum(os.path.getsize(os.path.join(fr.tmp_dir, n)) for n in names)
                return (len(names), total)
            # Progressive MP4 writes a single file, so its size is the progress.
            out = os.path.join(fr.tmp_dir, f"{stream_uid_str}.mp4")
            return (1 if os.path.exists(out) else 0, os.path.getsize(out))
        except (FileNotFoundError, OSError):
            # Temp dir not created yet, or already cleaned up.
            return (0, 0)

    def _check_mp4_buffer(self, fr: FileResolver, buffer_size: int) -> bool:
        """Check if MP4 buffer is ready for playback.

        Args:
            fr: FileResolver instance.
            buffer_size: Minimum buffer size in bytes.

        Returns:
            True if buffer is ready, False otherwise.
        """
        complete_transcode_before_play = self.preferences.get_or_default(
            "complete_transcode_before_play"
        )
        if complete_transcode_before_play:
            return False

        try:
            output_file_size = os.path.getsize(fr.output_file)
            if output_file_size > buffer_size:
                logging.debug(f"Buffering complete. File size: {output_file_size}")
                return True
        except FileNotFoundError:
            pass

        return False

    def log_ffmpeg_output(self) -> None:
        """Log any pending FFmpeg output from the queue."""
        if self.ffmpeg_log is None:
            return
        while self.ffmpeg_log.qsize() > 0:
            output = self.ffmpeg_log.get_nowait()
            logging.debug("[FFMPEG] " + output.decode("utf-8", "ignore").strip())

    def kill_ffmpeg(self) -> None:
        """Terminate the running FFmpeg process gracefully.

        Uses SIGTERM first, then SIGKILL if needed.
        Critical for Raspberry Pi to release GPU memory from h264_v4l2m2m encoder.
        """
        if self.ffmpeg_process:
            logging.debug("Terminating ffmpeg process gracefully")
            try:
                self.ffmpeg_process.terminate()
                self.ffmpeg_process.wait(timeout=5)
                logging.debug("FFmpeg process terminated gracefully")
            except subprocess.TimeoutExpired:
                logging.warning("FFmpeg did not terminate gracefully, forcing kill")
                self.ffmpeg_process.kill()
                self.ffmpeg_process.wait()
                logging.debug("FFmpeg process force killed")
            except Exception as e:
                logging.debug(f"FFmpeg termination exception: {e}")
            finally:
                self.ffmpeg_process = None
        self._current_fr = None
