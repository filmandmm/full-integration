"""Genres: what works for you inside each genre, and 50+ unseen films per genre picked on that logic.

For every genre we take the films you rated in it (up to your top 75 and the ones that missed) and compare them:
which themes, moods, places, decades, people, pace and length show up in your best films of that genre and which
show up in the ones that fell flat. Each feature gets an effect in stars, shrunk toward zero when it rests on few
films, so one great film can't make a rule.

Unseen films in the genre (drawn from the whole ranked pool, about 10,000 films) are then ranked by your predicted
rating plus how well they match that genre's own recipe, plus how close they sit to your best films in the genre.
Every pick names its closest favourite in the genre and the concrete things it shares with what worked.
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from . import nextup, taste
from .config import PATHS

_L = threading.Lock()
_C: dict = {"sig": None, "out": None}

# TMDB genres plus two your diary makes worth their own shelf
GENRES = ["Quiet, intimate drama", "Big, gripping drama", "Thriller", "Crime", "Horror", "Action", "Science Fiction", "Mystery", "In-your-face comedy", "Dark comedy", "Romance", "Documentary",
          "Adventure", "Fantasy", "War", "History", "Neo-noir", "Slow cinema", "Music-driven"]
DARK = {"dark comedy", "black comedy", "black humor", "gallows humor", "morbid humor", "dark humor"}
NOIR = {"neo-noir", "film noir", "noir", "femme fatale", "hardboiled", "private detective", "tech noir", "erotic thriller"}
SHORT = {"Science Fiction": "Sci-fi", "Dark comedy": "Dark & offbeat comedy"}
NREC = 150      # picks per genre page
POPMIX = {"Action", "Thriller", "Crime", "Horror", "Science Fiction", "In-your-face comedy", "Dark comedy", "Adventure", "Mystery", "Romance"}


def _pool():
    """The whole ranked pool if the last retrain saved it, else the phone's 5,000."""
    p = PATHS.out / "pool_all.npz"
    if p.exists():
        z = np.load(p)
        E = z["E"].astype(np.float32)
        E /= np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-6)
        return [int(i) for i in z["ids"]], E, z["mu"].astype(float), z["lo"], z["hi"], p.stat().st_mtime
    P = nextup._embeddings()["pool"]
    return [int(i) for i in P["ids"]], P["E"], np.asarray(P["mu"], float), P["lo"], P["hi"], PATHS.bundle.stat().st_mtime


# how strongly each TMDB genre claims a film it's tagged with: specific genres beat catch-alls (Drama, Thriller, Adventure)
CLAIM = {"Documentary": 3.5, "Horror": 1.6, "War": 1.6, "Science Fiction": 2.0, "Comedy": 0.8, "Action": 0.7, "Romance": 0.5, "Crime": 0.5,
         "Fantasy": 0.4, "Mystery": 0.3, "History": 0.2, "Thriller": 0.0, "Adventure": -0.3, "Drama": -0.8}
MUSIC_KW = {"musical", "rock opera", "rock musical", "hip-hop", "rave culture", "rock band", "punk rock", "reggae", "techno"}
OFFBEAT = {"surrealism", "surreal", "absurdism", "deadpan", "absurdist", "whimsical"}
WAR_KW = {"world war ii", "world war i", "french resistance", "vietnam war", "nazi occupation"}
THRILL = {"hostage", "hostage-taking", "negotiator", "conspiracy", "assassination", "espionage", "political thriller",
          "cover-up", "wrongly accused", "whistleblower"}     # tagged Action, but the pull is the situation


