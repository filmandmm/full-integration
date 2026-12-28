"""Plex autopilot: fills your Plex library from your recommendations, on its own, with variety.

It keeps a *shelf*: ``shelf`` (default 10) of its picks waiting in Plex, unwatched. Every 5 minutes (when
switched on) it counts the shelf; when you watch or delete one, the next pick goes through the normal Add to
Plex pipeline (search → TorBox → Plex folder → English subtitles → Plex scan), as long as the movies drive
keeps ``min_free_gb`` free after it lands and the film is under ``max_gb``.

Which film is "next" (``plan``):
  1. candidates are your unseen recommendations (the model's predicted rating, ``mu``), above a quality floor,
     minus anything already in Plex (on an unplugged drive too), already tried or cancelled, or marked *not interested*,
     and minus the kinds that are never fetched on their own (``_never``), whatever the Profile rules say;
  2. they're picked greedily by *maximal marginal relevance*: predicted rating, minus how much each film repeats
     what this batch and the last 30 autopilot adds already cover (same director, country, decade, language,
     genres), plus a bonus for what your Plex library has little of (a country with no films yet scores higher), with
     each kind of film (``MIX``) and English-language films (``ENGLISH``) held near their share.
  ``variety`` (0–1) sets how hard that trade is pushed; 0.6 means a 4.3★ film from a country you have plenty
  of will usually lose to a 4.1★ one from a country you have none of.

Guardrails (all editable in the app, saved in the state database data/state/cinema.db; the old
data/state/autopilot.json is imported once and kept as an archive): shelf size, size cap per film,
minimum free space left on the movies drive (room for the largest copy is kept, on top of films on their way), at most N autopilot downloads at once.
"""
from __future__ import annotations

import json
import logging
import os
import math
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

from ..config import PATHS, SHUTDOWN, register_thread
from ..io_utils import backup_path
from . import hold, home, jobs, storage, store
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
        for k in ("max_gb", "min_free_gb", "target_tb"):
            cur[k] = max(0.0, float(cur[k]))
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
    return feedback_ids(("not_interested", "seen", "rate")) | {int(b["id"]) for b in _rules()["bad"] if b.get("id")}


def _rules() -> dict:
    """Your Profile rules. Raises when they can't be read: no rules would look like "anything goes"."""
    from .. import taste
    d = taste.load()
    if d.get("_unreadable") or d.get("_damaged"):
        raise RuntimeError("your Profile rules couldn't be read")
    return d


def _old_drive(strict: bool = False) -> set[int]:
    """``strict``: raise when the list exists but can't be read, for callers that would otherwise fetch those films."""
    try:
        return {int(i) for i in json.loads(OLD.read_text(encoding="utf-8"))["tmdb"]}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, KeyError, TypeError) as e:
        if strict:
            raise RuntimeError("the list of films on your old drive couldn't be read") from e
        return set()


def _last_was_listed(st: dict) -> bool:
    """True when the most recent autopilot pick came from fill_list.json, so the next pick alternates to plan()."""
    hist = st.get("history") or []
    if not hist:
        return False
    last = hist[-1]
    if last.get("source"):
        return last["source"] == "list"
    try:
        films = json.loads(FILL.read_text(encoding="utf-8"))
        return last.get("tmdb") in {f.get("id") for f in films if isinstance(f, dict)}
    except (OSError, ValueError):
        return False


