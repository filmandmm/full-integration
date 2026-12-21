"""Did the picks work? Remembers every film the app put in front of you and scores each list once you rate them.

Next, Discover, Genres and autopilot rank films with rules set by hand, and nothing checked those rules against what
you thought of the films. Now each list you open is written down with the rating the model expected (first showing of
each day), and every retrain compares them with the ratings you gave afterwards: how many you liked, how far off the
forecast was, and whether the list beat your usual average. The result is on the Lab page and in data/out/lists.json.

Where a list has proved itself, the app acts on it: once ORDER_MIN of a Next row's films are rated, rows that work
better for you come first (best_first). It never hides a list, and rules you set by hand stay as they are.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time

from .config import PATHS

LOG = logging.getLogger(__name__)
PRIOR = 8              # a list counts as average until about this many of its films are rated
ORDER_MIN = 8
ORDER_GAP = 0.25       # stars a row must be ahead by before the order changes
GENRE_TOP = 40         # a genre page holds 150 films; only the ones near the top were really put forward
RESULTS = "lists.json"
_C: dict = {"t": None, "d": {}}
NEXT = {"similar": "Close match", "flip": "Complete 180", "inspired": "Inspired picks", "reliable": "Reliable and easy"}


def _db():
    from .acquire import jobs
    return jobs._db()


def note(rows: list[tuple[str, dict]], avg: float | None = None, now: float | None = None) -> int:
    """Write down (list name, film) pairs in the order shown. Never raises: a page must not fail because of this."""
    from .acquire import store
    now = now or time.time()
    day, pos, out = time.strftime("%Y-%m-%d", time.localtime(now)), {}, []
    for name, f in rows:
        pos[name] = pos.get(name, 0) + 1
        if f.get("id") and f.get("mu") is not None:
            out.append((day, int(f["id"]), name, pos[name], float(f["mu"]), avg, now))
    try:
        with store.connect(_db(), write=True) as con:
            con.executemany("INSERT OR IGNORE INTO shown(day, tmdb, list, pos, mu, avg, t) VALUES(?, ?, ?, ?, ?, ?, ?)", out)
        return len(out)
    except (sqlite3.Error, OSError) as e:
        LOG.warning("couldn't record what was shown: %s", e)
        return 0


def _avg() -> float | None:
    from . import nextup
    v = nextup._embeddings().get("b_now")
    return float(v) if v is not None else None


def page(kind: str, r: dict, owned: bool = False) -> None:
    """Record one answer of the Next, Discover or genre pages. Rewatch rows are films you know, so they're left out."""
    try:
        where = "In my Plex" if owned else None
        if kind == "next":
            rows = [(where or f"Next: {NEXT[x['lane']]}", x) for x in r.get("items") or [] if x.get("lane") in NEXT]
        elif kind == "discover":
            secs = dict(r.get("secs") or [])
            rows = [(where or f"Discover: {secs.get(L['sec'], L['sec'])}", x) for L in r.get("lanes") or []
                    if not L.get("seen") for x in L["items"]]
        elif kind == "genre":
            rows = [(where or f"Genre: {r.get('label') or r.get('g')}", x) for x in (r.get("recs") or [])[:GENRE_TOP]]
        else:
            rows = [(where or "Discover: Search and surprise", x) for x in [*(r.get("items") or []), r.get("item")] if x]
        if rows:
            note(rows, _avg())
    except Exception as e:
        LOG.warning("couldn't record the %s page: %s", kind, e)


def _autopilot() -> list[dict]:
    """Autopilot kept its own history with the forecast from the start, so its picks count from day one. Films from
    your own list have no forecast; they count for how you liked them only."""
    from .acquire import store
    try:
        st = store.load_autopilot(_db()) or {}
    except (sqlite3.Error, ValueError):
        return []
    return [{"tmdb": int(h["tmdb"]), "list": "Autopilot", "mu": h.get("mu"), "avg": None, "t": float(h["t"])}
            for h in st.get("history") or [] if h.get("tmdb") and h.get("t")]


def _rows() -> list[dict]:
    from .acquire import store
    try:
        with store.connect(_db()) as con:
            got = [dict(r) for r in con.execute("SELECT tmdb, list, mu, avg, t FROM shown")]
    except sqlite3.Error as e:
        LOG.warning("couldn't read what was shown: %s", e)
        got = []
    return got + _autopilot()


