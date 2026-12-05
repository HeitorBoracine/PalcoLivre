"""Unit & integration tests for PalcoLivre extensions (DSP scoring, party features, routes)."""

from __future__ import annotations

import base64
import math
from unittest.mock import MagicMock

import numpy as np
import pytest

from pikaraoke.lib.karaoke_database import KaraokeDatabase
from pikaraoke.lib.party_manager import PartyManager
from pikaraoke.lib.scoring_engine import (
    BandpassFilter,
    LiveScoringEngine,
    SAMPLE_RATE,
    YinPitchDetector,
    hz_to_midi,
    midi_to_note_name,
    parse_ultrastar_txt,
)
from pikaraoke.lib.youtube_dl import SearchResult, rank_karaoke_results
from pikaraoke.routes.party import party_bp
from pikaraoke.routes.party_api import party_api_bp
from tests.conftest import make_route_app


def _sine_wave(freq_hz: float, duration_s: float = 0.08, sr: int = SAMPLE_RATE, amp: float = 0.5) -> np.ndarray:
    t = np.arange(int(sr * duration_s), dtype=np.float64) / sr
    return amp * np.sin(2.0 * math.pi * freq_hz * t)


class TestYinAndBandpass:
    @pytest.mark.parametrize("freq", [220.0, 329.63, 440.0, 523.25])
    def test_yin_detects_pure_tone_accurately(self, freq):
        detector = YinPitchDetector(sample_rate=SAMPLE_RATE, threshold=0.30)
        wave = _sine_wave(freq, duration_s=0.064)
        res = detector.detect(wave)
        assert abs(res.pitch_hz - freq) < 1.5
        assert res.confidence > 0.85

    def test_yin_returns_none_for_silence(self):
        detector = YinPitchDetector(sample_rate=SAMPLE_RATE)
        res = detector.detect(np.zeros(1024, dtype=np.float64))
        assert res.pitch_hz == 0.0
        assert res.confidence == 0.0

    def test_bandpass_attenuates_sub_bass(self):
        bp = BandpassFilter(sample_rate=SAMPLE_RATE, low_cutoff=200.0, high_cutoff=3500.0)
        sub_bass = _sine_wave(50.0, duration_s=0.2)
        vocal = _sine_wave(440.0, duration_s=0.2)
        out_bass = bp.process(sub_bass)[400:]
        bp.reset()
        out_vocal = bp.process(vocal)[400:]
        rms_bass = float(np.sqrt(np.mean(out_bass**2)))
        rms_vocal = float(np.sqrt(np.mean(out_vocal**2)))
        assert rms_vocal > rms_bass * 4.0

    def test_midi_helpers(self):
        assert abs(hz_to_midi(440.0) - 69.0) < 1e-6
        assert midi_to_note_name(69.0) == "A4"
        assert midi_to_note_name(60.0) == "C4"


class TestUltraStarParser:
    def test_parses_notes_and_timestamps(self, tmp_path):
        txt = tmp_path / "song.txt"
        txt.write_text(
            "#TITLE:Test\n#BPM:120\n#GAP:1000\n: 0 4 9 A\n* 4 4 12 B\nE\n",
            encoding="utf-8",
        )
        ts, pitches = parse_ultrastar_txt(str(txt))
        assert len(ts) > 5
        assert ts[0] == 1000
        # pitch 9 -> MIDI 69 = 440 Hz
        assert abs(pitches[0] - 440.0) < 0.5


