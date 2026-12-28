"""'Next': ten films to consider after the last thing you watched.

What you watched last is the most recent of:
  * the Letterboxd RSS feed (checked live, cached for 10 minutes),
  * Plex's watch history (films you finished on any Plex player),
  * ratings and *seen* marks you log in this app,
  * what you typed yourself ("I just watched…"), which wins until you watch something newer.

The ten picks come from the same unseen pool the recommender scores (predicted rating ``mu``). Each film's
position in *theme space* (the model's 64-dimension embedding of keywords, genres, mood and form, country, era
and synopsis; people are left out) says how close it sits to the film you just finished:
Thirty picks in three tiers of ten:
  * Tier 1, close in theme, style, pacing and tone (theme embedding, the pace register, mood and colour palette);
  * Tier 2, a clear 180: little shared in theme and flipped on at least two of pace, tone, colour and genre;
  * Tier 3, inspired follow-ups, each with its own written reason: the same people behind the camera, a rare
    shared motif, a film you loved that sits between them, the same theme in the opposite register, the crowd
    pairing them, or the same year a world apart.
How it landed for you (your rating, or the overall score in "Tell me more", against your average) sets the order:
loved it, Tier 1 first; middling or missed, the 180 and inspired tiers lead, Tier 1 shrinks to films predicted well
above it, and nothing by the same director. The pace register (``register``) runs from contemplative art cinema to
kinetic genre cinema, so a slow film's 180 is a fast one, not another slow film from elsewhere.
One film per director. Every pick says what it shares with the film you watched (from TMDB keywords and genres).
A film outside the model's pool (something brand new) is placed in theme space by averaging the films TMDB
recommends alongside it.
"""
from __future__ import annotations

import ast
import base64
import json
import logging
import re
import threading
import time
import zlib
from datetime import datetime, timezone

import numpy as np

from .config import PATHS
from .io_utils import backup_path, write_json_atomic

STATE = PATHS.state / "last_watch.json"
_C = {"bundle_t": None, "emb": None, "rss": None, "rss_t": 0.0, "cat": None, "cat_t": None, "cat_look": 0.0}
_LOCK = threading.Lock()
_CAT_LOCK = threading.Lock()


# ------------------------------------------------------------------------------------------ data
def _embeddings():
    """id -> unit vector, for the rated films and the unseen pool, from the app bundle."""
    t = PATHS.bundle.stat().st_mtime
    if _C["bundle_t"] == t and _C["emb"]:
        return _C["emb"]
    b = json.loads(PATHS.bundle.read_text(encoding="utf-8"))
    d = b["device"]
    k = d["dims"]

    def dec(s):
        a = np.frombuffer(base64.b64decode(s), dtype=np.int8).astype(np.float32) / 127
        a = a.reshape(-1, k)
        return a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-6)
    P, R = dec(d["pool"]["E"]), dec(d["rated"]["E"])
    pool = {"ids": d["pool"]["ids"], "E": P, "mu": np.array(d["pool"]["mu"]), "lo": d["pool"]["lo"], "hi": d["pool"]["hi"],
            "t": d["pool"]["t"], "y": d["pool"]["y"], "p": d["pool"]["p"]}
    vec = {i: R[n] for n, i in enumerate(d["rated"]["ids"])}
    vec.update({i: P[n] for n, i in enumerate(d["pool"]["ids"])})
    rated = {r["id"]: r for r in b["rated"]}
    recent = (b.get("recent") or {}).get("films") or []
    emb = {"pool": pool, "vec": vec, "rated": rated, "recent": recent, "b_now": b["meta"].get("b_now"),
           "pidx": {i: n for n, i in enumerate(d["pool"]["ids"])}}
    _C.update(bundle_t=t, emb=emb)
    return emb


def _cat() -> dict:
    """The film catalogue, read again after a retrain has rewritten it (looked at once a minute)."""
    if _C["cat"] is not None and time.time() - _C["cat_look"] < 60:
        return _C["cat"]
    with _CAT_LOCK:            # 20 films starting together each loaded it, which ran the app out of memory
        if _C["cat"] is not None and time.time() - _C["cat_look"] < 60:
            return _C["cat"]
        from .catalog import CATALOG_FILE, load_catalog
        try:
            t = CATALOG_FILE.stat().st_mtime
        except OSError:
            t = None
        if _C["cat"] is None or (t is not None and t != _C["cat_t"]):
            try:
                _C["cat"], _C["cat_t"] = load_catalog(), t
            except (OSError, ValueError, EOFError):        # keep the copy in memory and look again in a minute
                if _C["cat"] is None:
                    raise
        _C["cat_look"] = time.time()
    return _C["cat"]


def _lit(v, default):
    if isinstance(v, (list, dict)):
        return v
    try:
        return ast.literal_eval(v) if isinstance(v, str) and v[:1] in "[{" else default
    except Exception:
        return default


def details(tmdb_id: int) -> dict:
    """Title, year, genres, countries, keywords, director, poster: catalog first, then TMDB."""
    c = _cat().get(f"m{tmdb_id}")
    if c:
        crew = _lit(c.get("crew"), {})
        return {"id": tmdb_id, "t": c.get("title"), "y": int(str(c.get("year") or 0)[:4] or 0) or None,
                "p": c.get("poster") if c.get("poster") not in (None, "None") else None,
                "g": _lit(c.get("genres"), []), "c": _lit(c.get("countries"), []), "kw": _lit(c.get("keywords"), []),
                "l": c.get("lang"), "dir": [p[1] for p in crew.get("director", [])][:2],
                "ov": (c.get("overview") or "")[:260], "rt": c.get("runtime")}
    try:
        from .tmdb import TMDB
        d = TMDB().get(f"/movie/{tmdb_id}", append_to_response="credits,keywords") or {}
        return {"id": tmdb_id, "t": d.get("title"), "y": int((d.get("release_date") or "0")[:4]) or None,
                "p": d.get("poster_path"), "g": [g["name"] for g in d.get("genres", [])],
                "c": [c["iso_3166_1"] for c in d.get("production_countries", [])], "l": d.get("original_language"),
                "kw": [k["name"] for k in (d.get("keywords") or {}).get("keywords", [])],
                "dir": [c["name"] for c in (d.get("credits") or {}).get("crew", []) if c.get("job") == "Director"][:2]}
    except Exception:
        return {"id": tmdb_id, "t": None, "y": None, "g": [], "c": [], "kw": [], "dir": []}


