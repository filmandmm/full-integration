"""Assemble the current personal dataset from: export (snapshot) + RSS (recent) + in-app feedback."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd

from . import rss
from .catalog import cat_key, load_catalog
from .config import PATHS
from .ingest import Export, film_key, film_table, load_export

FEEDBACK_FILE = PATHS.state / "feedback.jsonl"


def load_feedback() -> list[dict]:
    if not FEEDBACK_FILE.exists():
        return []
    out = []
    for line in FEEDBACK_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def replay_feedback(events: list[dict] | None = None) -> list[dict]:
    """The feedback log with every ``undo`` applied: an undo removes all earlier events for that film, the same way
    the app replays its own event list. Everything that reads feedback.jsonl goes through this, so an undone
    rating or dismissal never leaks into training, the seen set or autopilot's exclusions."""
    out: list[dict] = []
    for e in load_feedback() if events is None else events:
        if not isinstance(e, dict):
            continue
        if e.get("type") == "undo":
            tid = e.get("tmdb_id")
            out = [x for x in out if x.get("tmdb_id") != tid]
        else:
            out.append(e)
    return out


def append_feedback(events: list[dict]) -> int:
    allowed = {"rate", "not_interested", "seen", "want", "explanation_wrong", "unwant", "undo"}
    n = 0
    with FEEDBACK_FILE.open("a", encoding="utf-8") as f:
        for e in events:
            if e.get("type") not in allowed or not isinstance(e.get("tmdb_id"), int):
                continue
            if e["type"] == "rate":
                r = e.get("rating")
                if not isinstance(r, (int, float)) or not (0.5 <= r <= 5) or (r * 2) % 1:
                    continue
            e = {k: e[k] for k in ("type", "tmdb_id", "media_type", "rating", "reason", "ts", "title", "note",
                                   "rewatch", "date") if k in e}
            if "note" in e:
                e["note"] = str(e["note"])[:5000]
            e.setdefault("ts", datetime.now(timezone.utc).isoformat())
            f.write(json.dumps(e) + "\n")
            n += 1
    return n


def build(ex: Export | None = None, matches: pd.DataFrame | None = None) -> tuple[pd.DataFrame, Export]:
    ex = ex or load_export()
    films = film_table(ex)
    films["source"] = "export"
    if matches is None:
        from .catalog import load_matches
        matches = load_matches()
    m = matches.set_index("key")
    films["tmdb_id"] = films["key"].map(m["tmdb_id"]) if len(m) else None
    films["media_type"] = films["key"].map(m["media_type"]) if len(m) else None
    films["match_conf"] = films["key"].map(m["confidence"]) if "confidence" in m else None

    # ---- RSS: newer entries override / extend the export snapshot -----------------------
    export_date = pd.to_datetime(films["rating_date"]).max()
    r = rss.load()
    if len(r):
        r["watched_date"] = pd.to_datetime(r["watched_date"])
        r = r.sort_values("watched_date")
        for e in r.itertuples():
            idx = films.index[films["key"] == e.key]
            if len(idx) == 0 and pd.notna(e.tmdb_id):
                idx = films.index[(films["tmdb_id"] == e.tmdb_id) & (films["media_type"] == e.media_type)]
            newer = pd.isna(export_date) or e.watched_date > export_date
            if len(idx):
                i = idx[0]
                if pd.isna(films.at[i, "tmdb_id"]) and pd.notna(e.tmdb_id):
                    films.at[i, "tmdb_id"], films.at[i, "media_type"] = int(e.tmdb_id), e.media_type
                if newer and pd.notna(e.rating):
                    films.at[i, "rating"] = e.rating
                    films.at[i, "rating_date"] = e.watched_date.strftime("%Y-%m-%d")
                    films.at[i, "source"] = "rss"
            elif newer:
                films.loc[len(films)] = {
                    "key": e.key, "name": e.name, "year": str(e.year), "uri": e.link, "rating": e.rating,
                    "rating_date": e.watched_date.strftime("%Y-%m-%d"), "first_watch": e.watched_date,
                    "last_watch": e.watched_date, "view_date": e.watched_date, "view_date_source": "rss",
                    "n_views": 1, "n_rewatch": int(e.rewatch), "tags": "", "theatrical": False, "favorite": False,
                    "review": "", "on_watchlist_export": False, "tmdb_id": e.tmdb_id, "media_type": e.media_type,
                    "source": "rss", "match_conf": 1.0,
                }

    # ---- in-app feedback: ratings and "already seen" ------------------------------------
    cat = load_catalog()
    for e in replay_feedback():
        if e.get("type") not in ("rate", "seen") or e.get("tmdb_id") is None:
            continue
        tid, media = e["tmdb_id"], e.get("media_type", "movie")
        idx = films.index[(films["tmdb_id"] == tid) & (films["media_type"] == media)]
        ts = pd.to_datetime(e.get("ts"), utc=True).tz_localize(None)
        when = pd.to_datetime(e.get("date")) if e.get("date") else ts
        if len(idx):
            i = idx[0]
            if e["type"] == "rate":
                films.at[i, "rating"] = e["rating"]
                films.at[i, "rating_date"] = when.strftime("%Y-%m-%d")
                films.at[i, "source"] = "app"
                if e.get("rewatch"):
                    films.at[i, "n_views"] = int(films.at[i, "n_views"] or 0) + 1
                    films.at[i, "n_rewatch"] = int(films.at[i, "n_rewatch"] or 0) + 1
                    films.at[i, "last_watch"] = when
            if e.get("note"):
                prev = films.at[i, "review"] if isinstance(films.at[i, "review"], str) else ""
                films.at[i, "review"] = (prev + "\n\n" + e["note"]).strip()
            continue
        c = cat.get(cat_key(media, tid), {})
        films.loc[len(films)] = {
            "key": film_key(c.get("title", e.get("title", "")), c.get("year", "")), "name": c.get("title", e.get("title", "")),
            "year": c.get("year", ""), "uri": "", "rating": e.get("rating") if e["type"] == "rate" else None,
            "rating_date": when.strftime("%Y-%m-%d"), "first_watch": when, "last_watch": when, "view_date": when,
            "view_date_source": "app", "n_views": 1, "n_rewatch": 0, "tags": "", "theatrical": False,
            "favorite": False, "review": e.get("note", ""), "on_watchlist_export": False, "tmdb_id": tid, "media_type": media,
            "source": "app", "match_conf": 1.0,
        }
    films["view_date"] = pd.to_datetime(films["view_date"])
    films["tmdb_id"] = pd.to_numeric(films["tmdb_id"], errors="coerce")
    films["rating"] = pd.to_numeric(films["rating"], errors="coerce")
    films["match_conf"] = pd.to_numeric(films["match_conf"], errors="coerce")
    return films, ex


def dismissed_ids() -> dict[int, str]:
    """tmdb ids the user marked not-interested / seen (removed from recommendations)."""
    out: dict[int, str] = {}
    for e in replay_feedback():
        if e.get("type") in ("not_interested", "seen"):
            out[e["tmdb_id"]] = e.get("reason") or e["type"]
    return out
