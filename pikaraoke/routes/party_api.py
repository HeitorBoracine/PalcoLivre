"""REST API endpoints for PalcoLivre party, social, playlist, and scoring features."""

from __future__ import annotations

from flask import jsonify, request
from flask_smorest import Blueprint

from pikaraoke.lib.auth import public
from pikaraoke.lib.current_app import current_singer_name, get_karaoke_instance, is_admin
from pikaraoke.lib.youtube_stream import is_yt_stream_uri, parse_yt_stream_uri

party_api_bp = Blueprint("party_api", __name__)


def _client_key() -> str:
    return (
        current_singer_name()
        or request.cookies.get("user")
        or request.remote_addr
        or "anon"
    )


# ------------------------------------------------------------------
# Social State, Reactions, Comments, Votes, Duet
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/state", methods=["GET"])
@public
def get_party_state():
    """Return live social state, scoring status, and active tournament info."""
    k = get_karaoke_instance()
    state = k.party_manager.get_state(include_pending=is_admin())
    state["scoring"] = k.scoring_engine.get_status()
    return jsonify(state)


@party_api_bp.route("/api/party/reaction", methods=["POST"])
@public
def send_reaction():
    """Send an emoji reaction to appear live on the TV screen."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    reaction_id = str(data.get("reaction", "")).strip()
    sender = str(data.get("sender") or current_singer_name() or "Convidado").strip()
    result = k.party_manager.send_reaction(
        reaction_id, sender=sender, client_key=_client_key(), target=str(data.get("target") or "")
    )
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@party_api_bp.route("/api/party/comment", methods=["POST"])
@public
def send_comment():
    """Post a live comment/message to the room and TV screen."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    text = str(data.get("text", ""))
    sender = str(data.get("sender") or current_singer_name() or "Convidado").strip()
    result = k.party_manager.send_comment(
        text, sender=sender, client_key=_client_key(), is_admin=is_admin()
    )
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@party_api_bp.route("/api/party/comment/<comment_id>/approve", methods=["POST"])
def approve_comment(comment_id: str):
    """Approve a pending moderated comment (host-only)."""
    k = get_karaoke_instance()
    approved = k.party_manager.approve_comment(comment_id)
    if approved is None:
        return jsonify({"ok": False, "error": "Comentário não encontrado"}), 404
    return jsonify({"ok": True, "comment": approved})


@party_api_bp.route("/api/party/comment/<comment_id>/reject", methods=["POST"])
def reject_comment(comment_id: str):
    """Reject a pending moderated comment (host-only)."""
    k = get_karaoke_instance()
    ok = k.party_manager.reject_comment(comment_id)
    return jsonify({"ok": ok})


@party_api_bp.route("/api/party/comments/clear", methods=["POST"])
def clear_comments():
    """Clear all live comments (host-only)."""
    k = get_karaoke_instance()
    k.party_manager.clear_comments()
    return jsonify({"ok": True})


@party_api_bp.route("/api/party/vote", methods=["POST"])
@public
def cast_vote():
    """Vote 1..5 stars for the currently playing performance."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    stars = data.get("stars", 5)
    voter = str(data.get("voter") or _client_key())
    result = k.party_manager.cast_vote(stars, voter_key=voter, target=str(data.get("target") or ""))
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@party_api_bp.route("/api/party/duet", methods=["POST"])
@public
def set_duet():
    """Set or clear the optional duet partner for the current song."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    partner = str(data.get("partner", ""))
    saved = k.party_manager.set_duet_partner(partner)
    return jsonify({"ok": True, "duet_partner": saved})


# ------------------------------------------------------------------
# Playlists
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/playlists", methods=["GET"])
@public
def list_playlists():
    """List all saved playlists."""
    k = get_karaoke_instance()
    return jsonify({"playlists": k.party_manager.list_playlists()})


