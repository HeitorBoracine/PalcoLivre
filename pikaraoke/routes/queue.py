"""The queue page. What it calls lives in `queue_api`."""

from __future__ import annotations

import flask_babel
from flask import render_template
from flask_smorest import Blueprint

from pikaraoke.lib.auth import public
from pikaraoke.lib.current_app import get_karaoke_instance, get_site_name, is_admin
from pikaraoke.routes.queue_api import _queue_item_youtube_id

_ = flask_babel.gettext

queue_bp = Blueprint("queue", __name__)


@queue_bp.route("/queue")
@public
def queue():
    """Queue management page."""
    k = get_karaoke_instance()
    site_name = get_site_name()
    raw_q = k.queue_manager.queue if hasattr(k, "queue_manager") else []
    initial_queue = (
        [
            {**item, "youtube_id": _queue_item_youtube_id(item.get("file"))}
            for item in raw_q
            if isinstance(item, dict)
        ]
        if isinstance(raw_q, list)
        else []
    )
    raw_np = k.get_now_playing() if hasattr(k, "get_now_playing") else None
    initial_now_playing = raw_np if isinstance(raw_np, dict) else None
    val_stream = k.preferences.get_or_default("stream_online_mode") if hasattr(k, "preferences") else True
    val_show_lib = (
        k.preferences.get_or_default("show_library_in_stream_mode")
        if hasattr(k, "preferences")
        else False
    )
    stream_online_mode = val_stream if isinstance(val_stream, bool) else True
    show_library_in_stream_mode = val_show_lib if isinstance(val_show_lib, bool) else False
    show_local_library = (not stream_online_mode) or show_library_in_stream_mode
    return render_template(
        "queue.html",
        queue=k.queue_manager.queue,
        initial_queue=initial_queue,
        initial_now_playing=initial_now_playing,
        site_title=site_name,
        # MSG: Title of the queue page.
        title=_("Queue"),
        admin=is_admin(),
        autoplay=k.preferences.get_or_default("autoplay"),
        youtube_suggestions=k.preferences.get_or_default("youtube_suggestions"),
        show_local_library=show_local_library,
    )
