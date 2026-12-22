"""Plex autopilot: fills your Plex library from your recommendations, on its own, with variety.

It keeps a *shelf*: ``shelf`` (default 10) of its picks waiting in Plex, unwatched. Every 5 minutes (when
switched on) it counts the shelf; when you watch or delete one, the next pick goes through the normal Add to
Plex pipeline (search → TorBox → Plex folder → English subtitles → Plex scan), as long as the movies drive
keeps ``min_free_gb`` free after it lands and the film is under ``max_gb``.

Which film is "next" (``plan``):
  1. candidates are your unseen recommendations (the model's predicted rating, ``mu``), above a quality floor,
     minus anything already in Plex, already tried, or marked *not interested*;
  2. they're picked greedily by *maximal marginal relevance*: predicted rating, minus how much each film repeats
     what this batch and the last 30 autopilot adds already cover (same director, country, decade, language,
     genres), plus a bonus for what your Plex library has little of (a country with no films yet scores higher).
  ``variety`` (0–1) sets how hard that trade is pushed; 0.6 means a 4.3★ film from a country you have plenty
  of will usually lose to a 4.1★ one from a country you have none of.

Guardrails (all editable in the app, saved in the state database data/state/cinema.db; the old
data/state/autopilot.json is imported once and kept as an archive): shelf size, size cap per film,
minimum free space left on the movies drive, at most N autopilot downloads at once.
"""
from __future__ import annotations

import json
import logging
import os
import math
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

from ..config import PATHS
from ..io_utils import backup_path
from . import hold, jobs, store
from . import load as pc
from .settings import load

STATE = PATHS.state / "autopilot.json"
POOL = PATHS.out / "autopilot_pool.json"
DEFAULTS = {"enabled": False, "shelf": 10, "max_gb": 35.0, "min_free_gb": 50.0, "max_active": 4,
            "variety": 0.6, "min_stars": 3.0, "include_watchlist": True,
            "target_tb": 0.0,                # stop once the movies drive holds this much (0 = only min_free_gb decides)
            "night_from": 0, "night_to": 8,  # overnight on the PC's clock, 12am to 8am (equal hours = no overnight)
            "night_max_active": 4}           # downloads at once overnight, for autopilot and for copies to the PC
FILL = PATHS.state / "fill_list.json"        # films to load first, in this order (you've seen this list)
OLD = PATHS.state / "old_drive.json"         # films kept on a drive that's put away: never fetched again
CHECK_EVERY = 5 * 60
MOST = 10                                    # downloads at once, at most: TorBox Pro's slots
_LOCK = threading.RLock()
_T = {"thread": None, "last_run": None, "last_msg": "", "lib": None, "lib_t": 0.0}
LOG = logging.getLogger(__name__)


class StateCorrupt(RuntimeError):
    """autopilot.json is damaged and no good backup exists: refuse to overwrite it with empty defaults."""


# ---------------------------------------------------------------------------------------------- state
def _load_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def _db() -> Path:
    return store.db_for(STATE)


def _import(con, src: Path) -> bool:
    """One-time import of autopilot.json (its backup if a crash damaged it). The damaged original is copied aside to
    ``.corrupt`` once, and never changed."""
    d = _read_json()
    if not isinstance(d, dict) or d.get("_corrupt"):
        return False
    try:
        _load_json(STATE)
    except ValueError:
        aside = STATE.with_name(STATE.name + ".corrupt")
        if not aside.exists():
            try:
                aside.write_bytes(STATE.read_bytes())
            except OSError:
                pass
    except OSError:
        pass
    return store.import_autopilot_json(con, src, read=lambda: d)


def _read() -> dict:
    """The saved state: from the database, after importing autopilot.json if it is new or has changed. With nothing
    in the database, the old file's rules apply (a damaged file with no usable backup is reported as damaged)."""
    try:
        store.ensure_imported(_db(), "autopilot", STATE, _import)
        d = store.load_autopilot(_db())
        if d is not None:
            return d
    except Exception as e:     # database unreadable: fall back to the file
        LOG.warning("autopilot state database unreadable (%s); reading %s", e, STATE.name)
    return _read_json()


