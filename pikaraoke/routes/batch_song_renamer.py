import logging
import os
import re
import unicodedata

import flask_babel
from flask import Response, jsonify, render_template, render_template_string, request
from flask_paginate import Pagination
from flask_smorest import Blueprint
from marshmallow import Schema, fields

from pikaraoke.karaoke import SongInUseError
from pikaraoke.lib.current_app import get_karaoke_instance, get_site_name
from pikaraoke.lib.metadata_parser import get_song_correct_name, youtube_id_suffix
from pikaraoke.lib.song_manager import rename_collides

_ = flask_babel.gettext

batch_song_renamer_bp = Blueprint("batch_song_renamer", __name__)


class GetSongsToRenameQuery(Schema):
    song_index = fields.Integer(load_default=0, metadata={"description": "Starting song index"})
    page = fields.Integer(load_default=0, metadata={"description": "Current page number"})


class RenameSongForm(Schema):
    new_name = fields.String(required=True, metadata={"description": "New name for the song file"})
    old_name = fields.String(
        required=True, metadata={"description": "Full path of the song file to rename"}
    )


RESULTS_PER_PAGE = 10

table_lines_template = """
{% for song in songs %}
<tr class="rn-row">
    <td class="col-num">{{ loop.index + skip }}</td>
    <td class="col-old-name" data-label="Atual"><span class="old-name">{{ song.name }}</span></td>
    <td class="col-new-name" data-label="Sugerido"><input class="input is-small new-name
        {% if song.correct_name and song.is_equal %}
            is-success
        {% elif song.correct_name and not song.is_equal %}
            is-warning
        {% else %}
            is-danger
        {% endif %}" type="text" value="{{ song.correct_name or 'N/A' }}" data-new-name="{{ song.correct_name or 'N/A' }}" data-old-name="{{ song.name }}" /></td>
    <td class="col-btn">
        <a class="accept-change button is-small"
            href="#" data-old-name="{{ song.file }}"
            title="{% trans %}Accept suggested name{% endtrans %}"
            {{ 'disabled' if song.is_equal or song.correct_name == none else '' }}>
            <span class="icon"><i class="ph ph-check"></i></span><span>Aplicar</span>
        </a>
    </td>
</tr>
{% endfor %}
"""

all_songs_template = """
<p class="rn-summary">Mostrando <strong>{{ first }}–{{ last }}</strong> de <strong>{{ total }}</strong> músicas</p>
{{ pagination.links }}
<div class="rn-head"><span>#</span><span>Atual</span><span>Sugerido</span><span></span></div>
<table id="results-table" class="table songs-table rn-table">
<tbody>
{{ table_lines|safe }}
</tbody>
</table>
{{ pagination.links }}
"""


def _normalize_name_for_comparison(name: str) -> str:
    """Normalize for comparison: unify dashes, whitespace, case, and diacritics."""
    if not name:
        return ""
    name = re.sub(r"[-\u2013\u2014\u2212]", "-", name)
    name = re.sub(r"\s+", " ", name.strip())
    return unicodedata.normalize("NFD", name).encode("ascii", "ignore").decode("ascii").lower()


def _names_match(name: str, correct_name: str | None) -> bool:
    """Check if a song name and its corrected version are effectively identical."""
    normalized_name = _normalize_name_for_comparison(name)
    normalized_correct = _normalize_name_for_comparison(correct_name or "")
    return normalized_name == normalized_correct


def _error(message: str) -> Response:
    return jsonify({"success": False, "message": message, "categoryClass": "is-danger"})


@batch_song_renamer_bp.route("/batch-song-renamer", methods=["GET"])
def browse():
    """Batch song renamer page."""
    site_name = get_site_name()
    show_all_songs = request.args.get("show_all_songs") == "true"

    page = int(request.args.get("page", 1))

    # MSG: Title of the button to accept the suggested name
    _("Accept suggested name")

    return render_template(
        "batch-song-renamer.html",
        page=page,
        show_all_songs=show_all_songs,
        site_title=site_name,
        # MSG: Title of the files page.
        title=_("Batch Song Renamer"),
    )