def _genres_of(tid: int, reg: dict) -> set[str]:
    """The ONE genre a film truly belongs to, so a cross-genre film shows on one page only. TMDB lists a film's
    genres in order of how much it is that thing; that order is weighed against how defining each genre is."""
    c = nextup._cat().get(f"m{tid}") or {}
    gl = [g for g in nextup._lit(c.get("genres"), []) if g in CLAIM]
    if not gl:
        return set()
    kw = {k.lower() for k in nextup._lit(c.get("keywords"), [])}
    r = reg.get(tid)
    rr = r if r is not None else 0.5
    if "Documentary" not in gl and ("Music" in nextup._lit(c.get("genres"), []) or kw & MUSIC_KW) and "Horror" not in gl:
        return {"Music-driven"}
    score = {g: (3 - min(k, 3)) + CLAIM[g] for k, g in enumerate(gl)}
    if {"Action", "Comedy"} <= set(gl[:3]) and "Comedy" in gl[:2] and not {"Science Fiction", "Horror"} & set(gl):
        score["Comedy"] = max(score.values()) + 0.1      # Beverly Hills Cop, Grosse Pointe Blank
    if "Action" in score and ({"History", "War"} & set(gl) or rr < 0.4):   # epics and slow films aren't action
        score["Action"] -= 3
    if "Western" in nextup._lit(c.get("genres"), []) and "Comedy" not in score:       # TMDB files most westerns under Drama
        score["Adventure"] = max(score.values()) + 0.1
    if "Action" in score and "Thriller" in score and "Drama" in score and kw & THRILL:
        score["Thriller"] = max(score.values()) + 0.1
    # Sci-fi means serious, idea-driven science fiction (Aniara, Interstellar, Stalker, Solaris): not animation,
    # superheroes, YA dystopias, family films or comic-book adventure; those lean to Adventure/Action/Fantasy instead
    if "Science Fiction" in score:
        hero = "superhero" in " ".join(kw) or "based on comic" in kw
        ya = bool(kw & {"based on young adult novel", "young adult", "teen movie", "teenager"}) and "dystopia" in kw
        if hero or ya or "Comedy" in gl or {"Animation", "Family"} & set(nextup._lit(c.get("genres"), [])) or (rr > 1.6 and "Action" in gl) or ({"Action", "Adventure"} <= set(gl) and rr > 1.0) or ("Adventure" in gl and (rr > 1.8 or "Fantasy" in gl)):
            score["Science Fiction"] -= 4
            if hero and "Adventure" not in score:
                score["Adventure"] = 2.5
            if hero:
                score["Adventure"] = max(score.get("Adventure", 0), max(score.values()) + 0.1)
    if {"Animation"} & set(nextup._lit(c.get("genres"), [])) and "Science Fiction" in score and len(score) == 1:
        return set()
    g = max(score, key=score.get)
    if g in ("Crime", "Thriller", "Mystery") and kw & NOIR:
        return {"Neo-noir"}
    if g == "Comedy":
        dark = kw & OFFBEAT or (kw & DARK and "Action" not in gl and not kw & {"buddy comedy", "stoner", "hood", "slapstick comedy"}) \
            or "Horror" in gl or ("Crime" in gl and "Action" not in gl) or rr < 0.1
        return {"Dark comedy" if dark else "In-your-face comedy"}
    if g == "Drama":
        if kw & WAR_KW:
            return {"War"}
        if kw & {"prison", "prison riot", "prison life"}:
            return {"Crime"}
        if "History" in gl:
            return {"History"}
        if kw & {"slow cinema", "contemplative cinema"} or (rr <= -0.35 and c.get("lang") != "en" and not kw & GRIT):
            return {"Slow cinema"}
        return {"Quiet, intimate drama" if rr < 0.4 else "Big, gripping drama"}
    return {g}


# Craft, not subject: why a film works for you is its filmmaking (director's style, score, look, structure, acting),
# not surface themes like "obsession". Style keywords map to craft labels; everything else thematic is ignored here.
CRAFT_KW = {
    "nonlinear timeline": "Nonlinear structure", "multiple storylines": "Interwoven storylines", "hyperlink cinema": "Interwoven storylines",
    "multiple perspectives": "Interwoven storylines", "ensemble cast": "Ensemble acting", "surrealism": "Surreal, eccentric style",
    "surreal": "Surreal, eccentric style", "absurdism": "Surreal, eccentric style", "dreamlike": "Dreamlike style",
    "avant-garde": "Experimental form", "experimental film": "Experimental form", "experimental": "Experimental form",
    "body horror": "Body horror", "black and white": "Black and white", "long take": "Long takes", "one take": "Long takes",
    "single take": "Long takes", "found footage": "Found footage", "neo-noir": "Noir style", "film noir": "Noir style",
    "stylized violence": "Stylised violence", "visually striking": "Striking visuals", "psychedelic": "Psychedelic style",
    "slow cinema": "Slow, patient style", "minimalism": "Minimalist style", "split screen": "Split-screen style",
    "anthology": "Anthology structure", "mockumentary": "Mockumentary style", "fourth wall": "Breaks the fourth wall",
    "breaking the fourth wall": "Breaks the fourth wall", "voice-over": "Voice-over narration", "musical": "Music-driven",
    "cult film": "Cult eccentricity", "satire": "Satire", "rotoscoping": "Animation style", "stop motion": "Animation style"}
