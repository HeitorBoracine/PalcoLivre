"""API for previewing and downloading YouTube results."""

import os

import flask_babel
from flask import current_app, jsonify, request
from flask_smorest import Blueprint
from marshmallow import Schema, ValidationError, fields, validate, validates_schema

from pikaraoke.lib.auth import public
from pikaraoke.lib.current_app import get_karaoke_instance
from pikaraoke.lib.singer_manager import SINGER_NAME_MAX_LENGTH
from pikaraoke.lib.title_formatter import batch_format_search_titles
from pikaraoke.lib.youtube_dl import (
    canonical_youtube_url,
    get_search_results,
    get_stream_url,
    get_youtube_id_from_url,
    rank_karaoke_results,
)
from pikaraoke.lib.youtube_stream import make_yt_stream_uri

_ = flask_babel.gettext

search_api_bp = Blueprint("search_api", __name__)


def _validate_youtube_target(value: str, field_name: str) -> str:
    canonical = canonical_youtube_url(value)
    if canonical is None:
        # MSG: Error when a download or preview URL is not a valid YouTube video URL or ID
        raise ValidationError(_("Invalid YouTube URL"), field_name)
    return canonical


class PreviewQuery(Schema):
    url = fields.String(required=True, metadata={"description": "YouTube video URL to preview"})

    @validates_schema
    def check_url(self, data, **kwargs):
        data["url"] = _validate_youtube_target(data["url"], "url")


class DownloadBody(Schema):
    song_url = fields.String(required=True, metadata={"description": "YouTube URL to download"})
    song_added_by = fields.String(
        required=True,
        validate=validate.Length(max=SINGER_NAME_MAX_LENGTH),
        metadata={"description": "Name of the user requesting the download"},
    )
    song_title = fields.String(
        required=True, metadata={"description": "Display title for the song"}
    )
    queue = fields.Boolean(
        load_default=False, metadata={"description": "Whether to queue the song after download"}
    )

    @validates_schema
    def check_fields(self, data, **kwargs):
        name = data["song_added_by"]
        # Whitespace-only is blank: it would be truthy everywhere the name is read.
        if not name.strip():
            # MSG: Error when a download is requested without a name
            raise ValidationError(_("A name is required"), "song_added_by")
        if "<" in name or ">" in name:
            # MSG: Error when a singer name contains disallowed HTML angle brackets
            raise ValidationError(_("Invalid singer name"), "song_added_by")
        data["song_url"] = _validate_youtube_target(data["song_url"], "song_url")


@search_api_bp.route("/api/preview")
@public
@search_api_bp.arguments(PreviewQuery, location="query")
def preview(query):
    """Get a direct stream URL for previewing a YouTube video."""
    stream_url = get_stream_url(query["url"])
    if stream_url is None:
        return jsonify({"error": "Could not fetch stream URL"}), 500
    return jsonify({"stream_url": stream_url})


@search_api_bp.route("/api/download", methods=["POST"])
@public
@search_api_bp.arguments(DownloadBody, location="json")
def download(form):
    """Queue a YouTube song via direct online streaming (default) or download it."""
    k = get_karaoke_instance()
    song = form["song_url"]
    user = form["song_added_by"]
    title = form["song_title"]
    queue = form.get("queue", False)

    stream_online = False
    if queue and hasattr(k, "preferences") and k.preferences is not None:
        pref_val = k.preferences.get_or_default("stream_online_mode")
        if isinstance(pref_val, bool):
            stream_online = pref_val

    if queue and stream_online:
        video_id = get_youtube_id_from_url(song)
        if video_id:
            existing = k.db.get_paths_by_youtube_ids([video_id]).get(video_id)
            if existing and os.path.isfile(existing):
                success, message = k.queue_manager.enqueue(existing, user)
                return jsonify(
                    {
                        "status": "ok",
                        "mode": "local",
                        "queued": bool(success),
                        "message": str(message),
                    }
                )
            stream_uri = make_yt_stream_uri(video_id, title)
            success, message = k.queue_manager.enqueue(stream_uri, user)
            return jsonify(
                {
                    "status": "ok",
                    "mode": "stream",
                    "queued": bool(success),
                    "message": str(message),
                }
            )

    # Classic download mode (or explicit "Save for later" when queue=False)
    k.download_manager.queue_download(song, queue, user, title)

    return jsonify({"status": "ok", "mode": "download"})


@search_api_bp.route("/api/search/more", methods=["GET"])
@public
def search_more():
    """Fetch additional YouTube search results past the initial 10."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": [], "has_more": False, "next_offset": 0})

    non_karaoke = request.args.get("non_karaoke") == "true"
    try:
        offset = max(0, int(request.args.get("offset", 10)))
    except ValueError:
        offset = 10
    try:
        count = max(1, min(int(request.args.get("count", 10)), 20))
    except ValueError:
        count = 10

    exclude_raw = request.args.get("exclude") or ""
    seen_ids = {vid.strip() for vid in exclude_raw.split(",") if vid.strip()}

    max_cap = 50
    target_total = min(offset + count, max_cap)
    if target_total <= offset:
        return jsonify({"results": [], "has_more": False, "next_offset": offset})

    try:
        if non_karaoke:
            raw_results = get_search_results(q, num_results=target_total)
        else:
            raw_results = rank_karaoke_results(
                get_search_results(f'{q} "karaoke"', num_results=target_total), q
            )
    except Exception:
        return jsonify({"results": [], "has_more": False, "error": "Falha ao buscar mais resultados"}), 500

    # Filter out items already displayed on the page so there are never duplicates
    fresh = [r for r in raw_results if r.video_id not in seen_ids][:count]
    if fresh:
        use_catalog = not current_app.testing
        clean_titles = batch_format_search_titles([r.title for r in fresh], use_catalog=use_catalog)
        for res, clean in zip(fresh, clean_titles):
            res.title = clean

    k = get_karaoke_instance()
    library_matches = (
        k.db.get_paths_by_youtube_ids([r.video_id for r in fresh]) if fresh else {}
    )

    items = [
        {
            "video_id": r.video_id,
            "title": r.title,
            "url": r.url,
            "channel": r.channel,
            "duration": r.duration,
            "local_path": library_matches.get(r.video_id),
        }
        for r in fresh
    ]
    next_offset = offset + len(items)
    has_more = len(items) > 0 and target_total < max_cap and len(raw_results) >= target_total
    return jsonify({"results": items, "has_more": has_more, "next_offset": next_offset})