def _read_json() -> dict:
    """autopilot.json itself. A damaged file (a crash mid-write) falls back to ``autopilot.json.backup``; when neither
    parses, the history is reported as damaged instead of silently starting from nothing."""
    if not STATE.exists():
        return {}
    try:
        d = _load_json(STATE)
        if isinstance(d, dict):
            return d
        raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        bak = backup_path(STATE)
        try:
            d = _load_json(bak)
            if not isinstance(d, dict):
                raise ValueError("not a JSON object")
            LOG.warning("autopilot state %s is damaged (%s); using the backup %s", STATE.name, e, bak.name)
            return d
        except (OSError, ValueError):
            LOG.warning("autopilot state %s is damaged (%s) and no usable backup exists; "
                        "acquisition history is kept as it is and nothing will overwrite it", STATE.name, e)
            return {"_corrupt": True}


def state() -> dict:
    s = _read()
    out = {"settings": {**DEFAULTS, **(s.get("settings") or {})}, "history": s.get("history") or []}
    _night(out["settings"])
    if s.get("_corrupt"):
        out["_corrupt"] = True
        out["settings"]["enabled"] = False      # nothing runs on made-up defaults
    return out


def _unrecoverable() -> bool:
    """Nothing saved in the database, and the old state file exists but neither it nor its backup parses."""
    try:
        if store.load_autopilot(_db()) is not None:
            return False
    except Exception:
        pass
    if not STATE.exists():
        return False
    for p in (STATE, backup_path(STATE)):
        try:
            if isinstance(_load_json(p), dict):
                return False
        except (OSError, ValueError):
            continue
    return True


def _write(st: dict) -> None:
    if st.get("_corrupt") or _unrecoverable():
        raise StateCorrupt(f"{STATE} is damaged and has no usable backup; not overwriting it with defaults "
                           "(fix or remove the file to start fresh)")
    store.ensure_imported(_db(), "autopilot", STATE, _import)     # never let a later import undo this write
    store.save_autopilot(_db(), {k: v for k, v in st.items() if k != "_corrupt"})


def update_settings(new: dict) -> dict:
    with _LOCK:
        st = state()
        cur = st["settings"]
        for k, v in (new or {}).items():
            if k not in DEFAULTS:
                continue
            d = DEFAULTS[k]
            cur[k] = bool(v) if isinstance(d, bool) else type(d)(v)
        cur.pop("per_day", None)
        cur["shelf"] = max(0, min(1000, int(cur["shelf"])))   # free space (min_free_gb) is the real limit
        cur["variety"] = max(0.0, min(1.0, float(cur["variety"])))
        cur["max_active"] = max(1, min(MOST, int(cur["max_active"])))         # TorBox Pro has 10 download slots
        cur["night_max_active"] = max(1, min(MOST, int(cur["night_max_active"])))
        for k in ("night_from", "night_to"):
            cur[k] = int(cur[k]) % 24
        _night(cur)
        _write(st)
        return st


def _night(S: dict) -> None:
    """Hand the daytime number and the overnight window to the copy lanes, which read them many times a minute."""
    try:
        pc.set_night(S["night_from"], S["night_to"], S["night_max_active"])
        pc.set_day(S["max_active"])
    except (KeyError, TypeError, ValueError):
        pass


def max_active(S: dict, now: float | None = None) -> int:
    """Autopilot downloads allowed on their way at once: the usual number, or the overnight one when it's higher."""
    return max(S["max_active"], S["night_max_active"]) if pc.is_night(now) else S["max_active"]


# ---------------------------------------------------------------------------------------------- inputs
def _pool() -> list[dict]:
    rows = _pool_raw()
    for r in rows:                      # years arrive as text from some sources
        try:
            r["y"] = int(str(r.get("y") or "")[:4]) if r.get("y") else None
        except ValueError:
            r["y"] = None
    return rows