@batch_song_renamer_bp.route("/api/batch-song-renamer/get-all-songs/<int:page>", methods=["GET"])
def get_all_songs(page):
    """Get all songs with suggested renames."""
    start_index = (page - 1) * RESULTS_PER_PAGE

    k = get_karaoke_instance()
    available_songs = k.song_manager.songs
    artist_first = k.preferences.get_or_default("suggestion_name_order") == "artist_title"

    pagination = Pagination(
        css_framework="bulma",
        page=page,
        total=len(available_songs),
        record_name="songs",
        per_page=RESULTS_PER_PAGE,
        href="batch-song-renamer?show_all_songs=true&page={0}",
    )

    songs = []
    for song in available_songs[start_index : start_index + RESULTS_PER_PAGE]:
        song_name = k.song_manager.filename_from_path(song, tidy=False)
        correct_name = get_song_correct_name(
            song_name, raw_filename=song, artist_first=artist_first
        )
        is_equal = _names_match(song_name, correct_name)
        songs.append(
            {"file": song, "name": song_name, "correct_name": correct_name, "is_equal": is_equal}
        )

    table_lines_html = render_template_string(table_lines_template, songs=songs, skip=start_index)
    total = len(available_songs)
    html = render_template_string(
        all_songs_template,
        pagination=pagination,
        table_lines=table_lines_html,
        first=min(start_index + 1, total),
        last=min(start_index + RESULTS_PER_PAGE, total),
        total=total,
    )

    return jsonify({"html": html})


@batch_song_renamer_bp.route("/api/batch-song-renamer/get-songs-to-rename", methods=["GET"])
@batch_song_renamer_bp.arguments(GetSongsToRenameQuery, location="query")
def get_songs_to_rename(query):
    """Get songs that have rename suggestions different from their current name."""
    song_index = query["song_index"]
    page = query["page"]

    k = get_karaoke_instance()
    available_songs = k.song_manager.songs
    artist_first = k.preferences.get_or_default("suggestion_name_order") == "artist_title"

    songs = []
    display_offset = page * RESULTS_PER_PAGE

    while len(songs) < RESULTS_PER_PAGE and song_index < len(available_songs):
        song = available_songs[song_index]
        song_name = k.song_manager.filename_from_path(song, tidy=False)
        correct_name = get_song_correct_name(
            song_name, raw_filename=song, artist_first=artist_first
        )
        song_index += 1

        if _names_match(song_name, correct_name):
            continue

        songs.append(
            {"file": song, "name": song_name, "correct_name": correct_name, "is_equal": False}
        )

    # Look ahead for the next song that needs renaming, so the page only offers
    # "load more" when there really is something more to load. The song found is
    # not consumed: the next request starts at it.
    has_more = False
    while song_index < len(available_songs):
        song = available_songs[song_index]
        song_name = k.song_manager.filename_from_path(song, tidy=False)
        correct_name = get_song_correct_name(
            song_name, raw_filename=song, artist_first=artist_first
        )
        if not _names_match(song_name, correct_name):
            has_more = True
            break
        song_index += 1

    table_lines_html = render_template_string(
        table_lines_template, songs=songs, skip=display_offset
    )

    return jsonify(
        {
            "rows": table_lines_html,
            "count": len(songs),
            "page": page + 1,
            "song_index": song_index,
            "has_more": has_more,
        }
    )


@batch_song_renamer_bp.route("/api/batch-song-renamer/rename-song", methods=["POST"])
@batch_song_renamer_bp.arguments(RenameSongForm, location="form")
def rename_song(form):
    """Rename a song file."""
    k = get_karaoke_instance()
    old_name = form["old_name"]
    # The proposal is a display name. The YouTube id lives only in the
    # filename, and nothing can recover it once a rename drops it.
    new_name = form["new_name"].strip() + youtube_id_suffix(old_name)

    if k.is_song_in_use(old_name):
        # MSG: Message shown after trying to edit a song that is queued or playing.
        return _error(
            _("Error: Can't edit this song because it is queued or playing: %s") % old_name
        )

    target = k.song_manager.rename_target(old_name, new_name)
    if rename_collides(old_name, target):
        # MSG: Message shown after trying to rename a file to a name that already exists.
        return _error(
            _("Error renaming file: '%s' to '%s', Filename already exists")
            % (old_name, os.path.basename(target))
        )

    try:
        new_path = k.rename_song(old_name, new_name)
    except SongInUseError:
        # MSG: Message shown when the song being renamed started playing mid-edit.
        return _error(
            _("This song started playing while you were editing it. Rename it when it finishes.")
        )
    except OSError as e:
        logging.error(f"Error renaming file: {e}")
        # MSG: Message shown after a rename failed. Followed by the system error.
        return _error(_("Error renaming file: %s") % e)

    return jsonify({"success": True, "new_file_name": new_path})