class TestLiveScoringEngine:
    def test_scores_sung_frames_and_blends_with_audience_in_party_mode(self):
        emitted = []
        engine = LiveScoringEngine(emit_fn=lambda ev, p: emitted.append((ev, p)))
        engine.start_song("pb-1", file_path=None, semitones=0)
        # Bypass 2.5s warmup for unit test
        engine._song_started_at -= 5.0

        # Feed steady sung melody frames
        for freq in [261.63, 293.66, 329.63, 349.23, 392.00] * 5:
            engine.ingest_pitch_sample(pitch_hz=freq, confidence=0.88, rms=0.12, source="browser_mic")

        final = engine.finalize_performance(
            audience_score=90, votes_count=3, reaction_bonus=5, reactions_count=4
        )
        assert final["used_mic"] is True
        assert final["mic_score"] is not None
        assert 50 <= final["mic_score"] <= 100
        assert final["audience_score"] == 90
        assert final["reaction_bonus"] == 5
        assert 60 <= final["total_score"] <= 100
        assert final["grade"] in {"S+", "S", "A", "B", "C", "D"}

    @pytest.mark.parametrize("mode", ["pitch", "contour", "interval", "streak"])
    def test_all_scoring_modes_work(self, mode):
        engine = LiveScoringEngine()
        engine.configure(mode=mode)
        engine.start_song("pb-mode", file_path=None)
        engine._song_started_at -= 5.0
        for freq in [220.0, 246.94, 261.63, 293.66] * 5:
            engine.ingest_pitch_sample(pitch_hz=freq, confidence=0.85, rms=0.15)
        res = engine.finalize_performance()
        assert res["mode"] == mode
        assert res["used_mic"] is True
        assert 15 <= res["total_score"] <= 100


class TestPartyManager:
    @pytest.fixture
    def pm(self, tmp_path):
        db = KaraokeDatabase(str(tmp_path / "party.db"))
        events = []
        mgr = PartyManager(db=db, emit_fn=lambda ev, p: events.append((ev, p)), data_dir=str(tmp_path))
        mgr._test_events = events
        yield mgr
        db.close()

    def test_reactions_and_bonus(self, pm):
        r1 = pm.send_reaction("fire", sender="Ana", client_key="ana")
        assert r1["ok"] is True
        assert r1["reaction"]["group"] == "positive"
        # Immediate repeat from same client is rate-limited
        r_dup = pm.send_reaction("fire", sender="Ana", client_key="ana")
        assert r_dup["ok"] is False
        r2 = pm.send_reaction("laugh", sender="Beto", client_key="beto")
        assert r2["ok"] is True
        assert r2["reaction"]["group"] == "neutral"
        bonus_pos, count = pm.get_reaction_bonus()
        assert count == 2
        assert bonus_pos > 0

        # Negative reactions reduce the bonus
        r3 = pm.send_reaction("thumbsdown", sender="Cris", client_key="cris")
        r4 = pm.send_reaction("boo", sender="Dani", client_key="dani")
        r5 = pm.send_reaction("earplug", sender="Edu", client_key="edu")
        assert r3["reaction"]["group"] == "negative"
        assert r4["reaction"]["group"] == "negative"
        assert r5["reaction"]["group"] == "negative"
        bonus_neg, count_after = pm.get_reaction_bonus()
        assert count_after == 5
        assert bonus_neg < 0

    def test_comments_and_moderation(self, pm):
        pm.moderate_comments = True
        res = pm.send_comment("Mandou demais!", sender="Carlos", client_key="carlos", is_admin=False)
        assert res["ok"] is True
        assert res["pending"] is True
        cid = res["comment"]["id"]
        assert len(pm.get_comments(include_pending=True)["pending"]) == 1

        approved = pm.approve_comment(cid)
        assert approved is not None
        assert len(pm.get_comments(include_pending=True)["pending"]) == 0
        assert len(pm.get_comments()["comments"]) == 1

    def test_voting_deduplicates_per_voter(self, pm):
        pm.cast_vote(4, voter_key="u1")
        pm.cast_vote(5, voter_key="u2")
        pm.cast_vote(5, voter_key="u1")  # u1 changes vote from 4 -> 5
        summary = pm.get_vote_summary()
        assert summary["votes_count"] == 2
        assert summary["average_stars"] == 5.0
        assert summary["audience_score"] == 100

    def test_playlists_crud_and_enqueue(self, pm, tmp_path):
        pl = pm.create_playlist("Churrasco", description="Clássicos", created_by="Heitor")
        assert pl["name"] == "Churrasco"
        fake_song = tmp_path / "evidencias.mp4"
        fake_song.write_bytes(b"fake")
        item = pm.add_playlist_item(pl["id"], song_title="Evidências", song_path=str(fake_song))
        assert item["song_title"] == "Evidências"

        fake_k = MagicMock()
        fake_k.queue_manager.enqueue.return_value = (True, "ok")
        res = pm.enqueue_playlist(pl["id"], fake_k, user="Heitor")
        assert res["ok"] is True
        assert res["added"] == 1

        assert pm.remove_playlist_item(pl["id"], item["id"]) is True
        assert pm.delete_playlist(pl["id"]) is True

    def test_leaderboard_duet_and_tournament(self, pm):
        pm.start_tournament("Copa Churrasco")
        pm.set_duet_partner("Maria")
        rec = pm.record_performance_score(
            playback_id="pb-1",
            session_name="Sábado",
            singer_name="João",
            song_title="Evidências",
            youtube_id="abc12345678",
            total_score=94,
            mic_score=92,
            audience_score=96,
            reaction_bonus=4,
            mode="party",
            votes_count=4,
            reactions_count=6,
            used_mic=True,
            used_reference=False,
        )
        assert rec["is_duet"] is True
        assert rec["singer_name"] == "João & Maria"
        board = pm.get_leaderboard(tournament_only=True)
        assert board["tournament_name"] == "Copa Churrasco"
        assert len(board["top_singers"]) == 1
        assert board["top_singers"][0]["best_score"] == 94

    def test_photo_snapshot_save(self, pm):
        tiny_jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xd9").decode()
        res = pm.save_photo(tiny_jpg, singer_name="Heitor", score=95)
        assert res["ok"] is True
        assert "Heitor" in res["filename"]
        assert res["filename"] in pm.list_photos()