def _pool_raw() -> list[dict]:
    if POOL.exists():
        try:
            return json.loads(POOL.read_text(encoding="utf-8"))
        except Exception:
            pass
    # older bundles: build it from the app bundle (top unseen pool) plus cached TMDB details
    if not PATHS.bundle.exists():
        return []
    b = json.loads(PATHS.bundle.read_text(encoding="utf-8"))
    P = (b.get("device") or {}).get("pool") or {}
    films = b.get("films") or {}
    wl = {it["id"] for it in (b.get("feed") or {}).get("your_watchlist", [])}
    rows = [{"id": i, "t": t, "y": y, "p": p, "mu": mu, "lo": lo, "hi": hi, "wl": i in wl}
            for i, t, y, p, mu, lo, hi in zip(P.get("ids", []), P.get("t", []), P.get("y", []), P.get("p", []),
                                              P.get("mu", []), P.get("lo", []), P.get("hi", []))]
    rows.sort(key=lambda r: -r["mu"])
    rows = rows[:600]
    tm = None
    for r in rows:
        f = films.get(str(r["id"])) or films.get(r["id"])
        if f:
            r.update(g=f.get("g") or [], c=f.get("c") or [], l=f.get("l"), rt=f.get("rt"), ot=f.get("ot"),
                     dir=(f.get("crew") or {}).get("director", [])[:2])
            continue
        try:
            if tm is None:
                from ..tmdb import TMDB
                tm = TMDB()
            d = tm.get(f"/movie/{r['id']}", append_to_response="credits") or {}
            r.update(g=[g["name"] for g in d.get("genres", [])][:4],
                     c=[c["iso_3166_1"] for c in d.get("production_countries", [])][:3],
                     l=d.get("original_language"), rt=d.get("runtime"), ot=d.get("original_title"),
                     dir=[c["name"] for c in (d.get("credits") or {}).get("crew", []) if c.get("job") == "Director"][:2])
        except Exception:
            r.update(g=[], c=[], l=None, dir=[])
    return rows


def _excluded_ids() -> set[int]:
    """Films you dismissed, marked seen or rated in the app, with undone events taken back out."""
    from ..nextup import feedback_ids
    return feedback_ids(("not_interested", "seen", "rate"))


def _old_drive() -> set[int]:
    try:
        return {int(i) for i in json.loads(OLD.read_text(encoding="utf-8"))["tmdb"]}
    except (OSError, ValueError, KeyError):
        return set()


