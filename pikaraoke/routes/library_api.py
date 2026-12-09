"""API for the song library: its size, and a rescan of the filesystem."""

from flask import jsonify, request
from flask_smorest import Blueprint

from pikaraoke.lib.current_app import broadcast_event, get_karaoke_instance

library_bp = Blueprint("library", __name__)


@library_bp.route("/api/library_stats")
def library_stats():
    """Return song count for the admin dashboard."""
    k = get_karaoke_instance()
    return jsonify({"song_count": len(k.song_manager.songs)})


@library_bp.route("/api/sync_library", methods=["POST"])
def sync_library():
    """Trigger a background library scan."""
    k = get_karaoke_instance()
    started = k.sync_library()
    if started:
        return jsonify({"status": "started"})
    return jsonify({"status": "already_syncing"})


@library_bp.route("/api/library/path", methods=["POST"])
def change_library_path():
    """Switch the song folder (admin only). The queue is emptied: its paths belong to the old one."""
    k = get_karaoke_instance()
    previous = k.download_path
    ok, message = k.change_library_path(request.form.get("path") or "")
    if not ok:
        return jsonify({"success": False, "message": message, "path": previous}), 400
    if k.download_path != previous:
        k.queue_manager.queue_clear()
        broadcast_event("skip", "clear queue")
    return jsonify({"success": True, "message": message, "path": k.download_path})
