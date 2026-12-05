"""Party & social engine for PalcoLivre.

Brings together the best social, playlist, voting, reaction, comment, duet,
photo snapshot, and tournament leaderboard features inspired by VS Karaoke 5.0,
PWA Karaoke, and Karaokeando.
"""

from __future__ import annotations

import base64
import logging
import os
import random
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Callable

from pikaraoke.lib.get_platform import get_data_directory
from pikaraoke.lib.karaoke_database import KaraokeDatabase
from pikaraoke.lib.title_formatter import clean_karaoke_title
from pikaraoke.lib.youtube_stream import make_yt_stream_uri

# Allowed reaction definitions (id -> emoji + label + group + score weight)
REACTIONS: dict[str, dict[str, Any]] = {
    # Positivas (+ pontos na nota final)
    "fire": {"emoji": "🔥", "label": "Mandou bem", "group": "positive", "weight": 1.0},
    "clap": {"emoji": "👏", "label": "Aplausos", "group": "positive", "weight": 1.0},
    "heart": {"emoji": "❤️", "label": "Amei", "group": "positive", "weight": 1.0},
    "star": {"emoji": "🌟", "label": "Show!", "group": "positive", "weight": 1.2},
    # Neutras (0 pontos — só animação divertida na TV)
    "laugh": {"emoji": "😂", "label": "Haha", "group": "neutral", "weight": 0.0},
    "mindblown": {"emoji": "🤯", "label": "Chocado", "group": "neutral", "weight": 0.0},
    "beer": {"emoji": "🍺", "label": "Saúde!", "group": "neutral", "weight": 0.0},
    "mic": {"emoji": "🎤", "label": "Solta a voz", "group": "neutral", "weight": 0.0},
    # Negativas (- pontos na nota final)
    "thumbsdown": {"emoji": "👎", "label": "Desafinou", "group": "negative", "weight": -1.0},
    "tomato": {"emoji": "🍅", "label": "Tomate!", "group": "negative", "weight": -1.0},
    "boo": {"emoji": "😤", "label": "Vaia!", "group": "negative", "weight": -1.0},
    "earplug": {"emoji": "🙉", "label": "Ai ouvido!", "group": "negative", "weight": -1.2},
}

MAX_COMMENT_LENGTH = 140
MAX_RECENT_COMMENTS = 40
REACTION_COOLDOWN_S = 0.6
COMMENT_COOLDOWN_S = 2.0

_PARTY_SCHEMA = """
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    created_by TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL,
    song_path TEXT DEFAULT '',
    song_title TEXT NOT NULL,
    youtube_id TEXT DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_playlist_items_playlist
    ON playlist_items(playlist_id, position);

CREATE TABLE IF NOT EXISTS performance_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playback_id TEXT,
    session_name TEXT DEFAULT '',
    singer_name TEXT NOT NULL,
    duet_partner TEXT DEFAULT '',
    is_duet INTEGER DEFAULT 0,
    song_title TEXT NOT NULL,
    youtube_id TEXT DEFAULT '',
    total_score INTEGER NOT NULL,
    mic_score INTEGER,
    audience_score INTEGER,
    reaction_bonus INTEGER DEFAULT 0,
    mode TEXT DEFAULT 'party',
    votes_count INTEGER DEFAULT 0,
    reactions_count INTEGER DEFAULT 0,
    used_mic INTEGER DEFAULT 0,
    used_reference INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_perf_scores_total
    ON performance_scores(total_score DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_perf_scores_singer
    ON performance_scores(singer_name COLLATE NOCASE);
"""


