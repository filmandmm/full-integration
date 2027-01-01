"""Which copy a film deserves: the reason a full-size disc copy is or isn't worth the room.

Cedric (2026-12-24): "Not every film needs to be a remux but there should be a rationale for what does need to be a
remux and what does not." Before this, a film added by hand always got the biggest copy (60-90 GB for a 4K disc)
and autopilot's picks always got a 1080p one, whatever the film was. Each film now gets one of three copies:

* showcase: the best copy there is, 4K HDR or Dolby Vision from the disc when a good one exists, any size
  (release.hdr_first, the rules from before; a best_dv copy only for these). For films where the picture is the point or that look like keepers:
    1. you asked for it by name and put it first in line (rush);
    2. a canonical film (TMDB 7.8+ from 1,500+ votes): these get careful 4K restorations, made to be seen big;
    3. shot by a cinematographer whose films you rate highly, or one with a run of acclaimed films, or tagged as
       visually striking, when the film itself looks good enough to sit through (predicted 3.6+ or crowd 7.5+);
    4. predicted 4.1+ for you (the top 1% of the pool): a likely keeper you'll watch again.
* light: a good Blu-ray encode up to LIGHT_GB (release.compact with a lower cap). Where a disc copy adds little:
    5. documentaries (unless one of the above);
    6. films that are a comedy first;
    7. long shots, predicted under 3.5 for you, unless the crowd rates them 7.5+: the model under-rates the classics
       you set out to explore (Hitchcock comes out at 2.8-3.3), so a low guess on an acclaimed film isn't a reason.
* standard: everything else gets a 1080p disc copy up to 45 GB (release.compact), "still looking for 1080 remuxes"
  as Cedric put it on 2026-12-17.

Since 2027-01-01 the queue never picks light by itself (safe_decide): those films get the standard disc copy.

A release you pick yourself, or an upgrade, is never changed by this. Neither is a film already downloading.
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter

SHOWCASE, STANDARD, LIGHT = "showcase", "standard", "light"
TIERS = (SHOWCASE, STANDARD, LIGHT)
LIGHT_GB = 20.0                     # the most a light copy takes: a good 1080p Blu-ray encode is 8-20 GB
CANON_AVG, CANON_VOTES = 7.8, 1500  # a film the crowd holds among the very best, from enough votes to mean it
KEEPER_MU = 4.1                     # predicted stars for you: about the top 1% of the pool
EYE_MU, EYE_CROWD = 3.6, 7.5        # a visual film still has to look good enough to be worth the room
LONGSHOT_MU = 3.5                   # below this a film is a try-out
FAV_DOP_SCORE = 3.9                 # your score for a cinematographer (favorites.py): the top of your table
RENOWNED_N = 4                      # acclaimed films a cinematographer has shot (7.5+ from ACCLAIM_VOTES+ votes)
ACCLAIM_VOTES = 200                 # low enough to count Gregg Toland's or Oswald Morris's films, which have fewer votes
_VISUAL = re.compile(r"(?i)\b(visually striking|visual spectacle|stylized|stylised|neon|expressionis\w*|"
                     r"colou?r symbolism|widescreen epic)\b")

_C: dict = {}
_LOCK = threading.Lock()


def _mu() -> dict[int, float]:
    """Predicted stars for every film in the last retrain's pool (data/out/pool_all.npz)."""
    from ..config import PATHS
    p = PATHS.out / "pool_all.npz"
    try:
        t = p.stat().st_mtime
    except OSError:
        return {}
    if _C.get("mu_t") != t:
        import numpy as np
        z = np.load(p)
        _C["mu"], _C["mu_t"] = dict(zip((int(i) for i in z["ids"]), (float(m) for m in z["mu"]))), t
    return _C["mu"]


def _fav_dops() -> dict[int, tuple[str, float]]:
    """Cinematographers at the top of your own table: id -> (name, your score)."""
    from ..config import PATHS
    try:
        t = PATHS.bundle.stat().st_mtime
    except OSError:
        return {}
    if _C.get("dop_t") != t:
        rows = ((json.loads(PATHS.bundle.read_text(encoding="utf-8")).get("favorites") or {}).get("roles") or {}).get("dop") or {}
        _C["dop"] = {int(r["id"]): (r.get("name") or "", float(r["score"])) for r in rows.get("rows") or []
                     if r.get("score") is not None and float(r["score"]) >= FAV_DOP_SCORE}
        _C["dop_t"] = t
    return _C["dop"]