def _next_listed(st: dict) -> dict | None:
    """The next film on your list that isn't in Plex, watched, on the old drive or already tried."""
    try:
        films = json.loads(FILL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from .. import nextup
    lib = library()
    skip = ({h["tmdb"] for h in st["history"]} | {j["tmdb"] for j in jobs.list_jobs() if j["status"] not in ("cancelled", "failed")}
            | lib["tmdb"] | lib.get("away", set()) | nextup.seen_strict() | _excluded_ids() | _old_drive(strict=True))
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


def _stopped_early(m: dict, now: float | None = None) -> bool:
    """Plex keeps where you stopped a film you didn't finish: early on, and not just last night, means it lost you."""
    try:
        off, at = int(m.get("viewOffset") or 0), int(m.get("lastViewedAt") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < off < ABANDON_SECS * 1000 and 0 < at < (now or time.time()) - ABANDON_AFTER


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
    tm, keys, watched, rkeys, away = set(), set(), set(), {}, set()
    stopped: dict[int, dict] = {}           # started and stopped early, never finished (checked against the history below)
    named: list[tuple] = []                 # (tmdb id, title, year) of each film, to look up in the play history
    countries, decades, genres, langs = Counter(), Counter(), Counter(), Counter()
    n = 0
    roots: dict[str, bool] = {}
    for sec in [x for x in plex.sections() if x["type"] == "movie"]:
        d = plex._get(f"/library/sections/{sec['id']}/all", type=1, includeGuids=1) or {}
        for m in (d.get("MediaContainer") or {}).get("Metadata", []):
            if not _on_disk(m, roots):      # its drive is unplugged: not playable now, but still yours, so never fetched again
                away |= {int(g["id"][7:]) for g in m.get("Guid", []) if str(g.get("id")).startswith("tmdb://") and g["id"][7:].isdigit()}
                keys.add(((m.get("title") or "").lower(), m.get("year")))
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
                    elif _stopped_early(m):
                        stopped[int(gid[7:])] = {"t": m.get("title"), "y": m.get("year"), "at": m.get("lastViewedAt"),
                                                 "min": round(int(m["viewOffset"]) / 60000)}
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
        _remember_abandoned({i: v for i, v in stopped.items() if i not in watched})
    except Exception as e:
        seen_keys = None
        LOG.warning("autopilot: couldn't read Plex's watch history: %s", e)
    try:                       # the server's id, for "Play in Plex" links
        machine = ((plex._get("/identity") or {}).get("MediaContainer") or {}).get("machineIdentifier")
    except Exception:
        machine = None
    lib = {"n": n, "tmdb": tm, "away": away - tm, "keys": keys, "countries": countries, "decades": decades, "genres": genres,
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


# The country a film belongs to, by its spoken language: TMDB lists a co-production's countries in no useful order
# (Terminator 2 is France first), so the first one made Hollywood films pass for European ones and win on variety.
HOME = {"en": ("US", "GB", "AU", "CA", "IE", "NZ"), "fr": ("FR", "BE", "CA", "CH"), "de": ("DE", "AT", "CH"), "it": ("IT",),
        "es": ("ES", "MX", "AR", "CL", "CO"), "pt": ("BR", "PT"), "ja": ("JP",), "ko": ("KR",), "zh": ("CN", "TW", "HK"),
        "cn": ("HK", "CN"), "sv": ("SE",), "da": ("DK",), "no": ("NO",), "fi": ("FI",), "nl": ("NL", "BE"), "pl": ("PL",),
        "ru": ("RU", "SU"), "fa": ("IR",), "tr": ("TR",), "th": ("TH",), "el": ("GR",), "hu": ("HU",), "cs": ("CZ",), "ro": ("RO",)}
INDIAN = {"hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "gu"}
RRR = 579974                             # the one Indian film you asked to keep


def _home_first(countries: list[str], lang: str | None) -> list[str]:
    home = next((c for c in HOME.get(lang or "", ()) if c in countries), None)
    return [home, *(c for c in countries if c != home)] if home else list(countries)


def _never(f: dict, wanted: set[str] = frozenset()) -> str:
    """Why this film is never picked on its own, or "". These hold whether or not Profile has a rule for them, because
    a lost or edited rule would otherwise download cartoons. ``wanted``: what a Profile rule asks for more of, which wins.
    Films on your own list aren't checked: you've seen that list."""
    g, c = set(f.get("g") or []), f.get("c") or []
    if "Animation" in g and "genre:Animation" not in wanted:
        return "animation"
    if "Family" in g and "genre:Family" not in wanted:
        return "a family film"
    if f["id"] != RRR and "country:IN" not in wanted and "IN" in c and (c[0] == "IN" or f.get("l") in INDIAN):
        return "an Indian film"
    from .. import nextup, taste
    if "combo:modern-superhero" in taste.features(f["id"]) and "combo:modern-superhero" not in wanted:
        r = nextup._cat().get(f"m{f['id']}") or {}
        kw = " ".join(str(k).lower() for k in nextup._lit(r.get("keywords"), []))
        made = nextup._lit(r.get("companies"), [])
        if "based on comic" in kw or "cinematic universe" in kw or any("Marvel" in str(x) or str(x).startswith("DC") for x in made):
            return "a superhero film"
    if nextup._JUNK.search(f.get("t") or "") or f.get("vc") is not None and int(f["vc"] or 0) < 120:
        return "too obscure, or not a film"         # the genre pages check this themselves; the spare pool doesn't
    return ""


def _pages() -> list[dict]:
    """Every pick on the genre pages, best first on each page. They're ranked against your taste inside each genre and
    already leave out anything too obscure to find, so popcorn films stand next to prestige ones instead of below them."""
    try:
        from .. import explore, genres, nextup
        out, had, saved = [], set(), explore._watchlist()
        for g in genres.build()["genres"]:
            for n, r in enumerate(g["recs"]):
                if r["id"] in had:
                    continue
                had.add(r["id"])
                _KIND[r["id"]] = g["g"]
                c = nextup._cat().get(f"m{r['id']}") or {}
                # Keep the historical selection score private to Autopilot. "ready" prevents a second adjustment.
                score = round(r["mu"] + r.get("preference", 0.0), 2)
                out.append({**r, "mu": score, "y": int(r["y"] or 0), "g": nextup._lit(c.get("genres"), []), "l": c.get("lang"),
                            "c": nextup._lit(c.get("countries"), []), "wl": r["id"] in saved,
                            "page": 1 - n / max(1, len(g["recs"])), "ready": True})
        return out
    except Exception as e:
        LOG.warning("autopilot: the genre pages couldn't be built (%s); choosing from the spare pool", e)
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


ENGLISH = .6        # English-language films lead; without a share, a Plex full of Hollywood films got no more of them at all
# 2026-12-23: a third of the films you rate are new releases, yet none of autopilot's 96 picks was from 2025 or later (the
# rare-decade bonus counted against the 2020s). Films new on digital get this share of the picks and no decade penalty.
NEW_SHARE = .25
NEW_YEARS = 1                 # released this year or last
# Both of the films autopilot added that you then watched to the end were on your watchlist (2026-12-23).
WATCHLIST_BONUS = .25
# A film you started and stopped within this long, and never finished, isn't one you want: it's never fetched again.
ABANDON_SECS = 20 * 60
ABANDON_AFTER = 2 * 86400     # a film stopped this recently may only be paused for the night
_DIGITAL: dict[int, tuple[float, bool]] = {}


def _digital(tid: int) -> bool:
    """Has this film come out digitally (or on disc) anywhere yet? Before that only camera copies exist. TMDB's answer
    is kept for a day while it's no, for good once it's yes. Unknown (TMDB away) counts as no."""
    hit = _DIGITAL.get(tid)
    if hit and (hit[1] or time.time() - hit[0] < 86400):
        return hit[1]
    try:
        from ..tmdb import TMDB
        d = TMDB().get(f"/movie/{tid}/release_dates", max_age_days=1) or {}
        today = time.strftime("%Y-%m-%d")
        ok = any(r.get("type") in (4, 5) and str(r.get("release_date") or "")[:10] <= today
                 for c in d.get("results") or [] for r in c.get("release_dates") or [])
    except Exception as e:
        LOG.info("autopilot: couldn't ask TMDB whether film %s is out digitally: %s", tid, e)
        return False
    _DIGITAL[tid] = (time.time(), ok)
    return ok


def _year_int(v) -> int | None:
    """Coerce a year (int, float, or string like '2024' or '2024-05-01') to int, or None."""
    if v is None or v == "":
        return None
    if isinstance(v, int):
        return v or None
    s = str(v).strip()[:4]
    return int(s) if s.isdigit() and int(s) > 0 else None


def _recent_year(y) -> bool:
    yi = _year_int(y)
    return yi is not None and yi >= int(time.strftime("%Y")) - NEW_YEARS


def _owed_new(new: bool, so_far: list[bool]) -> float:
    """-1 to 1, as _owed: how far films new on digital are below (or above) their share among the recent picks.
    Only a new film is owed anything; an older one isn't held back by it."""
    if not new:
        return 0.0
    return max(-1.0, min(1.0, 1 - sum(so_far) / (NEW_SHARE * (len(so_far) + 8))))


def abandoned() -> set[int]:
    """Films you started in Plex and stopped early without finishing, remembered even after the film is deleted."""
    try:
        return {int(k) for k in (store.get_kv(_db(), "meta", "autopilot_abandoned") or {})}
    except Exception as e:
        LOG.warning("autopilot: couldn't read the films you stopped early: %s", e)
        return set()


def _remember_abandoned(found: dict[int, dict]) -> None:
    if not found:
        return
    try:
        old = store.get_kv(_db(), "meta", "autopilot_abandoned") or {}
        new = {str(k): v for k, v in found.items() if str(k) not in old}
        if new:
            store.set_kv(_db(), "meta", "autopilot_abandoned", {**old, **new})
            LOG.info("autopilot: won't fetch again, stopped early in Plex: %s", ", ".join(v["t"] for v in new.values()))
    except Exception as e:
        LOG.warning("autopilot: couldn't save the films you stopped early: %s", e)


# Cedric (2026-12-23), after Trespass came from Next's close matches to Hard Target: "that was a perfect
# recommendation and more like that should take download priority", then: "less about the director and more about
# exposing me to lesser known directors like that which are still clearly highly capable filmmakers. I do not watch
# the same directors in close proximity". So after a film you loved, its closest Next matches are added ahead of the
# shelf (never rushed: only Cedric rushes a film, 2026-12-24), each by a
# different director who is neither famous nor one you've watched lately.
FOLLOW_N = 3              # follow-ups fetched for each film you loved
FOLLOW_DAYS = 7           # only for a film watched in the last week
FOLLOW_FLOOR = 3.0        # under min_stars on purpose: Trespass was predicted 3.23 and was a perfect pick
FAMOUS_VOTES = 3000       # a director whose best-known film has this many TMDB votes is no discovery
DIRECTOR_GAP_DAYS = 180   # nor is one you watched in the last six months
FOLLOW_CROWD = 6.6        # "clearly highly capable": TMDB viewers rate it this well...
FOLLOW_VOTES = 150        # ...and enough of them have seen it to say so
FOLLOW_LANES = ("similar", "inspired")
FOLLOW_LOOK = 25          # how far down Next's tiers to look: the crowd bar thins them out


def _director_fame() -> dict[str, int]:
    """Director -> TMDB votes on their best-known film in the catalogue."""
    if _T.get("fame") is None:
        from .. import nextup
        fame: dict[str, int] = {}
        for f in nextup._cat().values():
            for p in nextup._lit(f.get("crew"), {}).get("director", []) or []:
                n = p[1] if isinstance(p, (list, tuple)) else p
                fame[n] = max(fame.get(n, 0), int(f.get("vote_count") or 0))
        _T["fame"] = fame
    return _T["fame"]


def _recent_directors(st: dict, now: float) -> set[str]:
    """Directors of films you rated in the last DIRECTOR_GAP_DAYS, and of films autopilot added in that time."""
    from .. import nextup
    cut = time.strftime("%Y-%m-%d", time.localtime(now - DIRECTOR_GAP_DAYS * 86400))
    out = {d for r in nextup._embeddings()["rated"].values() if (r.get("d") or "") >= cut for d in r.get("dir") or []}
    out |= {d for h in st["history"] if now - float(h.get("t") or 0) < DIRECTOR_GAP_DAYS * 86400 for d in h.get("dir") or []}
    return out


def _loved(last: dict) -> bool:
    from .. import nextup
    tell = nextup.tell_get(last["id"]) or {}
    rating = tell.get("overall", last.get("rating"))
    if rating is None:
        return False
    rs = [float(r["r"]) for r in nextup._embeddings()["rated"].values() if r.get("r") is not None]
    return nextup._mode(float(rating), sum(rs) / len(rs) if rs else 3.4, tell) == "loved"


def follow_up(st: dict, lib: dict, now: float | None = None) -> dict | None:
    """The next close match to rush for the film you last watched, if you loved it; None otherwise."""
    from .. import nextup
    now = now or time.time()
    last = nextup.last_watch()
    if not last or not last.get("id") or now - float(last.get("at") or 0) > FOLLOW_DAYS * 86400 or not _loved(last):
        return None
    if sum(1 for h in st["history"] if h.get("seed") == last["id"]) >= FOLLOW_N:
        return None
    queued = {int(j["tmdb"]) for j in jobs.list_jobs() if j.get("tmdb") and j.get("status") != "cancelled"}
    skip = set(lib.get("tmdb") or ()) | set(lib.get("away") or ()) | queued | abandoned() | _excluded_ids() \
        | {h.get("tmdb") for h in st["history"]}
    fame, recent = _director_fame(), _recent_directors(st, now) | set(nextup.details(last["id"]).get("dir") or [])
    cat = nextup._cat()
    for it in nextup.picks(last, n=FOLLOW_LOOK).get("items") or []:
        ds, c = it.get("dir") or [], cat.get(f"m{it['id']}") or {}
        if (it.get("lane") not in FOLLOW_LANES or not ds or it["id"] in skip or float(it.get("mu") or 0) < FOLLOW_FLOOR
                or any(fame.get(d, 0) >= FAMOUS_VOTES for d in ds) or set(ds) & recent
                or float(c.get("vote_avg") or 0) < FOLLOW_CROWD or int(c.get("vote_count") or 0) < FOLLOW_VOTES):
            continue
        return {**it, "seed": last["id"], "seed_t": last.get("t")}
    return None


def _owed_language(lang: str | None, so_far: list[str]) -> float:
    """The same for the split between English-language and foreign films."""
    if not lang:
        return 0.0
    en = lang == "en"
    share = ENGLISH if en else 1 - ENGLISH
    return max(-1.0, min(1.0, 1 - sum((x == "en") == en for x in so_far) / (share * (len(so_far) + 8))))


def _feat(a: dict) -> tuple:
    """What _sim compares, worked out once per film: plan() compares each candidate with every recent pick."""
    y = _year_int(a.get("y"))
    return (frozenset(a.get("dir") or ()), (a.get("c") or [None])[0], y // 10 if y else None,
            a.get("l") or None, frozenset(a.get("g") or ()))


def _sim_feat(fa: tuple, fb: tuple) -> float:
    s = 0.0
    if fa[0] and not fa[0].isdisjoint(fb[0]):
        s += 1.0
    if fa[1] and fa[1] == fb[1] and fa[1] != "US":        # as on the other pages, only the US may come up often
        s += 0.45
    if fa[2] is not None and fa[2] == fb[2]:
        s += 0.3
    if fa[3] and fa[3] == fb[3]:
        s += 0.2
    if fa[4] and fb[4]:
        s += 0.5 * len(fa[4] & fb[4]) / len(fa[4] | fb[4])
    return s


def _sim(a: dict, b: dict) -> float:
    return _sim_feat(_feat(a), _feat(b))


def _why(f: dict, lib: dict, picked: list[dict]) -> str:
    bits = [f"predicted {f['mu']:.1f}★"]
    if f.get("new"):
        bits.append("new on digital")
    if f.get("wl"):
        bits.append("on your watchlist")
    c = (f.get("c") or [None])[0]
    if c:
        have = max(lib["countries"].get(c, 0), lib["countries"].get(_cname(c), 0))
        bits.append(f"{_cname(c)}: {'none in your Plex yet' if have == 0 else f'only {have} in your Plex' if have < 5 else f'{have} in your Plex'}")
    fy = _year_int(f.get("y"))
    if fy:
        dec = fy // 10 * 10
        have = lib["decades"].get(dec, 0)
        bits.append(f"{dec}s" + (" (rare in your Plex)" if have < 5 else ""))
    if f.get("dir"):
        bits.append("dir. " + ", ".join(f["dir"][:1]))
    bits += [r.split(": ", 1)[-1] for r in (f.get("rules") or [])[:1]]
    return " · ".join(bits)


def plan(n: int = 12, settings: dict | None = None) -> list[dict]:
    """The next ``n`` picks. Empty when something it must check first can't be read (``_T["blind"]`` says what)."""
    _T["blind"] = ""
    try:
        return _plan(n, settings)
    except RuntimeError as e:
        _T["blind"] = str(e)
        LOG.warning("autopilot: %s; adding nothing this round", e)
        return []


_SEQ_RX = re.compile(r"\s*(?:[:\-–—]\s*)?(?:(?:part|chapter|vol\.?|volume)\s+)?(?:[2-9]|[²³]|ii|iii|iv|v|vi)$", re.I)
_COL_IDX: dict = {"cat_id": None, "by_col": {}, "by_title": {}}


def _sequel_indexes(cat: dict) -> tuple[dict, dict]:
    """Build collection -> [(year, tid)] and lower(title) -> [(year, tid)] once per loaded catalog."""
    cid = id(cat)
    if _COL_IDX["cat_id"] == cid:
        return _COL_IDX["by_col"], _COL_IDX["by_title"]
    by_col: dict[str, list[tuple[int, int]]] = {}
    by_title: dict[str, list[tuple[int, int]]] = {}
    for k, v in cat.items():
        if not isinstance(v, dict) or v.get("media") not in (None, "movie"):
            continue
        try:
            tid = int(str(k).lstrip("m"))
        except ValueError:
            continue
        yr = _year_int(v.get("year") or v.get("release_date"))
        if not yr:
            continue
        col = v.get("collection")
        if col and str(col) != "None":
            by_col.setdefault(str(col), []).append((yr, tid))
        t = str(v.get("title") or "").strip().lower()
        if t:
            by_title.setdefault(t, []).append((yr, tid))
    _COL_IDX.update(cat_id=cid, by_col=by_col, by_title=by_title)
    return by_col, by_title


def _has_unseen_prequel(tid: int, seen: set[int], cat: dict, title: str = "", year: int | None = None) -> bool:
    """True when this film is a sequel (same TMDB collection or numbered title) to an earlier film you haven't seen."""
    if not cat:
        return False
    c = cat.get(f"m{tid}") or {}
    # Only trust catalog metadata when its title matches (guards against synthetic test IDs colliding with real TMDB IDs)
    if not c or (title and c.get("title") and str(c.get("title")).strip().lower() != str(title).strip().lower()):
        return False
    yr = _year_int(year or c.get("year") or c.get("release_date"))
    if not yr:
        return False
    by_col, by_title = _sequel_indexes(cat)
    col = c.get("collection")
    if col and str(col) != "None":
        earlier = [otid for oyr, otid in by_col.get(str(col), ()) if oyr < yr and otid != tid]
        if earlier and any(otid not in seen for otid in earlier):
            return True
    t = str(title or c.get("title") or "").strip()
    m = _SEQ_RX.search(t)
    if m:
        base = t[:m.start()].strip().lower()
        if len(base) >= 3:
            earlier = [otid for oyr, otid in by_title.get(base, ()) if oyr < yr and otid != tid]
            if earlier and any(otid not in seen for otid in earlier):
                return True
    return False


def _plan(n: int, settings: dict | None) -> list[dict]:
    st = state()
    S = settings or st["settings"]
    lib = library()
    tried = {h["tmdb"] for h in st["history"]}
    # a finished job counts only while Plex still has the film (an hour's grace for the scan). Every other job counts:
    # on its way, paused, waiting for your answer, failed (self-heal tries it again) or cancelled by you.
    active = {j["tmdb"] for j in jobs.list_jobs() if j["status"] not in ("done", "in_plex") or
              j["tmdb"] in lib["tmdb"] or j.get("updated", 0) > time.time() - 3600}
    rules = _rules()
    skip = tried | active | _excluded_ids() | lib["tmdb"] | lib.get("away", set()) | _old_drive(strict=True) | abandoned()
    try:
        from .. import nextup
        seen = nextup.seen_strict()
        skip |= seen    # never fetch something you've already watched, even after you delete it
    except Exception as e:                   # unknown = maybe seen: fetch nothing this round rather than a film you've seen
        raise RuntimeError(f"couldn't read the films you've seen ({e})") from e
    if lib.get("watched_keys", {}) is None:
        raise RuntimeError("Plex's watch history couldn't be read")
    cat = nextup._cat() if hasattr(nextup, "_cat") else {}
    src = _pages() or _pool()
    cands = [f for f in src if f["id"] not in skip and (f.get("t") or "").lower() and
             ((f.get("t") or "").lower(), f.get("y")) not in lib["keys"] and not played(lib, f.get("t"), f.get("y")) and
             not _has_unseen_prequel(f["id"], seen, cat, f.get("t") or "", f.get("y")) and
             f["mu"] >= S["min_stars"] - 1.6          # loose here: your Profile rules can lift a film over the floor
             and (f.get("y") or 0) >= 1968]          # nothing before 1968 gets downloaded on its own
    wanted = {r["key"] for r in rules.get("rules", []) if r.get("w", 0) > 0}
    cands = [{**f, "c": _home_first(f.get("c") or [], f.get("l"))} for f in cands]
    cands = [f for f in cands if not _never(f, wanted)]
    try:
        from .. import taste
        T = taste.pool_adjustments([f["id"] for f in src])
        blocked = set(T["blocked"])
        cands = [{**f, "mu": f["mu"] + (0 if f.get("ready") else T["adj"].get(f["id"], [0.0])[0]), "rules": T["adj"].get(f["id"], [0, []])[1]}
                 for f in cands if f["id"] not in blocked]
    except Exception as e:                   # your Profile rules block films: without them, add nothing rather than guess
        raise RuntimeError(f"couldn't apply your Profile rules ({e})") from e
    # genre-page films face the same floor: ranking first on a thin page used to be enough to get in
    cands = [f for f in cands if f["mu"] >= S["min_stars"] or (S["include_watchlist"] and f.get("wl") and f["mu"] >= S["min_stars"] - 0.4)]
    cands.sort(key=lambda f: -f.get("page", f["mu"]))
    if not cands:
        return []
    recent = [h for h in st["history"] if h.get("t", 0) > time.time() - 30 * 86400]
    mus = [f["mu"] for f in cands]
    lo_, hi_ = min(mus), max(mus)
    span = max(0.25, hi_ - lo_)
    lam = S["variety"]
    picked: list[dict] = []
    chosen: set[int] = set()
    pool = cands[:800]
    # Everything about a candidate that doesn't depend on what's been picked so far is worked out once, not once per pick.
    # red (closeness to the nearest recent or picked film) only grows as picks are added, so it's kept as a running max:
    # each round compares a candidate with the one new pick instead of with all ~100 recent films again.
    fixed, red = [], []
    recent_feats = [_feat(p) for p in recent]
    for f in pool:
        stars = (f["mu"] - lo_) / span
        rel = 0.5 * f["page"] + 0.5 * stars if "page" in f else stars    # a page's top film is only as good as its rating
        new = _recent_year(f.get("y")) and _digital(f["id"])
        c = (f.get("c") or [None])[0]
        nov = 0.5 if c == "US" else (1.0 - min(1.0, 8 * _lib_share(lib, "countries", c))) if c else 0.3
        fy = _year_int(f.get("y"))
        dnov = 1.0 if new else (1.0 - min(1.0, 6 * _lib_share(lib, "decades", fy // 10 * 10))) if fy else 0.3
        ff = _feat(f)
        fixed.append((f, ff, _kind(f["id"]), f.get("l"), new, (1 - lam) * rel, lam * (0.5 * nov + 0.25 * dnov),
                      WATCHLIST_BONUS if f.get("wl") and S["include_watchlist"] else 0))
        red.append(max([_sim_feat(ff, rf) for rf in recent_feats] or [0.0]))
    kinds = [_kind(x["tmdb"] if "tmdb" in x else x["id"]) for x in recent]
    langs = [x["l"] for x in recent if x.get("l")]
    news = [_recent_year(x.get("y") if x.get("y") is not None else x.get("year")) for x in recent]
    for _ in range(min(n, len(pool))):
        best, best_i, best_s = None, -1, -math.inf
        for i, (f, _ff, kind, lang, new, t_rel, t_nov, t_wl) in enumerate(fixed):
            if f["id"] in chosen:
                continue
            # the same sum, in the same order, as before it was split up: a reordered float sum can flip a near-tie
            s = (0.6 * lam * (_owed(kind, kinds) + _owed_language(lang, langs)) + 0.6 * _owed_new(new, news)
                 + t_rel - lam * 0.6 * red[i] + t_nov + t_wl)
            if s > best_s:
                best, best_i, best_s = f, i, s
        if best is None:
            break
        if fixed[best_i][4]:
            best = {**best, "new": True}
        picked.append(best)
        chosen.add(best["id"])
        kinds.append(_kind(best["tmdb"] if "tmdb" in best else best["id"]))
        if best.get("l"):
            langs.append(best["l"])
        news.append(_recent_year(best.get("y") if best.get("y") is not None else best.get("year")))
        bf = fixed[best_i][1]
        red = [max(r, _sim_feat(ff, bf)) for r, (_f, ff, *_rest) in zip(red, fixed)]
    return [{**{k: f.get(k) for k in ("id", "t", "y", "p", "mu", "lo", "hi", "c", "g", "dir", "l", "wl", "new")},
             "why": _why(f, lib, picked[:i])} for i, f in enumerate(picked)]


# ---------------------------------------------------------------------------------------------- running
def _free_gb() -> float | None:
    s = load()
    try:
        return shutil.disk_usage(Path(s.movies_dir).anchor or s.movies_dir).free / 1e9
    except Exception:
        return None


TYPICAL_TB = 0.032        # room to keep for a film whose size is not known yet (release.COMPACT_GB)
BIG_TB = 0.095            # room there must be before a film is added: the largest remuxes are about this, and neither
                          # your list nor a good 4K Dolby Vision copy is held to max_gb


def _jobs_for_storage() -> list[dict]:
    """Merge jobs.list_jobs() with full raw records from jobs._JOBS so both production (full candidates/files)
    and tests that monkeypatch jobs.list_jobs() produce accurate storage snapshots."""
    raw = {j["id"]: j for j in jobs.all_jobs_raw() if j.get("id")}
    out = []
    for j in jobs.list_jobs():
        jid = j.get("id")
        if jid and jid in raw:
            out.append({**raw[jid], **j})
        else:
            out.append(j)
    return out


def _committed_tb() -> float:
    """Genuinely committed bytes that active downloads still have to write to the movies drive (in TB)."""
    s = load()
    snap = storage.snapshot(_jobs_for_storage(), s, active_space=dict(jobs._SPACE))
    return snap["committed_bytes"] / 1e12


def _coming_tb() -> float:
    """Total estimated bytes for active + speculative queued jobs (in TB)."""
    s = load()
    snap = storage.snapshot(_jobs_for_storage(), s, active_space=dict(jobs._SPACE))
    return (snap["committed_bytes"] + snap["speculative_bytes"]) / 1e12


_DEFAULT_COMING_TB = _coming_tb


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


def in_flight_lanes(st: dict | None = None, all_jobs: list[dict] | None = None, s=None) -> dict:
    """Count genuinely active in-flight acquisitions per lane (TorBox download/queue vs qBittorrent downloading).
    Finished-at-TorBox local copies (downloading without home_hash), Plex scans, completed films, and seeding
    torrents are NEVER counted against download-slot capacity."""
    st = st or state()
    S = st["settings"]
    s = s or load()
    by = {j["id"]: j for j in (all_jobs if all_jobs is not None else jobs.list_jobs())}
    hist_ids = {h.get("job") for h in st.get("history") or [] if h.get("job")}
    pending = torbox_dl = private_dl = finishing_local = 0
    for jid in hist_ids:
        j = by.get(jid)
        if not j or j.get("status") not in jobs.ACTIVE:
            continue
        jst = j.get("status")
        if jst in ("queued", "looking", "adding"):
            pending += 1
        elif jst == "torbox":
            torbox_dl += 1
        elif jst == "downloading" and j.get("home_hash"):
            private_dl += 1
        else:
            finishing_local += 1
    tb_limit = min(max_active(S), int(getattr(s, "torbox_slots", 10) or 10))
    priv_limit = int(getattr(s, "max_private_downloads", 4) or 4)
    priv_backlog_cap = max(priv_limit + 1, 2 * priv_limit)
    tb_used = torbox_dl + pending
    priv_used = private_dl + pending
    home_enabled = home.on(s)
    priv_backpressure = home_enabled and private_dl >= priv_backlog_cap
    torbox_open = tb_used < tb_limit and not priv_backpressure
    private_open = home_enabled and priv_used < priv_limit
    return {
        "pending_dispatch": pending,
        "torbox_downloading": torbox_dl,
        "torbox_used": tb_used,
        "torbox_limit": tb_limit,
        "torbox_open": torbox_open,
        "private_enabled": home_enabled,
        "private_downloading": private_dl,
        "private_used": priv_used,
        "private_limit": priv_limit,
        "private_backlog_cap": priv_backlog_cap,
        "private_backpressure": priv_backpressure,
        "private_open": private_open,
        "finishing_local": finishing_local,
        "has_capacity": torbox_open or private_open,
    }


def status() -> dict:
    st = state()
    S = st["settings"]
    try:
        sh = shelf(st)
        counts = {k: len(v) for k, v in sh.items()}
    except Exception:
        counts = {}
    all_jobs = jobs.list_jobs()
    by = {j["id"]: j for j in all_jobs}
    hist = []
    for h in reversed(st["history"][-60:]):
        j = by.get(h.get("job")) or {}
        hist.append({**h, "status": j.get("status"), "progress": j.get("progress"), "chosen": (j.get("chosen") or {}).get("title"),
                     "error": j.get("error")})
    lanes = in_flight_lanes(st, all_jobs)
    s = load()
    stor = storage.snapshot(jobs.all_jobs_raw(), s, ap_min_free_gb=S.get("min_free_gb"), active_space=dict(jobs._SPACE))
    return {"settings": S, "used_tb": _used_tb(), "shelf": counts, "active": counts.get("coming", 0), "lanes": lanes,
            "storage": stor, "free_gb": _free_gb(), "last_run": _T["last_run"], "last_msg": _T["last_msg"], "history": hist,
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
        lib = library(force=True)
        sh = shelf(st, lib)
        n_shelf = len(sh["waiting"]) + len(sh["coming"])
        try:
            fu = follow_up(st, lib)
        except Exception as e:            # never let the follow-up stop the rest of autopilot
            LOG.info("follow-up skipped: %s", e)
            fu = None
        if not fu and not force and n_shelf >= S["shelf"]:
            return _msg(f"shelf full: {len(sh['waiting'])} unwatched in Plex + {len(sh['coming'])} on the way "
                        f"(target {S['shelf']}); watch or delete one to make room")
        lanes = in_flight_lanes(st, s=s)
        if not fu and not force and not lanes["has_capacity"]:
            full = jobs.slots_why()      # more would only wait in the same line: say what really holds it up
            n_act = lanes["torbox_downloading"] + lanes["private_downloading"] + lanes["pending_dispatch"]
            return _msg(f"waiting: {n_act} autopilot download(s) on the way" + (f"; {full}" if full else " still running"))
        free, used = _free_gb(), _used_tb()
        if free is None or used is None:
            return _msg("waiting: the movies drive can't be read (unplugged?)")
        coming = _coming_tb() if _coming_tb is not _DEFAULT_COMING_TB else _committed_tb()
        if free - 1000 * (coming + BIG_TB) < S["min_free_gb"]:
            return _msg(f"paused: only {free:.0f} GB free on the movies drive, and films on their way need {1000 * coming:.0f} GB "
                        f"of it (keeping {S['min_free_gb']:.0f} GB free)")
        if S["target_tb"] and S["target_tb"] - used - coming < BIG_TB:
            return _msg(f"done: the movies drive holds {used:.1f} TB, and one more film could pass your {S['target_tb']:g} TB limit")
        if fu:                            # ahead of the shelf and the lanes, but never rushed: Cedric (2026-12-24) "rush tags
                                          # need to be removed unless explicitly told to apply ... nothing else needs rushed"
            why = f"close match to {fu['seed_t']}, which you loved"
            fy = _year_int(fu.get("y"))
            j = jobs.submit(fu["id"], fu["t"], fy, max_gb=S["max_gb"], origin="autopilot",
                            why=why)       # never rushed; the copy: tier.decide, as for every film
            st["history"].append({"tmdb": fu["id"], "title": fu["t"], "year": fy, "why": why, "job": j["id"],
                                  "source": "follow", "seed": fu["seed"], "t": time.time(), "day": today,
                                  "c": fu.get("c"), "g": fu.get("g"), "dir": fu.get("dir"), "y": fy,
                                  "p": fu.get("p"), "mu": fu.get("mu")})
            _write(st)
            return _msg(f"adding {fu['t']} ({fu.get('y')}): {why}")
        prefer_plan = _last_was_listed(st)
        f, listed = None, False
        if prefer_plan:
            f = next(iter(plan(1, S)), None)
        if not f:
            try:
                f = _next_listed(st)
            except RuntimeError as e:          # can't tell which films you've seen: add nothing rather than guess
                return _msg(f"waiting: {e}")
            listed = f is not None
        if not f and not prefer_plan:
            f = next(iter(plan(1, S)), None)
        if not f and _T.get("blind"):
            return _msg(f"waiting: {_T['blind']}")
        if not f:
            return _msg("nothing left to add above your quality floor")
        # films on your list have no size cap here
        fy = _year_int(f.get("y"))
        j = jobs.submit(f["id"], f["t"], fy, max_gb=None if listed else S["max_gb"], origin="autopilot", why=f["why"])
        st["history"].append({"tmdb": f["id"], "title": f["t"], "year": fy, "why": f["why"], "job": j["id"],
                              "source": "list" if listed else "plan",
                              "t": time.time(), "day": today, "c": f.get("c"), "g": f.get("g"), "dir": f.get("dir"),
                              "l": f.get("l"), "y": fy, "p": f.get("p"), "mu": f.get("mu")})
        _write(st)
        return _msg(f"adding {f['t']} ({f.get('y')}) [{n_shelf + 1}/{S['shelf']}]: {f['why']}")


def _msg(m: str) -> str:
    _T["last_msg"] = m
    return m


def _loop() -> None:
    if SHUTDOWN.wait(60):     # let the server settle first
        return
    while not SHUTDOWN.is_set():
        try:
            step()
        except Exception as e:
            _msg(f"error: {e}")
        if SHUTDOWN.wait(CHECK_EVERY):
            break


def start() -> None:
    with _LOCK:
        t = _T.get("thread")
        if t is None or not t.is_alive():
            _T["thread"] = register_thread(threading.Thread(target=_loop, name="plex-autopilot", daemon=True))
            _T["thread"].start()
