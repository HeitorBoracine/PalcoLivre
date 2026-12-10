"""YouTube suggestions: the next recommended video is queued when the last song starts."""

import subprocess
from urllib.parse import unquote
from unittest.mock import MagicMock, patch

import pytest

from pikaraoke.lib import youtube_suggestions
from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.preference_manager import PreferenceManager
from pikaraoke.lib.queue_manager import SUGGESTION_SINGER, QueueManager
from pikaraoke.lib.youtube_stream import make_yt_stream_uri
from pikaraoke.lib.youtube_suggestions import SuggestionManager, fetch_mix

SEED = "aaaaaaaaaaa"
OTHER = "ggggggggggg"


def title_of(path: str, *_args) -> str:
    return path.rsplit("/", 1)[-1]


def mix_for(seed: str, _proxy: str | None = None) -> list[tuple[str, str]]:
    """The seed itself, then recommendations whose ids are derived from the seed."""
    return [(seed, "Seed")] + [(f"{seed[:5]}r{n:05d}", f"Rec {n} of {seed[:2]}") for n in range(4)]


def uri(video_id: str) -> str:
    return make_yt_stream_uri(video_id, "Song")


@pytest.fixture
def preferences(tmp_path):
    return PreferenceManager(config_file_path=str(tmp_path / "config.ini"))


@pytest.fixture
def events():
    return EventSystem()


@pytest.fixture
def queue_manager(preferences, events):
    return QueueManager(preferences=preferences, events=events, filename_from_path=title_of)


@pytest.fixture
def fetch():
    return MagicMock(side_effect=mix_for)


@pytest.fixture
def suggestions(queue_manager, preferences, events, fetch):
    preferences.set("youtube_suggestions", "True")
    return SuggestionManager(
        queue_manager=queue_manager,
        preferences=preferences,
        events=events,
        fetch=fetch,
        run_async=lambda func, *args: func(*args),
    )


def suggested(queue_manager) -> list[dict]:
    return [item for item in queue_manager.queue if item.get("suggested")]


def test_queues_a_recommendation_after_the_song_that_started(suggestions, queue_manager):
    suggestions.on_song_started(uri(SEED))

    assert len(queue_manager.queue) == 1
    item = queue_manager.queue[0]
    assert item["suggested"] is True
    assert item["user"] == SUGGESTION_SINGER
    assert item["file"].startswith(f"ytstream://{SEED[:5]}r00000")


def test_keeps_a_suggestion_at_the_end_whatever_is_queued(suggestions, queue_manager):
    queue_manager.enqueue(uri(OTHER), "Ana")
    queue_manager.enqueue("/songs/local---abc.mp4", "Bia")

    suggestions.on_song_started(uri(SEED))

    assert [item["user"] for item in queue_manager.queue] == ["Ana", "Bia", SUGGESTION_SINGER]
    assert queue_manager.queue[-1]["file"].startswith(f"ytstream://{OTHER[:5]}r")


def test_a_song_a_singer_queues_goes_in_front_and_the_same_suggestion_stays(
    suggestions, queue_manager
):
    suggestions.on_song_started(uri(SEED))
    suggestion = queue_manager.queue[-1]["file"]

    queue_manager.enqueue(uri(OTHER), "Ana")

    assert [item["user"] for item in queue_manager.queue] == ["Ana", SUGGESTION_SINGER]
    assert queue_manager.queue[-1]["file"] == suggestion


def test_a_local_song_queued_last_leaves_the_suggestion_at_the_end(suggestions, queue_manager):
    suggestions.on_song_started(uri(SEED))

    queue_manager.enqueue("/songs/local---abc.mp4", "Ana")

    assert [item["user"] for item in queue_manager.queue] == ["Ana", SUGGESTION_SINGER]


def test_the_suggestion_is_replaced_when_it_starts_playing(suggestions, queue_manager):
    suggestions.on_song_started(uri(SEED))
    playing = queue_manager.pop_next()

    suggestions.on_song_started(playing["file"])

    assert len(queue_manager.queue) == 1
    assert queue_manager.queue[0]["file"] != playing["file"]
    assert queue_manager.queue[0]["suggested"] is True


