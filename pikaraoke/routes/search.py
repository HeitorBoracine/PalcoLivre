"""The YouTube search page. What it calls lives in `search_api`."""

from __future__ import annotations

import flask_babel
from flask import current_app, render_template, request
from flask_smorest import Blueprint

from pikaraoke.lib.auth import public
from pikaraoke.lib.current_app import get_karaoke_instance, get_site_name
from pikaraoke.lib.title_formatter import batch_format_search_titles
from pikaraoke.lib.youtube_dl import get_search_results, rank_karaoke_results

_ = flask_babel.gettext

search_bp = Blueprint("search", __name__)


@search_bp.route("/search", methods=["GET"])
@public
def search():
    """YouTube search page."""
    k = get_karaoke_instance()
    site_name = get_site_name()
    search_string = request.args.get("search_string")
    if search_string:
        non_karaoke = request.args.get("non_karaoke") == "true"
        if non_karaoke:
            search_results = get_search_results(search_string)
        else:
            # Quoting makes the term a hard requirement, not a ranking hint:
            # 91% karaoke results against 82% unquoted, over 60 tail results.
            search_results = rank_karaoke_results(
                get_search_results(f'{search_string} "karaoke"'), search_string
            )
        if search_results:
            # Clean noisy YouTube titles into standardized "Música – Artista" format
            use_catalog = not current_app.testing
            clean_titles = batch_format_search_titles(
                [r.title for r in search_results], use_catalog=use_catalog
            )
            for res, clean in zip(search_results, clean_titles):
                res.title = clean
    else:
        search_string = None
        search_results = None
    # A result already on this machine gets a queue action instead of a pointless
    # second download. One indexed query for the page, not one per result.
    library_matches = (
        k.db.get_paths_by_youtube_ids([r.video_id for r in search_results])
        if search_results
        else {}
    )
    stream_online_mode = (
        k.preferences.get_or_default("stream_online_mode")
        if hasattr(k, "preferences") and k.preferences is not None
        else True
    )
    if not isinstance(stream_online_mode, bool):
        stream_online_mode = True
    max_video_resolution = (
        k.preferences.get_or_default("max_video_resolution")
        if hasattr(k, "preferences") and k.preferences is not None
        else 1080
    )
    if not isinstance(max_video_resolution, int):
        max_video_resolution = 1080
    return render_template(
        "search.html",
        site_title=site_name,
        # MSG: Title of the page used to get new songs into the library.
        title=_("Add New"),
        search_results=search_results,
        search_string=search_string,
        library_matches=library_matches,
        stream_online_mode=stream_online_mode,
        max_video_resolution=max_video_resolution,
    )