class TestSmartKaraokeRanking:
    def test_karaoke_cut_outranks_official_video(self):
        results = [
            SearchResult("Evidências (Official Music Video)", "u1", "id1", "VEVO", "4:30"),
            SearchResult("Evidências - Karaokê Instrumental", "u2", "id2", "Karaoke Brasil", "4:35"),
        ]
        ranked = rank_karaoke_results(results, "evidencias")
        assert ranked[0].video_id == "id2"


class TestPartyRoutes:
    def test_party_pages_render_and_api_responds(self, tmp_path):
        db = KaraokeDatabase(str(tmp_path / "routes.db"))
        pm = PartyManager(db=db, data_dir=str(tmp_path))
        scoring = LiveScoringEngine()

        k = MagicMock()
        k.party_manager = pm
        k.scoring_engine = scoring
        k.song_manager.songs = []
        k.url = "http://192.168.0.10:5555"
        k.playback_controller.now_playing = "Evidências"
        k.playback_controller.now_playing_user = "Heitor"
        k.playback_controller.now_playing_filename = None
        k.playback_controller.playback_id = "pb-route"
        k.play_history.get_current_session_name.return_value = "Churrasco"

        page_app = make_route_app(party_bp, [("/splash", "splash.splash")], admin=True)
        page_app.config["KARAOKE_INSTANCE"] = k
        page_app.config["SITE_NAME"] = "PalcoLivre"

        page_client = page_app.test_client()
        for path in ("/playlists", "/leaderboard", "/operator", "/mic"):
            resp = page_client.get(path)
            assert resp.status_code == 200, f"Failed page {path}"

        api_app = make_route_app(party_api_bp, [], admin=True)
        api_app.config["KARAOKE_INSTANCE"] = k
        api_client = api_app.test_client()
        assert api_client.get("/api/party/state").status_code == 200
        assert api_client.post("/api/party/reaction", json={"reaction": "fire", "sender": "Ana"}).status_code == 200
        assert api_client.post("/api/party/vote", json={"stars": 5, "voter": "Ana"}).status_code == 200
        fin = api_client.post("/api/party/scoring/finalize")
        assert fin.status_code == 200
        assert fin.get_json()["ok"] is True
        db.close()


