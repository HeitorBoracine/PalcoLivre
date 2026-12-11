"""Tests for the splash-screen browser launcher."""

from types import SimpleNamespace

from pikaraoke.lib.browser import Browser


def _fake_karaoke(**overrides) -> SimpleNamespace:
    defaults = {
        "url": "http://192.168.1.50:5555",
        "port": 5555,
        "is_raspberry_pi": False,
        "log_level": 20,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_splash_url_uses_loopback_not_the_advertised_url():
    browser = Browser(_fake_karaoke())
    assert browser.splash_url == "http://127.0.0.1:5555/splash"


def test_splash_url_ignores_url_override_and_base_path():
    karaoke = _fake_karaoke(url="https://karaoke.example.com/karaoke", port=5555)
    browser = Browser(karaoke)
    assert browser.splash_url == "http://127.0.0.1:5555/splash"


def test_splash_url_follows_the_configured_port():
    browser = Browser(_fake_karaoke(url="http://192.168.1.50:8080", port=8080))
    assert browser.splash_url == "http://127.0.0.1:8080/splash"


def test_window_counts_as_open_until_nothing_uses_the_profile(monkeypatch):
    """A browser that handed its window to an older instance exits at once; the app
    must still wait for that window, then quit when it is gone."""
    import threading
    from unittest.mock import MagicMock

    from pikaraoke.lib import browser as browser_module

    stopped = threading.Event()
    karaoke = _fake_karaoke(stop=stopped.set)
    browser = Browser(karaoke, quit_on_close=True)
    process = MagicMock()
    process.poll.return_value = 0  # the launched process is already gone
    browser.browser_process = process
    in_use = iter([True, True, False])
    monkeypatch.setattr(browser, "_profile_in_use", lambda: next(in_use))
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(browser_module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(browser_module.time, "sleep", lambda _s: None)

    browser._quit_when_window_closes(process)

    assert stopped.wait(timeout=5)