def _renowned(cat: dict) -> set[int]:
    """Cinematographers with a run of acclaimed films in the catalogue (counted once per catalogue)."""
    from .. import nextup
    if _C.get("ren_of") is not cat:
        n = Counter()
        for k, c in cat.items():
            if k.startswith("m") and (c.get("vote_avg") or 0) >= 7.5 and (c.get("vote_count") or 0) >= ACCLAIM_VOTES:
                for p in nextup._lit((c.get("crew") or {}).get("dop"), [])[:1]:
                    n[int(p[0])] += 1
        _C["ren"], _C["ren_of"] = {i for i, v in n.items() if v >= RENOWNED_N}, cat
    return _C["ren"]


def facts(tmdb: int) -> dict:
    """What the rationale reads about a film: genres, keywords, crowd score, cinematographer, predicted stars."""
    from .. import nextup
    with _LOCK:
        cat = nextup._cat()
        c = cat.get(f"m{tmdb}") or {}
        dop = (nextup._lit((c.get("crew") or {}).get("dop"), []) or [[None, ""]])[0]
        fav = _fav_dops()
        return {"genres": list(nextup._lit(c.get("genres"), [])), "keywords": list(nextup._lit(c.get("keywords"), [])),
                "crowd": c.get("vote_avg"), "votes": c.get("vote_count") or 0, "mu": _mu().get(int(tmdb)),
                "dop": dop[1] if len(dop) > 1 else "", "fav_dop": dop[0] is not None and int(dop[0]) in fav,
                "renowned_dop": dop[0] is not None and int(dop[0]) in _renowned(cat)}


def decide(tmdb: int, rush: bool = False, origin: str = "button", f: dict | None = None) -> tuple[str, str]:
    """(tier, why) for a film. ``f`` is facts(tmdb), passed in by tests."""
    if rush and origin != "autopilot":
        return SHOWCASE, "you asked for it first in line"
    f = facts(tmdb) if f is None else f
    mu, crowd, votes = f.get("mu"), f.get("crowd") or 0, f.get("votes") or 0
    star = f" (predicted {mu:.1f}★)" if mu is not None else ""
    if crowd >= CANON_AVG and votes >= CANON_VOTES:
        return SHOWCASE, f"a canonical film ({crowd:.1f} from {votes:,} votes): restorations are made to be seen big"
    worth = (mu is not None and mu >= EYE_MU) or crowd >= EYE_CROWD
    if worth and f.get("fav_dop"):
        return SHOWCASE, f"shot by {f['dop']}, one of your favourite cinematographers"
    if worth and f.get("renowned_dop"):
        return SHOWCASE, f"shot by {f['dop']}, a cinematographer with a run of acclaimed films"
    if worth and any(_VISUAL.search(k) for k in f.get("keywords") or []):
        return SHOWCASE, "known for its look"
    if mu is not None and mu >= KEEPER_MU:
        return SHOWCASE, f"predicted {mu:.1f}★ for you: a likely keeper"
    g = f.get("genres") or []
    if "Documentary" in g:
        return LIGHT, "a documentary: the story carries it, a disc copy adds little" + star
    if g[:1] == ["Comedy"]:
        return LIGHT, "a comedy first: a disc copy adds little" + star
    if mu is not None and mu < LONGSHOT_MU and crowd < EYE_CROWD:     # a low guess on an acclaimed film is the model's blind spot
        return LIGHT, f"a long shot (predicted {mu:.1f}★): worth a try, not the room of a disc copy"
    return STANDARD, "a 1080p disc copy" + star


def safe_decide(tmdb: int, rush: bool = False, origin: str = "button") -> tuple[str, str]:
    """What the queue uses: decide(), but never a light copy, and a catalogue that can't be read gives the middle copy
    instead of stopping the download. The owner (2027-01-01), after autopilot chose a 14 GB encode of Runaway Train: no more
    compressed copies. A film decide() would make light gets a disc copy; an encode is only used when no disc copy will do.
    Asking for quality="light" yourself still works: that never comes through here."""
    try:
        t, why = decide(tmdb, rush, origin)
        return (STANDARD, "a 1080p disc copy: no compressed copies") if t == LIGHT else (t, why)
    except Exception as e:
        return STANDARD, f"a 1080p disc copy (couldn't weigh the film: {str(e)[:80]})"