@party_api_bp.route("/api/party/playlists", methods=["POST"])
@public
def create_playlist():
    """Create a new saved playlist."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    name = str(data.get("name", "")).strip()
    description = str(data.get("description", "")).strip()
    created_by = str(data.get("created_by") or current_singer_name() or "Anfitrião").strip()
    if not name:
        return jsonify({"ok": False, "error": "Informe um nome para a playlist"}), 400
    pl = k.party_manager.create_playlist(name, description=description, created_by=created_by)
    return jsonify({"ok": True, "playlist": pl}), 201


@party_api_bp.route("/api/party/playlists/<int:playlist_id>", methods=["GET"])
@public
def get_playlist(playlist_id: int):
    """Get a single playlist and its songs."""
    k = get_karaoke_instance()
    pl = k.party_manager.get_playlist(playlist_id)
    if pl is None:
        return jsonify({"ok": False, "error": "Playlist não encontrada"}), 404
    return jsonify({"ok": True, "playlist": pl})


@party_api_bp.route("/api/party/playlists/<int:playlist_id>/delete", methods=["POST"])
def delete_playlist(playlist_id: int):
    """Delete a saved playlist (host-only)."""
    k = get_karaoke_instance()
    ok = k.party_manager.delete_playlist(playlist_id)
    return jsonify({"ok": ok})


@party_api_bp.route("/api/party/playlists/<int:playlist_id>/items", methods=["POST"])
@public
def add_playlist_item(playlist_id: int):
    """Add a local song or YouTube track to a playlist."""
    k = get_karaoke_instance()
    pl = k.party_manager.get_playlist(playlist_id)
    if pl is None:
        return jsonify({"ok": False, "error": "Playlist não encontrada"}), 404
    data = request.get_json(silent=True) or request.form or {}
    song_path = str(data.get("song_path", "")).strip()
    youtube_id = str(data.get("youtube_id", "")).strip()
    song_title = str(data.get("song_title", "")).strip()
    if not song_title and song_path:
        song_title = k.song_manager.display_name_from_path(song_path, remove_youtube_id=True)
    if not song_title:
        return jsonify({"ok": False, "error": "Informe a música"}), 400
    item = k.party_manager.add_playlist_item(
        playlist_id,
        song_title=song_title,
        song_path=song_path,
        youtube_id=youtube_id,
    )
    return jsonify({"ok": True, "item": item}), 201


@party_api_bp.route("/api/party/playlists/<int:playlist_id>/import_youtube", methods=["POST"])
@public
def import_youtube_playlist(playlist_id: int):
    """Import a single YouTube video URL or an entire YouTube playlist URL into a Palco Livre playlist."""
    from pikaraoke.lib.youtube_dl import extract_youtube_url_or_playlist

    k = get_karaoke_instance()
    pl = k.party_manager.get_playlist(playlist_id)
    if pl is None:
        return jsonify({"ok": False, "error": "Playlist não encontrada"}), 404

    data = request.get_json(silent=True) or request.form or {}
    raw_url = str(data.get("url") or "").strip()
    custom_title = str(data.get("title") or "").strip()
    if not raw_url:
        return jsonify({"ok": False, "error": "Cole um link de vídeo ou playlist do YouTube."}), 400

    proxy = getattr(k, "youtubedl_proxy", None)
    extracted = extract_youtube_url_or_playlist(raw_url, youtubedl_proxy=proxy)
    if not extracted.get("ok"):
        return jsonify({"ok": False, "error": extracted.get("error") or "Erro ao importar."}), 400

    existing_yt_ids = {
        str(it.get("youtube_id") or "").strip()
        for it in (pl.get("items") or [])
        if it.get("youtube_id")
    }
    added_items = []
    skipped = 0
    is_pl = bool(extracted.get("is_playlist"))
    for entry in extracted.get("items") or []:
        yt_id = entry["youtube_id"]
        if yt_id in existing_yt_ids:
            skipped += 1
            continue
        title = custom_title if (not is_pl and custom_title) else entry["title"]
        item = k.party_manager.add_playlist_item(
            playlist_id,
            song_title=title,
            youtube_id=yt_id,
        )
        existing_yt_ids.add(yt_id)
        added_items.append(item)

    return jsonify(
        {
            "ok": True,
            "is_playlist": is_pl,
            "playlist_title": extracted.get("playlist_title") or "",
            "added_count": len(added_items),
            "skipped_count": skipped,
            "items": added_items,
        }
    ), 201


@party_api_bp.route("/api/party/playlists/<int:playlist_id>/items/<int:item_id>/delete", methods=["POST"])
@public
def remove_playlist_item(playlist_id: int, item_id: int):
    """Remove an item from a playlist."""
    k = get_karaoke_instance()
    ok = k.party_manager.remove_playlist_item(playlist_id, item_id)
    return jsonify({"ok": ok})


@party_api_bp.route("/api/party/playlists/<int:playlist_id>/enqueue", methods=["POST"])
@public
def enqueue_playlist(playlist_id: int):
    """Add every song from a playlist to the live karaoke queue."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    shuffle = str(data.get("shuffle", "")).lower() in ("1", "true", "yes")
    user = str(data.get("user") or current_singer_name() or "Playlist").strip()
    result = k.party_manager.enqueue_playlist(playlist_id, k, user=user, shuffle=shuffle)
    status = 200 if result.get("ok") else 404
    return jsonify(result), status


