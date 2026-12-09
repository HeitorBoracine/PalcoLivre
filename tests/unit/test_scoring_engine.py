"""Unit tests for the scoring engine's signal processing."""

import numpy as np

from pikaraoke.lib.scoring_engine import SAMPLE_RATE, YinPitchDetector, bandpass_whole_song


def _tone(hz: float, seconds: float = 2.0) -> np.ndarray:
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return np.sin(2 * np.pi * hz * t)


def test_bandpass_whole_song_removes_hum_and_keeps_the_voice():
    """Low-frequency hum is dropped, so the detector still finds the sung note."""
    signal = _tone(440.0) + 0.8 * _tone(50.0)

    filtered = bandpass_whole_song(signal)

    result = YinPitchDetector(threshold=0.2).detect(filtered[16000:17024])
    assert abs(result.pitch_hz - 440.0) < 5.0


def test_bandpass_whole_song_keeps_the_length():
    signal = _tone(300.0, seconds=1.5)

    assert len(bandpass_whole_song(signal)) == len(signal)
