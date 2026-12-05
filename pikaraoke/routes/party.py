"""HTML page routes for PalcoLivre (Playlists, Leaderboard, Operator Deck, Mobile Mic)."""

from __future__ import annotations

import os

from flask import abort, render_template, send_from_directory
from flask_smorest import Blueprint

from pikaraoke.lib.auth import public
from pikaraoke.lib.current_app import get_karaoke_instance, get_site_name, is_admin
from pikaraoke.lib.party_manager import REACTIONS
from pikaraoke.lib.scoring_engine import SCORING_MODES

party_bp = Blueprint("party", __name__)


@party_bp.route("/playlists")
@public
def playlists():
    """Playlists management page."""
    k = get_karaoke_instance()
    songs = [
        {
            "path": path,
            "title": k.song_manager.display_name_from_path(path, remove_youtube_id=True),
        }
        for path in list(k.song_manager.songs)[:500]
    ]
    return render_template(
        "playlists.html",
        site_title=get_site_name(),
        title="Playlists",
        playlists=k.party_manager.list_playlists(),
        local_songs=songs,
        admin=is_admin(),
    )


@party_bp.route("/leaderboard")
@public
def leaderboard():
    """High scores, podium, tournament, and singer photo gallery."""
    k = get_karaoke_instance()
    return render_template(
        "leaderboard.html",
        site_title=get_site_name(),
        title="Placar & Torneio",
        board=k.party_manager.get_leaderboard(tournament_only=False),
        tournament_board=(
            k.party_manager.get_leaderboard(tournament_only=True)
            if k.party_manager.tournament_started_at
            else None
        ),
        photos=k.party_manager.list_photos(),
        admin=is_admin(),
    )


@party_bp.route("/operator")
def operator():
    """Dual-screen Operator Deck for the host notebook while TV runs /splash."""
    k = get_karaoke_instance()
    return render_template(
        "operator.html",
        site_title=get_site_name(),
        title="Modo Operador",
        url=k.url,
        reactions=REACTIONS,
        scoring_modes=SCORING_MODES,
        scoring_status=k.scoring_engine.get_status(),
        party_state=k.party_manager.get_state(include_pending=True),
        playlists=k.party_manager.list_playlists(),
        admin=is_admin(),
    )


@party_bp.route("/mic")
@public
def mic():
    """Browser/smartphone microphone pitch detector & live tuner page."""
    k = get_karaoke_instance()
    return render_template(
        "mic.html",
        site_title=get_site_name(),
        title="Microfone ao Vivo",
        scoring_status=k.scoring_engine.get_status(),
        admin=is_admin(),
    )


@party_bp.route("/party/photos/<path:filename>")
@public
def serve_photo(filename: str):
    """Serve a saved local singer snapshot safely."""
    k = get_karaoke_instance()
    safe_name = os.path.basename(filename)
    if safe_name != filename or not safe_name.lower().endswith((".jpg", ".jpeg", ".png")):
        abort(404)
    pdir = os.path.join(k.party_manager._data_dir, "photos")
    return send_from_directory(pdir, safe_name)