# ------------------------------------------------------------------
# Scores, Leaderboard & Tournament
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/scores", methods=["GET"])
@public
def get_scores():
    """Return leaderboard of highest scores, singer averages, and recent scores."""
    k = get_karaoke_instance()
    tournament_only = request.args.get("tournament") in ("1", "true", "yes")
    return jsonify(k.party_manager.get_leaderboard(tournament_only=tournament_only))


@party_api_bp.route("/api/party/tournament/start", methods=["POST"])
def start_tournament():
    """Start a named karaoke tournament (host-only)."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or request.form or {}
    name = str(data.get("name", "Torneio Palco Livre"))
    return jsonify({"ok": True, **k.party_manager.start_tournament(name)})


@party_api_bp.route("/api/party/tournament/end", methods=["POST"])
def end_tournament():
    """End the active tournament (host-only)."""
    k = get_karaoke_instance()
    k.party_manager.end_tournament()
    return jsonify({"ok": True})


# ------------------------------------------------------------------
# Real-Time Microphone Scoring & Moderation Config
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/scoring/status", methods=["GET"])
@public
def scoring_status():
    """Return current live scoring configuration, available mics, and telemetry."""
    k = get_karaoke_instance()
    return jsonify(k.scoring_engine.get_status())


@party_api_bp.route("/api/party/scoring/config", methods=["POST"])
def scoring_config():
    """Configure real-time scoring & social display options (host-only)."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or {}

    if "moderate_comments" in data:
        k.party_manager.moderate_comments = bool(data["moderate_comments"])
    if "show_comments_on_tv" in data:
        k.party_manager.show_comments_on_tv = bool(data["show_comments_on_tv"])
    if "show_reactions_on_tv" in data:
        k.party_manager.show_reactions_on_tv = bool(data["show_reactions_on_tv"])

    status = k.scoring_engine.configure(
        mode=data.get("mode"),
        enabled=data.get("enabled"),
        server_mic_enabled=data.get("server_mic_enabled"),
        device_id=data.get("device_id"),
        noise_gate=data.get("noise_gate"),
        pitch_tolerance=data.get("pitch_tolerance"),
    )
    return jsonify({"ok": True, "scoring": status, "party": k.party_manager.get_state(include_pending=True)})


@party_api_bp.route("/api/party/scoring/calibrate", methods=["POST"])
def scoring_calibrate():
    """Auto-calibrate the ambient noise gate from recent microphone RMS."""
    k = get_karaoke_instance()
    threshold = k.scoring_engine.calibrate_noise_floor()
    return jsonify({"ok": True, "noise_gate_threshold": round(threshold, 4)})