# what your own reviews praise, per film: these are the strongest evidence of why it worked
CRAFT_REV = {
    "Score and sound": r"\b(score|soundtrack|composer|music|sound design|sonic)\b",
    "Look and colour": r"\b(cinematograph\w*|colou?r(s| grad\w*| palette)?|lighting|visuals?|shot|frames?|framing|imagery|gorgeous|beautiful(ly)? shot)\b",
    "Performances": r"\b(acting|performances?|perfomances?|cast|actors?|actress)\b",
    "Direction and style": r"\b(direct(ion|ed|or)|style|stylish|stylized|filmmaking|auteur|vision|craft)\b",
    "Structure and editing": r"\b(editing|edited|structure|interwoven|nonlinear|storylines|pacing|paced)\b",
    "Writing and dialogue": r"\b(writing|script|dialogue|screenplay|written)\b",
    "Atmosphere": r"\b(atmosphere|atmospheric|mood|vibe|tension|dread|immersive|immersion)\b",
    "Strangeness": r"\b(weird|strange|bizarre|eccentric|unhinged|insane|wild|batshit)\b"}


# Crime means gritty, dark crime (King of New York, Good Time, Uncut Gems): a film needs crime-world substance, and
# uplifting / school / courtroom-drama films that TMDB happens to tag Crime don't count
GRIT = {"drug dealer", "drug trafficking", "drugs", "gangster", "gang", "street gang", "mafia", "mobster", "organized crime",
        "heist", "robbery", "bank robbery", "hitman", "contract killer", "murder", "serial killer", "police corruption",
        "corrupt cop", "crime boss", "drug lord", "cocaine", "heroin", "drug addiction", "gambling", "loan shark",
        "kidnapping", "revenge", "criminal", "crime spree", "con artist", "dirty cop", "underworld", "triad", "yakuza",
        "neo-noir", "violence", "shootout", "prison", "ex-con", "money laundering", "small-time crook", "thief", "burglar"}
SOFT = {"teacher", "high school", "inspirational", "student", "based on memoir or autobiography", "coming of age",
        "family relationships", "courtroom", "lawyer", "christmas", "feel-good", "musical", "romantic comedy", "biography"}


def _gritty(c: dict) -> bool:
    kw = {str(k).lower() for k in nextup._lit(c.get("keywords"), [])}
    return len(kw & GRIT) >= 2 and len(kw & SOFT) <= 1 and "Family" not in nextup._lit(c.get("genres"), [])


# Crowd scores favour prestige and punish pulp you love (Gamer sits under 6), so the floor only keeps out junk. The vote
# count stays: it says whether a copy can be found.
FLOOR = {"Crime": (4.8, 150), "Science Fiction": (4.8, 150), "Thriller": (4.8, 200), "Mystery": (4.8, 200), "Documentary": (6.6, 40), "Horror": (4.8, 150)}
PER_DIR = 6     # films one director may have on a page


def _floor_ok(G: str, c: dict) -> bool:
    if G == "Crime" and not _gritty(c):
        return False
    if G == "Documentary":   # docs that feel like films: formal invention, essay, observational or staged; no talking heads
        from .poolrules import ART_DOC_KW
        kw = {str(k).lower() for k in nextup._lit(c.get("keywords"), [])}
        if not (kw & (set(ART_DOC_KW) | {"reenactment", "hybrid documentary", "essay film", "observational", "experimental",
                                          "voyeurism", "city symphony", "found footage", "staged"})):
            return False
    if G not in FLOOR:
        return True
    va, vc = FLOOR[G]
    return float(c.get("vote_avg") or 0) >= va and int(c.get("vote_count") or 0) >= vc