def test_removing_a_suggestion_queues_the_next_one(suggestions, queue_manager):
    suggestions.on_song_started(uri(SEED))
    first = queue_manager.queue[0]["file"]

    queue_manager.queue_edit(first, "delete")

    assert len(queue_manager.queue) == 1
    assert queue_manager.queue[0]["file"] != first
    assert queue_manager.queue[0]["suggested"] is True


def test_a_removed_suggestion_is_not_offered_again(suggestions, queue_manager):
    suggestions.on_song_started(uri(SEED))
    offered = set()
    for _ in range(6):
        if not queue_manager.queue:
            break
        offered.add(queue_manager.queue[0]["file"])
        queue_manager.queue_edit(queue_manager.queue[0]["file"], "delete")

    assert queue_manager.queue == []
    assert len(offered) == 4


def test_does_nothing_when_the_preference_is_off(suggestions, queue_manager, preferences):
    preferences.set("youtube_suggestions", "False")

    suggestions.on_song_started(uri(SEED))

    assert queue_manager.queue == []


def test_turning_the_preference_on_queues_one_and_off_takes_it_back(
    suggestions, queue_manager, preferences
):
    preferences.set("youtube_suggestions", "False")
    suggestions.on_song_started(uri(SEED))
    preferences.set("youtube_suggestions", "True")

    suggestions.on_preference_changed()
    assert len(suggested(queue_manager)) == 1

    preferences.set("youtube_suggestions", "False")
    suggestions.on_preference_changed()
    assert queue_manager.queue == []


def test_nothing_to_follow_when_only_local_songs_play(suggestions, queue_manager, fetch):
    suggestions.on_song_started("/songs/local---abc.mp4")

    assert queue_manager.queue == []
    fetch.assert_not_called()


def test_reads_each_mix_once(suggestions, queue_manager, fetch):
    suggestions.on_song_started(uri(SEED))
    queue_manager.queue_edit(queue_manager.queue[0]["file"], "delete")
    queue_manager.queue_edit(queue_manager.queue[0]["file"], "delete")

    assert [call.args[0] for call in fetch.call_args_list].count(SEED) == 1


def test_the_mix_of_a_queued_suggestion_is_read_ahead(suggestions, queue_manager, fetch):
    suggestions.on_song_started(uri(SEED))
    suggested_id = queue_manager.queue[-1]["file"].split("/")[2]

    assert suggested_id in [call.args[0] for call in fetch.call_args_list]


def test_an_empty_mix_queues_nothing_and_is_not_retried_in_a_loop(
    suggestions, queue_manager, fetch
):
    fetch.side_effect = lambda seed, proxy=None: []

    suggestions.on_song_started(uri(SEED))
    queue_manager.enqueue("/songs/local---abc.mp4", "Ana")

    assert [item["user"] for item in queue_manager.queue] == ["Ana"]
    fetch.assert_called_once()


def test_fetch_mix_parses_ids_and_titles():
    stdout = f"{SEED}\tSeed\nbbbbbbbbbbb\tSecond: with\ttab\nnot-an-id\tIgnored\n"
    done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    with patch.object(youtube_suggestions.subprocess, "run", return_value=done):
        pairs = fetch_mix(SEED)

    assert pairs == [(SEED, "Seed"), ("bbbbbbbbbbb", "Second: with\ttab")]


def test_fetch_mix_returns_nothing_when_yt_dlp_fails():
    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="boom")

    with patch.object(youtube_suggestions.subprocess, "run", return_value=failed):
        assert fetch_mix(SEED) == []


def test_suggestion_titles_get_the_same_clean_up_as_search_results(suggestions, queue_manager, fetch):
    fetch.side_effect = lambda seed, proxy=None: [
        (seed, "Seed"),
        ("bbbbbbbbbbb", "Ed Sheeran - Perfect (Karaoke Version)"),
    ]

    suggestions.on_song_started(uri(SEED))

    assert unquote(queue_manager.queue[-1]["title"]) == "Ed Sheeran - Perfect"