def _next_listed(st: dict) -> dict | None:
    """The next film on your list that isn't in Plex, watched, on the old drive or already tried."""
    try:
        films = json.loads(FILL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from .. import nextup
    lib = library()
    skip = ({h["tmdb"] for h in st["history"]} | {j["tmdb"] for j in jobs.list_jobs() if j["status"] not in ("cancelled", "failed")}
            | lib["tmdb"] | nextup.seen_strict() | _excluded_ids() | _old_drive())
    return next((f for f in films if f["id"] not in skip and not played(lib, f.get("t"), f.get("y"))), None)


def _on_disk(m: dict, roots: dict) -> bool:
    """False when every copy Plex lists sits on a drive this PC no longer has (a dead or unplugged external)."""
    files = [p.get("file") or "" for x in m.get("Media", []) for p in x.get("Part", [])]
    if os.name != "nt" or not files:
        return True
    for f in files:
        drive = os.path.splitdrive(f)[0].upper()
        if not (len(drive) == 2 and drive[1] == ":"):
            return True                       # a network or container path: can't judge it from here
        if roots.setdefault(drive, os.path.exists(drive + os.sep)):
            return True
    return False


def plex_link(lib: dict, tmdb_id: int) -> str | None:
    """Plex Web deep link to an owned film (opens the Plex app on a phone that has it)."""
    from urllib.parse import quote
    rk = (lib.get("rating_keys") or {}).get(int(tmdb_id))
    if not rk or not lib.get("machine"):
        return None
    return f"https://app.plex.tv/desktop/#!/server/{lib['machine']}/details?key={quote('/library/metadata/' + str(rk), safe='')}"


def owned_unwatched(lib: dict | None = None) -> set[int]:
    """Films in your Plex that you haven't watched (neither in Plex nor on Letterboxd)."""
    lib = lib if lib is not None else library()
    try:
        from .. import nextup
        seen = nextup._seen()
    except Exception:
        seen = set()
    return set(lib.get("tmdb") or ()) - set(lib.get("watched") or ()) - seen


def played(lib: dict, title: str | None, year: int | None) -> bool:
    """Is this film in Plex's play history? By title and year (a year apart at most), because the history doesn't say
    which film in your library a play belongs to. Raises when the history couldn't be read, so nothing is fetched on a guess."""
    keys = lib.get("watched_keys", {})
    if keys is None:
        raise RuntimeError("Plex's watch history couldn't be read")
    years = keys.get((title or "").strip().lower()) if title else None
    return years is not None and (not year or None in years or any(abs(y - year) <= 1 for y in years))


def invalidate_library() -> None:
    """Forget the cached Plex library, so the next look sees a film that just finished."""
    _T["lib_t"] = 0.0


def library(force: bool = False) -> dict:
    """What's in the Plex movie libraries: TMDB/IMDb ids, title+year keys and the country/decade/genre mix."""
    if _T["lib"] and not force and time.time() - _T["lib_t"] < 1800:
        return _T["lib"]
    s = load()
    from .plex import Plex
    plex = Plex(s.plex_url, s.plex_token)
    tm, keys, watched, rkeys = set(), set(), set(), {}
    named: list[tuple] = []                 # (tmdb id, title, year) of each film, to look up in the play history
    countries, decades, genres, langs = Counter(), Counter(), Counter(), Counter()
    n = 0
    roots: dict[str, bool] = {}
    for sec in [x for x in plex.sections() if x["type"] == "movie"]:
        d = plex._get(f"/library/sections/{sec['id']}/all", type=1, includeGuids=1) or {}
        for m in (d.get("MediaContainer") or {}).get("Metadata", []):
            if not _on_disk(m, roots):
                continue
            n += 1
            for g in m.get("Guid", []):
                gid = g.get("id", "")
                if gid.startswith("tmdb://") and gid[7:].isdigit():
                    tm.add(int(gid[7:]))
                    if m.get("ratingKey"):
                        rkeys.setdefault(int(gid[7:]), str(m["ratingKey"]))
                    named.append((int(gid[7:]), m.get("title"), m.get("year")))
                    if m.get("viewCount"):
                        watched.add(int(gid[7:]))
            keys.add(((m.get("title") or "").lower(), m.get("year")))
            for c in m.get("Country", []):
                countries[c.get("tag")] += 1
            for g in m.get("Genre", []):
                genres[g.get("tag")] += 1
            if m.get("year"):
                decades[m["year"] // 10 * 10] += 1
    # Plex's play history: a film's own play count stays 0 when you watch as another Plex user, and a deleted
    # film has none, but every play is in the history (2026-12-22: The Proposition and Ravenous were missed).
    seen_keys: dict[str, set] | None = {}    # title -> the years it was played under
    try:
        h = plex._get("/status/sessions/history/all", sort="viewedAt:desc") or {}     # no type=1: Plex then leaves out nearly all plays (2 of 1,059)
        for e in (h.get("MediaContainer") or {}).get("Metadata", []):
            if e.get("type") not in (None, "movie"):
                continue
            y = e.get("year") or str(e.get("originallyAvailableAt") or "")[:4]
            if e.get("title"):
                seen_keys.setdefault(e["title"].strip().lower(), set()).add(int(y) if str(y).isdigit() else None)
        watched |= {i for i, t, y in named if played({"watched_keys": seen_keys}, t, y)}
    except Exception as e:
        seen_keys = None
        LOG.warning("autopilot: couldn't read Plex's watch history: %s", e)
    try:                       # the server's id, for "Play in Plex" links
        machine = ((plex._get("/identity") or {}).get("MediaContainer") or {}).get("machineIdentifier")
    except Exception:
        machine = None
    lib = {"n": n, "tmdb": tm, "keys": keys, "countries": countries, "decades": decades, "genres": genres,
           "watched": watched, "watched_keys": seen_keys, "rating_keys": rkeys, "machine": machine}
    _T.update(lib=lib, lib_t=time.time())
    return lib


# ---------------------------------------------------------------------------------------------- choosing
COUNTRY_NAMES = {"US": "United States of America", "GB": "United Kingdom", "FR": "France", "DE": "Germany",
                 "IT": "Italy", "ES": "Spain", "JP": "Japan", "KR": "South Korea", "CN": "China", "HK": "Hong Kong",
                 "TW": "Taiwan", "IN": "India", "IR": "Iran", "SE": "Sweden", "DK": "Denmark", "NO": "Norway",
                 "FI": "Finland", "PL": "Poland", "RU": "Russia", "SU": "Soviet Union", "BR": "Brazil",
                 "MX": "Mexico", "AR": "Argentina", "CA": "Canada", "AU": "Australia", "PT": "Portugal",
                 "BE": "Belgium", "NL": "Netherlands", "AT": "Austria", "CH": "Switzerland", "TH": "Thailand",
                 "PH": "Philippines", "SN": "Senegal", "TR": "Turkey", "GR": "Greece", "HU": "Hungary",
                 "CZ": "Czech Republic", "RO": "Romania", "IE": "Ireland", "CL": "Chile", "CO": "Colombia"}


def _cname(c: str) -> str:
    return COUNTRY_NAMES.get(c, c)


def _lib_share(lib: dict, kind: str, key) -> float:
    C = lib[kind]
    tot = sum(C.values()) or 1
    if kind == "countries":
        v = max(C.get(key, 0), C.get(_cname(key), 0))
    else:
        v = C.get(key, 0)
    return v / tot


# what share of the autopilot's picks each kind of film should get: plenty to just enjoy, a little slow cinema
MIX = {"Action": .12, "Thriller": .10, "Mystery": .05, "Neo-noir": .05, "Crime": .09, "Horror": .08, "Science Fiction": .10,
       "Adventure": .07, "War": .04, "History": .02, "Fantasy": .02, "In-your-face comedy": .05, "Dark comedy": .04,
       "Big, gripping drama": .05, "Quiet, intimate drama": .02, "Slow cinema": .02, "Romance": .04, "Documentary": .02, "Music-driven": .06}
_KIND: dict[int, str] = {}


def _pages() -> list[dict]:
    """Every pick on the genre pages, best first on each page. They're ranked against your taste inside each genre and
    already leave out anything too obscure to find, so popcorn films stand next to prestige ones instead of below them."""
    try:
        from .. import genres, nextup
        out, had = [], set()
        for g in genres.build()["genres"]:
            for n, r in enumerate(g["recs"]):
                if r["id"] in had:
                    continue
                had.add(r["id"])
                _KIND[r["id"]] = g["g"]
                c = nextup._cat().get(f"m{r['id']}") or {}
                out.append({**r, "y": int(r["y"] or 0), "g": nextup._lit(c.get("genres"), []), "l": c.get("lang"),
                            "page": 1 - n / max(1, len(g["recs"])), "ready": True})
        return out
    except Exception:
        return []


def _kind(tid: int) -> str:
    if tid not in _KIND:
        try:
            from .. import genres, nextup
            _KIND[tid] = next(iter(genres._genres_of(tid, {tid: nextup.register(tid)})), "")
        except Exception:
            _KIND[tid] = ""
    return _KIND[tid]


def _owed(kind: str, so_far: list[str]) -> float:
    """-1 to 1: how far below (or above) its share this kind of film is among the recent picks."""
    share = MIX.get(kind, 0.02)
    return max(-1.0, min(1.0, 1 - so_far.count(kind) / (share * (len(so_far) + 8))))


def _sim(a: dict, b: dict) -> float:
    s = 0.0
    if set(a.get("dir") or []) & set(b.get("dir") or []):
        s += 1.0
    ca, cb = (a.get("c") or [None])[0], (b.get("c") or [None])[0]
    if ca and ca == cb:
        s += 0.45
    if a.get("y") and b.get("y") and a["y"] // 10 == b["y"] // 10:
        s += 0.3
    if a.get("l") and a.get("l") == b.get("l"):
        s += 0.2
    ga, gb = set(a.get("g") or []), set(b.get("g") or [])
    if ga and gb:
        s += 0.5 * len(ga & gb) / len(ga | gb)
    return s


def _why(f: dict, lib: dict, picked: list[dict]) -> str:
    bits = [f"predicted {f['mu']:.1f}★"]
    if f.get("wl"):
        bits.append("on your watchlist")
    c = (f.get("c") or [None])[0]
    if c:
        have = max(lib["countries"].get(c, 0), lib["countries"].get(_cname(c), 0))
        bits.append(f"{_cname(c)}: {'none in your Plex yet' if have == 0 else f'only {have} in your Plex' if have < 5 else f'{have} in your Plex'}")
    if f.get("y"):
        dec = f["y"] // 10 * 10
        have = lib["decades"].get(dec, 0)
        bits.append(f"{dec}s" + (" (rare in your Plex)" if have < 5 else ""))
    if f.get("dir"):
        bits.append("dir. " + ", ".join(f["dir"][:1]))
    bits += [r.split(": ", 1)[-1] for r in (f.get("rules") or [])[:1]]
    return " · ".join(bits)


def plan(n: int = 12, settings: dict | None = None) -> list[dict]:
    st = state()
    S = settings or st["settings"]
    lib = library()
    tried = {h["tmdb"] for h in st["history"]}
    # a finished job counts only while Plex still has the film (an hour's grace for the scan), so films lost with a
    # removed drive can come back
    active = {j["tmdb"] for j in jobs.list_jobs() if j["status"] in jobs.ACTIVE or
              (j["status"] in ("done", "in_plex") and (j["tmdb"] in lib["tmdb"] or j.get("updated", 0) > time.time() - 3600))}
    skip = tried | active | _excluded_ids() | lib["tmdb"] | _old_drive()
    try:
        from .. import nextup
        skip |= nextup.seen_strict()    # never fetch something you've already watched, even after you delete it
    except Exception as e:                   # unknown = maybe seen: fetch nothing this round rather than a film you've seen
        LOG.warning("autopilot: couldn't read the films you've seen (%s); adding nothing this round", e)
        return []
    if lib.get("watched_keys", {}) is None:
        LOG.warning("autopilot: Plex's watch history couldn't be read; adding nothing this round")
        return []
    src = _pages() or _pool()
    cands = [f for f in src if f["id"] not in skip and (f.get("t") or "").lower() and
             ((f.get("t") or "").lower(), f.get("y")) not in lib["keys"] and not played(lib, f.get("t"), f.get("y")) and
             f["mu"] >= S["min_stars"] - 1.6          # loose here: your Profile rules can lift a film over the floor
             and (f.get("y") or 0) >= 1968]          # nothing before 1968 gets downloaded on its own
    try:
        from .. import taste
        T = taste.pool_adjustments([f["id"] for f in src])
        blocked = set(T["blocked"])
        cands = [{**f, "mu": f["mu"] + (0 if f.get("ready") else T["adj"].get(f["id"], [0.0])[0]), "rules": T["adj"].get(f["id"], [0, []])[1]}
                 for f in cands if f["id"] not in blocked]
    except Exception as e:                   # your Profile rules block films: without them, add nothing rather than guess
        LOG.warning("autopilot: couldn't apply your Profile rules (%s); adding nothing this round", e)
        return []
    cands = [f for f in cands if f.get("ready") or f["mu"] >= S["min_stars"] or (S["include_watchlist"] and f.get("wl") and f["mu"] >= S["min_stars"] - 0.4)]
    cands.sort(key=lambda f: -f.get("page", f["mu"]))
    if not cands:
        return []
    recent = [h for h in st["history"] if h.get("t", 0) > time.time() - 30 * 86400]
    mus = [f["mu"] for f in cands]
    lo_, hi_ = min(mus), max(mus)
    span = max(0.25, hi_ - lo_)
    lam = S["variety"]
    picked: list[dict] = []
    pool = cands[:800]
    for _ in range(min(n, len(pool))):
        best, best_s = None, -math.inf
        kinds = [_kind(x["tmdb"] if "tmdb" in x else x["id"]) for x in recent + picked]
        for f in pool:
            if f in picked:
                continue
            rel = f["page"] if "page" in f else (f["mu"] - lo_) / span
            red = max([_sim(f, p) for p in picked + recent] or [0.0])
            c = (f.get("c") or [None])[0]
            nov = (1.0 - min(1.0, 8 * _lib_share(lib, "countries", c))) if c else 0.3
            dnov = (1.0 - min(1.0, 6 * _lib_share(lib, "decades", f["y"] // 10 * 10))) if f.get("y") else 0.3
            s = 0.6 * lam * _owed(_kind(f["id"]), kinds) + (1 - lam) * rel - lam * 0.6 * red + lam * (0.5 * nov + 0.25 * dnov) + (0.08 if f.get("wl") else 0)
            if s > best_s:
                best, best_s = f, s
        if best is None:
            break
        picked.append(best)
    return [{**{k: f.get(k) for k in ("id", "t", "y", "p", "mu", "lo", "hi", "c", "g", "dir", "l", "wl")},
             "why": _why(f, lib, picked[:i])} for i, f in enumerate(picked)]


# ---------------------------------------------------------------------------------------------- running
def _free_gb() -> float | None:
    s = load()
    try:
        return shutil.disk_usage(Path(s.movies_dir).anchor or s.movies_dir).free / 1e9
    except Exception:
        return None


TYPICAL_TB = 0.032        # room to keep for a film whose size is not known yet (release.COMPACT_GB)
BIG_TB = 0.095            # the same for a film marked "big": the largest remuxes are about this


def _coming_tb() -> float:
    """What the films already on their way still have to add to the drive."""
    left = 0.0
    full = jobs.active_size_remaining()          # list_jobs() drops candidates, so sizes come from the queue itself
    for j in jobs.list_jobs():
        if j.get("status") in jobs.ACTIVE:
            b = full[j["id"]] if j.get("id") in full else jobs.remaining_bytes(j)
            left += b / 1e12 if b is not None else TYPICAL_TB
    return left


def _used_tb() -> float | None:
    s = load()
    try:
        return shutil.disk_usage(Path(s.movies_dir).anchor or s.movies_dir).used / 1e12
    except Exception:
        return None


def shelf(st: dict | None = None, lib: dict | None = None) -> dict:
    """The autopilot's films that are waiting for you: in Plex (or on their way) and not watched yet.
    Watched or deleted ones leave the shelf, which is what makes room for the next pick."""
    st = st or state()
    lib = lib or library()
    by = {j["id"]: j for j in jobs.list_jobs()}
    waiting, coming, watched, gone = [], [], [], []
    for h in st["history"]:
        j = by.get(h.get("job")) or {}
        if j.get("status") in jobs.ACTIVE:
            coming.append(h)
        elif h["tmdb"] in lib["watched"]:
            watched.append(h)
        elif h["tmdb"] in lib["tmdb"] or j.get("status") in ("done", "in_plex") and h.get("t", 0) > time.time() - 3600:
            waiting.append(h)      # (a film added in the last hour may not carry its TMDB id in Plex yet)
        else:
            gone.append(h)
    return {"waiting": waiting, "coming": coming, "watched": watched, "gone": gone}


def status() -> dict:
    st = state()
    S = st["settings"]
    try:
        sh = shelf(st)
        counts = {k: len(v) for k, v in sh.items()}
    except Exception:
        counts = {}
    by = {j["id"]: j for j in jobs.list_jobs()}
    hist = []
    for h in reversed(st["history"][-60:]):
        j = by.get(h.get("job")) or {}
        hist.append({**h, "status": j.get("status"), "progress": j.get("progress"), "chosen": (j.get("chosen") or {}).get("title"),
                     "error": j.get("error")})
    return {"settings": S, "used_tb": _used_tb(), "shelf": counts, "active": counts.get("coming", 0), "free_gb": _free_gb(),
            "last_run": _T["last_run"], "last_msg": _T["last_msg"], "history": hist,
            "library_size": (_T["lib"] or {}).get("n")}


def step(force: bool = False) -> str:
    """One autopilot decision. ``force`` = 'add one now' from the app (still respects disk space)."""
    with _LOCK:
        st = state()
        S = st["settings"]
        _T["last_run"] = time.time()
        if st.get("_corrupt"):
            return _msg(f"stopped: {STATE.name} is damaged and has no usable backup; history kept untouched")
        if not (S["enabled"] or force):
            return _msg("autopilot is off")
        if hold.on():
            return _msg("all downloads are paused: nothing is added until you press Resume all downloads")
        s = load()
        if s.missing():
            return _msg("Add to Plex isn't set up: " + ", ".join(s.missing()))
        today = time.strftime("%Y-%m-%d")
        sh = shelf(st, library(force=True))
        n_shelf = len(sh["waiting"]) + len(sh["coming"])
        if not force and n_shelf >= S["shelf"]:
            return _msg(f"shelf full: {len(sh['waiting'])} unwatched in Plex + {len(sh['coming'])} on the way "
                        f"(target {S['shelf']}); watch or delete one to make room")
        act = sh["coming"]
        if len(act) >= max_active(S):
            return _msg(f"waiting: {len(act)} autopilot download(s) still running")
        free = _free_gb()
        if free is not None and free - S["max_gb"] < S["min_free_gb"]:
            return _msg(f"paused: only {free:.0f} GB free on the movies drive (keeping {S['min_free_gb']:.0f} GB free)")
        used = _used_tb()
        room = S["target_tb"] - used - _coming_tb() if S["target_tb"] and used is not None else math.inf
        full = f"done: the movies drive holds {used or 0:.1f} TB, and one more film could pass your {S['target_tb']:g} TB limit"
        if room < TYPICAL_TB:
            return _msg(full)
        try:
            f = _next_listed(st)
        except RuntimeError as e:          # can't tell which films you've seen: add nothing rather than guess
            return _msg(f"waiting: {e}")
        listed = f is not None
        big = listed and bool(f.get("big"))      # the few films worth a full remux; every other one gets a sensible size
        if big and room < BIG_TB:
            big = False
        if not f:
            f = next(iter(plan(1, S)), None)
        if not f:
            return _msg("nothing left to add above your quality floor")
        # films on your list have no size cap here
        j = jobs.submit(f["id"], f["t"], f.get("y"), max_gb=None if listed else S["max_gb"], origin="autopilot", why=f["why"],
                        compact=not big)
        st["history"].append({"tmdb": f["id"], "title": f["t"], "year": f.get("y"), "why": f["why"], "job": j["id"],
                              "t": time.time(), "day": today, "c": f.get("c"), "g": f.get("g"), "dir": f.get("dir"),
                              "l": f.get("l"), "y": f.get("y"), "p": f.get("p"), "mu": f.get("mu")})
        _write(st)
        return _msg(f"adding {f['t']} ({f.get('y')}) [{n_shelf + 1}/{S['shelf']}]: {f['why']}")


def _msg(m: str) -> str:
    _T["last_msg"] = m
    return m


def _loop() -> None:
    time.sleep(60)            # let the server settle first
    while True:
        try:
            step()
        except Exception as e:
            _msg(f"error: {e}")
        time.sleep(CHECK_EVERY)


def start() -> None:
    with _LOCK:
        if not _T["thread"]:
            _T["thread"] = threading.Thread(target=_loop, name="plex-autopilot", daemon=True)
            _T["thread"].start()