def _review_craft() -> dict[int, set[str]]:
    if "rc" not in _RC:
        import re as _re
        out = {}
        try:
            import pandas as pd
            from .config import PATHS
            r = pd.read_csv(PATHS.raw / "export" / "reviews.csv")
            R = nextup._embeddings()["rated"]
            key = {((x.get("t") or "").lower(), str(x.get("y") or "")[:4]): i for i, x in R.items()}
            for _, row in r.iterrows():
                i = key.get((str(row["Name"]).lower(), str(row["Year"])[:4]))
                txt = str(row.get("Review") or "").lower()
                if i is None or not txt:
                    continue
                out.setdefault(i, set()).update(f"craft:{lab}" for lab, rx in CRAFT_REV.items() if _re.search(rx, txt))
        except Exception:
            pass
        _RC["rc"] = out
    return _RC["rc"]


_RC: dict = {}


_BUILD = threading.local()      # the Profile rules build() read once, seen by _keys/_effects on the same thread


def _rules(rules: list[dict] | None) -> list[dict]:
    """The rules to use: given ones, else the ones the current build() read, else taste_overrides.json."""
    if rules is not None:
        return rules
    got = getattr(_BUILD, "rules", None)
    return got if got is not None else taste.load().get("rules", [])


def _keys(tid: int, rules: list[dict] | None = None) -> set[str]:
    """Features that can explain why a film works for you: who made it (director's style, composer, cinematographer,
    editor, lead actors), its form and style, what your review praised, plus length and pace. Not themes."""
    c = nextup._cat().get(f"m{tid}") or {}
    crew = nextup._lit(c.get("crew"), {}) or {}
    nm = lambda p: p[-1] if isinstance(p, (list, tuple)) else p
    out = set()
    for role, lab in (("director", "dir"), ("composer", "score"), ("dop", "dop"), ("editor", "editor")):
        for p in (crew.get(role) or [])[:1]:
            out.add(f"{lab}:{nm(p)}")
    for p in nextup._lit(c.get("cast"), [])[:3]:
        out.add(f"actor:{nm(p)}")
    kw = {str(k).lower() for k in nextup._lit(c.get("keywords"), [])}
    out |= {f"style:{v}" for k, v in CRAFT_KW.items() if k in kw}
    out |= _review_craft().get(tid, set())
    rules = _rules(rules)
    for r in rules:                            # people you've told me about count as actors
        if r["key"].startswith("person:") and r["key"][7:] in {nm(p) for p in nextup._lit(c.get("cast"), [])[:5]}:
            out.add(r["key"])
    try:
        rt = float(c.get("runtime") or 0)
    except (TypeError, ValueError):
        rt = 0
    if rt and (rt < 95 or rt >= 140):
        out.add("len:short" if rt < 95 else "len:long")
    r = _REG.get(tid)
    if r is not None and (r < 0 or r > 1.2):
        out.add("pace:slow" if r < 0 else "pace:kinetic")
    return out


_REG: dict = {}
JUNK = {f"kw:{k}" for k in ("duringcreditsstinger", "aftercreditsstinger", "woman director", "based on novel or book", "remake",
                            "sequel", "based on comic", "independent film", "masturbation", "admiring", "introspective", "complex",
                            "audacious", "assertive", "bold", "lighthearted", "dramatic", "suspenseful", "intense", "reflective")}


def _label(k: str) -> str:
    kind, _, v = k.partition(":")
    if kind == "len":
        return {"short": "under 95 minutes", "long": "long (140+ min)", "mid": "standard length"}[v]
    if kind == "pace":
        return {"slow": "slow and patient", "kinetic": "fast and kinetic", "mid": "even pace"}[v]
    if kind == "kw":
        return v
    if kind == "dir":
        return f"{v}'s direction"
    if kind == "score":
        return f"{v}'s score"
    if kind == "dop":
        return f"{v}'s cinematography"
    if kind == "editor":
        return f"{v}'s editing"
    if kind == "actor":
        return f"{v}'s performance"
    if kind in ("style", "craft"):
        return v
    if kind == "person":
        return v
    return taste.label_for(k).lower() if kind in ("concept",) else taste.label_for(k)