# ------------------------------------------------------------------------------------------ last watch
def _ts(s: str | None) -> float:
    if not s:
        return 0.0
    for fmt in ("%Y-%m-%d", "%a, %d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            d = datetime.strptime(s, fmt)
            if not d.tzinfo:
                d = d.replace(tzinfo=timezone.utc)
            return d.timestamp()
        except ValueError:
            continue
    return 0.0


def _from_rss() -> dict | None:
    if time.time() - _C["rss_t"] < (600 if _C["rss"] is not None else 60):
        return _C["rss"]
    best = None
    try:
        from .rss import fetch
        entries = fetch()
        _remember({int(e["tmdb_id"]) for e in entries if e.get("tmdb_id") and e.get("media_type") == "movie"})
        for e in entries:
            if e.get("tmdb_id") and e.get("media_type") == "movie":
                t = max(_ts(e.get("published")), _ts(e.get("watched_date")))
                if not best or t > best["at"]:
                    best = {"id": int(e["tmdb_id"]), "t": e["name"], "y": e.get("year"), "at": t, "rating": e.get("rating"),
                            "source": "Letterboxd", "when": e.get("watched_date")}
    except Exception:
        best = None
    _C.update(rss=best, rss_t=time.time())
    return best


def _from_plex() -> dict | None:
    try:
        from .acquire.settings import load
        from .acquire.plex import Plex
        s = load()
        p = Plex(s.plex_url, s.plex_token)
        d = p._get("/status/sessions/history/all", sort="viewedAt:desc", **{"X-Plex-Container-Size": 25,
                                                                           "X-Plex-Container-Start": 0}) or {}
        for m in (d.get("MediaContainer") or {}).get("Metadata", []):
            if m.get("type") != "movie":
                continue
            key = m.get("ratingKey")
            md = ((p._get(f"/library/metadata/{key}", includeGuids=1) or {}).get("MediaContainer") or {}).get("Metadata", [{}])[0]
            tm = next((int(g["id"][7:]) for g in md.get("Guid", []) if g.get("id", "").startswith("tmdb://")), None)
            if tm:
                return {"id": tm, "t": m.get("title"), "y": m.get("year") or md.get("year"), "at": float(m.get("viewedAt") or 0),
                        "source": "Plex", "when": datetime.fromtimestamp(float(m.get("viewedAt") or 0)).strftime("%Y-%m-%d")}
    except Exception:
        return None
    return None


def _from_app() -> dict | None:
    fb = PATHS.state / "feedback.jsonl"
    best = None
    if fb.exists():
        for ln in fb.read_text(encoding="utf-8").splitlines()[-400:]:
            try:
                e = json.loads(ln)
            except Exception:
                continue
            if e.get("type") in ("rate", "seen") and e.get("tmdb_id"):
                t = _ts((e.get("ts") or "")[:19] + "Z") or _ts(e.get("date"))
                if not best or t >= best["at"]:
                    best = {"id": int(e["tmdb_id"]), "t": e.get("title"), "y": e.get("year"), "at": t,
                            "rating": e.get("rating"), "source": "this app", "when": e.get("date")}
    return best


def _manual() -> dict | None:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return None


def set_last(tmdb_id: int | None, title: str = "", year=None) -> dict | None:
    if not tmdb_id:
        STATE.unlink(missing_ok=True)
        return None
    rec = {"id": int(tmdb_id), "t": title, "y": year, "at": time.time(), "source": "you",
           "when": time.strftime("%Y-%m-%d")}
    write_json_atomic(STATE, rec)
    return rec


def last_watch() -> dict | None:
    cands = [c for c in (_manual(), _from_rss(), _from_plex(), _from_app()) if c]
    if not cands:
        emb = _embeddings()
        r = (emb["recent"] or [None])[0]
        return {"id": r["id"], "t": r["t"], "y": r.get("y"), "at": _ts(r.get("d")), "rating": r.get("r"),
                "source": "your last export", "when": r.get("d")} if r else None
    best = max(cands, key=lambda c: c["at"])
    best["others"] = [{"source": c["source"], "t": c["t"], "when": c.get("when")} for c in cands if c is not best]
    return best


# ------------------------------------------------------------------------------------------ picks
def _vector(tmdb_id: int):
    emb = _embeddings()
    v = emb["vec"].get(tmdb_id)
    if v is not None:
        return v, "model"
    try:
        from .tmdb import TMDB
        api = TMDB()
        ids = [r["id"] for path in (f"/movie/{tmdb_id}/recommendations", f"/movie/{tmdb_id}/similar")
               for r in (api.get(path) or {}).get("results", [])]
        vs = [emb["vec"][i] for i in ids if i in emb["vec"]]
        if len(vs) >= 3:
            m = np.mean(vs, axis=0)
            return m / max(np.linalg.norm(m), 1e-6), f"placed via {len(vs)} related films"
    except Exception:
        pass
    return None, "unknown"


_TITLES: dict = {"cat": None, "idx": {}}


def _title_index() -> dict[str, list[tuple[int, int]]]:
    """Lower-cased title (and original title) -> [(year, tmdb id)] for every film in the catalogue. Built once per
    catalogue: it took ~4 s, and _watched_ids rebuilt it every 10 minutes though only your export had changed."""
    cat = _cat()
    if _TITLES["cat"] is not cat:
        idx: dict[str, list] = {}
        for k, v in cat.items():
            if v.get("media") == "movie":
                for t in {str(v.get("title") or "").lower(), str(v.get("original_title") or "").lower()}:
                    if t:
                        idx.setdefault(t, []).append((int(str(v.get("year") or 0)[:4] or 0), int(k[1:])))
        _TITLES.update(cat=cat, idx=idx)
    return _TITLES["idx"]


def _watched_ids() -> set[int]:
    """Every film you've logged on Letterboxd (watched, diary, ratings, reviews, RSS), rated or not, matched to TMDB.
    Matching is by the export's own TMDB match, then by title with the year allowed to differ by one (Letterboxd and
    TMDB often disagree on the year: Beast 2017/2018, Antiporno 2016/2017)."""
    if "_wids" in _C and time.time() - _C["_wids"][0] < 600:
        return _C["_wids"][1]
    out: set[int] = set()
    try:
        import pandas as pd
        from .catalog import load_matches
        ex = PATHS.raw / "export"
        rows = []
        for f in ("watched.csv", "diary.csv", "ratings.csv", "reviews.csv"):
            if (ex / f).exists():
                d = pd.read_csv(ex / f, usecols=lambda c: c in ("Name", "Year", "Letterboxd URI"))
                rows.append(d)
        if not rows:                 # no export, or one being swapped in: that isn't "seen nothing"
            raise FileNotFoundError("there is no Letterboxd export in data/raw/export")
        W = pd.concat(rows)
        try:
            mt = load_matches()
            mt = mt[mt["media_type"] == "movie"]
        except Exception:
            mt = None
        idx = _title_index()
        mkeys: dict[str, int] = {}
        if mt is not None and len(mt):
            mkeys = {str(k): int(t) for k, t in zip(mt["key"], mt["tmdb_id"]) if pd.notna(t)}
        from .ingest import film_key
        for _, r in W.drop_duplicates(["Name", "Year"]).iterrows():
            try:
                y = int(float(r["Year"]))
            except (TypeError, ValueError):
                y = 0
            hit = mkeys.get(film_key(str(r["Name"]), str(y) if y else ""))
            if hit:                   # the export's own TMDB match: survives accents and punctuation
                out.add(hit)
            for yy, i in idx.get(str(r["Name"]).lower(), []):
                if not y or abs(yy - y) <= 1:
                    out.add(i)
    except Exception as e:
        # an unreadable export would look like "seen nothing": remember that it failed, so anything that fetches films
        # (autopilot, Add) can refuse to guess. The pages still show, just without that filter.
        logging.getLogger(__name__).warning("couldn't read your Letterboxd films: %s", e)
        _C["_wids_err"] = time.time()
        return out
    _C.pop("_wids_err", None)
    _C["_wids"] = (time.time(), out)
    return out


LIVE = PATHS.state / "live_seen.json"


def _remember(ids: set[int]) -> None:
    """Films from your live Letterboxd feed. The feed only holds the last 50, so every one it ever shows is kept."""
    try:
        old = _live_file()
    except OSError as e:              # in use for a moment: writing now would leave only the feed's last 50
        logging.getLogger(__name__).warning("couldn't read %s; not adding to it this time: %s", LIVE.name, e)
        return
    if ids - old:
        write_json_atomic(LIVE, sorted(old | ids), backup=True)


def _live_file() -> set[int]:
    """The saved films, from the backup when the file is damaged. Raises OSError when it exists but can't be opened."""
    for p in (LIVE, backup_path(LIVE)):
        try:
            return {int(i) for i in json.loads(p.read_text(encoding="utf-8"))}
        except FileNotFoundError:
            continue
        except (ValueError, TypeError) as e:
            logging.getLogger(__name__).warning("%s is damaged: %s", p.name, e)
    return set()


def live_seen() -> set[int]:
    """Films you've watched since the last Letterboxd export and rebuild: the live Letterboxd feed, films you told the
    app about, films you marked as your last watch, and films Plex has played to the end."""
    _from_rss()                       # refreshes the file above at most every 10 minutes
    out, bad = set(), ""
    try:
        out = _live_file()
    except OSError as e:
        bad = f"{LIVE.name}: {e}"
    try:
        from .rss import load as rss_load
        r = rss_load()
        if len(r):
            out |= {int(i) for i in r[r["media_type"] == "movie"]["tmdb_id"].dropna()}
    except Exception as e:
        bad = f"rss_entries.csv: {e}"
    _C["_live_err"] = bad             # seen_strict refuses to guess; the pages still show
    try:
        out |= {int(i) for i in json.loads(TELL.read_text(encoding="utf-8"))}
    except Exception:
        pass
    m = _manual()
    if m and m.get("id"):
        out.add(int(m["id"]))
    try:
        from .acquire import autopilot
        out |= {int(i) for i in (autopilot.library().get("watched") or ())}
    except Exception:
        pass
    return out


def seen_strict() -> set[int]:
    """Every film you've seen, or an error when your Letterboxd films couldn't be read: for callers that would
    otherwise download a film you've seen (autopilot, Add)."""
    out = _seen()
    if "_wids_err" in _C or _C.get("_live_err"):
        raise RuntimeError("your Letterboxd films couldn't be read")
    return out


def _seen() -> set[int]:
    emb = _embeddings()
    out = set(emb["rated"]) | _watched_ids() | live_seen()
    out |= feedback_ids(("rate", "seen", "not_interested"))
    return out


def feedback_ids(types: tuple[str, ...]) -> set[int]:
    """TMDB ids with a live feedback event of one of these types: undone events are taken back out first."""
    from .dataset import replay_feedback
    out = set()
    for e in replay_feedback():
        try:
            if e.get("type") in types and e.get("tmdb_id"):
                out.add(int(e["tmdb_id"]))
        except (TypeError, ValueError):
            pass
    return out


def _concepts(d: dict) -> dict:
    """Mood / theme / form concepts the recommender's lexicon reads from a film's keywords and genres."""
    if "_con" not in d:
        try:
            from . import lexicon
            sc = lexicon.score(d.get("kw") or [], d.get("g") or [])
            d["_con"] = {k[1].replace("_", " "): v for k, v in sc.items() if v > 0.25}
        except Exception:
            d["_con"] = {}
    return d["_con"]


def _shared(a: dict, b: dict) -> list[str]:
    ca, cb = _concepts(a), _concepts(b)
    con = sorted((k for k in ca if k in cb), key=lambda k: -min(ca[k], cb[k]))[:3]
    kw = [k for k in b.get("kw", []) if k in set(a.get("kw", []))][:2]
    g = [x.lower() for x in b.get("g", []) if x in set(a.get("g", []))][:2]
    out = []
    for x in con + kw + g:
        if x not in out:
            out.append(x)
    return out[:4]


# ------------------------------------------------------------------------------------------ register (pace & style)
GENRE_PACE = {"Action": 1.0, "Thriller": 0.6, "Horror": 0.5, "Science Fiction": 0.6, "Crime": 0.35, "Adventure": 0.6,
              "Comedy": 0.35, "Animation": 0.2, "Fantasy": 0.3, "War": 0.3, "Western": 0.2, "Drama": -0.35,
              "Documentary": -0.5, "History": -0.2, "Romance": -0.1, "Family": 0.1, "Mystery": 0.15}


def register(tmdb_id: int) -> float | None:
    """Where a film sits between contemplative art cinema (negative, e.g. Sátántangó -1.6, Erice ~0) and kinetic
    genre cinema (positive, e.g. Gamer 2.3, Hardcore Henry 3.0): genres, action/minimalism/long-take moods,
    runtime, English-language, how widely seen and how expensive it was."""
    cat = _cat()
    if _REG_MEMO["cat"] is not cat:
        _REG_MEMO.update(cat=cat, v={})
    memo = _REG_MEMO["v"]
    if tmdb_id not in memo:      # pure in the film's catalogue entry; the pages asked for it ~9 times per film
        memo[tmdb_id] = _register(cat.get(f"m{tmdb_id}"))
    return memo[tmdb_id]


_REG_MEMO: dict = {"cat": None, "v": {}}


def _register(c: dict | None) -> float | None:
    import math
    if not c:
        return None
    g, kw = _lit(c.get("genres"), []), _lit(c.get("keywords"), [])
    try:
        from . import lexicon
        sc = lexicon.score(kw, g)
    except Exception:
        sc = {}
    k = sum(GENRE_PACE.get(x, 0) for x in g) / max(1, len(g)) ** 0.5
    k += (1.2 * sc.get(("intensity", "spectacle_action"), 0) - 0.9 * sc.get(("formal", "minimalism"), 0)
          - 0.8 * sc.get(("formal", "long_take"), 0) - 0.4 * sc.get(("atmosphere", "melancholy"), 0)
          - 0.3 * sc.get(("thematic", "existential"), 0) + 0.3 * sc.get(("thematic", "violence_brutality"), 0))

    def num(v, d=0.0):
        try:
            return float(v)
        except (TypeError, ValueError):
            return d
    k += 0.004 * (110 - num(c.get("runtime"), 110)) + 0.25 * (c.get("lang") == "en")
    k += 0.08 * (math.log10(num(c.get("vote_count")) + 1) - 2.5)
    b = num(c.get("budget"))
    k += 0.1 * (math.log10(b + 1) - 6) if b > 0 else 0
    return round(k, 2)


def _registers():
    emb = _embeddings()
    if emb.get("K") is None:
        emb["K"] = np.array([np.nan if (r := register(int(i))) is None else r for i in emb["pool"]["ids"]])
    return emb["K"]


# ------------------------------------------------------------------------------------------ "tell me more"
TELL = PATHS.state / "tell_more.json"
ASPECTS = {"craft": "Technical craft", "acting": "Acting", "style": "Style", "plot": "Story", "score": "Score",
           "overall": "Overall enjoyment"}


def tell_get(tmdb_id: int) -> dict | None:
    try:
        return json.loads(TELL.read_text(encoding="utf-8")).get(str(tmdb_id))
    except Exception:
        return None


def tell_set(tmdb_id: int, title: str, aspects: dict) -> dict:
    """Save how you felt about a film, aspect by aspect (0.5-5). Strong feelings about its music or its actors
    become Profile rules (so they shape every list, and you can undo them there)."""
    try:
        allv = json.loads(TELL.read_text(encoding="utf-8"))
    except Exception:
        allv = {}
    a = {k: max(0.5, min(5.0, float(v))) for k, v in aspects.items() if k in ASPECTS and v not in (None, "")}
    allv[str(tmdb_id)] = {**a, "t": title, "at": time.time()}
    write_json_atomic(TELL, allv, indent=1)
    from . import taste
    c = _cat().get(f"m{tmdb_id}") or {}
    crew, cast = _lit(c.get("crew"), {}), _lit(c.get("cast"), [])
    people = {"score": [p[1] for p in crew.get("composer", [])[:1]], "acting": [p[1] for p in cast[:2]],
              "craft": [p[1] for p in crew.get("dop", [])[:1]]}
    for asp, names in people.items():
        v = a.get(asp)
        for nm in names:
            key = f"person:{nm}"
            cur = taste.rule_of(key)
            if v is not None and (v >= 4.5 or v <= 1.5) and not (cur and cur.get("src") == "you"):
                taste.add_rule(key, 1 if v >= 4.5 else -1, nm, f"{ASPECTS[asp].lower()} in {title}: {v:g}★", f"Tell me more · {title}")
    return allv[str(tmdb_id)]


FAMILIES = {"style": ("concept:formal.", "concept:atmosphere."), "plot": ("concept:thematic.", "kw:"),
            "craft": ("concept:formal.",), "acting": ("person:",), "score": ("person:",)}


def _aspect_bonus(last_id: int, cand_id: int, tell: dict) -> float:
    """Pull toward what you liked about the last film and away from what you didn't, via shared traits."""
    if not tell:
        return 0.0
    from . import taste
    A, B = taste.features(last_id), taste.features(cand_id)
    out = 0.0
    for asp, pre in FAMILIES.items():
        v = tell.get(asp)
        if v is None:
            continue
        fa = {f for f in A if f.startswith(pre)}
        if not fa:
            continue
        ov = len(fa & B) / len(fa)
        out += (v - 3.0) / 2.0 * ov * 0.5
    return out


# ------------------------------------------------------------------------------------------ picks
def _landed(rating: float, tell: dict | None = None) -> float:
    """How much you enjoyed it: your overall stars, moved up or down by how you scored its parts."""
    parts = [float(v) for k, v in (tell or {}).items() if k in ASPECTS and k != "overall" and v is not None]
    return rating if not parts else 0.7 * rating + 0.3 * sum(parts) / len(parts)


def _mode(rating: float | None, mean: float, tell: dict | None = None) -> str:
    """Your own scale, checked against what you said: Klute and A Snake of June at 3.5 were films you enjoyed, The
    Spirit of the Beehive at 3 was middling. 3.5 and up is always at least "liked"; good sub-scores can lift a 3."""
    if rating is None:
        return "unrated"
    if rating >= max(4.0, min(4.5, mean + 0.6)):
        return "loved"
    x = _landed(rating, tell)
    if rating >= 3.5 or x >= 3.4:
        return "liked"
    return "mixed" if x >= 2.75 else "missed"


MODE_TEXT = {
    "loved": "You loved it, so the closest matches come first, then inspired follow-ups, then a full change of direction.",
    "liked": "You liked it, so we keep going: close matches first, leaning on the parts you rated highest, then inspired follow-ups, then a full change of direction.",
    "mixed": "It was middling for you, so inspired follow-ups lead, then a clear 180; close matches are last and limited to ones you're predicted to like a lot more.",
    "missed": "It didn't land for you, so a clear 180 leads and nothing is by the same director; close matches are last and only the ones predicted well above it.",
    "unrated": "You haven't rated it yet. Rate it in Tell me more and the order of these tiers follows how it landed.",
}
ORDER = {"loved": ["similar", "inspired", "flip"], "liked": ["similar", "inspired", "flip"], "unrated": ["similar", "inspired", "flip"],
         "mixed": ["inspired", "flip", "similar"], "missed": ["flip", "inspired", "similar"]}
TIERS = {"similar": "Close match", "flip": "Complete 180", "inspired": "Inspired picks"}
DARK = ("dread", "melancholy", "grief_loss", "tragedy", "isolation", "alienation", "psychological_unease", "existential",
        "violence_brutality")
LIGHT = ("humor_warmth", "spectacle_action", "love_romance")


def _colours() -> dict:
    if _C.get("col") is None:
        try:
            _C["col"] = json.loads((PATHS.cache / "colors.json").read_text(encoding="utf-8"))
        except Exception:
            _C["col"] = {}
    return _C["col"]


def _tone(fe: set) -> float:
    d = sum(1 for k in DARK if any(f.endswith("." + k) for f in fe))
    l = sum(1 for k in LIGHT if any(f.endswith("." + k) for f in fe))
    return (l - d) / 3.0


def _kw_df() -> dict:
    if _C.get("df") is None:
        from collections import Counter
        df = Counter()
        for c in _cat().values():
            df.update(set(_lit(c.get("keywords"), [])))
        _C["df"] = df
    return _C["df"]


def _people(tmdb_id: int) -> dict:
    c = _cat().get(f"m{tmdb_id}") or {}
    crew, cast = _lit(c.get("crew"), {}), _lit(c.get("cast"), [])
    out = {role: [p[1] for p in crew.get(role, [])[:2]] for role in ("dop", "composer", "editor", "writer", "production_design")}
    out["cast"] = [p[1] for p in cast[:6]]
    out["director"] = [p[1] for p in crew.get("director", [])[:2]]
    return out


ROLE_N = {"dop": "cinematographer", "composer": "composer", "editor": "editor", "writer": "writer",
          "production_design": "designer", "cast": "actor"}
ROLE = {"dop": "shot", "composer": "scored", "editor": "cut", "writer": "wrote", "production_design": "designed", "cast": "acts in"}


def _crowd_recs(tmdb_id: int) -> list[int]:
    key = f"recs{tmdb_id}"
    if key not in _C:
        try:
            from .tmdb import TMDB
            _C[key] = [r["id"] for r in (TMDB().get(f"/movie/{tmdb_id}/recommendations") or {}).get("results", [])][:40]
        except Exception:
            _C[key] = []
    return _C[key]


def _first_sentence(t: str | None) -> str:
    t = (t or "").strip()
    if not t:
        return ""
    parts = t.split(". ")
    cut = parts[0].rstrip(".")
    if len(cut) < 70 and len(parts) > 1:
        cut += ". " + parts[1].rstrip(".")
    return cut[:240] + ("…" if len(cut) > 240 else "")


PACE_W = lambda k: ("fast and kinetic" if k > 1.4 else "genre-paced" if k > 0.7 else "measured" if k > 0.15
                     else "slow and contemplative")


# lexicon names that read badly once the underscore is dropped ("love romance")
THEME_WORD = {"love romance": "love and romance", "society power": "society and power", "spectacle action": "action and spectacle",
              "violence brutality": "violence", "grief loss": "grief and loss", "humor warmth": "humor and warmth",
              "existential": "existential questions"}


def _themes(xs: list[str]) -> str:
    ws = [THEME_WORD.get(x, x) for x in xs]
    return (", " if any(" and " in w for w in ws) else " and ").join(ws)


def _pace_change(a: float, b: float) -> str:
    """How film b's pace compares with film a's, from the register, always in the right direction."""
    s = b - a
    return ("much faster" if s > 1.2 else "faster" if s > 0.6 else "much slower" if s < -1.2 else "slower" if s < -0.6
            else "similar in pace")


def _connection(X: dict, d: dict, i_sim: float, emb, last_vec, cand_vec, kreg: tuple, used_types: dict) -> tuple[str, str, float] | None:
    """The most surprising, concrete link between the last film and a candidate, written out in full.
    Kinds: the same hands (crew), a rare shared motif, a film you loved that bridges them, a mirrored theme
    in the opposite register, the crowd pairing them, and two films made the same year a world apart.
    Each sentence says only what was measured here: the pace change in its real direction, and closeness as it is."""
    lt, ct = X.get("t") or "it", d.get("t") or "this"
    from .countries import country
    place = lambda f: country(f["c"][0]) if f.get("c") else ""
    where = lambda f: ", ".join(str(x) for x in (place(f), f.get("y")) if x) or "year unknown"
    ov = _first_sentence(d.get("ov"))
    ov = "" if not ov else " " + ov + ("" if ov[-1] in ".!?…" else ".")
    shift = kreg[1] - kreg[0]
    pace = _pace_change(*kreg)
    opts: list[tuple[str, str, float]] = []
    # 1. the same hands, a different film
    A, B = _people(X["id"]), _people(d["id"])
    dirs = set(A.get("director") or []) | set(B.get("director") or [])
    shared = [(role, nm) for role in ("cast", "dop", "composer", "editor", "writer", "production_design")
              for nm in A.get(role, []) if nm in B.get(role, []) and nm not in dirs]
    if shared:
        said = "; ".join(f"{nm} {ROLE[role]} both" for role, nm in shared[:3])
        lead = shared[0][1]
        short = f"{lead} is in both" if shared[0][0] == "cast" else f"same {ROLE_N[shared[0][0]]}: {lead}"
        opts.append(("hands", f"{said}. {ct} ({where(d)}, directed by {', '.join(d.get('dir') or ['someone else'])}) is {pace} "
                     f"{'to' if pace == 'similar in pace' else 'than'} {lt}.{ov}", 1.5 + 0.3 * len(shared) + {"cast": 1.0, "dop": 0.8, "composer": 0.8, "writer": 0.6, "editor": 0.4}.get(shared[0][0], 0.1), short))
    # 2. a rare motif only a handful of films share
    df = _kw_df()
    rare = sorted((k for k in set(X.get("kw") or []) & set(d.get("kw") or []) if df.get(k, 999) <= 60), key=lambda k: df[k])
    if rare:
        k = rare[0]
        more = [x for x in rare[1:3]]
        opts.append(("motif", f"Both are tagged with {k}{(' and ' + ', '.join(more)) if more else ''}. Only {df[k]} of the "
                     f"{len(_cat()):,} films in your catalogue share {'the first of those tags' if more else 'that tag'}. {ct} ({where(d)}) is {pace} "
                     f"{'to' if pace == 'similar in pace' else 'than'} {lt}.{ov}", 1.7 + 0.6 * (60 - df[k]) / 60, "also about " + re.sub(r"\s*\(.*?\)", "", k)))
    # 3. the same question, answered in the opposite register
    from . import taste
    FA, FB = taste.features(X["id"]), taste.features(d["id"])
    th = [f.split(".", 1)[1].replace("_", " ") for f in FA & FB if f.startswith("concept:thematic.")]
    if th and abs(shift) > 0.9:
        opts.append(("mirror", f"Both are about {_themes(th[:2])}. {lt} is {PACE_W(kreg[0])}; {ct} ({where(d)}) is {pace}.{ov}", 1.3, f"same theme ({_themes(th[:1])}), {pace}"))
    # 4. a film you loved that sits between them
    R = emb["rated"]
    best = None
    for rid, r in R.items():
        if (r.get("r") or 0) < 4.5 or rid in (X["id"], d["id"]):
            continue
        rv = emb["vec"].get(rid)
        if rv is None:
            continue
        a, b = float(rv @ last_vec), float(rv @ cand_vec)
        if best is None or min(a, b) > best[0]:
            best = (min(a, b), r, a, b)
    s1 = s2 = []
    if best and best[0] <= 0.5:
        best = None
    if best:
        _, r, a, b = best
        RB = details(r["id"])
        generic = {g.lower() for g in GENRE_PACE} | {"science fiction", "romance", "music"}
        s1 = [x for x in _shared(X, RB) if x not in generic][:2]
        s2 = [x for x in _shared(RB, d) if x not in generic][:2]
        if not (s1 and s2):
            best = None
    if best:
        _, r, a, b = best
        pa, pb = round(100 * a), round(100 * b)
        sits = (f"about equally close to both ({pa}% and {pb}% theme match)" if abs(pa - pb) < 10 else
                f"closer to {lt if pa > pb else ct} ({max(pa, pb)}% theme match) than to {ct if pa > pb else lt} ({min(pa, pb)}%)")
        opts.append(("bridge", f"The link is {r['t']}, which you gave {r['r']:g}★. It shares {_themes(s1)} with {lt} and "
                     f"{_themes(s2)} with {ct} ({where(d)}), and is {sits}.{ov}", 1.0 + best[0], f"linked by {r['t']}, your {r['r']:g}★"))
    # 5. the crowd pairs them, though on paper they share little
    if d["id"] in _crowd_recs(X["id"]) and i_sim < 0.55:
        opts.append(("crowd", f"TMDB recommends {ct} ({where(d)}) to people looking at {lt}, although the two share few themes "
                     f"in your taste model.{ov}", 1.0, "TMDB pairs them"))
    # 6. made in the same year, a world apart
    if X.get("y") and d.get("y") == X.get("y") and (d.get("c") or [None])[0] != (X.get("c") or [None])[0]:
        opts.append(("year", f"{ct} ({where(d)}) came out the same year as {lt}{f' ({place(X)})' if place(X) else ''}. It is {pace} "
                     f"{'to' if pace == 'similar in pace' else 'than'} {lt}.{ov}", 0.6,
                     f"also from {X['y']}{f' ({place(d)})' if place(d) else ''}"))
    if not opts:
        return None
    opts.sort(key=lambda o: -(o[2] - 0.7 * used_types.get(o[0], 0)))
    return opts[0]


SHOWN = STATE.parent / "next_shown.json"


def _shown_get() -> dict:
    try:
        return json.loads(SHOWN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _shown_add(last_id: int, ids: list) -> None:
    """Remember which last-watched films each pick was shown after (the 8 most recent), to rotate them out."""
    d = _shown_get()
    for i in ids:
        ks = [k for k in d.get(str(i), []) if k != str(last_id)] + [str(last_id)]
        d[str(i)] = ks[-8:]
    try:
        write_json_atomic(SHOWN, d)
    except OSError:
        pass


def _plex_ids() -> set:
    try:
        from .acquire import autopilot
        return set(autopilot.library().get("tmdb") or ())
    except Exception:
        return set()


def _backdrop(tmdb_id: int) -> str | None:
    b = (_cat().get(f"m{tmdb_id}") or {}).get("backdrop")
    return b if b and b != "None" else None


_JUNK = re.compile(r"royal rumble|wrestlemania|summerslam|survivor series|\bwwe\b|\bufc\b|in concert|concert at|live at the|anniversary concert", re.I)


SERIAL_KW = {"serial", "film serial", "movie serial", "cliffhanger", "chapter play", "chapterplay"}


def _age_days(c: dict) -> float:
    try:
        return (datetime.now() - datetime.strptime(str(c.get("release_date") or "")[:10], "%Y-%m-%d")).days
    except ValueError:
        return 9999


def findable(c: dict, floor: int = 150) -> bool:
    """Can you realistically find and want this: enough of an audience (TMDB votes track Letterboxd and torrent
    availability closely) and not a 1930s-50s cliffhanger serial cut into a feature. Votes take time to come in, so a
    film needs 40% of them in its first six months and 70% until it's a year and a half old."""
    age = _age_days(c)
    floor = floor * (0.4 if age < 183 else 0.7 if age < 548 else 1)
    kw = {str(k).lower() for k in _lit(c.get("keywords"), [])}
    if kw & SERIAL_KW:
        return False
    return int(c.get("vote_count") or 0) >= floor


def rut_state(n: int = 8) -> dict:
    """A rough patch is a run of films that didn't land, not a run of one genre: of your last n diary films, half or
    more at 2.5★ or below, or an average well under your norm. Provisional thresholds; a streak you enjoyed never counts."""
    R = _embeddings()["rated"]
    rows = sorted((r for r in R.values() if r.get("r") is not None and r.get("d")), key=lambda r: r["d"])[-n:]
    if len(rows) < n:
        return {"rut": False}
    allr = [r["r"] for r in R.values() if r.get("r") is not None]
    mean = sum(allr) / len(allr)
    rs = [r["r"] for r in rows]
    low = sum(x <= 2.5 for x in rs)
    avg = sum(rs) / len(rs)
    rut = low >= n // 2 or avg <= mean - 0.6
    return {"rut": rut, "low": low, "avg": round(avg, 2), "mean": round(mean, 2), "n": n,
            "why": f"{low} of your last {n} films were 2.5★ or lower (average {avg:.1f}★ against your usual {mean:.1f}★)" if rut else ""}


def _lang(tmdb_id: int) -> str:
    """Original spoken language (TMDB original_language): "en" goes to the English section, anything else to Foreign."""
    return str((_cat().get(f"m{tmdb_id}") or {}).get("lang") or "en")


def picks(last: dict, n: int = 10, lang: str | None = None, owned_only: bool = False) -> dict:
    """``owned_only``: only unwatched films already in your Plex, with no penalty for owning them."""
    emb = _embeddings()
    v, how = _vector(last["id"])
    if v is None:
        return {"items": [], "note": "Couldn't place this film in your taste space yet (too new or too obscure)."}
    P = emb["pool"]
    sims = P["E"] @ v
    seen = _seen() | {last["id"]}
    from . import taste
    T = taste.pool_adjustments(list(P["ids"]))
    blocked = set(T["blocked"])
    mu = P["mu"] + np.array([T["adj"].get(int(i), [0.0])[0] for i in P["ids"]])
    ok = np.array([i not in seen and int(i) not in blocked for i in P["ids"]])
    if lang:
        ok &= np.array([(_lang(int(i)) == "en") == (lang == "en") for i in P["ids"]])
    ok &= np.array([not _JUNK.search(str(t)) for t in P["t"]])
    _c = _cat()
    ok &= np.array([float((_c.get(f"m{int(i)}") or {}).get("vote_avg") or 10) >= 4.8 or int((_c.get(f"m{int(i)}") or {}).get("vote_count") or 0) < 50 for i in P["ids"]])
    if owned_only:             # it's on your drive, so "too obscure to find" doesn't apply
        from .acquire import autopilot
        mine = autopilot.owned_unwatched()
        ok &= np.array([int(i) in mine for i in P["ids"]])
    else:
        ok &= np.array([findable(_c.get(f"m{int(i)}") or {}) for i in P["ids"]])   # nothing too obscure to find
    if not ok.any():
        return {"items": [], "note": "None of your unwatched films in Plex fit here yet." if owned_only else
                "Nothing left to suggest here."}
    base = float(emb["b_now"] or np.median(mu))
    # score each film against your norm for its own kind of film (see appetite.py), not raw predicted stars
    from . import appetite
    _, rel = appetite.relative(P["ids"], P["E"], mu)
    z = (rel - np.median(rel)) / max(rel.std(), 1e-6)
    zc = np.clip(z, -2, 3) / 3
    # variety: films already shown after other recent watches sink, owned ones sink a little, plus a daily shuffle
    shown = _shown_get(); lib = set() if owned_only else _plex_ids()
    day = time.strftime("%Y%m%d")
    zc = zc - np.array([0.14 * min(len([k for k in shown.get(str(i), []) if k != str(last["id"])]), 5)
                        + (0.12 if int(i) in lib else 0.0)
                        + 0.10 * ((zlib.crc32(f"{day}:{int(i)}".encode()) % 1000) / 1000 - 0.5) for i in P["ids"]])
    X = details(last["id"])
    pids = [int(i) for i in P["ids"]]
    K = np.nan_to_num(_registers(), nan=0.0)
    xk = register(last["id"]) or 0.0
    far_dir = 1.0 if xk < 1.0 else -1.0      # a 180 means more energy, unless the film was already fast
    tell = tell_get(last["id"]) or {}
    rating = tell.get("overall", last.get("rating"))
    mean = float(np.mean([r["r"] for r in emb["rated"].values() if r.get("r") is not None]) or 3.4)
    mode = _mode(None if rating is None else float(rating), mean, tell)
    last_dirs = set(X.get("dir") or [])
    smax = max(float(sims.max()), 1e-6)
    simn = sims / smax
    q = lambda p: float(np.quantile(sims[ok], p))
    col = _colours()
    xc = col.get(str(last["id"]))
    XF = taste.features(last["id"])
    xt = _tone(XF)
    taken: set[int] = set()
    used_dirs = set(last_dirs) if mode in ("mixed", "missed") else set()
    out: dict[str, list] = {"similar": [], "flip": [], "inspired": []}

    def item(i, d, tier, why, short=""):
        return {"id": pids[i], "t": P["t"][i], "y": P["y"][i], "p": P["p"][i], "mu": round(float(P["mu"][i]), 2),
                "lo": P["lo"][i], "hi": P["hi"][i], "tadj": T["adj"].get(pids[i], [0])[0], "sim": round(float(sims[i]), 2),
                "lane": tier, "dir": d.get("dir") or [], "c": d.get("c") or [], "g": d.get("g") or [],
                "why": why + T["adj"].get(pids[i], [0, []])[1], "short": short, "b": _backdrop(pids[i]),
                "sw": (col.get(str(pids[i])) or {}).get("sw"), "ov": d.get("ov"), "rt": d.get("rt"), "reg": round(float(K[i]), 2)}

    def usable(i):
        return ok[i] and pids[i] not in taken

    from collections import Counter as _Ctr
    by_country = _Ctr()
    ccap = {"US": 3 * n, "GB": n} if lang == "en" else {}

    def claim(i, d):
        dirs = set(d.get("dir") or [])
        if dirs & used_dirs:
            return False
        c0 = (d.get("c") or ["?"])[0]
        if by_country[c0] >= ccap.get(c0, 4):   # no one country (e.g. India) floods the list
            return False
        by_country[c0] += 1
        used_dirs.update(dirs)
        taken.add(pids[i])
        return True

    def colour_word(c):
        if not c:
            return None
        return {"mono": "black-and-white or near-monochrome", "shadow": "dark, low-key images", "amber": "warm amber and gold",
                "crimson": "blood-red colour", "verdant": "earthy greens", "cold": "cold blues and teals", "neon": "neon violets",
                "pastel": "bright, high-key images", "muted": "muted, washed-out colour"}.get(c.get("f"), "its own palette")

    def tone_word(t):
        return "warm, funny or thrilling" if t > 0.2 else "heavy and melancholic" if t < -0.2 else "even-tempered"

    pace_word = PACE_W

    # ---- Tier 1: close in theme, style, pacing, tone (and colour, where we've read the stills)
    def s_similar(i):
        c = col.get(str(pids[i]))
        cs = 0.0 if not (xc and c) else 1 - min(1.0, abs(c["s"] - xc["s"]) * 4 + abs(c["l"] - xc["l"]) * 2)
        f = taste.features(pids[i]) if simn[i] > 0.5 else set()
        ts = 1 - min(1.0, abs(_tone(f) - xt)) if f else 0.5
        return 0.5 * simn[i] + 0.2 * (1 - min(1.0, abs(K[i] - xk) / 1.5)) + 0.1 * cs + 0.1 * ts + 0.25 * zc[i] + _aspect_bonus(last["id"], pids[i], tell)
    cand = [i for i in np.argsort(-sims)[:400] if usable(i)]
    if mode in ("mixed", "missed"):
        cand = [i for i in cand if mu[i] >= np.quantile(mu[ok], 0.75)]
    for i in sorted(cand, key=s_similar, reverse=True):
        if len(out["similar"]) >= n:
            break
        d = details(pids[i])
        if not claim(i, d):
            continue
        sh = _shared(X, d)
        c = col.get(str(pids[i]))
        bits = [f"{round(100 * simn[i])}% theme match" + (f": {', '.join(sh)}" if sh else "")]
        same = [w for w, a, b in (("pacing", pace_word(K[i]), pace_word(xk)), ("tone", tone_word(_tone(taste.features(pids[i]))), tone_word(xt)),
                                  ("look", colour_word(c), colour_word(xc))) if a and a == b]
        if same:
            bits.append("same " + ", ".join(same) + f" ({pace_word(xk)}, {tone_word(xt)}" + (f", {colour_word(xc)}" if "look" in same else "") + ")")
        if set(d.get("dir") or []) & last_dirs:
            bits.append("same director")
        sh2 = [x for x in sh if x not in ("drama",)][:2] or sh[:1]
        out["similar"].append(item(i, d, "similar", ["; ".join(bits)],
                                   f"{round(100 * simn[i])}% match" + (" · same director" if set(d.get("dir") or []) & last_dirs else "")
                                   + (" · same country" if (d.get("c") or [None])[0] == (X.get("c") or [None])[0] and X.get("c") else "")
                                   + (f" · {sh2[0]}" if sh2 and sh2[0] not in ("fantasy", "drama") else "")
                                   + (" · same pace" if pace_word(K[i]) == pace_word(xk) else "")
                                   + (" · same look" if "look" in same else "")))

    # ---- Tier 2: a clear 180 in pace, tone and look, and little shared in theme
    flips = []
    for i in np.where(ok & (sims <= q(0.3)))[0]:
        if not usable(i):
            continue
        if not owned_only and int((_cat().get(f"m{pids[i]}") or {}).get("vote_count") or 0) < 1500:   # a 180 is a well-known change of pace
            continue
        f = taste.features(pids[i])
        axes = []
        dk = (K[i] - xk) * far_dir
        if dk >= 0.8:
            axes.append(("pace", f"{pace_word(xk)} → {pace_word(K[i])}"))
        t = _tone(f)
        if abs(t - xt) >= 0.6 and np.sign(t - xt) != 0:
            axes.append(("tone", f"{tone_word(xt)} → {tone_word(t)}"))
        c = col.get(str(pids[i]))
        if xc and c and (abs(c["s"] - xc["s"]) >= 0.1 or abs(c["l"] - xc["l"]) >= 0.18) and colour_word(c) != colour_word(xc):
            axes.append(("look", f"{colour_word(xc)} → {colour_word(c)}"))
        gx, gc = set(X.get("g") or []), set(_lit((_cat().get(f"m{pids[i]}") or {}).get("genres"), []))
        if gc and not (gx & gc):
            gx1 = (X.get("g") or ["its genre"])[0].lower()
            gc1 = _lit((_cat().get(f"m{pids[i]}") or {}).get("genres"), ["?"])[0].lower()
            axes.append(("genre", f"{gx1} → {gc1}"))
        if len(axes) >= 2 and any(a[0] == "pace" for a in axes) or len(axes) >= 3:
            flips.append((zc[i] + 0.08 * len(axes), i, axes))
    flips.sort(key=lambda x: -x[0])
    for _, i, axes in flips:
        if len(out["flip"]) >= n:
            break
        d = details(pids[i])
        if not claim(i, d):
            continue
        sw_ = lambda t: t.replace("slow and contemplative", "slow").replace("fast and kinetic", "fast").replace("genre-paced", "punchy").replace("warm, funny or thrilling", "light").replace("heavy and melancholic", "heavy").replace("even-tempered", "calm")
        short = " · ".join(sw_(a[1]) for a in axes if a[0] in ("pace", "tone", "genre"))[:70]
        out["flip"].append(item(i, d, "flip", ["flips it: " + " · ".join(a[1] for a in axes),
                                                f"almost nothing in common in theme, and predicted {mu[i]:.1f}★ for you"], short))

    # ---- Tier 3: inspired follow-ups, each with its own reason
    used_types: dict[str, int] = {}
    df = _kw_df()
    xkw = {k for k in (X.get("kw") or []) if df.get(k, 999) <= 60}
    xp = {n for r, ns in _people(last["id"]).items() if r != "director" for n in ns}
    special = []
    for i in np.where(ok & (z > -0.8))[0]:
        c = _cat().get(f"m{pids[i]}") or {}
        if xkw & set(_lit(c.get("keywords"), [])) or xp & {n for r, ns in _people(pids[i]).items() if r != "director" for n in ns}:
            special.append(i)
    mid = np.where(ok & (sims >= q(0.25)) & (sims <= q(0.97)))[0]
    pool = list(dict.fromkeys(special + sorted((i for i in mid if usable(i)), key=lambda i: -(zc[i] + 0.3 * simn[i]))[:220]))
    pool = [i for i in pool if usable(i)]
    scored = []
    for i in pool:
        d = details(pids[i])
        con = _connection({**X, "id": last["id"]}, {**d, "id": pids[i]}, float(simn[i]), emb, v, P["E"][i], (xk, float(K[i])), {})
        if con:
            scored.append((con[2] + zc[i], i, d))
    scored.sort(key=lambda x: -x[0])
    for _, i, d in scored + [(None, i, d) for _, i, d in scored]:   # second pass relaxes the per-kind caps
        if len(out["inspired"]) >= n:
            break
        relax = _ is None
        if not usable(i):
            continue
        con = _connection({**X, "id": last["id"]}, {**d, "id": pids[i]}, float(simn[i]), emb, v, P["E"][i], (xk, float(K[i])), used_types)
        cap = ({"year": 1, "crowd": 2, "bridge": 3}.get(con[0], 4) + (3 if relax else 0)) if con else 0
        if not con or used_types.get(con[0], 0) >= cap or not claim(i, d):
            continue
        used_types[con[0]] = used_types.get(con[0], 0) + 1
        out["inspired"].append(item(i, d, "inspired", [con[1]], con[3]))
    order = ORDER[mode]
    if rut_state()["rut"] and mode not in ("loved", "liked"):   # rough patch: lead with the clear change of pace, keep close matches last
        order = ["flip", "inspired", "similar"]
    elif mode in ("loved", "liked", "unrated"):
        from . import shown as shown_mod
        order = shown_mod.best_first(order)
    items = [x for tier in order for x in out[tier]]
    if not owned_only:
        _shown_add(last["id"], [x["id"] for x in items])
    return {"items": items, "tiers": [[t, TIERS[t]] for t in order], "placed": how, "film": X, "mode": mode,
            "mode_text": MODE_TEXT[mode], "rating": rating, "mean": round(mean, 2), "register": xk, "tell": tell}


def report(force: bool = False, owned_only: bool = False) -> dict:
    with _LOCK:
        if force:
            _C["rss_t"] = 0.0
        last = last_watch()
        if not last:
            return {"last": None, "items": []}
        r = picks(last, lang="en", owned_only=owned_only)
        f = picks(last, lang="xx", owned_only=owned_only)
        for it in r.get("items", []):
            it["sec"] = "en"
        for it in f.get("items", []):
            it["sec"] = "xx"
        extra = []
        try:
            if owned_only:
                raise LookupError("your Plex only: no extra lanes")
            from . import explore
            ex = explore.after(last["id"])
            had = {it["id"] for x in (r, f) for it in x.get("items", [])}      # one film, one place on the page
            for lane in ("reliable", "rewatch"):
                for it in ex[lane]:
                    if it["id"] in had:
                        continue
                    extra.append(dict(it, sec="more", lane=lane, why=it.get("short")))
        except Exception:
            pass
        r["items"] = r.get("items", []) + f.get("items", []) + extra
        r["tiers"] = (r.get("tiers") or []) + [["reliable", "Reliable and easy"], ["rewatch", "Rewatch a favourite"]]
        d = r.get("film") or f.get("film") or {}
        last.update(b=_backdrop(last["id"]), sw=(_colours().get(str(last["id"])) or {}).get("sw"), p=last.get("p") or d.get("p"), dir=d.get("dir"), g=d.get("g"), c=d.get("c"),
                    t=last.get("t") or d.get("t"), y=last.get("y") or d.get("y"))
        rated = _embeddings()["rated"].get(last["id"])
        if rated and last.get("rating") is None:
            last["rating"] = rated.get("r")
        return {"owned_only": owned_only, "last": last, "items": r["items"], "placed": r.get("placed"), "note": r.get("note"), "mode": r.get("mode"),
                "mode_text": r.get("mode_text"), "mean": r.get("mean"), "rut": rut_state(), "tiers": r.get("tiers"), "tell": r.get("tell") or {}, "aspects": ASPECTS}