class TestLocalHttpsCert:
    def test_generates_and_reuses_self_signed_cert(self, tmp_path):
        from pikaraoke.lib.ssl_cert import ensure_local_cert

        pair1 = ensure_local_cert("192.168.1.50", cert_dir=str(tmp_path))
        assert pair1 is not None
        cert_path, key_path = pair1
        assert (tmp_path / "palcolivre-cert.pem").is_file()
        assert (tmp_path / "palcolivre-key.pem").is_file()

        mtime1 = (tmp_path / "palcolivre-cert.pem").stat().st_mtime
        pair2 = ensure_local_cert("192.168.1.50", cert_dir=str(tmp_path))
        assert pair2 == pair1
        assert (tmp_path / "palcolivre-cert.pem").stat().st_mtime == mtime1

    def test_lan_https_redirect_upgrades_phones_but_preserves_localhost_and_splash(self):
        from types import SimpleNamespace
        from pikaraoke.lib.ssl_cert import build_lan_https_redirect_url

        # Phone on Wi-Fi hitting HTTP -> redirects to HTTPS 5443
        req_phone = SimpleNamespace(
            scheme="http", method="GET", host="192.168.0.11:5555",
            path="/mic", full_path="/mic?", headers={},
        )
        assert build_lan_https_redirect_url(req_phone, 5443) == "https://192.168.0.11:5443/mic"

        req_home = SimpleNamespace(
            scheme="http", method="GET", host="192.168.0.11:5555",
            path="/search", full_path="/search?search_string=psy", headers={},
        )
        assert (
            build_lan_https_redirect_url(req_home, 5443)
            == "https://192.168.0.11:5443/search?search_string=psy"
        )

        # Already HTTPS -> no redirect
        req_https = SimpleNamespace(
            scheme="https", method="GET", host="192.168.0.11:5443",
            path="/", full_path="/?", headers={},
        )
        assert build_lan_https_redirect_url(req_https, 5443) is None

        # Host PC localhost / 127.0.0.1 -> no redirect
        req_local = SimpleNamespace(
            scheme="http", method="GET", host="localhost:5555",
            path="/operator", full_path="/operator?", headers={},
        )
        assert build_lan_https_redirect_url(req_local, 5443) is None

        # TV /splash and /stream/ -> no redirect
        req_splash = SimpleNamespace(
            scheme="http", method="GET", host="192.168.0.11:5555",
            path="/splash", full_path="/splash?", headers={},
        )
        assert build_lan_https_redirect_url(req_splash, 5443) is None


class TestTitleFormatter:
    def test_strips_noisy_youtube_karaoke_tags(self):
        from pikaraoke.lib.title_formatter import clean_karaoke_title

        assert (
            clean_karaoke_title("World's Smallest Violin – AJR – Lyrics-1 – Karaokê – Instrumental PTHD")
            == "World's Smallest Violin – AJR"
        )
        assert (
            clean_karaoke_title(
                "World Smallest Violin - AJR (Lyrics_Minus One_Karaoke_Instrumental) PT HD---MEuCPhs_jMI"
            )
            == "World Smallest Violin – AJR"
        )
        assert clean_karaoke_title("Secos & Molhados - Fala - Karaoke---klTh2PzNQ9g") == "Secos & Molhados – Fala"
        assert (
            clean_karaoke_title("Evidências - Chitãozinho e Xororó (Karaokê Oficial HD 1080p) | Videokê")
            == "Evidências – Chitãozinho e Xororó"
        )

    def test_catalog_candidate_scoring_and_file_stem_standardization(self, monkeypatch):
        from pikaraoke.lib import title_formatter as tf

        src_wsv = tf._norm_tokens("World Smallest Violin – AJR")
        score_wsv, track_wsv, artist_wsv = tf._score_candidate_pair(
            src_wsv, "World's Smallest Violin", "AJR"
        )
        assert score_wsv >= 0.85
        assert track_wsv == "World's Smallest Violin"
        assert artist_wsv == "AJR"

        src_fala = tf._norm_tokens("Secos & Molhados – Fala")
        score_fala, track_fala, artist_fala = tf._score_candidate_pair(
            src_fala, "Fala (Remastered)", "Secos & Molhados"
        )
        assert score_fala >= 0.85
        assert track_fala == "Fala"
        assert artist_fala == "Secos & Molhados"

        # Unrelated candidate must be rejected (score 0)
        score_bad, _, _ = tf._score_candidate_pair(src_fala, "Fala", "Outro Artista")
        assert score_bad == 0.0

        # standardize_file_stem preserves YouTube ID suffix when catalog resolves
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setattr(
            tf,
            "lookup_catalog_entry",
            lambda cleaned, timeout=2.5: ("World's Smallest Violin", "AJR"),
        )
        stem, track, artist = tf.standardize_file_stem(
            "C:/musicas/World Smallest Violin - AJR (Lyrics_Minus One_Karaoke_Instrumental) PT HD---MEuCPhs_jMI.mp4",
            use_catalog=True,
        )
        assert stem == "World's Smallest Violin - AJR---MEuCPhs_jMI"
        assert track == "World's Smallest Violin"
        assert artist == "AJR"