def _effects(films: list[tuple[int, float]], mean: float, min_n: int = 3,
             rules: list[dict] | None = None) -> list[tuple[str, float, int]]:
    """Star effect of each feature among these films, shrunk toward 0 when it rests on few films."""
    by = defaultdict(list)
    rules = _rules(rules)
    for tid, r in films:
        for k in _keys(tid):
            by[k].append(r)
    stated = {r["key"]: r["w"] for r in rules}   # what you've said outranks what stars suggest
    out = []
    for k, rs in by.items():
        n = len(rs)
        if k in stated:
            out.append((k, 0.3 * stated[k], n))
            continue
        if n < min_n or n > 0.8 * len(films):
            continue
        eff = (np.mean(rs) - mean) * n / (n + 5)
        out.append((k, float(eff), n))
    return out


def build(force: bool = False) -> dict:
    try:
        return _build(force)
    finally:
        _BUILD.rules = None


def _build(force: bool = False) -> dict:
    with _L:
        ids, E, mu, lo, hi, sig = _pool()
        if _C["out"] and _C["sig"] == (sig, taste.load().get("updated")) and not force:
            return _C["out"]
        t0 = time.time()
        emb = nextup._embeddings()
        rated = emb["rated"]
        seen = nextup._seen()
        for tid in list(rated) + ids:
            if tid not in _REG:
                _REG[tid] = nextup.register(tid)
        T = taste.pool_adjustments(ids)
        blocked = set(T["blocked"])
        _BUILD.rules = taste.load().get("rules", [])      # taste_overrides.json, read once for the whole build
        allr = [r["r"] for r in rated.values() if r.get("r") is not None]
        gmean = float(np.mean(allr))
        lib = nextup._plex_ids()
        pidx = {t: i for i, t in enumerate(ids)}
        pool_g = [_genres_of(t, _REG) for t in ids]
        # part of the prediction explained by runtime/year alone (see explore.py)
        cat = nextup._cat()
        rt = np.array([float((cat.get(f"m{t}") or {}).get("runtime") or 100) for t in ids])
        yr = np.array([float(str((cat.get(f"m{t}") or {}).get("year") or 1990)[:4] or 1990) for t in ids])
        r_ = np.clip(rt, 60, 200)
        lv = np.log10(np.array([float((cat.get(f"m{t}") or {}).get("vote_count") or 1) for t in ids]) + 1)
        A = np.c_[np.ones_like(r_), r_, r_ ** 2, yr, yr ** 2, lv]
        A = (A - A.mean(0)) / np.maximum(A.std(0), 1e-6); A[:, 0] = 1
        coef, *_ = np.linalg.lstsq(A, mu, rcond=None)
        generic = A @ coef; generic -= generic.mean()
        adj = np.array([T["adj"].get(t, [0.0])[0] for t in ids])
        from . import appetite
        _, rel = appetite.relative(ids, E, mu)
        base = rel + adj - 0.6 * generic
        out = []
        for G in GENRES:
            mine = [(tid, float(r["r"])) for tid, r in rated.items() if r.get("r") is not None and G in _genres_of(tid, _REG)]
            if len(mine) < 12:
                continue
            mine.sort(key=lambda x: -x[1])
            gm = float(np.mean([r for _, r in mine]))
            eff = _effects(mine, gm)
            pos = sorted([e for e in eff if e[1] > 0.12], key=lambda e: -e[1])
            neg = sorted([e for e in eff if e[1] < -0.12], key=lambda e: e[1])
            effd = {k: v for k, v, _ in eff}
            top = mine[:75]
            cut = min(gm - 0.5, 3.0)
            low = [x for x in mine if x[1] <= cut][-25:][::-1]

            def film(tid, r, good):
                ks = _keys(tid)
                hits = sorted(((k, effd[k]) for k in ks if k in effd and (effd[k] > 0.12 if good else effd[k] < -0.12)),
                              key=lambda x: -abs(x[1]))[:3]
                if good and len(hits) < 3:   # always name the craft behind a loved film: your review's praise, then its makers
                    own = sorted((k for k in ks if k.split(":")[0] in ("craft", "dir", "score", "dop", "style") and k not in dict(hits)),
                                 key=lambda k: ["craft", "dir", "score", "dop", "style"].index(k.split(":")[0]))
                    hits += [(k, 0) for k in own[:3 - len(hits)]]
                x = rated[tid]
                return {"id": tid, "t": x.get("t"), "y": x.get("y"), "p": x.get("p"), "r": r,
                        "why": ", ".join(_label(k) for k, _ in hits)}
            # what it says about you in this genre
            topv = [emb["vec"][t] for t, r in top if t in emb["vec"] and r >= max(4.0, gm)]
            TV = np.stack(topv) if topv else None
            topids = [t for t, r in top if t in emb["vec"] and r >= max(4.0, gm)]
            from . import guide
            GR = guide.load()["recs"]
            cand = [i for i, t in enumerate(ids) if G in pool_g[i] and t not in seen and t not in blocked
                    and not nextup._JUNK.search(str((cat.get(f"m{t}") or {}).get("title") or ""))
                    and (t in GR or _floor_ok(G, cat.get(f"m{t}") or {})) and nextup.findable(cat.get(f"m{t}") or {}, 40 if G == "Documentary" or t in GR else 120)]
            recs = []
            if cand and TV is not None:
                greg = float(np.median([_REG.get(t) or 0.5 for t in topids]))
                S = E[cand] @ TV.T
                nn = S.argmax(1); near = S.max(1)
                rec_scores = []
                for j, i in enumerate(cand):
                    ks = _keys(ids[i])
                    fit = sum(effd.get(k, 0) for k in ks)
                    fit = float(np.clip(fit, -1.5, 1.5))
                    tone = abs((_REG.get(ids[i]) or 0.5) - greg)   # same pace and weight as the films you love here
                    rec_scores.append(base[i] + 0.35 * fit + (2.0 if G in ("Science Fiction", "Thriller", "Crime", "Mystery") else 0.9) * near[j] - 0.25 * tone - (0.25 if ids[i] in lib else 0) + (0.6 if ids[i] in GR else 0))
                order = np.argsort(-np.array(rec_scores))
                # "In my Plex (unwatched)": every film of this genre already in your Plex, ranked the same way but
                # without the small penalty for owning it, and with no per-director or per-country caps
                own_js = sorted((j for j in range(len(cand)) if ids[cand[j]] in lib), key=lambda j: -(rec_scores[j] + 0.25))
                owned_recs = [{"id": ids[cand[j]], "t": (cat.get(f"m{ids[cand[j]]}") or {}).get("title"),
                               "y": str((cat.get(f"m{ids[cand[j]]}") or {}).get("year") or "")[:4],
                               "p": (cat.get(f"m{ids[cand[j]]}") or {}).get("poster"),
                               "b": (cat.get(f"m{ids[cand[j]]}") or {}).get("backdrop"),
                               "mu": round(float(mu[cand[j]]), 2), "lo": float(lo[cand[j]]),
                               "preference": float(adj[cand[j]]), "preferenceReasons": T["adj"].get(ids[cand[j]], [0, []])[1],
                               "hi": float(hi[cand[j]]), "dir": [], "c": nextup._lit((cat.get(f"m{ids[cand[j]]}") or {}).get("countries"), [])[:1],
                               "short": f"in your Plex · like {rated[topids[nn[j]]].get('t')} ({rated[topids[nn[j]]].get('r'):g}★)",
                               "risk": ""} for j in own_js[:NREC]]
                dirs = Counter(); ccount = Counter()
                for j in order:
                    i = cand[j]; t = ids[i]
                    c = cat.get(f"m{t}") or {}
                    crew = nextup._lit(c.get("crew"), {}) or {}
                    d = [p[-1] if isinstance(p, (list, tuple)) else p for p in (crew.get("director") or [])][:1]
                    if d and dirs[d[0]] >= PER_DIR:
                        continue
                    c0 = (nextup._lit(c.get("countries"), []) or ["?"])[0]
                    if ccount[c0] >= (60 if c0 == "US" else 15):   # no one country floods a genre
                        continue
                    ccount[c0] += 1
                    ks = _keys(t)
                    shared = sorted(((k, effd[k]) for k in ks if effd.get(k, 0) > 0.12), key=lambda x: -x[1])[:3]
                    risk = sorted(((k, effd[k]) for k in ks if effd.get(k, 0) < -0.2), key=lambda x: x[1])[:1]
                    fav = rated[topids[nn[j]]]
                    if d:
                        dirs[d[0]] += 1
                    recs.append({"id": t, "t": c.get("title"), "y": str(c.get("year") or "")[:4], "p": c.get("poster"),
                                 "b": c.get("backdrop"), "dir": d, "c": nextup._lit(c.get("countries"), [])[:1],
                                 "mu": round(float(mu[i]), 2), "lo": float(lo[i]), "hi": float(hi[i]),
                                 "preference": float(adj[i]), "preferenceReasons": T["adj"].get(t, [0, []])[1],
                                 "short": f"like {fav.get('t')} ({fav.get('r'):g}★)" + (" · " + ", ".join(_label(k) for k, _ in shared) if shared else ""),
                                 "risk": ("watch out: " + _label(risk[0][0])) if risk else ""})
                    recs[-1]["_v"] = int(c.get("vote_count") or 0)
                    recs[-1]["_b"] = 0 if (_REG.get(t) or 0) < 0.4 else 2 if (_REG.get(t) or 0) > 1.3 else 1
                    if len(recs) >= 450:
                        break
                # balance: for the genre-driven pages, mix well-known, mid-known and lesser-known films (2:2:1) so obscure
                # titles can't take over; elsewhere interleave art-house, middle-ground and kinetic films
                if G in POPMIX:
                    pop = lambda x: 0 if x["_v"] >= 2000 else 1 if x["_v"] >= 300 else 2
                    lanes_ = [[x for x in recs if pop(x) == b] for b in (0, 1, 2)]
                    pattern = [0, 1, 0, 1, 2]
                else:
                    lanes_ = [[x for x in recs if x["_b"] == b] for b in (0, 1, 2)]
                    pattern = [0, 1, 2]
                mixed, k = [], 0
                while len(mixed) < NREC and any(lanes_):
                    L = lanes_[pattern[k % len(pattern)]]; k += 1
                    mixed.append((L or next(L2 for L2 in lanes_ if L2)).pop(0))
                # spread countries: at most 2 from one non-US country in any run of 12
                spread, rest = [], list(mixed)
                while rest:
                    for j, x in enumerate(rest):
                        c0 = (x["c"] or ["?"])[0]
                        if c0 == "US" or sum(1 for y in spread[-11:] if (y["c"] or ["?"])[0] == c0) < 2:
                            spread.append(rest.pop(j)); break
                    else:
                        spread.append(rest.pop(0))
                recs = [{k: v for k, v in x.items() if k not in ("_b", "_v")} for x in spread]
            if not (cand and TV is not None):
                owned_recs = []
            out.append({
                "owned": owned_recs,
                "g": G, "label": SHORT.get(G, G), "n": len(mine), "avg": round(gm, 2), "vs": round(gm - gmean, 2),
                "hit": round(sum(r >= 4 for _, r in mine) / len(mine), 2),
                "works": [{"k": k, "label": _label(k), "eff": round(v, 2), "n": n} for k, v, n in pos[:8]],
                "fails": [{"k": k, "label": _label(k), "eff": round(v, 2), "n": n} for k, v, n in neg[:6]],
                "top": [film(t, r, True) for t, r in top], "low": [film(t, r, False) for t, r in low],
                "recs": recs, "pool": len(cand)})
        res = {"genres": out, "pool": len(ids), "rated": len(allr), "mean": round(gmean, 2), "secs": round(time.time() - t0, 1)}
        _C.update(sig=(sig, taste.load().get("updated")), out=res)
        return res


def summary() -> dict:
    """Genre tiles: name, how it goes for you, best film poster."""
    r = build()
    return {"pool": r["pool"], "rated": r["rated"], "mean": r["mean"],
            "genres": [{k: g[k] for k in ("g", "label", "n", "avg", "vs", "hit", "pool")} | {"cover": g["top"][0] if g["top"] else None,
                                                                                              "works": g["works"][:3]} for g in r["genres"]]}


def owned_filter(recs: list[dict], owned_ids: set[int]) -> list[dict]:
    """Only films in ``owned_ids`` (your unwatched Plex films), order kept."""
    return [x for x in recs if x["id"] in owned_ids]


def one(name: str, owned_only: bool = False) -> dict:
    for g in build()["genres"]:
        if g["g"] == name:
            seen = nextup._seen()       # the page is built once, so drop anything you've watched since
            if owned_only:
                from .acquire import autopilot
                mine = autopilot.owned_unwatched() - seen
                return {**g, "owned_only": True, "recs": owned_filter(g.get("owned") or [], mine)}
            return {**g, "recs": [x for x in g["recs"] if x["id"] not in seen]}
    return {"error": "unknown genre"}