@dataclass
class CommentEntry:
    id: str
    sender: str
    text: str
    timestamp: float
    approved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PartyManager:
    """Manages live social features, playlists, voting, duets, photos, and scores."""

    def __init__(
        self,
        db: KaraokeDatabase,
        emit_fn: Callable[[str, Any], None] | None = None,
        data_dir: str | None = None,
    ) -> None:
        self.db = db
        self._emit_fn = emit_fn
        self._data_dir = data_dir or get_data_directory()
        self._lock = threading.Lock()

        # Live performance social state (reset on each new song)
        self._current_playback_id: str | None = None
        self._votes: dict[str, int] = {}  # voter_key -> 1..5 stars
        self._reaction_counts: dict[str, int] = {}
        self._reaction_weighted_sum: float = 0.0
        self._total_reactions: int = 0
        # Interactions aimed at one singer when several sing together:
        # singer_id -> {voter_key: stars}, and singer_id -> [weighted_sum, count].
        self._target_votes: dict[str, dict[str, int]] = {}
        self._target_reactions: dict[str, list[float]] = {}
        self._duet_partner: str = ""

        # Live comments & moderation
        self._comments: list[CommentEntry] = []
        self._pending_comments: list[CommentEntry] = []
        self.moderate_comments: bool = False
        self.show_comments_on_tv: bool = True
        self.show_reactions_on_tv: bool = True

        # Tournament state
        self.tournament_name: str = ""
        self.tournament_started_at: str | None = None

        # Rate-limit trackers
        self._last_reaction_at: dict[str, float] = {}
        self._last_comment_at: dict[str, float] = {}

        # Initialize SQLite tables idempotently
        self._init_tables()

    def _init_tables(self) -> None:
        for stmt in _PARTY_SCHEMA.strip().split(";"):
            cleaned = stmt.strip()
            if cleaned:
                self.db.execute(cleaned)

    def _emit(self, event: str, payload: Any) -> None:
        if self._emit_fn is not None:
            try:
                self._emit_fn(event, payload)
            except Exception as exc:
                logging.debug(f"PartyManager emit failed for {event}: {exc}")

    # ------------------------------------------------------------------
    # Playback lifecycle
    # ------------------------------------------------------------------

    def start_performance(self, playback_id: str | None) -> None:
        """Reset per-song votes and reactions when a new track starts."""
        with self._lock:
            self._current_playback_id = playback_id
            self._votes.clear()
            self._reaction_counts.clear()
            self._reaction_weighted_sum = 0.0
            self._total_reactions = 0
            self._target_votes.clear()
            self._target_reactions.clear()
        self._emit("party_vote_update", self.get_vote_summary())

    def set_duet_partner(self, partner: str) -> str:
        """Set or clear the optional duet partner for the current song."""
        cleaned = partner.strip()[:40]
        with self._lock:
            self._duet_partner = cleaned
        self._emit("party_duet_update", {"duet_partner": cleaned})
        return cleaned

    def get_duet_partner(self) -> str:
        with self._lock:
            return self._duet_partner

    def clear_duet_partner(self) -> None:
        self.set_duet_partner("")

    # ------------------------------------------------------------------
    # Live Reactions
    # ------------------------------------------------------------------

    def send_reaction(
        self, reaction_id: str, sender: str = "Convidado", client_key: str = "", target: str = ""
    ) -> dict[str, Any]:
        """Register and broadcast an emoji reaction."""
        if reaction_id not in REACTIONS:
            return {"ok": False, "error": "Reação inválida"}

        now = time.monotonic()
        rate_key = client_key or sender.lower() or "anon"
        with self._lock:
            last = self._last_reaction_at.get(rate_key, 0.0)
            if now - last < REACTION_COOLDOWN_S:
                return {"ok": False, "error": "Aguarde um instante"}
            self._last_reaction_at[rate_key] = now

            info = REACTIONS[reaction_id]
            self._reaction_counts[reaction_id] = self._reaction_counts.get(reaction_id, 0) + 1
            self._reaction_weighted_sum += float(info["weight"])
            self._total_reactions += 1
            total = self._total_reactions
            target = (target or "").strip()[:40]
            if target:
                tr = self._target_reactions.setdefault(target, [0.0, 0])
                tr[0] += float(info["weight"])
                tr[1] += 1

        payload = {
            "id": str(uuid.uuid4())[:8],
            "reaction": reaction_id,
            "emoji": info["emoji"],
            "label": info["label"],
            "group": info.get("group", "neutral"),
            "sender": (sender or "Convidado").strip()[:30],
            "target": target,
            "total_reactions": total,
            "show_on_tv": self.show_reactions_on_tv,
        }
        self._emit("party_reaction", payload)
        return {"ok": True, "reaction": payload}

    def get_reaction_bonus(self) -> tuple[int, int]:
        """Return (bonus_points [-10..+10], total_reactions) for current song."""
        with self._lock:
            if self._total_reactions == 0:
                return 0, 0
            # Positive reactions add up to +10 pts; neutral add 0; negative subtract up to -10 pts
            raw = round(self._reaction_weighted_sum * 1.5)
            bonus = max(-10, min(10, raw))
            return bonus, self._total_reactions

    def get_singer_reaction_bonus(self, singer_id: str) -> tuple[int, int]:
        """Bonus for one of several singers: reactions to everyone plus those aimed at them."""
        with self._lock:
            aimed_sum = sum(v[0] for v in self._target_reactions.values())
            aimed_count = sum(int(v[1]) for v in self._target_reactions.values())
            mine = self._target_reactions.get(singer_id, [0.0, 0])
            wsum = (self._reaction_weighted_sum - aimed_sum) + mine[0]
            count = (self._total_reactions - aimed_count) + int(mine[1])
            if count <= 0:
                return 0, 0
            return max(-10, min(10, round(wsum * 1.5))), count

    # ------------------------------------------------------------------
    # Live Comments / Recados
    # ------------------------------------------------------------------

    def send_comment(
        self, text: str, sender: str = "Convidado", client_key: str = "", is_admin: bool = False
    ) -> dict[str, Any]:
        """Post a live comment to the room (or moderation queue if enabled)."""
        cleaned_text = re.sub(r"\s+", " ", (text or "").strip())[:MAX_COMMENT_LENGTH]
        if not cleaned_text:
            return {"ok": False, "error": "Mensagem vazia"}

        cleaned_sender = (sender or "Convidado").strip()[:30] or "Convidado"
        now = time.monotonic()
        rate_key = client_key or cleaned_sender.lower()

        with self._lock:
            if not is_admin:
                last = self._last_comment_at.get(rate_key, 0.0)
                if now - last < COMMENT_COOLDOWN_S:
                    return {"ok": False, "error": "Envie uma mensagem por vez"}
                self._last_comment_at[rate_key] = now

            approved = is_admin or not self.moderate_comments
            entry = CommentEntry(
                id=str(uuid.uuid4())[:8],
                sender=cleaned_sender,
                text=cleaned_text,
                timestamp=time.time(),
                approved=approved,
            )
            if approved:
                self._comments.append(entry)
                if len(self._comments) > MAX_RECENT_COMMENTS:
                    self._comments = self._comments[-MAX_RECENT_COMMENTS:]
            else:
                self._pending_comments.append(entry)
                if len(self._pending_comments) > MAX_RECENT_COMMENTS:
                    self._pending_comments = self._pending_comments[-MAX_RECENT_COMMENTS:]

        if approved:
            payload = {**entry.to_dict(), "show_on_tv": self.show_comments_on_tv}
            self._emit("party_comment", payload)
        else:
            self._emit("party_comment_pending", entry.to_dict())

        return {"ok": True, "comment": entry.to_dict(), "pending": not approved}

    def approve_comment(self, comment_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = None
            for i, entry in enumerate(self._pending_comments):
                if entry.id == comment_id:
                    found = self._pending_comments.pop(i)
                    break
            if found is None:
                return None
            found.approved = True
            self._comments.append(found)
            if len(self._comments) > MAX_RECENT_COMMENTS:
                self._comments = self._comments[-MAX_RECENT_COMMENTS:]

        payload = {**found.to_dict(), "show_on_tv": self.show_comments_on_tv}
        self._emit("party_comment", payload)
        return payload

    def reject_comment(self, comment_id: str) -> bool:
        with self._lock:
            before = len(self._pending_comments)
            self._pending_comments = [c for c in self._pending_comments if c.id != comment_id]
            return len(self._pending_comments) < before

    def clear_comments(self) -> None:
        with self._lock:
            self._comments.clear()
            self._pending_comments.clear()
        self._emit("party_comments_cleared", {})

    def get_comments(self, include_pending: bool = False) -> dict[str, Any]:
        with self._lock:
            result: dict[str, Any] = {
                "comments": [c.to_dict() for c in self._comments[-20:]],
                "moderate_comments": self.moderate_comments,
                "show_comments_on_tv": self.show_comments_on_tv,
            }
            if include_pending:
                result["pending"] = [c.to_dict() for c in self._pending_comments]
            return result

    # ------------------------------------------------------------------
    # Live Audience Voting (1..5 stars -> 0..100 score)
    # ------------------------------------------------------------------

    def cast_vote(self, stars: int, voter_key: str, target: str = "") -> dict[str, Any]:
        """Record or update a 1..5 star vote for the current performance."""
        try:
            stars_int = int(stars)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Nota inválida"}
        stars_int = max(1, min(5, stars_int))
        key = (voter_key or "anon").strip().lower()[:64]

        target = (target or "").strip()[:40]
        with self._lock:
            if target:
                self._target_votes.setdefault(target, {})[key] = stars_int
            else:
                self._votes[key] = stars_int

        summary = self.get_vote_summary()
        self._emit("party_vote_update", summary)
        return {"ok": True, "stars": stars_int, "summary": summary}

    def get_singer_audience(self, singer_id: str) -> tuple[int | None, int]:
        """Audience score for one of several singers: votes for everyone plus those aimed at them."""
        with self._lock:
            stars = list(self._votes.values()) + list(self._target_votes.get(singer_id, {}).values())
        if not stars:
            return None, 0
        return int(max(0, min(100, round(sum(stars) / len(stars) * 20)))), len(stars)

    def get_vote_summary(self) -> dict[str, Any]:
        with self._lock:
            all_stars = list(self._votes.values())
            for tv in self._target_votes.values():
                all_stars.extend(tv.values())
            count = len(all_stars)
            if count == 0:
                return {
                    "votes_count": 0,
                    "average_stars": 0.0,
                    "audience_score": None,
                }
            avg_stars = sum(all_stars) / count
            # Map 1..5 stars -> 20..100
            audience_score = round(avg_stars * 20)
            return {
                "votes_count": count,
                "average_stars": round(avg_stars, 2),
                "audience_score": int(max(0, min(100, audience_score))),
            }

    # ------------------------------------------------------------------
    # Playlists (SQLite persisted)
    # ------------------------------------------------------------------

    def list_playlists(self) -> list[dict[str, Any]]:
        rows = self.db.query(
            """
            SELECT p.id, p.name, p.description, p.created_by, p.created_at,
                   COUNT(i.id) AS item_count
            FROM playlists p
            LEFT JOIN playlist_items i ON i.playlist_id = p.id
            GROUP BY p.id
            ORDER BY p.updated_at DESC, p.id DESC
            """
        )
        return [dict(r) for r in rows]

    def get_playlist(self, playlist_id: int) -> dict[str, Any] | None:
        rows = self.db.query(
            "SELECT id, name, description, created_by, created_at FROM playlists WHERE id = ?",
            (playlist_id,),
        )
        if not rows:
            return None
        pl = dict(rows[0])
        items = self.db.query(
            """
            SELECT id, playlist_id, song_path, song_title, youtube_id, position, created_at
            FROM playlist_items
            WHERE playlist_id = ?
            ORDER BY position ASC, id ASC
            """,
            (playlist_id,),
        )
        pl["items"] = [dict(i) for i in items]
        return pl

    def create_playlist(self, name: str, description: str = "", created_by: str = "") -> dict[str, Any]:
        clean_name = (name or "").strip()[:80]
        if not clean_name:
            raise ValueError("Nome da playlist é obrigatório")
        clean_desc = (description or "").strip()[:200]
        clean_author = (created_by or "").strip()[:40]
        cur = self.db.execute(
            "INSERT INTO playlists (name, description, created_by) VALUES (?, ?, ?)",
            (clean_name, clean_desc, clean_author),
        )
        playlist_id = int(cur.lastrowid)
        return self.get_playlist(playlist_id) or {"id": playlist_id, "name": clean_name, "items": []}

    def delete_playlist(self, playlist_id: int) -> bool:
        cur = self.db.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        return cur.rowcount > 0

    def add_playlist_item(
        self,
        playlist_id: int,
        song_title: str,
        song_path: str = "",
        youtube_id: str = "",
    ) -> dict[str, Any]:
        pos_row = self.db.query(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM playlist_items WHERE playlist_id = ?",
            (playlist_id,),
        )
        next_pos = int(pos_row[0]["next_pos"]) if pos_row else 0
        cur = self.db.execute(
            """
            INSERT INTO playlist_items (playlist_id, song_path, song_title, youtube_id, position)
            VALUES (?, ?, ?, ?, ?)
            """,
            (playlist_id, song_path or "", song_title.strip()[:200], youtube_id or "", next_pos),
        )
        self.db.execute(
            "UPDATE playlists SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (playlist_id,)
        )
        return {
            "id": int(cur.lastrowid),
            "playlist_id": playlist_id,
            "song_path": song_path or "",
            "song_title": song_title.strip()[:200],
            "youtube_id": youtube_id or "",
            "position": next_pos,
        }

    def remove_playlist_item(self, playlist_id: int, item_id: int) -> bool:
        cur = self.db.execute(
            "DELETE FROM playlist_items WHERE id = ? AND playlist_id = ?",
            (item_id, playlist_id),
        )
        return cur.rowcount > 0

    def enqueue_playlist(self, playlist_id: int, karaoke: Any, user: str = "Playlist", shuffle: bool = False) -> dict[str, Any]:
        """Enqueue all available local songs from a playlist (and trigger YT download if needed)."""
        pl = self.get_playlist(playlist_id)
        if not pl:
            return {"ok": False, "error": "Playlist não encontrada", "added": 0, "queued_downloads": 0}

        items = list(pl["items"])
        if shuffle:
            random.shuffle(items)

        added = 0
        downloads = 0
        for item in items:
            path = item.get("song_path") or ""
            yt_id = item.get("youtube_id") or ""
            if path and os.path.isfile(path):
                ok, _msg = karaoke.queue_manager.enqueue(path, user)
                if ok:
                    added += 1
            elif yt_id:
                # Check if already downloaded in library
                existing = karaoke.db.get_paths_by_youtube_ids([yt_id]).get(yt_id)
                if existing and os.path.isfile(existing):
                    ok, _msg = karaoke.queue_manager.enqueue(existing, user)
                    if ok:
                        added += 1
                else:
                    stream_online = False
                    if hasattr(karaoke, "preferences") and karaoke.preferences is not None:
                        pref_val = karaoke.preferences.get_or_default("stream_online_mode")
                        if isinstance(pref_val, bool):
                            stream_online = pref_val
                    if stream_online:
                        ok, _msg = karaoke.queue_manager.enqueue(
                            make_yt_stream_uri(yt_id, item.get("song_title") or ""), user
                        )
                        if ok:
                            added += 1
                    else:
                        karaoke.download_video(
                            f"https://www.youtube.com/watch?v={yt_id}",
                            enqueue=True,
                            user=user,
                            title=item.get("song_title") or yt_id,
                        )
                        downloads += 1

        return {"ok": True, "added": added, "queued_downloads": downloads, "playlist_name": pl["name"]}

    # ------------------------------------------------------------------
    # Score Persistence, Leaderboard & Tournament
    # ------------------------------------------------------------------

    def start_tournament(self, name: str) -> dict[str, Any]:
        clean = (name or "Torneio Palco Livre").strip()[:60]
        now_utc = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        with self._lock:
            self.tournament_name = clean
            self.tournament_started_at = now_utc
        payload = {"tournament_name": clean, "started_at": now_utc}
        self._emit("party_tournament_update", payload)
        return payload

    def end_tournament(self) -> None:
        with self._lock:
            self.tournament_name = ""
            self.tournament_started_at = None
        self._emit("party_tournament_update", {"tournament_name": "", "started_at": None})

    def record_performance_score(
        self,
        *,
        playback_id: str | None,
        session_name: str,
        singer_name: str,
        song_title: str,
        youtube_id: str,
        total_score: int,
        mic_score: int | None,
        audience_score: int | None,
        reaction_bonus: int,
        mode: str,
        votes_count: int,
        reactions_count: int,
        used_mic: bool,
        used_reference: bool,
        duet_partner: str = "",
        use_duet: bool = True,
    ) -> dict[str, Any]:
        """Persist a completed performance's score breakdown.

        use_duet=False saves the row for one singer of a group, ignoring the
        single "duet partner" field.
        """
        singer = (singer_name or "Cantor").strip()[:60]
        partner = (duet_partner or (self.get_duet_partner() if use_duet else "") or "").strip()[:60]
        is_duet = 1 if partner else 0
        display_singer = f"{singer} & {partner}" if is_duet else singer
        song_title = clean_karaoke_title(song_title or "Música") or "Música"

        cur = self.db.execute(
            """
            INSERT INTO performance_scores (
                playback_id, session_name, singer_name, duet_partner, is_duet,
                song_title, youtube_id, total_score, mic_score, audience_score,
                reaction_bonus, mode, votes_count, reactions_count,
                used_mic, used_reference
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                playback_id or "",
                session_name or "",
                display_singer,
                partner,
                is_duet,
                song_title or "Música",
                youtube_id or "",
                int(max(0, min(100, total_score))),
                int(mic_score) if mic_score is not None else None,
                int(audience_score) if audience_score is not None else None,
                int(reaction_bonus),
                mode or "party",
                int(votes_count),
                int(reactions_count),
                1 if used_mic else 0,
                1 if used_reference else 0,
            ),
        )
        score_id = int(cur.lastrowid)
        # Clear duet partner after saving so next song starts clean
        if is_duet:
            self.clear_duet_partner()

        record = {
            "id": score_id,
            "singer_name": display_singer,
            "duet_partner": partner,
            "is_duet": bool(is_duet),
            "song_title": song_title,
            "total_score": int(max(0, min(100, total_score))),
            "mic_score": mic_score,
            "audience_score": audience_score,
            "reaction_bonus": reaction_bonus,
            "mode": mode,
            "votes_count": votes_count,
            "reactions_count": reactions_count,
            "used_mic": used_mic,
            "used_reference": used_reference,
        }
        self._emit("party_score_recorded", record)
        return record

    def get_leaderboard(self, tournament_only: bool = False, limit: int = 20) -> dict[str, Any]:
        """Return top singers, top individual scores, duets, and recent history."""
        where = ""
        params: tuple = ()
        if tournament_only and self.tournament_started_at:
            where = "WHERE created_at >= ?"
            params = (self.tournament_started_at,)

        top_singers = [
            dict(r)
            for r in self.db.query(
                f"""
                SELECT singer_name,
                       COUNT(*) AS performances,
                       MAX(total_score) AS best_score,
                       ROUND(AVG(total_score), 1) AS avg_score,
                       SUM(reactions_count) AS total_reactions
                FROM performance_scores
                {where}
                GROUP BY LOWER(singer_name)
                ORDER BY best_score DESC, avg_score DESC, performances DESC
                LIMIT ?
                """,
                params + (limit,),
            )
        ]

        top_performances = [
            {**dict(r), "song_title": clean_karaoke_title(r["song_title"]) or r["song_title"]}
            for r in self.db.query(
                f"""
                SELECT id, singer_name, song_title, total_score, mic_score,
                       audience_score, reaction_bonus, mode, is_duet,
                       votes_count, reactions_count, used_mic, used_reference,
                       datetime(created_at, 'localtime') AS created_at
                FROM performance_scores
                {where}
                ORDER BY total_score DESC, created_at DESC
                LIMIT ?
                """,
                params + (limit,),
            )
        ]

        recent = [
            {**dict(r), "song_title": clean_karaoke_title(r["song_title"]) or r["song_title"]}
            for r in self.db.query(
                f"""
                SELECT id, singer_name, song_title, total_score, mic_score,
                       audience_score, reaction_bonus, mode, is_duet,
                       votes_count, reactions_count, used_mic, used_reference,
                       datetime(created_at, 'localtime') AS created_at
                FROM performance_scores
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                params + (limit,),
            )
        ]

        return {
            "tournament_name": self.tournament_name,
            "tournament_started_at": self.tournament_started_at,
            "top_singers": top_singers,
            "top_performances": top_performances,
            "recent": recent,
        }

    # ------------------------------------------------------------------
    # Singer Photo Snapshots (VS Karaoke 5.0 "Modo Foto")
    # ------------------------------------------------------------------

    def _photos_dir(self) -> str:
        path = os.path.join(self._data_dir, "photos")
        os.makedirs(path, exist_ok=True)
        return path

    def save_photo(self, data_url: str, singer_name: str = "Cantor", score: int | None = None) -> dict[str, Any]:
        """Save a base64 JPEG/PNG webcam snapshot locally."""
        if not data_url or "," not in data_url:
            return {"ok": False, "error": "Imagem inválida"}
        header, encoded = data_url.split(",", 1)
        ext = "png" if "image/png" in header else "jpg"
        try:
            raw = base64.b64decode(encoded)
        except Exception:
            return {"ok": False, "error": "Falha ao decodificar imagem"}

        if len(raw) > 5 * 1024 * 1024:
            return {"ok": False, "error": "Imagem muito grande (máx 5MB)"}

        safe_singer = re.sub(r"[^A-Za-z0-9_-]+", "_", singer_name or "cantor")[:24]
        stamp = time.strftime("%Y%m%d_%H%M%S")
        score_tag = f"_nota{int(score)}" if score is not None else ""
        filename = f"{stamp}_{safe_singer}{score_tag}.{ext}"
        full_path = os.path.join(self._photos_dir(), filename)
        with open(full_path, "wb") as f:
            f.write(raw)

        return {"ok": True, "filename": filename, "path": full_path}

    def list_photos(self, limit: int = 24) -> list[str]:
        pdir = self._photos_dir()
        files = [
            f
            for f in os.listdir(pdir)
            if f.lower().endswith((".jpg", ".jpeg", ".png"))
        ]
        files.sort(reverse=True)
        return files[:limit]

    # ------------------------------------------------------------------
    # Full Live Snapshot
    # ------------------------------------------------------------------

    def get_state(self, include_pending: bool = False) -> dict[str, Any]:
        bonus, total_reactions = self.get_reaction_bonus()
        return {
            "reactions_palette": REACTIONS,
            "total_reactions": total_reactions,
            "reaction_bonus": bonus,
            "votes": self.get_vote_summary(),
            "duet_partner": self.get_duet_partner(),
            "show_reactions_on_tv": self.show_reactions_on_tv,
            "tournament_name": self.tournament_name,
            **self.get_comments(include_pending=include_pending),
        }
