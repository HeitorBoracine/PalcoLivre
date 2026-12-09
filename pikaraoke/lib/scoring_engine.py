"""Real-time vocal pitch detection & scoring engine for PalcoLivre.

Combines proven DSP and karaoke scoring techniques from:
- Frank Karaoke (IIR 200-3500 Hz bandpass filter, YIN pitch detection with
  confidence, adaptive 25th-percentile RMS baseline, PitchOracle speaker-bleed
  filtering, and pitch/contour/interval/streak modes)
- UltraStar Deluxe (octave-agnostic pitch-class comparison & .txt song sheets)
- VS Karaoke 5.0 & PWA Karaoke (Party mode blending mic + audience votes +
  reactions, plus browser/smartphone microphone fallback).

Crucially, server-side microphone capture is ANALYSIS-ONLY (never plays back
to speakers), so Bluetooth speaker setups experience ZERO voice latency.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import random
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from pikaraoke.lib.get_platform import get_data_directory

try:
    import sounddevice as sd

    _SOUNDDEVICE_OK = True
except (ImportError, OSError):
    sd = None
    _SOUNDDEVICE_OK = False

SAMPLE_RATE = 16000  # 16 kHz covers up to 8 kHz (plenty for 85-1100 Hz voice + harmonics)
FRAME_SIZE = 1024  # 64 ms frames at 16 kHz -> resolves down to ~31 Hz
HOP_SIZE = 512  # 32 ms step (~31 fps pitch analysis)

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

SCORING_MODES: dict[str, dict[str, str]] = {
    "party": {
        "name": "Modo Festa (Mic + Plateia)",
        "description": "Combina afinação do microfone (70%) + votos da plateia (30%) + bônus de reações.",
    },
    "pitch": {
        "name": "Afinação Precisa",
        "description": "Avalia precisão tonal nota por nota (com gabarito da música quando disponível).",
    },
    "contour": {
        "name": "Contorno Melódico",
        "description": "Avalia o desenho da melodia (subidas e descidas), ótimo para músicas novas.",
    },
    "interval": {
        "name": "Intervalos Musicais",
        "description": "Avalia a musicalidade das transições entre notas consecutivas.",
    },
    "streak": {
        "name": "Combo / Sequência",
        "description": "Afinação precisa com multiplicador de combo por notas certas em sequência.",
    },
}

VIRTUAL_INPUT_NAMES = {
    "Microsoft Sound Mapper - Input",
    "Primary Sound Capture Driver",
    "Mapeador de som da Microsoft - Input",
    "Driver de captura de som primário",
}


def hz_to_midi(hz: float) -> float:
    """Convert frequency in Hz to continuous MIDI note number (A4=440Hz -> 69)."""
    if hz <= 0.0:
        return 0.0
    return 69.0 + 12.0 * math.log2(hz / 440.0)


def midi_to_hz(midi: float) -> float:
    """Convert MIDI note number to frequency in Hz."""
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def midi_to_note_name(midi: float) -> str:
    """Return human-readable note name like 'A4' or 'C#3'."""
    if midi <= 0.0:
        return "--"
    nn = int(round(midi))
    return f"{NOTE_NAMES[nn % 12]}{nn // 12 - 1}"


def score_to_grade(score: int) -> str:
    if score >= 95:
        return "S+"
    if score >= 88:
        return "S"
    if score >= 80:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


# ======================================================================
# 1. DSP: Butterworth IIR Bandpass Filter (200 - 3500 Hz)
# ======================================================================


class _Biquad:
    """Second-order IIR Butterworth filter section."""

    def __init__(self, b0: float, b1: float, b2: float, a1: float, a2: float) -> None:
        self.b0 = b0
        self.b1 = b1
        self.b2 = b2
        self.a1 = a1
        self.a2 = a2
        self._x1 = 0.0
        self._x2 = 0.0
        self._y1 = 0.0
        self._y2 = 0.0

    @classmethod
    def high_pass(cls, cutoff: float, sample_rate: float) -> "_Biquad":
        w0 = 2.0 * math.pi * cutoff / sample_rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * 0.70710678)
        a0 = 1.0 + alpha
        return cls(
            (1.0 + cos_w0) / 2.0 / a0,
            -(1.0 + cos_w0) / a0,
            (1.0 + cos_w0) / 2.0 / a0,
            -2.0 * cos_w0 / a0,
            (1.0 - alpha) / a0,
        )

    @classmethod
    def low_pass(cls, cutoff: float, sample_rate: float) -> "_Biquad":
        w0 = 2.0 * math.pi * cutoff / sample_rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * 0.70710678)
        a0 = 1.0 + alpha
        return cls(
            (1.0 - cos_w0) / 2.0 / a0,
            (1.0 - cos_w0) / a0,
            (1.0 - cos_w0) / 2.0 / a0,
            -2.0 * cos_w0 / a0,
            (1.0 - alpha) / a0,
        )

    def process(self, samples: np.ndarray) -> np.ndarray:
        out = np.empty_like(samples, dtype=np.float64)
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        x1, x2, y1, y2 = self._x1, self._x2, self._y1, self._y2
        for i, x in enumerate(samples):
            y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2 = x1
            x1 = float(x)
            y2 = y1
            y1 = y
            out[i] = y
        self._x1, self._x2, self._y1, self._y2 = x1, x2, y1, y2
        return out

    def reset(self) -> None:
        self._x1 = self._x2 = self._y1 = self._y2 = 0.0


class BandpassFilter:
    """Cascaded 200-3500 Hz bandpass filter isolating vocal fundamentals & harmonics."""

    def __init__(
        self,
        sample_rate: float = SAMPLE_RATE,
        low_cutoff: float = 200.0,
        high_cutoff: float = 3500.0,
    ) -> None:
        self._hp = _Biquad.high_pass(low_cutoff, sample_rate)
        self._lp = _Biquad.low_pass(high_cutoff, sample_rate)

    def process(self, samples: np.ndarray) -> np.ndarray:
        return self._lp.process(self._hp.process(samples))

    def reset(self) -> None:
        self._hp.reset()
        self._lp.reset()


def bandpass_whole_song(
    samples: np.ndarray,
    sample_rate: float = SAMPLE_RATE,
    low_cutoff: float = 200.0,
    high_cutoff: float = 3500.0,
) -> np.ndarray:
    """Vocal-band filter for a whole decoded song in one FFT pass.

    BandpassFilter recurses sample by sample in Python, which is right for the live
    mic blocks but takes ~10 s on a 4-minute song, long enough to stall the server.
    Offline there is no latency to respect, so the spectrum is masked directly.
    """
    spectrum = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(len(samples), d=1.0 / sample_rate)
    spectrum[(freqs < low_cutoff) | (freqs > high_cutoff)] = 0.0
    return np.fft.irfft(spectrum, n=len(samples))


# ======================================================================
# 2. DSP: FFT-Accelerated YIN Pitch Detector (de Cheveigné & Kawahara 2002)
# ======================================================================


@dataclass(frozen=True)
class PitchResult:
    pitch_hz: float
    confidence: float

    @staticmethod
    def none() -> "PitchResult":
        return PitchResult(0.0, 0.0)


class YinPitchDetector:
    """Fast NumPy FFT-accelerated YIN pitch detector with confidence estimation."""

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        threshold: float = 0.65,
        min_hz: float = 65.0,
        max_hz: float = 1100.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.min_tau = max(2, int(sample_rate / max_hz))
        self.max_tau_limit = int(sample_rate / min_hz)

    def detect(self, samples: np.ndarray) -> PitchResult:
        """Detect fundamental frequency (Hz) and confidence [0..1] from a mono frame."""
        n = len(samples)
        if n < 32:
            return PitchResult.none()

        x = np.asarray(samples, dtype=np.float64)
        # Remove DC offset
        x = x - np.mean(x)
        if float(np.dot(x, x)) < 1e-12:
            return PitchResult.none()

        w = n // 2
        max_tau = min(w, self.max_tau_limit)
        if max_tau <= self.min_tau + 2:
            return PitchResult.none()

        # FFT-accelerated difference function:
        # d(tau) = E(0..w-1) + E(tau..tau+w-1) - 2 * corr(tau)
        fft_len = 1 << (n - 1).bit_length()
        if fft_len < n + w:
            fft_len *= 2

        x_head = x[:w]
        f_head = np.fft.rfft(x_head, n=fft_len)
        f_full = np.fft.rfft(x, n=fft_len)
        # Cross-correlation sum_{j=0}^{w-1} x[j] * x[j + tau]
        corr = np.fft.irfft(np.conj(f_head) * f_full, n=fft_len)[:max_tau]

        sq = x * x
        csum = np.concatenate(([0.0], np.cumsum(sq)))
        e0 = csum[w]
        e_shifted = csum[w : w + max_tau] - csum[:max_tau]
        diff = np.maximum(0.0, e0 + e_shifted - 2.0 * corr)

        # Cumulative mean normalized difference function (CMNDF)
        cmndf = np.ones(max_tau, dtype=np.float64)
        taus = np.arange(1, max_tau, dtype=np.float64)
        running = np.cumsum(diff[1:max_tau])
        valid = running > 1e-12
        cmndf[1:max_tau] = np.where(valid, diff[1:max_tau] * taus / np.where(valid, running, 1.0), 1.0)

        # Absolute threshold search with local minimum refinement
        tau_est = -1
        for tau in range(self.min_tau, max_tau - 1):
            if cmndf[tau] < self.threshold:
                while tau + 1 < max_tau and cmndf[tau + 1] < cmndf[tau]:
                    tau += 1
                tau_est = tau
                break

        if tau_est < 0:
            return PitchResult.none()

        cmndf_min = float(cmndf[tau_est])

        # Parabolic interpolation around tau_est for sub-sample precision
        if 0 < tau_est < max_tau - 1:
            s0 = float(cmndf[tau_est - 1])
            s1 = float(cmndf[tau_est])
            s2 = float(cmndf[tau_est + 1])
            denom = 2.0 * s1 - s2 - s0
            better_tau = tau_est + (s2 - s0) / (2.0 * denom) if abs(denom) > 1e-10 else float(tau_est)
        else:
            better_tau = float(tau_est)

        if better_tau <= 0.0:
            return PitchResult.none()

        pitch_hz = self.sample_rate / better_tau
        confidence = max(0.0, min(1.0, 1.0 - (cmndf_min / self.threshold)))
        return PitchResult(pitch_hz=pitch_hz, confidence=confidence)


# ======================================================================
# 3. Pitch Oracle (UltraStar .txt + Cached FFmpeg Reference Extraction)
# ======================================================================


def parse_ultrastar_txt(txt_path: str) -> tuple[list[int], list[float]]:
    """Parse an UltraStar Deluxe .txt note file into (timestamps_ms, pitch_hz)."""
    bpm = 120.0
    gap_ms = 0.0
    notes: list[tuple[int, int, float]] = []  # (start_ms, end_ms, hz)

    try:
        with open(txt_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except OSError:
        return [], []

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("#BPM:"):
            try:
                bpm = float(line.split(":", 1)[1].replace(",", ".").strip())
            except ValueError:
                pass
        elif upper.startswith("#GAP:"):
            try:
                gap_ms = float(line.split(":", 1)[1].replace(",", ".").strip())
            except ValueError:
                pass
        elif line[0] in (":", "*", "G") and len(line) > 2:
            # Format: <type> <start_beat> <length_beats> <pitch> <lyric>
            parts = line.split(None, 4)
            if len(parts) >= 4:
                try:
                    start_beat = int(parts[1])
                    length_beats = int(parts[2])
                    raw_pitch = int(parts[3])
                    # UltraStar pitch 0 = C4 (MIDI 60)
                    midi = 60 + raw_pitch
                    beat_ms = 60000.0 / (bpm * 4.0) if bpm > 0 else 125.0
                    start_ms = int(round(gap_ms + start_beat * beat_ms))
                    end_ms = int(round(gap_ms + (start_beat + max(1, length_beats)) * beat_ms))
                    notes.append((start_ms, end_ms, midi_to_hz(midi)))
                except ValueError:
                    continue

    if not notes:
        return [], []

    # Sample note intervals at 50 ms resolution for uniform O(log N) lookup
    timestamps: list[int] = []
    pitches: list[float] = []
    notes.sort(key=lambda item: item[0])
    for start_ms, end_ms, hz in notes:
        t = start_ms
        while t <= end_ms:
            timestamps.append(t)
            pitches.append(hz)
            t += 50
    return timestamps, pitches


class PitchOracle:
    """Reference pitch timeline for the currently playing song.

    Supports:
    1. UltraStar .txt files located next to the local song file (exact melody).
    2. Background FFmpeg + YIN extraction from the playing audio file, cached
       to disk so repeat plays load instantly (used for pitch comparison and
       speaker-bleed rejection).
    """

    def __init__(self, cache_dir: str | None = None) -> None:
        self._cache_dir = cache_dir or os.path.join(get_data_directory(), "pitch_cache")
        os.makedirs(self._cache_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._timestamps: list[int] = []
        self._pitches: list[float] = []
        self._source_type: str = "none"  # "none" | "ultrastar" | "audio"
        self._ready: bool = False
        self._loading: bool = False
        self._active_key: str | None = None
        self._cancel_event = threading.Event()

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def source_type(self) -> str:
        with self._lock:
            return self._source_type

    def reset(self) -> None:
        self._cancel_event.set()
        with self._lock:
            self._timestamps = []
            self._pitches = []
            self._source_type = "none"
            self._ready = False
            self._loading = False
            self._active_key = None

    def load_for_file_async(self, file_path: str) -> None:
        """Start loading or building reference pitch timeline in background."""
        if not file_path or not os.path.isfile(file_path):
            self.reset()
            return

        self._cancel_event.set()
        cancel = threading.Event()
        self._cancel_event = cancel

        with self._lock:
            self._timestamps = []
            self._pitches = []
            self._source_type = "none"
            self._ready = False
            self._loading = True
            self._active_key = file_path

        thread = threading.Thread(
            target=self._build_worker, args=(file_path, cancel), daemon=True
        )
        thread.start()

    def _cache_path(self, file_path: str) -> str:
        stat = os.stat(file_path)
        sig = f"{os.path.basename(file_path)}:{stat.st_size}:{int(stat.st_mtime)}"
        digest = hashlib.sha1(sig.encode("utf-8", errors="ignore")).hexdigest()[:16]
        return os.path.join(self._cache_dir, f"{digest}.json")

    def _build_worker(self, file_path: str, cancel: threading.Event) -> None:
        try:
            # 1. Check for sibling UltraStar .txt file first (highest accuracy!)
            base, _ext = os.path.splitext(file_path)
            for candidate in (f"{base}.txt", os.path.join(os.path.dirname(file_path), "notes.txt")):
                if os.path.isfile(candidate):
                    ts, ps = parse_ultrastar_txt(candidate)
                    if ts and not cancel.is_set():
                        with self._lock:
                            self._timestamps = ts
                            self._pitches = ps
                            self._source_type = "ultrastar"
                            self._ready = True
                            self._loading = False
                        logging.info(f"PitchOracle: loaded UltraStar notes ({len(ts)} pts) from {candidate}")
                        return

            # 2. Check disk cache
            cpath = self._cache_path(file_path)
            if os.path.isfile(cpath):
                with open(cpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not cancel.is_set() and data.get("t"):
                    with self._lock:
                        self._timestamps = data["t"]
                        self._pitches = data["p"]
                        self._source_type = "audio"
                        self._ready = True
                        self._loading = False
                    logging.info(f"PitchOracle: loaded cached pitch ({len(self._timestamps)} pts)")
                    return

            # 3. Extract mono 16kHz PCM via FFmpeg and analyze with fast YIN
            cmd = [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                file_path,
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "-f",
                "s16le",
                "-",
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            raw_bytes = proc.stdout.read() if proc.stdout else b""
            proc.wait(timeout=30)

            if cancel.is_set() or len(raw_bytes) < FRAME_SIZE * 2:
                with self._lock:
                    self._loading = False
                return

            pcm = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float64) / 32768.0
            detector = YinPitchDetector(sample_rate=SAMPLE_RATE, threshold=0.20)
            filtered = bandpass_whole_song(pcm)

            ts_list: list[int] = []
            p_list: list[float] = []
            # Step every 1024 samples (~64ms) for quick extraction on CPU (<1.5s per song!)
            step = FRAME_SIZE
            for i in range(0, len(filtered) - FRAME_SIZE, step):
                if cancel.is_set():
                    return
                res = detector.detect(filtered[i : i + FRAME_SIZE])
                if (i // step) % 32 == 0:
                    # Cooperative server: yield so playback commands are not held up.
                    time.sleep(0)
                ms = int(round(i * 1000.0 / SAMPLE_RATE))
                hz = round(res.pitch_hz, 1) if (res.pitch_hz >= 65.0 and res.confidence >= 0.25) else 0.0
                ts_list.append(ms)
                p_list.append(hz)

            if cancel.is_set() or not ts_list:
                return

            try:
                with open(cpath, "w", encoding="utf-8") as f:
                    json.dump({"t": ts_list, "p": p_list}, f)
            except OSError:
                pass

            with self._lock:
                self._timestamps = ts_list
                self._pitches = p_list
                self._source_type = "audio"
                self._ready = True
                self._loading = False
            logging.info(f"PitchOracle: built audio reference ({len(ts_list)} pts)")
        except Exception as exc:
            logging.debug(f"PitchOracle build skipped: {exc}")
            with self._lock:
                self._loading = False

    def get_pitch_at(self, seconds: float) -> float:
        with self._lock:
            if not self._ready or not self._timestamps:
                return 0.0
            ms = int(round(seconds * 1000.0))
            idx = bisect.bisect_left(self._timestamps, ms)
            if idx >= len(self._timestamps):
                idx = len(self._timestamps) - 1
            elif idx > 0 and abs(ms - self._timestamps[idx - 1]) < abs(self._timestamps[idx] - ms):
                idx -= 1
            # For UltraStar note gaps, ignore if nearest sample is >250ms away
            if abs(ms - self._timestamps[idx]) > 250:
                return 0.0
            return self._pitches[idx]

    def is_exact_vocal_reference(self) -> bool:
        with self._lock:
            return self._ready and self._source_type == "ultrastar"

    def speaker_bleed_confidence(self, mic_hz: float, seconds: float) -> float:
        """Estimate probability [0..1] that mic_hz is the singer rather than speaker bleed.

        Only applies to backing-track ('audio') references; UltraStar references
        represent the target vocal melody itself so matching them is desired!
        """
        with self._lock:
            if not self._ready or self._source_type != "audio":
                return 1.0
        ref_hz = self.get_pitch_at(seconds)
        if ref_hz <= 0.0:
            return 1.0
        mic_class = hz_to_midi(mic_hz) % 12.0
        ref_class = hz_to_midi(ref_hz) % 12.0
        dist = abs(mic_class - ref_class)
        if dist > 6.0:
            dist = 12.0 - dist
        # Note: if singer is harmonizing or singing in key with backing track,
        # keep a generous floor (0.65) so we never zero-out an in-key singer!
        return max(0.65, min(1.0, dist / 2.0 + 0.5))


# ======================================================================
# 4. Live Scoring Engine (Server Mic + Browser/Phone Mic + 5 Modes)
# ======================================================================


class LiveScoringEngine:
    """Real-time microphone vocal scoring engine with multi-source input."""

    def __init__(self, emit_fn: Callable[[str, Any], None] | None = None) -> None:
        self._emit_fn = emit_fn
        self._lock = threading.Lock()

        # Configuration
        self.mode: str = "party"  # party | pitch | contour | interval | streak
        self.enabled: bool = True
        self.server_mic_enabled: bool = False
        self.selected_device_id: int | None = None
        self.noise_gate_threshold: float = 0.012
        self.pitch_tolerance: float = 2.0  # semitones (forgiving party default)

        # DSP helpers
        self._bandpass = BandpassFilter(sample_rate=SAMPLE_RATE)
        self._detector = YinPitchDetector(sample_rate=SAMPLE_RATE, threshold=0.68)
        self.oracle = PitchOracle()

        # Server-side sounddevice stream (ANALYSIS ONLY - zero playback latency!)
        self._stream = None
        self._pcm_buffer = np.zeros(0, dtype=np.float64)

        # Active song state
        self._song_active: bool = False
        self._playback_id: str | None = None
        self._pitch_shift: int = 0
        self._video_time_s: float = 0.0
        self._song_started_at: float = 0.0
        self._active_source: str = "none"  # "server_mic" | "browser_mic" | "none"

        # Adaptive baseline + scoring accumulators
        self._rms_history: deque[float] = deque(maxlen=120)
        self._baseline_rms: float = 0.0
        self._recent_pitches: deque[float] = deque(maxlen=16)
        self._singer_contour: deque[float] = deque(maxlen=20)
        self._ref_contour: deque[float] = deque(maxlen=20)
        self._prev_singer_midi: float = 0.0
        self._prev_singer_hz: float = 0.0
        self._prev_ref_midi: float = 0.0
        self._prev_ref_hz: float = 0.0

        self._ema_score: float = 0.0
        self._ema_init: bool = False
        self._total_voiced_frames: int = 0
        self._score_sum: float = 0.0
        self._streak_count: int = 0
        self._max_streak: int = 0
        self._silent_frames: int = 0
        self._frame_counter: int = 0

        # Per-singer live cards for the TV (one per phone with its mic on).
        self._singers: dict[str, dict[str, Any]] = {}
        self._singers_lock = threading.Lock()
        self._singers_emit_at: float = 0.0

        # Latest telemetry snapshot
        self._last_emit_at: float = 0.0
        self._last_telemetry: dict[str, Any] = {
            "live_score": 0,
            "overall_score": 0,
            "note_name": "--",
            "pitch_hz": 0.0,
            "confidence": 0.0,
            "rms": 0.0,
            "streak": 0,
            "is_singing": False,
            "has_reference": False,
            "mode": self.mode,
            "active_source": "none",
        }

    def _emit(self, event: str, payload: Any) -> None:
        if self._emit_fn is not None:
            try:
                self._emit_fn(event, payload)
            except Exception as exc:
                logging.debug(f"ScoringEngine emit error: {exc}")

    # ------------------------------------------------------------------
    # Microphone enumeration & analysis-only capture
    # ------------------------------------------------------------------

    @staticmethod
    def list_input_devices() -> list[dict[str, Any]]:
        """Enumerate available microphone input devices on the host PC."""
        if not _SOUNDDEVICE_OK or sd is None:
            return []
        try:
            devices = sd.query_devices()
        except Exception as exc:
            logging.warning(f"Could not query audio input devices: {exc}")
            return []

        preferred_hostapi = None
        try:
            default_in = sd.query_devices(kind="input")
            preferred_hostapi = default_in.get("hostapi")
        except Exception:
            pass

        result = []
        for idx, dev in enumerate(devices):
            if dev.get("max_input_channels", 0) <= 0:
                continue
            name = dev.get("name", f"Mic {idx}")
            if name in VIRTUAL_INPUT_NAMES:
                continue
            if preferred_hostapi is not None and dev.get("hostapi") != preferred_hostapi:
                continue
            result.append(
                {
                    "deviceId": idx,
                    "label": name,
                    "channels": int(dev.get("max_input_channels", 1)),
                    "defaultSampleRate": int(dev.get("default_samplerate", SAMPLE_RATE)),
                }
            )
        return result

    def configure(
        self,
        *,
        mode: str | None = None,
        enabled: bool | None = None,
        server_mic_enabled: bool | None = None,
        device_id: int | None = None,
        noise_gate: float | None = None,
        pitch_tolerance: float | None = None,
    ) -> dict[str, Any]:
        restart_stream = False
        with self._lock:
            if mode is not None and mode in SCORING_MODES:
                self.mode = mode
            if enabled is not None:
                self.enabled = bool(enabled)
            if noise_gate is not None:
                self.noise_gate_threshold = max(0.002, min(0.2, float(noise_gate)))
            if pitch_tolerance is not None:
                self.pitch_tolerance = max(0.8, min(4.0, float(pitch_tolerance)))
            if device_id is not None and device_id != self.selected_device_id:
                self.selected_device_id = int(device_id)
                restart_stream = True
            if server_mic_enabled is not None and bool(server_mic_enabled) != self.server_mic_enabled:
                self.server_mic_enabled = bool(server_mic_enabled)
                restart_stream = True

        if restart_stream:
            self.stop_server_mic()
            if self.server_mic_enabled and self.enabled:
                self.start_server_mic()

        status = self.get_status()
        self._emit("scoring_status", status)
        return status

    def start_server_mic(self) -> bool:
        """Start analysis-only microphone stream (never writes to speakers)."""
        if not _SOUNDDEVICE_OK or sd is None:
            logging.warning("sounddevice unavailable; server mic scoring disabled")
            return False

        self.stop_server_mic()
        try:
            dev_idx = self.selected_device_id
            # Fall back to default input if none chosen
            if dev_idx is None:
                default_in = sd.default.device[0]
                if default_in is not None and default_in >= 0:
                    dev_idx = int(default_in)

            # Query native sample rate if 16kHz is rejected by a USB card
            dev_info = sd.query_devices(dev_idx, kind="input") if dev_idx is not None else sd.query_devices(kind="input")
            stream_sr = SAMPLE_RATE
            try:
                sd.check_input_settings(device=dev_idx, channels=1, samplerate=SAMPLE_RATE)
            except Exception:
                stream_sr = int(dev_info.get("default_samplerate", 44100))

            self._bandpass = BandpassFilter(sample_rate=stream_sr)
            self._detector = YinPitchDetector(sample_rate=stream_sr, threshold=0.68)
            frame_len = max(FRAME_SIZE, int(round(stream_sr * 0.064)))
            hop_len = frame_len // 2
            self._pcm_buffer = np.zeros(0, dtype=np.float64)

            def _audio_callback(indata, frames, _time_info, status):
                if status:
                    pass
                mono = indata[:, 0].astype(np.float64)
                self._pcm_buffer = np.concatenate((self._pcm_buffer, mono))
                while len(self._pcm_buffer) >= frame_len:
                    chunk = self._pcm_buffer[:frame_len]
                    self._pcm_buffer = self._pcm_buffer[hop_len:]
                    self.process_audio_frame(chunk, source="server_mic")

            self._stream = sd.InputStream(
                device=dev_idx,
                channels=1,
                samplerate=stream_sr,
                blocksize=hop_len,
                dtype="float32",
                callback=_audio_callback,
            )
            self._stream.start()
            self.server_mic_enabled = True
            self.selected_device_id = dev_idx
            logging.info(f"LiveScoringEngine: analysis-only mic started (device={dev_idx}, sr={stream_sr}Hz)")
            return True
        except Exception as exc:
            logging.error(f"LiveScoringEngine: failed to start server mic: {exc}")
            self._stream = None
            return False

    def stop_server_mic(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def calibrate_noise_floor(self) -> float:
        """Set noise gate from current ambient RMS history."""
        with self._lock:
            if len(self._rms_history) >= 5:
                ambient = float(np.percentile(list(self._rms_history), 75))
                self.noise_gate_threshold = max(0.005, min(0.15, ambient * 1.35))
            return self.noise_gate_threshold

    # ------------------------------------------------------------------
    # Song lifecycle
    # ------------------------------------------------------------------

    def start_song(
        self,
        playback_id: str | None,
        file_path: str | None = None,
        semitones: int = 0,
    ) -> None:
        with self._lock:
            self._song_active = True
            self._playback_id = playback_id
            self._pitch_shift = int(semitones or 0)
            self._video_time_s = 0.0
            self._song_started_at = time.monotonic()
            self._active_source = "server_mic" if self._stream is not None else "none"
            self._rms_history.clear()
            self._baseline_rms = 0.0
            self._recent_pitches.clear()
            self._singer_contour.clear()
            self._ref_contour.clear()
            self._prev_singer_midi = 0.0
            self._prev_singer_hz = 0.0
            self._prev_ref_midi = 0.0
            self._prev_ref_hz = 0.0
            self._ema_score = 0.0
            self._ema_init = False
            self._total_voiced_frames = 0
            self._score_sum = 0.0
            self._streak_count = 0
            self._max_streak = 0
            self._silent_frames = 0
            self._frame_counter = 0
            self._bandpass.reset()

        with self._singers_lock:
            self._singers.clear()
        self._emit("scoring_singers", [])

        if file_path:
            self.oracle.load_for_file_async(file_path)
        else:
            self.oracle.reset()

    def update_position(self, seconds: float) -> None:
        with self._lock:
            self._video_time_s = max(0.0, float(seconds))

    def stop_song(self) -> None:
        with self._lock:
            self._song_active = False
        self._emit("scoring_singers", [])

    # ------------------------------------------------------------------
    # Per-singer live cards (several phones singing at once)
    # ------------------------------------------------------------------

    SINGER_STALE_S = 4.0

    def track_singer(
        self,
        singer_id: str,
        name: str,
        *,
        pitch_hz: float,
        confidence: float,
        rms: float,
    ) -> None:
        """Keep a light, independent live score for one phone and emit the cards.

        This only feeds the TV's live cards; the song's final score still comes
        from the main analysis in ingest_pitch_sample().
        """
        now = time.monotonic()
        singing = (
            rms >= self.noise_gate_threshold and pitch_hz >= 65.0 and confidence >= 0.30
        )
        with self._singers_lock:
            st = self._singers.get(singer_id)
            if st is None:
                st = {
                    "id": singer_id,
                    "joined": now,
                    "ema": 0.0,
                    "ema_init": False,
                    "sum": 0.0,
                    "frames": 0,
                    "streak": 0,
                    "silent": 0,
                    "note": "--",
                }
                self._singers[singer_id] = st
            st["name"] = (name or "").strip()[:24] or "Cantor"
            st["seen"] = now
            st["singing"] = singing
            if singing:
                st["silent"] = 0
                midi = hz_to_midi(pitch_hz) - self._pitch_shift
                st["note"] = midi_to_note_name(midi)
                ref_hz = self.oracle.get_pitch_at(self._video_time_s) if self._song_active else 0.0
                if self.oracle.is_exact_vocal_reference() and ref_hz >= 65.0:
                    dist = abs((midi % 12.0) - (hz_to_midi(ref_hz) % 12.0))
                    if dist > 6.0:
                        dist = 12.0 - dist
                    frame = max(0.0, min(1.0, 1.0 - dist / self.pitch_tolerance))
                else:
                    conf_score = max(0.0, min(1.0, (confidence - 0.30) / 0.60))
                    dev = abs(midi - round(midi)) * 100.0
                    clean = max(0.0, min(1.0, 1.0 - dev / (self.pitch_tolerance * 100.0 / 3.0)))
                    frame = conf_score * 0.40 + clean * conf_score * 0.30 + 0.18
                frame = max(0.0, min(1.0, frame))
                st["ema"] = frame if not st["ema_init"] else 0.15 * frame + 0.85 * st["ema"]
                st["ema_init"] = True
                st["sum"] += frame
                st["frames"] += 1
                st["streak"] = st["streak"] + 1 if frame >= 0.60 else 0
            else:
                st["silent"] += 1
                if st["silent"] > 15:
                    st["streak"] = 0
                    st["note"] = "--"
            st["max_streak"] = max(st.get("max_streak", 0), st["streak"])

            if now - self._singers_emit_at < 0.14:
                return
            self._singers_emit_at = now
            cards = self._singers_cards_locked(now)
        self._emit("scoring_singers", cards)

    def _singers_cards_locked(self, now: float) -> list[dict[str, Any]]:
        # Singers who went quiet leave the cards but stay in the song's record,
        # so their final score is still there when the song ends.
        ordered = sorted(
            (v for v in self._singers.values() if now - v["seen"] <= self.SINGER_STALE_S),
            key=lambda v: v["joined"],
        )
        return [
            {
                "id": v["id"],
                "name": v["name"],
                "note": v["note"],
                "score": int(round((v["sum"] / v["frames"]) * 100)) if v["frames"] else 0,
                "live": int(round(v["ema"] * 100)) if v["ema_init"] else 0,
                "streak": v["streak"],
                "singing": v["singing"],
            }
            for v in ordered
        ]

    def finalize_singers(self, audience_for, bonus_for) -> list[dict[str, Any]]:
        """Final score for each phone that really sang this song (about 0.5s or more).

        `audience_for(id)` gives (audience_score|None, votes) and `bonus_for(id)`
        gives (reaction_bonus, reactions): both already blend what was aimed at
        everyone with what was aimed at that singer.
        """
        with self._singers_lock:
            sang = [dict(v) for v in self._singers.values() if v["frames"] >= 12]
        out = []
        for v in sang:
            avg = v["sum"] / v["frames"]
            curved = math.pow(max(0.0, min(1.0, avg)), 0.72) * 100.0
            mic = int(max(15, min(100, round(curved))))
            audience, votes = audience_for(v["id"])
            bonus, reactions = bonus_for(v["id"])
            if self.mode == "party":
                if audience is not None:
                    base = round(mic * 0.70 + audience * 0.30)
                else:
                    base = mic
                total = max(10, min(100, base + bonus))
            else:
                total = mic
            out.append(
                {
                    "id": v["id"],
                    "name": v["name"],
                    "total_score": int(total),
                    "mic_score": mic,
                    "audience_score": audience,
                    "reaction_bonus": int(bonus),
                    "votes_count": int(votes),
                    "reactions_count": int(reactions),
                    "max_streak": int(v.get("max_streak", 0)),
                    "grade": score_to_grade(int(total)),
                }
            )
        out.sort(key=lambda r: r["total_score"], reverse=True)
        return out

    def flush_singers(self) -> None:
        """Re-emit the cards so a singer who stopped disappears from the TV."""
        now = time.monotonic()
        with self._singers_lock:
            had = bool(self._singers)
            cards = self._singers_cards_locked(now)
        if had:
            self._emit("scoring_singers", cards)

    # ------------------------------------------------------------------
    # Frame processing (Server Mic PCM or Browser/Phone Pitch Telemetry)
    # ------------------------------------------------------------------

    def process_audio_frame(self, samples: np.ndarray, source: str = "server_mic") -> dict[str, Any]:
        """Process a raw mono PCM audio frame through Bandpass + YIN + Scoring."""
        rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) > 0 else 0.0
        filtered = self._bandpass.process(samples)
        pitch_res = self._detector.detect(filtered)
        return self.ingest_pitch_sample(
            pitch_hz=pitch_res.pitch_hz,
            confidence=pitch_res.confidence,
            rms=rms,
            source=source,
        )

    def ingest_pitch_sample(
        self,
        *,
        pitch_hz: float,
        confidence: float,
        rms: float,
        source: str = "browser_mic",
    ) -> dict[str, Any]:
        """Score a detected pitch frame (from server mic or remote phone/browser mic)."""
        now = time.monotonic()
        emit_payload = None

        with self._lock:
            if not self.enabled:
                return self._last_telemetry

            self._frame_counter += 1
            self._active_source = source
            self._rms_history.append(rms)

            if len(self._rms_history) >= 20 and self._frame_counter % 20 == 0:
                self._baseline_rms = float(np.percentile(list(self._rms_history), 25))

            # Brief 2.5s warmup after song start to ignore intro clicks
            in_warmup = self._song_active and (now - self._song_started_at) < 2.5
            is_above_gate = rms >= self.noise_gate_threshold
            is_voice = (
                rms > self._baseline_rms * 1.4
                if self._baseline_rms > 0.002
                else is_above_gate
            )

            note_name = "--"
            is_singing = False

            if not in_warmup and is_above_gate and is_voice and pitch_hz >= 65.0 and confidence >= 0.30:
                is_singing = True
                self._silent_frames = 0
                singer_midi = hz_to_midi(pitch_hz) - self._pitch_shift
                note_name = midi_to_note_name(singer_midi)

                self._recent_pitches.append(singer_midi)

                # Reference lookup (UltraStar exact vocal or audio backing oracle)
                ref_hz = self.oracle.get_pitch_at(self._video_time_s) if self._song_active else 0.0
                use_exact_ref = self.oracle.is_exact_vocal_reference() and ref_hz >= 65.0
                bleed_conf = (
                    self.oracle.speaker_bleed_confidence(pitch_hz, self._video_time_s)
                    if self._song_active
                    else 1.0
                )

                if use_exact_ref:
                    primary = self._score_with_reference(singer_midi, hz_to_midi(ref_hz))
                else:
                    primary = self._score_voice_only(singer_midi, confidence)

                frame_score = max(0.0, min(1.0, primary * bleed_conf))

                if self.mode == "streak":
                    if frame_score >= 0.45:
                        self._streak_count += 1
                        self._max_streak = max(self._max_streak, self._streak_count)
                        frame_score = min(1.0, frame_score + min(self._streak_count, 30) / 75.0)
                    else:
                        self._streak_count = 0
                elif frame_score >= 0.60:
                    self._streak_count += 1
                    self._max_streak = max(self._max_streak, self._streak_count)
                else:
                    self._streak_count = 0

                if self._song_active:
                    if not self._ema_init:
                        self._ema_score = frame_score
                        self._ema_init = True
                    else:
                        self._ema_score = 0.15 * frame_score + 0.85 * self._ema_score
                    self._total_voiced_frames += 1
                    self._score_sum += frame_score

                self._prev_singer_midi = singer_midi
                self._prev_singer_hz = pitch_hz
                if ref_hz >= 65.0:
                    self._prev_ref_hz = ref_hz
                    self._prev_ref_midi = hz_to_midi(ref_hz)
            else:
                self._silent_frames += 1
                if self._silent_frames > 15:
                    self._prev_singer_midi = 0.0
                    self._prev_singer_hz = 0.0
                    self._recent_pitches.clear()
                    self._singer_contour.clear()
                    self._streak_count = 0

            live_score = int(round(self._ema_score * 100)) if self._ema_init else 0
            overall_score = (
                int(round((self._score_sum / self._total_voiced_frames) * 100))
                if self._total_voiced_frames > 0
                else 0
            )

            self._last_telemetry = {
                "live_score": max(0, min(100, live_score)),
                "overall_score": max(0, min(100, overall_score)),
                "note_name": note_name,
                "pitch_hz": round(pitch_hz, 1) if is_singing else 0.0,
                "confidence": round(confidence, 2) if is_singing else 0.0,
                "rms": round(rms, 4),
                "baseline_rms": round(self._baseline_rms, 4),
                "streak": self._streak_count,
                "is_singing": is_singing,
                "has_reference": self.oracle.is_ready,
                "reference_source": self.oracle.source_type,
                "mode": self.mode,
                "active_source": self._active_source,
                "voiced_frames": self._total_voiced_frames,
            }

            # Throttle Socket.IO telemetry to ~7 Hz so UI stays silky smooth
            if now - self._last_emit_at >= 0.14:
                self._last_emit_at = now
                emit_payload = dict(self._last_telemetry)

        if emit_payload is not None:
            self._emit("scoring_telemetry", emit_payload)

        return self._last_telemetry

    # ------------------------------------------------------------------
    # Scoring Algorithms (Frank Karaoke + UltraStar octave-agnostic math)
    # ------------------------------------------------------------------

    def _score_voice_only(self, singer_midi: float, confidence: float) -> float:
        """Evaluate vocal quality without a pre-made vocal note sheet."""
        # 1. Tonal confidence (40%): clear sung tone vs spoken/noise
        conf_score = max(0.0, min(1.0, (confidence - 0.30) / 0.60))

        # 2. Pitch cleanliness (30%): closeness to exact semitone center (in cents)
        deviation_cents = abs(singer_midi - round(singer_midi)) * 100.0
        snap_tolerance = self.pitch_tolerance * 100.0 / 3.0  # ~67 cents default
        raw_snap = max(0.0, min(1.0, 1.0 - deviation_cents / snap_tolerance))
        clean_score = raw_snap * conf_score

        # 3. Musicality (30%): melodic variety + smooth musical intervals
        musical_score = 0.45
        if len(self._recent_pitches) >= 5:
            p_range = max(self._recent_pitches) - min(self._recent_pitches)
            if p_range < 0.4:
                range_score = 0.15
            elif p_range <= 6.0:
                range_score = max(0.0, min(1.0, p_range / 5.0))
            else:
                range_score = max(0.35, 1.0 - (p_range - 6.0) / 12.0)

            interval_score = 0.6
            if self._prev_singer_hz > 0.0:
                interval = abs(singer_midi - hz_to_midi(self._prev_singer_hz))
                if interval < 0.3:
                    interval_score = 0.7  # holding a steady note
                elif interval <= 5.0:
                    interval_score = 1.0  # musical step/third/fourth
                elif interval <= 8.0:
                    interval_score = 0.5
                else:
                    interval_score = 0.2

            if self.mode == "interval":
                return max(0.0, min(1.0, interval_score * 0.65 + clean_score * 0.35))
            if self.mode == "contour":
                return max(0.0, min(1.0, range_score * 0.55 + interval_score * 0.45))

            musical_score = range_score * 0.5 + interval_score * 0.5

        combined = conf_score * 0.40 + clean_score * 0.30 + musical_score * 0.30
        return max(0.0, min(1.0, combined))

    def _score_with_reference(self, singer_midi: float, ref_midi: float) -> float:
        """Compare singer MIDI against exact reference MIDI (octave-agnostic)."""
        if self.mode == "contour":
            if self._prev_singer_midi > 0:
                self._singer_contour.append(singer_midi - self._prev_singer_midi)
            if self._prev_ref_midi > 0:
                self._ref_contour.append(ref_midi - self._prev_ref_midi)
            if len(self._singer_contour) < 3 or len(self._ref_contour) < 3:
                return 0.5
            n = min(len(self._singer_contour), len(self._ref_contour))
            a = np.array(list(self._singer_contour)[-n:], dtype=np.float64)
            b = np.array(list(self._ref_contour)[-n:], dtype=np.float64)
            na = float(np.dot(a, a))
            nb = float(np.dot(b, b))
            if na < 1e-3 and nb < 1e-3:
                return 0.85
            if na < 1e-3 or nb < 1e-3:
                return 0.35
            cos = float(np.dot(a, b) / (math.sqrt(na) * math.sqrt(nb)))
            return max(0.0, min(1.0, (cos + 1.0) / 2.0))

        if self.mode == "interval":
            if self._prev_singer_hz <= 0 or self._prev_ref_hz <= 0:
                return 0.5
            singer_int = singer_midi - hz_to_midi(self._prev_singer_hz)
            ref_int = ref_midi - self._prev_ref_midi
            return max(0.0, min(1.0, 1.0 - abs(singer_int - ref_int) / 4.0))

        # Pitch class comparison (octave-agnostic, like UltraStar Deluxe)
        s_class = singer_midi % 12.0
        r_class = ref_midi % 12.0
        dist = abs(s_class - r_class)
        if dist > 6.0:
            dist = 12.0 - dist
        return max(0.0, min(1.0, 1.0 - dist / self.pitch_tolerance))

    # ------------------------------------------------------------------
    # Final Score Calculation (Blending Mic + Audience Votes + Reactions)
    # ------------------------------------------------------------------

    def finalize_performance(
        self,
        audience_score: int | None = None,
        votes_count: int = 0,
        reaction_bonus: int = 0,
        reactions_count: int = 0,
    ) -> dict[str, Any]:
        """Compute final score & detailed breakdown at the end of a song."""
        with self._lock:
            voiced = self._total_voiced_frames
            used_mic = voiced >= 12  # At least ~0.5s of real singing detected
            raw_mic_score: int | None = None
            if used_mic:
                # Apply a friendly karaoke curve so realistic amateur singing lands in 55..99
                avg = self._score_sum / voiced
                curved = math.pow(max(0.0, min(1.0, avg)), 0.72) * 100.0
                raw_mic_score = int(max(15, min(100, round(curved))))

            mode = self.mode
            used_ref = self.oracle.is_ready
            max_streak = self._max_streak
            self._song_active = False

        if mode == "party":
            if raw_mic_score is not None and audience_score is not None:
                base = round(raw_mic_score * 0.70 + audience_score * 0.30)
                total = max(10, min(100, base + reaction_bonus))
            elif raw_mic_score is not None:
                total = max(10, min(100, raw_mic_score + reaction_bonus))
            elif audience_score is not None:
                total = max(10, min(100, audience_score + reaction_bonus))
            else:
                # Classic fun fallback when neither mic nor votes were used
                total = int(math.floor((random.random() ** 0.5) * 95) + 5)
                total = max(10, min(100, total + reaction_bonus))
        else:
            if raw_mic_score is not None:
                total = raw_mic_score
            elif audience_score is not None:
                total = audience_score
            else:
                total = int(math.floor((random.random() ** 0.5) * 95) + 5)

        return {
            "total_score": int(total),
            "mic_score": raw_mic_score,
            "audience_score": audience_score,
            "reaction_bonus": int(reaction_bonus),
            "votes_count": int(votes_count),
            "reactions_count": int(reactions_count),
            "voiced_frames": int(voiced),
            "max_streak": int(max_streak),
            "used_mic": used_mic,
            "used_reference": used_ref,
            "mode": mode,
            "grade": score_to_grade(int(total)),
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "mode": self.mode,
                "modes": SCORING_MODES,
                "server_mic_enabled": self.server_mic_enabled and self._stream is not None,
                "selected_device_id": self.selected_device_id,
                "noise_gate_threshold": round(self.noise_gate_threshold, 4),
                "pitch_tolerance": self.pitch_tolerance,
                "sounddevice_available": _SOUNDDEVICE_OK,
                "devices": self.list_input_devices(),
                "telemetry": dict(self._last_telemetry),
            }

    def shutdown(self) -> None:
        self.stop_server_mic()
        self.oracle.reset()
