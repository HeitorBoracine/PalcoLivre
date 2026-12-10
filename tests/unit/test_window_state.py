"""Window placement: centred by default, remembered when it still fits a screen."""

from pikaraoke.lib import window_state as ws

SCREEN = (0, 0, 1920, 1040)


def test_default_is_centered_in_the_screen():
    state = ws.choose(None, (1280, 720), [SCREEN])

    assert (state.x, state.y, state.width, state.height) == (320, 160, 1280, 720)
    assert state.mode == "normal"


def test_default_shrinks_to_a_small_screen():
    state = ws.centered((1280, 720), (0, 0, 1024, 600))

    assert state.rect == (0, 0, 1024, 600)


def test_saved_placement_is_kept_when_it_fits():
    saved = ws.WindowState(100, 80, 900, 600, "normal")

    assert ws.choose(saved, (1280, 720), [SCREEN]) == saved


def test_saved_size_that_would_be_cut_off_is_replaced_by_the_default():
    saved = ws.WindowState(1500, 600, 900, 600, "normal")

    assert ws.choose(saved, (1280, 720), [SCREEN]).rect == (320, 160, 1280, 720)


def test_saved_placement_on_a_screen_that_is_gone_is_replaced():
    saved = ws.WindowState(2500, 100, 900, 600, "normal")

    assert ws.choose(saved, (1280, 720), [SCREEN]).rect == (320, 160, 1280, 720)


def test_fullscreen_survives_even_when_its_normal_size_no_longer_fits():
    saved = ws.WindowState(2500, 100, 900, 600, "fullscreen")

    state = ws.choose(saved, (1280, 720), [SCREEN])

    assert state.mode == "fullscreen"
    assert state.rect == (320, 160, 1280, 720)


def test_parse_size_falls_back_on_garbage():
    assert ws.parse_size("1000,700") == (1000, 700)
    assert ws.parse_size("x") == ws.DEFAULT_SIZE
    assert ws.parse_size(None) == ws.DEFAULT_SIZE


def test_state_round_trips_through_the_file(tmp_path):
    path = str(tmp_path / "sub" / "window_state.json")
    state = ws.WindowState(10, 20, 900, 600, "maximized")

    ws.save(path, state)

    assert ws.load(path) == state


def test_missing_or_broken_file_means_no_saved_state(tmp_path):
    assert ws.load(str(tmp_path / "nope.json")) is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert ws.load(str(broken)) is None