@party_api_bp.route("/api/party/scoring/finalize", methods=["POST"])
@public
def scoring_finalize():
    """Finalize and persist the score for the performance that just ended."""
    k = get_karaoke_instance()
    vote_summary = k.party_manager.get_vote_summary()
    reaction_bonus, reactions_count = k.party_manager.get_reaction_bonus()

    result = k.scoring_engine.finalize_performance(
        audience_score=vote_summary["audience_score"],
        votes_count=vote_summary["votes_count"],
        reaction_bonus=reaction_bonus,
        reactions_count=reactions_count,
    )

    pc = k.playback_controller
    singer = pc.now_playing_user or "Cantor"
    song_title = pc.now_playing or "Música"

    # Two or more singers had their mic on: each gets a score of their own.
    singers = k.scoring_engine.finalize_singers(
        audience_for=k.party_manager.get_singer_audience,
        bonus_for=k.party_manager.get_singer_reaction_bonus,
    )
    if len(singers) >= 2:
        youtube_id = ""
        if pc.now_playing_filename:
            if is_yt_stream_uri(pc.now_playing_filename):
                youtube_id, _ = parse_yt_stream_uri(pc.now_playing_filename)
            else:
                _sid, yt_id = k.db.get_song_identity(pc.now_playing_filename)
                youtube_id = yt_id or ""
        for sg in singers:
            k.party_manager.record_performance_score(
                playback_id=pc.playback_id,
                session_name=k.play_history.get_current_session_name() or "",
                singer_name=sg["name"],
                song_title=song_title,
                youtube_id=youtube_id,
                total_score=sg["total_score"],
                mic_score=sg["mic_score"],
                audience_score=sg["audience_score"],
                reaction_bonus=sg["reaction_bonus"],
                mode=result["mode"],
                votes_count=sg["votes_count"],
                reactions_count=sg["reactions_count"],
                used_mic=True,
                used_reference=result["used_reference"],
                use_duet=False,
            )
        result["multi"] = True
        result["singers"] = singers
        result["total_score"] = max(sg["total_score"] for sg in singers)
        return jsonify({"ok": True, **result, "record": None})

    youtube_id = ""
    if pc.now_playing_filename:
        if is_yt_stream_uri(pc.now_playing_filename):
            youtube_id, _ = parse_yt_stream_uri(pc.now_playing_filename)
        else:
            _sid, yt_id = k.db.get_song_identity(pc.now_playing_filename)
            youtube_id = yt_id or ""

    saved = k.party_manager.record_performance_score(
        playback_id=pc.playback_id,
        session_name=k.play_history.get_current_session_name() or "",
        singer_name=singer,
        song_title=song_title,
        youtube_id=youtube_id,
        total_score=result["total_score"],
        mic_score=result["mic_score"],
        audience_score=result["audience_score"],
        reaction_bonus=result["reaction_bonus"],
        mode=result["mode"],
        votes_count=result["votes_count"],
        reactions_count=result["reactions_count"],
        used_mic=result["used_mic"],
        used_reference=result["used_reference"],
    )
    return jsonify({"ok": True, **result, "record": saved})


# ------------------------------------------------------------------
# Singer Photo Snapshots
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/photo", methods=["POST"])
def save_photo():
    """Save a webcam snapshot of the singer locally (host-only)."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or {}
    image = str(data.get("image", ""))
    singer = str(data.get("singer") or k.playback_controller.now_playing_user or "Cantor")
    score = data.get("score")
    res = k.party_manager.save_photo(image, singer_name=singer, score=score)
    status = 200 if res.get("ok") else 400
    return jsonify(res), status


@party_api_bp.route("/api/party/photos", methods=["GET"])
@public
def list_photos():
    """List saved local singer snapshots."""
    k = get_karaoke_instance()
    return jsonify({"photos": k.party_manager.list_photos()})


# ------------------------------------------------------------------
# Song Library Catalog Standardization (Deezer + iTunes BR)
# ------------------------------------------------------------------


@party_api_bp.route("/api/party/library/standardize", methods=["POST"])
def standardize_library():
    """Standardize local song filenames using Deezer/iTunes catalog (host-only)."""
    k = get_karaoke_instance()
    data = request.get_json(silent=True) or {}
    force = bool(data.get("force", True))
    result = k.standardize_library(force=force)
    return jsonify({"ok": True, **result})