class TestOnlineStreamingMode:
    def test_yt_stream_uri_roundtrip_and_song_manager_display(self):
        from pikaraoke.lib.song_manager import SongManager
        from pikaraoke.lib.youtube_stream import (
            is_yt_stream_uri,
            make_yt_stream_uri,
            parse_yt_stream_uri,
        )

        uri = make_yt_stream_uri("MEuCPhs_jMI", "World's Smallest Violin – AJR")
        assert is_yt_stream_uri(uri) is True
        assert is_yt_stream_uri("/songs/test.mp4") is False
        vid, title = parse_yt_stream_uri(uri)
        assert vid == "MEuCPhs_jMI"
        assert title == "World's Smallest Violin – AJR"
        assert SongManager.filename_from_path(uri) == "World's Smallest Violin – AJR"

    def test_format_selector_strictly_caps_resolution_downward(self):
        from pikaraoke.lib.youtube_stream import (
            build_stream_format_selector,
            normalize_max_resolution,
        )

        assert normalize_max_resolution(1080) == 1080
        assert normalize_max_resolution(2160) == 1080  # Never above Full HD
        assert normalize_max_resolution(720) == 720

        sel_1080 = build_stream_format_selector(1080)
        assert "height<=1080" in sel_1080
        assert "height>1080" not in sel_1080

        sel_720 = build_stream_format_selector(720)
        assert "height<=720" in sel_720
        assert "height<=1080" not in sel_720

    def test_select_candidates_prefers_1080p_dash_then_1080p_hls_never_above_cap(self):
        from pikaraoke.lib.youtube_stream import _select_candidates_from_info

        info = {
            "title": "Pais e Filhos - Karaoke",
            "duration": 300,
            "formats": [
                {"format_id": "401", "height": 2160, "vcodec": "av01", "acodec": "none", "protocol": "https", "url": "https://v/4k", "tbr": 8000},
                {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "protocol": "https", "url": "https://v/1080.mp4", "tbr": 1500},
                {"format_id": "270", "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "protocol": "m3u8_native", "url": "https://v/1080.m3u8", "tbr": 1500},
                {"format_id": "18", "height": 360, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "protocol": "https", "url": "https://v/360.mp4", "tbr": 300},
                {"format_id": "140", "height": None, "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "protocol": "https", "url": "https://a/140.m4a", "tbr": 128},
                {"format_id": "234", "height": None, "vcodec": "none", "acodec": None, "ext": "mp4", "protocol": "m3u8_native", "url": "https://a/234.m3u8", "format_note": "high"},
            ],
        }
        cands = _select_candidates_from_info("HycjqQvu7pM", info, max_height=1080)
        assert len(cands) >= 2
        assert cands[0].height == 1080 and cands[0].protocol == "https"
        assert cands[1].height == 1080 and cands[1].protocol == "m3u8"
        assert all((c.height or 0) <= 1080 for c in cands)

    def test_ffmpeg_cmd_supports_dual_remote_streams_and_transpose(self):
        from types import SimpleNamespace
        from pikaraoke.lib.ffmpeg import build_ffmpeg_cmd

        fr = SimpleNamespace(
            file_path="https://video.example/v.mp4",
            remote_video_url="https://video.example/v.mp4",
            remote_audio_url="https://audio.example/a.m4a",
            remote_headers={"User-Agent": "PalcoLivreTest/1.0"},
            cdg_file_path=None,
            cdg_stream=None,
            file_extension=".mp4",
            output_file="/tmp/stream.m3u8",
            init_filename="1_init.mp4",
            segment_pattern="/tmp/1_seg_%03d.m4s",
            duration_exact=200.0,
        )
        out = build_ffmpeg_cmd(fr, semitones=2, normalize_audio=False)
        args = out.get_args()
        assert "https://video.example/v.mp4" in args
        assert "https://audio.example/a.m4a" in args
        assert "-reconnect" in args
        assert "copy" in args  # H.264 stream copy
        assert any("rubberband=pitch=" in str(a) for a in args)

    def test_download_api_streams_online_by_default_and_downloads_when_disabled(self):
        import json
        from unittest.mock import patch
        from flask import Flask
        from flask_babel import Babel
        from pikaraoke.lib.preference_manager import PreferenceManager
        from pikaraoke.routes.search_api import search_api_bp

        app = Flask(__name__)
        Babel(app)
        app.register_blueprint(search_api_bp)
        client = app.test_client()

        prefs = PreferenceManager("/nonexistent/stream_mode_test.ini")
        assert prefs.get_or_default("stream_online_mode") is True
        assert prefs.get_or_default("max_video_resolution") == 1080

        k = MagicMock()
        k.preferences = prefs
        k.db.get_paths_by_youtube_ids.return_value = {}
        k.queue_manager.enqueue.return_value = [True, "Adicionada à fila"]

        body = {
            "song_url": "https://www.youtube.com/watch?v=MEuCPhs_jMI",
            "song_title": "World's Smallest Violin – AJR",
            "song_added_by": "Heitor",
            "queue": True,
        }
        with patch("pikaraoke.routes.search_api.get_karaoke_instance", return_value=k):
            resp = client.post("/api/download", data=json.dumps(body), content_type="application/json")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["mode"] == "stream"
            assert data["queued"] is True
            k.download_manager.queue_download.assert_not_called()
            enqueued_path = k.queue_manager.enqueue.call_args[0][0]
            assert enqueued_path.startswith("ytstream://MEuCPhs_jMI/")

            # Disable streaming mode -> falls back to classic download
            prefs.get_or_default = lambda key: False if key == "stream_online_mode" else 1080
            resp2 = client.post("/api/download", data=json.dumps(body), content_type="application/json")
            assert resp2.status_code == 200
            assert resp2.get_json()["mode"] == "download"
            k.download_manager.queue_download.assert_called_once()

    def test_search_more_endpoint_deduplicates_and_paginates(self):
        from unittest.mock import patch
        from flask import Flask
        from flask_babel import Babel
        from pikaraoke.lib.youtube_dl import SearchResult
        from pikaraoke.routes.search_api import search_api_bp

        app = Flask(__name__)
        app.testing = True
        Babel(app)
        app.register_blueprint(search_api_bp)
        client = app.test_client()

        mock_results = [
            SearchResult(f"Song {i} - Karaoke", f"https://youtu.be/vid{i:08d}", f"vid{i:08d}", "Chan", "3:30")
            for i in range(20)
        ]
        k = MagicMock()
        k.db.get_paths_by_youtube_ids.return_value = {"vid00000010": "/musicas/Song 10.mp4"}

        already = ",".join(f"vid{i:08d}" for i in range(10))
        with (
            patch("pikaraoke.routes.search_api.get_karaoke_instance", return_value=k),
            patch("pikaraoke.routes.search_api.get_search_results", return_value=mock_results) as mock_get,
        ):
            resp = client.get(f"/api/search/more?q=legiao&offset=10&count=10&exclude={already}")
            assert resp.status_code == 200
            data = resp.get_json()
            assert len(data["results"]) == 10
            assert data["results"][0]["video_id"] == "vid00000010"
            assert data["results"][0]["local_path"] == "/musicas/Song 10.mp4"
            assert data["has_more"] is True
            assert data["next_offset"] == 20
            mock_get.assert_called_once_with('legiao "karaoke"', num_results=20)

    def test_queue_thumbnails_play_now_and_unqueue(self):
        from unittest.mock import patch
        from flask import Flask
        from flask_babel import Babel
        from pikaraoke.lib.events import EventSystem
        from pikaraoke.lib.preference_manager import PreferenceManager
        from pikaraoke.lib.queue_manager import QueueManager
        from pikaraoke.lib.song_manager import SongManager
        from pikaraoke.lib.youtube_stream import make_yt_stream_uri
        from pikaraoke.routes.queue_api import queue_api_bp

        app = Flask(__name__)
        Babel(app)
        app.register_blueprint(queue_api_bp)
        client = app.test_client()

        events = EventSystem()
        prefs = PreferenceManager("/nonexistent/q_test.ini")
        qm = QueueManager(prefs, events, filename_from_path=SongManager.filename_from_path)
        uri1 = make_yt_stream_uri("HycjqQvu7pM", "Pais e Filhos - Legião Urbana")
        uri2 = make_yt_stream_uri("MEuCPhs_jMI", "World's Smallest Violin - AJR")
        qm.enqueue(uri1, "Heitor")
        qm.enqueue(uri2, "Ana")

        k = MagicMock()
        k.queue_manager = qm
        k.events = events
        k.song_manager.display_name_from_path = SongManager.filename_from_path
        k.playback_controller.is_playing = True
        k.playback_controller.now_playing_filename = "/musicas/Fala - Secos & Molhados---klTh2PzNQ9g.mp4"

        with patch("pikaraoke.routes.queue_api.get_karaoke_instance", return_value=k):
            # 1. /api/get_queue enriches each item with youtube_id
            q_resp = client.get("/api/get_queue").get_json()
            assert len(q_resp) == 2
            assert q_resp[0]["youtube_id"] == "HycjqQvu7pM"
            assert q_resp[1]["youtube_id"] == "MEuCPhs_jMI"

            # 2. play_now moves item #2 to top (index 0), arms start, and skips current song
            pn = client.post(f"/api/queue/edit?action=play_now&song={uri2}")
            assert pn.status_code == 200
            assert pn.get_json()["success"] is True
            assert qm.queue[0]["file"] == uri2
            k.playback_controller.request_start.assert_called_once()
            k.playback_controller.skip.assert_called_once_with(log_action=False)

            # 3. /api/queue/unqueue removes a queued song by video_id
            uq = client.post("/api/queue/unqueue", json={"video_id": "HycjqQvu7pM"})
            assert uq.status_code == 200
            assert uq.get_json()["removed"] is True
            assert len(qm.queue) == 1

            # 4. /api/queue/unqueue stops the song if it is currently playing on stage
            k.playback_controller.skip.reset_mock()
            uq2 = client.post("/api/queue/unqueue", json={"video_id": "klTh2PzNQ9g"})
            assert uq2.status_code == 200
            assert uq2.get_json()["stopped"] is True
            k.playback_controller.skip.assert_called_once_with(log_action=False)


class TestYouTubePlaylistImport:
    def test_extract_youtube_playlist_and_import_deduplicates(self, tmp_path):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from pikaraoke.lib.youtube_dl import extract_youtube_url_or_playlist

        fake_yt_json = json.dumps(
            {
                "title": "Karaoke Brasil",
                "entries": [
                    {"id": "HycjqQvu7pM", "title": "Pais e Filhos - Legião Urbana (Karaokê)"},
                    {"id": "MEuCPhs_jMI", "title": "World's Smallest Violin - AJR Karaoke"},
                    {"id": "aaaaaaaaaaa", "title": "[Private video]"},
                ],
            }
        ).encode("utf-8")

        with patch(
            "pikaraoke.lib.youtube_dl.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=fake_yt_json, stderr=b""),
        ):
            res = extract_youtube_url_or_playlist(
                "https://www.youtube.com/playlist?list=PLtest123456"
            )
            assert res["ok"] is True
            assert res["is_playlist"] is True
            assert len(res["items"]) == 2
            assert res["items"][0]["youtube_id"] == "HycjqQvu7pM"
            assert res["items"][1]["youtube_id"] == "MEuCPhs_jMI"

        # Test HTTP endpoint + deduplication on re-import
        db = KaraokeDatabase(str(tmp_path / "pl_import.db"))
        pm = PartyManager(db)
        pl = pm.create_playlist("Churrasco", created_by="Heitor")
        k = MagicMock()
        k.party_manager = pm
        k.youtubedl_proxy = None

        app = make_route_app(party_api_bp, [], admin=True)
        app.config["KARAOKE_INSTANCE"] = k
        client = app.test_client()

        with patch(
            "pikaraoke.lib.youtube_dl.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=fake_yt_json, stderr=b""),
        ):
            r1 = client.post(
                f"/api/party/playlists/{pl['id']}/import_youtube",
                json={"url": "https://www.youtube.com/playlist?list=PLtest123456"},
            )
            assert r1.status_code == 201
            d1 = r1.get_json()
            assert d1["ok"] is True
            assert d1["is_playlist"] is True
            assert d1["added_count"] == 2
            assert d1["skipped_count"] == 0

            # Importing the same playlist again skips already-added songs
            r2 = client.post(
                f"/api/party/playlists/{pl['id']}/import_youtube",
                json={"url": "https://www.youtube.com/playlist?list=PLtest123456"},
            )
            assert r2.status_code == 201
            d2 = r2.get_json()
            assert d2["added_count"] == 0
            assert d2["skipped_count"] == 2
        db.close()


class TestPreloadAndSeek:
    def test_youtube_stream_cache_avoids_duplicate_extraction(self):
        from unittest.mock import patch
        from pikaraoke.lib.youtube_stream import (
            ResolvedYouTubeStream,
            clear_stream_cache,
            resolve_youtube_stream,
        )

        clear_stream_cache()
        fake_cand = ResolvedYouTubeStream(
            video_id="HycjqQvu7pM",
            video_url="https://example.com/v.m3u8",
            audio_url="https://example.com/a.m3u8",
            vcodec="avc1.640028",
            height=1080,
            duration=240.0,
            protocol="m3u8_native",
        )
        with (
            patch("pikaraoke.lib.youtube_stream._extract_video_info", return_value={"id": "HycjqQvu7pM"}) as mock_ext,
            patch("pikaraoke.lib.youtube_stream._select_candidates_from_info", return_value=[fake_cand]),
            patch("pikaraoke.lib.youtube_stream._stream_is_reachable", return_value=True),
        ):
            r1 = resolve_youtube_stream("HycjqQvu7pM", max_height=1080)
            r2 = resolve_youtube_stream("HycjqQvu7pM", max_height=1080)
            assert r1 is fake_cand
            assert r2 is fake_cand
            assert mock_ext.call_count == 1
        clear_stream_cache()

    def test_playback_controller_seek_and_route(self):
        from unittest.mock import patch
        from pikaraoke.lib.events import EventSystem
        from pikaraoke.lib.playback_controller import PlaybackController
        from pikaraoke.lib.preference_manager import PreferenceManager
        from pikaraoke.routes.controller import controller_bp

        events = EventSystem()
        prefs = PreferenceManager("/nonexistent/seek_test.ini")
        pc = PlaybackController(prefs, events, MagicMock(), lambda p, **kw: p)
        pc.is_playing = True
        pc.is_paused = False
        pc.now_playing_duration = 180

        assert pc.seek(75.5) == 75.5
        assert pc.now_playing_position == 75.5
        # Clamps safely at [0, duration - 0.5]
        assert pc.seek(-10) == 0.0
        assert pc.seek(999) == 179.5

        app = make_route_app(controller_bp, [], admin=True)
        k = MagicMock()
        k.playback_controller = pc
        app.config["KARAOKE_INSTANCE"] = k
        client = app.test_client()

        with patch("pikaraoke.routes.controller.broadcast_event") as mock_bcast:
            resp = client.post("/api/seek/42.5")
            assert resp.status_code == 200
            assert resp.get_json()["position"] == 42.5
            mock_bcast.assert_called_once_with("seek", 42.5)