def _score(xs: list[dict], base: float) -> dict:
    """``base`` = your average rating, for films shown without one."""
    n = len(xs)
    gain = [x["rating"] - (x["avg"] if x["avg"] is not None else base) for x in xs]
    f = [x for x in xs if x["mu"] is not None]
    return {"rated": n, "avg": round(sum(x["rating"] for x in xs) / n, 2),
            "liked": round(sum(x["rating"] >= 4 for x in xs) / n, 3), "lift": round(sum(gain) / (n + PRIOR), 3),
            "error": round(sum(abs(x["rating"] - x["mu"]) for x in f) / len(f), 3) if f else None}


def outcomes(films_df) -> dict:
    """Each list against the ratings you gave after it showed the film (the latest showing before you watched it)."""
    import pandas as pd
    shown = _rows()
    r = films_df.dropna(subset=["tmdb_id", "rating"])
    r = r[r["media_type"] == "movie"] if "media_type" in r else r
    when = pd.to_datetime(r["last_watch"]).fillna(pd.to_datetime(r["rating_date"]))
    rated = {int(i): (float(x), w) for i, x, w in zip(r["tmdb_id"], r["rating"], when) if pd.notna(w)}
    if not shown:
        return {"lists": [], "since": None}
    base = float(r["rating"].mean()) if len(r) else 3.0
    since = min(x["t"] for x in shown)
    # Letterboxd gives a day, not an hour: a film watched the day it was shown counts
    shown_day = lambda x: pd.Timestamp(time.strftime("%Y-%m-%d", time.localtime(x["t"])))
    best: dict[tuple, dict] = {}
    films: dict[str, set] = {}
    for x in shown:
        films.setdefault(x["list"], set()).add(x["tmdb"])
        got = rated.get(x["tmdb"])
        if not got or shown_day(x) > got[1].normalize():
            continue
        k = (x["list"], x["tmdb"])
        if k not in best or x["t"] > best[k]["t"]:
            best[k] = {**x, "rating": got[0]}
    lists = []
    for name, ids in films.items():
        xs = [v for (n, _), v in best.items() if n == name]
        lists.append({"list": name, "shown": len(ids), **(_score(xs, base) if xs else {"rated": 0})})
    lists.sort(key=lambda d: (-d["rated"], -d["shown"], d["list"]))
    one: dict[int, dict] = {}                          # a film on several lists counts once in the total
    for v in best.values():
        if v["tmdb"] not in one or (v["mu"] is not None, v["t"]) > (one[v["tmdb"]]["mu"] is not None, one[v["tmdb"]]["t"]):
            one[v["tmdb"]] = v
    day0 = shown_day({"t": since})
    own = [x for i, (x, w) in rated.items() if w.normalize() >= day0 and i not in one]
    return {"since": str(day0.date()), "lists": lists, "all": _score(list(one.values()), base) if one else {"rated": 0},
            "own": {"rated": len(own), "avg": round(sum(own) / len(own), 2), "liked": round(sum(x >= 4 for x in own) / len(own), 3)}
            if own else {"rated": 0}}


def save(res: dict) -> None:
    from .io_utils import write_json_atomic
    write_json_atomic(PATHS.out / RESULTS, res)


def _results() -> dict:
    f = PATHS.out / RESULTS
    try:
        t = f.stat().st_mtime
        if _C["t"] != t:
            _C.update(t=t, d={x["list"]: x for x in json.loads(f.read_text(encoding="utf-8")).get("lists", [])})
        return _C["d"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def best_first(order: list[str]) -> list[str]:
    """Next's rows, the usual order kept unless a later row has clearly worked better than the one before it."""
    d = _results()

    def lift(tier):
        x = d.get(f"Next: {NEXT.get(tier)}") or {}
        return float(x.get("lift") or 0) if (x.get("rated") or 0) >= ORDER_MIN else None
    out = list(order)
    for _ in out:
        for k in range(len(out) - 1):
            a, b = lift(out[k]), lift(out[k + 1])
            if a is not None and b is not None and b - a >= ORDER_GAP:
                out[k], out[k + 1] = out[k + 1], out[k]
    return out
