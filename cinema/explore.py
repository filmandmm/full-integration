"""Discover, rebuilt for variety.

The old Discover lanes were cut from a few short precomputed lists (about 100 films), so the same titles showed up in
every lane. Here every lane is drawn live from the whole unseen pool, and:
  * no film appears in more than one lane, and each lane has one film per director;
  * picks are sampled, not just sorted: a film near the top is likely, never certain, so lanes change every visit;
  * films you've already been shown sink for a few days, and films already in Plex sink too;
  * the part of a prediction that comes only from runtime and release year (why a 181-minute 1971 film topped
    everything) is largely taken out of the ranking;
  * a film needs real evidence: it must sit close to something you rated 4★ or more, which is also its reason.
It also powers the filters (mood, length, era, colour), Surprise me and This or that.
"""
from __future__ import annotations

import json
import random
import threading
import time
from collections import Counter

import numpy as np

from . import nextup
from .config import PATHS
from .io_utils import write_json_atomic

SHOWN = PATHS.state / "discover_shown.json"
DUELS = PATHS.state / "duels.json"
_L = threading.Lock()
_C: dict = {"sig": None}


def _read(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(p, d):
    try:
        write_json_atomic(p, d)
    except OSError:
        pass


def _name(x):
    return x[-1] if isinstance(x, (list, tuple)) and x else x


def _fresh(emb) -> bool:
    """True when the cache was built from this bundle. Otherwise drop what was derived from the old one (appetite
    scores, relative ranks, watchlist): a retrain changes the pool's size, and stale arrays crash or mislead."""
    if _C.get("sig") == id(emb):
        return True
    for k in ("app", "rel", "wl"):
        _C.pop(k, None)
    return False


def _base() -> dict:
    """Everything per pool film that doesn't change between visits (cached on the bundle)."""
    emb = nextup._embeddings()
    P = emb["pool"]
    if _fresh(emb):
        return _C
    ids = [int(i) for i in P["ids"]]
    cat = nextup._cat()
    rt = np.array([float((cat.get(f"m{i}") or {}).get("runtime") or 100) for i in ids])
    yr = np.array([float(str(y)[:4]) if str(y)[:4].isdigit() else 1990.0 for y in P["y"]])
    mu = np.asarray(P["mu"], dtype=float)
    # the part of the prediction explained by runtime and year alone
    r = np.clip(rt, 60, 200)
    lv = np.log10(np.array([float((cat.get(f"m{i}") or {}).get("vote_count") or 1) for i in ids]) + 1)
    A = np.c_[np.ones_like(r), r, r ** 2, yr, yr ** 2, lv]   # runtime, year and obscurity: lift none of them should give
    A = (A - A.mean(0)) / np.maximum(A.std(0), 1e-6); A[:, 0] = 1
    coef, *_ = np.linalg.lstsq(A, mu, rcond=None)
    fit = A @ coef
    generic = fit - fit.mean()
    # evidence: nearest film you rated 4 or more
    rated = emb["rated"]
    good = [i for i, x in rated.items() if (x.get("r") or 0) >= 4 and i in emb["vec"]]
    G = np.stack([emb["vec"][i] for i in good]) if good else np.zeros((1, P["E"].shape[1]))
    S = P["E"] @ G.T
    nn = S.argmax(1)
    near = S.max(1)
    # and the nearest film that didn't work for you (2★ or less), for an honest "might disappoint" note
    bad = [i for i, x in rated.items() if x.get("r") is not None and x["r"] <= 2 and i in emb["vec"]]
    Sb = P["E"] @ np.stack([emb["vec"][i] for i in bad]).T if bad else np.zeros((len(ids), 1))
    nb, nbs = Sb.argmax(1), Sb.max(1)
    # centroid of everything rated, for "something different"
    allv = np.stack([emb["vec"][i] for i in rated if i in emb["vec"]])
    cen = allv.mean(0); cen /= max(np.linalg.norm(cen), 1e-6)
    seen_c = Counter(); seen_d = Counter(); seen_g = Counter()
    for i in rated:
        c = cat.get(f"m{i}") or {}
        for x in nextup._lit(c.get("countries"), [])[:1]:
            seen_c[x] += 1
        y = str(c.get("year") or "")[:3]
        if y.isdigit():
            seen_d[y] += 1
        for g in nextup._lit(c.get("genres"), []):
            seen_g[g] += 1
    meta = []
    for i in ids:
        c = cat.get(f"m{i}") or {}
        crew = nextup._lit(c.get("crew"), {}) or {}
        meta.append({"c": (nextup._lit(c.get("countries"), []) or [None])[0], "g": nextup._lit(c.get("genres"), []),
                     "dir": _name((crew.get("director") or [None])[0]) if isinstance(crew, dict) else None,
                     "vc": int(c.get("vote_count") or 0), "va": float(c.get("vote_avg") or 0), "b": c.get("backdrop")})
    reg = np.nan_to_num(nextup._registers(), nan=0.5)
    _C.update(sig=id(emb), reg=reg, bad=bad, nb=nb, nbs=nbs, ids=ids, rt=rt, yr=yr, mu=mu, generic=generic, near=near, nn=nn, good=good,
              cdist=P["E"] @ cen, meta=meta, seen_c=seen_c, seen_d=seen_d, seen_g=seen_g, q_near=float(np.quantile(near, 0.35)))
    return _C


def _owned_unwatched() -> set[int]:
    try:
        from .acquire import autopilot
        return autopilot.owned_unwatched()
    except Exception:
        return set()


def _scores(seed_extra: str = "", owned_only: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """``owned_only``: "Watch tonight from my Plex". No penalty for owning a film; only unwatched films already in
    your Plex pass, and the closeness floor is dropped (you chose to own them)."""
    B = _base()
    from . import taste
    T = taste.pool_adjustments(B["ids"])
    adj = np.array([T["adj"].get(i, [0.0])[0] for i in B["ids"]])
    blocked = set(T["blocked"]) | nextup._seen()
    shown = _read(SHOWN, {})
    day = time.strftime("%Y%m%d")
    lib = nextup._plex_ids()
    dup = np.array([0.15 * min(len([d for d in shown.get(str(i), []) if d != day]), 5) for i in B["ids"]])
    owned = np.zeros(len(B["ids"])) if owned_only else np.array([0.3 if i in lib else 0.0 for i in B["ids"]])
    bias = duel_bias()
    nudge = np.zeros(len(B["ids"]))
    if bias:
        nudge = np.array([0.05 * sum(max(-4, min(4, bias.get(k, 0))) for k in taste.features(i) if k in bias) for i in B["ids"]])
    from . import appetite
    if "app" not in B:
        B["app"], B["rel"] = appetite.relative(B["ids"], nextup._embeddings()["pool"]["E"], B["mu"])
    score = B["rel"] + adj - 0.75 * B["generic"] - dup - owned + np.clip(nudge, -0.4, 0.4)
    if owned_only:
        mine = _owned_unwatched()
        ok = np.array([i in mine and i not in blocked for i in B["ids"]])
        return score, ok
    ok = np.array([i not in blocked and not nextup._JUNK.search(str(t)) and nextup.findable(nextup._cat().get(f"m{i}") or {}, 60)
                   for i, t in zip(B["ids"], nextup._embeddings()["pool"]["t"])]) & (B["near"] >= B["q_near"]) & ((B["mu"] + adj >= 2.9) | (np.array([m["vc"] >= 800 and m["va"] >= 5.5 for m in B["meta"]]) & (B["mu"] + adj >= 2.6))) & np.array([m["va"] >= 4.8 or m["vc"] < 50 for m in B["meta"]]) & np.array([("Family" not in m["g"] and "Animation" not in m["g"]) or mu_ >= 3.6 for m, mu_ in zip(B["meta"], B["mu"] + adj)])
    return score, ok


class _Picker:
    def __init__(self, seed: str, owned_only: bool = False):
        self.score, self.ok = _scores(owned_only=owned_only)
        self.used: set[int] = set()
        self.rng = random.Random(seed)
        self.B = _base()

    def _bucket(self, i):
        r = self.B["reg"][i]
        return 0 if r < 0.4 else 2 if r > 1.3 else 1   # art cinema / middle / kinetic genre cinema

    def take(self, mask: np.ndarray, n: int = 12, temp: float = 0.22, top: int = 300, key=None, balance: bool = True) -> list[int]:
        """Weighted-random picks. With balance, each row is split about evenly between art-house, middle-ground and
        kinetic genre films (each sampled from its own best), so acclaimed art cinema can't take over a row."""
        B = self.B
        idx = [i for i in np.where(mask & self.ok)[0] if B["ids"][i] not in self.used]
        if not idx:
            return []
        st = {"dirs": set(), "cc": Counter(), "out": []}
        if balance:
            quota = {0: round(n * 0.36), 1: round(n * 0.34)}; quota[2] = n - quota[0] - quota[1]
            for b in (2, 1, 0):
                self._draw([i for i in idx if self._bucket(i) == b], quota[b], temp, top, key, st)
        self._draw(idx, n - len(st["out"]), temp, top, key, st)
        return st["out"]

    def _draw(self, idx, k_n, temp, top, key, st):
        B = self.B; n_row = max(k_n, 12)
        idx = [i for i in idx if B["ids"][i] not in self.used]
        if k_n <= 0 or not idx:
            return
        s = np.array([self.score[i] if key is None else key(i) for i in idx])
        order = np.argsort(-s)[:top]
        cand = [idx[k] for k in order]; w = list(np.exp((s[order] - s[order].max()) / temp))
        got = 0
        while cand and got < k_n:
            k = self.rng.choices(range(len(cand)), weights=w)[0]
            i = cand.pop(k); w.pop(k)
            d = B["meta"][i]["dir"]; c = B["meta"][i]["c"]
            if d and d in st["dirs"]:
                continue
            if st["cc"][c] >= (max(2, n_row // 2) if c == "US" else max(1, n_row // 4)):   # no one country floods a row
                continue
            st["cc"][c] += 1; st["dirs"].add(d); st["out"].append(i); self.used.add(B["ids"][i]); got += 1


def _card(i: int, why: str) -> dict:
    B = _base(); P = nextup._embeddings()["pool"]; m = B["meta"][i]
    return {"id": B["ids"][i], "t": P["t"][i], "y": P["y"][i], "p": P["p"][i], "mu": float(P["mu"][i]), "lo": P["lo"][i],
            "hi": P["hi"][i], "dir": [m["dir"]] if m["dir"] else [], "c": [m["c"]] if m["c"] else [], "g": m["g"][:2],
            "rt": int(B["rt"][i]), "b": m["b"], "short": why, "sw": (nextup._colours().get(str(B["ids"][i])) or {}).get("sw")}


def _like(i: int) -> str:
    """Why, in a few words: the film you loved it's closest to and what they share (a named territory when they
    share one), plus the film you disliked it most resembles when that resemblance is about as strong."""
    from . import territories as TR
    B = _base(); R = nextup._embeddings()["rated"]
    gid = B["good"][B["nn"][i]]; r = R[gid]
    common = [TR.LABEL[k] for k, _, _ in TR.T if k in TR.of(B["ids"][i]) and k in TR.of(gid)]
    out = f"like {r.get('t')}, your {r.get('r'):g}★" + (f" · {common[0].lower()}" if common else "")
    if B["bad"] and B["nbs"][i] >= B["near"][i] - 0.02:
        b = R[B["bad"][B["nb"][i]]]
        out += f" · risk: also close to {b.get('t')} ({b.get('r'):g}★)"
    return out


def lanes(seed: str = "", owned_only: bool = False) -> dict:
    """Discover, rebuilt as five sections, each row with one clear job and a matching method that fits its title:
    tonight (best bets), because you loved (anchored on one named film, matched on closeness AND tone), sides of
    your taste (territories), moods (plain-language kinds of night), go further (decades, countries, gems), and
    your lists (watchlist, rewatches)."""
    with _L:
        B = _base()
        day = time.strftime("%Y%m%d")
        rng = random.Random(day + seed)
        pk = _Picker(day + seed, owned_only=owned_only)
        n = len(B["ids"])
        emb = nextup._embeddings(); P = emb["pool"]; R = emb["rated"]
        meta = B["meta"]
        out = []

        def add(sec, key, title, blurb, idx, why=None):
            if len(idx) >= (2 if owned_only else 4):
                out.append({"sec": sec, "k": key, "title": title, "blurb": blurb,
                            "items": [_card(i, why(i) if why else _like(i)) for i in idx]})

        known = np.array([m["vc"] >= 100 for m in meta])
        z = lambda x: (x - x[pk.ok].mean()) / (x[pk.ok].std() + 1e-9)
        zs = z(pk.score)
        from . import territories as TR

        # ---- Tonight
        if nextup.rut_state().get("rut"):
            add("tonight", "reliable", "Something reliably good", "A run of films hasn't landed lately, so here are dependable, entertaining picks.",
                pk.take(np.array([m["vc"] >= 1500 and m["va"] >= 6.4 for m in meta]) & (B["reg"] >= 0.4), temp=0.25, balance=False),
                lambda i: f"{meta[i]['va']:.1f}/10 from {meta[i]['vc']:,} viewers · " + _like(i))
        terr = list(TR.T); rng.shuffle(terr)
        topi, tlab = [], {}
        for k, lab, _ in terr[:12]:   # one film from each of 12 of your 17 territories
            got = pk.take(np.array([k in TR.of(i) for i in B["ids"]]) & known, n=1, temp=0.25, top=150, balance=False)
            for i in got:
                tlab[i] = lab
            topi += got
        add("tonight", "top", "Top picks for you", "Your best bets right now, one from each side of your taste.", topi,
            lambda i: f"{tlab.get(i, '').lower()} · " + _like(i).split(" · ")[0])

        # ---- Because you loved: one named film per row; matched on closeness of content, then tone (pace and weight)
        # and how likely you are to enjoy it. Recent loves first, so the rows follow what you're into now.
        from datetime import date, timedelta
        cut = (date.today() - timedelta(days=150)).isoformat()
        loved = [i for i, r in R.items() if (r.get("r") or 0) >= 4.5 and i in emb["vec"]]
        recent = [i for i in loved if (R[i].get("d") or "") >= cut]
        anchors = rng.sample(recent, min(3, len(recent)))
        anchors += rng.sample([i for i in loved if i not in anchors], max(0, 3 - len(anchors)))
        for lid in anchors:
            v = emb["vec"][lid]; sim = P["E"] @ v
            reg0 = nextup.register(lid)
            tone = -np.abs(B["reg"] - (reg0 if reg0 is not None else 0.6))
            g0 = set(nextup._lit((nextup._cat().get(f"m{lid}") or {}).get("genres"), []))
            gfit = np.array([len(g0 & set(m["g"])) / max(1, len(g0 | set(m["g"]))) for m in meta])
            key = 2.0 * z(sim) + 0.8 * zs + 0.9 * tone + 0.8 * gfit
            close = (sim >= np.quantile(sim, 0.9)) & known
            add("because", f"because{lid}", f"Because you loved {R[lid].get('t')}",
                "Close to it in subject, tone and pace, by other directors.",
                pk.take(close, temp=0.35, top=60, key=lambda i, key=key: key[i], balance=False),
                lambda i, v=v, t=R[lid].get("t"): f"{round(100 * float(P['E'][i] @ v))}% match to {t} · " + _like(i).split(" · ")[0])

        # ---- Sides of your taste: three of your territories a day, and directors you love
        for k, label, _ in terr[12:15] if len(terr) >= 15 else terr[:3]:
            add("sides", f"terr_{k}", label, "One of the sides of your taste, drawn from films that fit you.",
                pk.take(np.array([k in TR.of(i) for i in B["ids"]]) & known, temp=0.3, top=250, balance=False))
        dr = {}
        for r in R.values():
            for d in r.get("dir") or []:
                dr.setdefault(d, []).append(r.get("r") or 0)
        fav = {d for d, rs in dr.items() if len(rs) >= 2 and np.mean(rs) >= 4.0}
        add("sides", "dirs", "From directors you love", "Films you haven't seen by directors whose work you rate highly.",
            pk.take(np.array([m["dir"] in fav for m in meta]), temp=0.3, top=300, balance=False),
            lambda i: f"{meta[i]['dir']} · you average {np.mean(dr[meta[i]['dir']]):.1f}★")

        # ---- Moods: plain kinds of night
        G = lambda i, *gs: bool(set(gs) & set(meta[i]["g"]))
        pulp = np.array([G(i, "Action") and not G(i, "History", "War", "Drama") and meta[i]["vc"] >= 400
                         and G(i, "Science Fiction", "Thriller", "Crime", "Horror") for i in range(n)])
        add("moods", "pulp", "Pulpy, stylish action", "Gunfights, big premises and excess, in the Woo and Paul W.S. Anderson direction.",
            pk.take(pulp & (B["reg"] > 0.9), temp=0.35, top=400, balance=False))
        heavy = np.array([G(i, "Drama") and not G(i, "Comedy", "Family", "Animation") and meta[i]["vc"] >= 150 for i in range(n)])
        add("moods", "heavy", "Heavy and emotional", "Dramas that hit hard: lives under pressure, grief, injustice, survival.",
            pk.take(heavy & (B["reg"] < 0.9), temp=0.3, top=300, balance=False))
        add("moods", "dread", "Dread and horror", "Horror and unease that fits what scares you well.",
            pk.take(np.array([G(i, "Horror") for i in range(n)]) & known, temp=0.3, top=300, balance=False))
        add("moods", "laugh", "Something to laugh at", "Comedies that fit you, loud and dark both.",
            pk.take(np.array([G(i, "Comedy") and not G(i, "Horror") for i in range(n)]) & known, temp=0.3, top=300, balance=False))
        from . import taste as _t
        ecc = np.array(["combo:eccentric" in _t.features(int(i)) for i in B["ids"]])
        add("moods", "odd", "Eccentric and odd", "Genre-bending, funky, unclassifiable films in the spirit of Walker and Repo Man.",
            pk.take(ecc & known & np.array([m["va"] >= 6.0 for m in meta]), temp=0.3, top=300, balance=False))
        add("moods", "short", "Under 100 minutes", "For a shorter night.", pk.take((B["rt"] <= 100) & known))

        # ---- Go further
        dec = rng.choices(["195", "196", "197", "198", "199", "200", "201", "202"], weights=[1, 1, 3, 3, 3, 1.5, 1, 1])[0]
        add("further", "decade", f"From the {dec}0s", "A different decade every day.",
            pk.take(np.array([str(int(y))[:3] == dec for y in B["yr"]]) & known))
        rare = {c for c, k in Counter(m["c"] for m in meta).items() if c and B["seen_c"].get(c, 0) <= 6}
        from .taste import CNAME
        add("further", "world", "Countries you rarely watch", "Strong picks from places you've barely explored.",
            pk.take(np.array([m["c"] in rare for m in meta])), lambda i: f"{CNAME.get(meta[i]['c'], meta[i]['c'])} · " + _like(i))
        add("further", "gems", "Hidden gems", "Little-known films (under 300 votes) that fit you.",
            pk.take(np.array([m["vc"] < 300 for m in meta])), lambda i: f"{meta[i]['vc']} votes · " + _like(i))
        add("further", "different", "Something different", "Far from what you usually watch, but likely to land.",
            pk.take((B["cdist"] <= np.quantile(B["cdist"], 0.2)) & known))

        # ---- Your lists
        if owned_only:              # your Plex already: no rewatches, and the shown-history is left alone
            secs = [["tonight", "Tonight"], ["because", "Because you loved"], ["sides", "Sides of your taste"],
                    ["moods", "Moods"], ["further", "Go further"]]
            return {"lanes": out, "pool": int(pk.ok.sum()), "owned_only": True,
                    "secs": [x for x in secs if any(L["sec"] == x[0] for L in out)]}
        wl = _watchlist()
        if wl:
            add("lists", "wl", "From your watchlist", "Films you saved, ranked by how much you'll actually enjoy them.",
                pk.take(np.array([i in wl for i in B["ids"]]), temp=0.3, top=400), lambda i: "on your watchlist · " + _like(i))
        rw = rewatch(rng)
        if rw:
            out.append({"sec": "lists", "k": "rewatch", "title": "Rewatch a favourite", "blurb": "Films you loved enough to see more than once.", "items": rw, "seen": True})
        _note([x["id"] for L in out if not L.get("seen") for x in L["items"]])
        secs = [["tonight", "Tonight"], ["because", "Because you loved"], ["sides", "Sides of your taste"],
                ["moods", "Moods"], ["further", "Go further"], ["lists", "Your lists"]]
        return {"lanes": out, "pool": n, "secs": [x for x in secs if any(L["sec"] == x[0] for L in out)]}


def _watchlist() -> set[int]:
    if "wl" not in _C:
        try:   # the whole Letterboxd watchlist (not just the 80 the old ranking kept), matched to TMDB
            from .catalog import load_matches
            from .ingest import load_export
            keys = set(load_export().watchlist.get("key", []))
            mt = load_matches()
            _C["wl"] = set(mt[mt["key"].isin(keys) & (mt["media_type"] == "movie")]["tmdb_id"].dropna().astype(int))
        except Exception:
            _C["wl"] = set()
    return _C["wl"]


def after(last_id: int, n: int = 10) -> dict:
    """Two of the six follow-up paths for Next: a reliable, easy watch and a rewatch of a proven favourite."""
    with _L:
        B = _base(); pk = _Picker(time.strftime("%Y%m%d") + f"after{last_id}")
        easy = {"Action", "Thriller", "Comedy", "Adventure", "Crime", "Romance", "Science Fiction"}
        rel = pk.take(np.array([m["vc"] >= 1500 and m["va"] >= 6.5 and bool(easy & set(m["g"])) and "Horror" not in m["g"] for m in B["meta"]]) & (B["reg"] >= 0.4), n=n, temp=0.25, balance=False)
        rw = [x for x in rewatch(random.Random(f"{last_id}"), n + 1) if x["id"] != last_id][:n]
        return {"reliable": [_card(i, f"{B['meta'][i]['va']:.1f}/10 from {B['meta'][i]['vc']:,} viewers · " + _like(i)) for i in rel],
                "rewatch": rw}


def rewatch(rng, n: int = 10) -> list[dict]:
    """Favourites you've already rewatched (seen 2+ times, 4.5★+) and haven't seen in the last 45 days."""
    emb = nextup._embeddings(); R = emb["rated"]
    cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - 45 * 86400))
    c = [r for r in R.values() if (r.get("nv") or 1) >= 2 and (r.get("r") or 0) >= 4.5 and (r.get("d") or "") < cut]
    rng.shuffle(c)
    return [{"id": r["id"], "t": r["t"], "y": r.get("y"), "p": r.get("p"), "mu": r["r"], "lo": r["r"], "hi": r["r"],
             "dir": r.get("dir") or [], "short": f"your {r['r']:g}★ · seen {r.get('nv')} times · last {r.get('d')}", "seen": True} for r in c[:n]]


def rewatch_page(seed: str = "") -> dict:
    """The Rewatch tab: films you rated 3-5 stars worth revisiting, mostly to share. Never anything under 3 stars,
    never animation or kids' films; favours films you haven't seen for a while, in shareable rows."""
    rng = random.Random(time.strftime("%Y%m%d") + seed)
    emb = nextup._embeddings(); R = emb["rated"]; cat = nextup._cat()
    today = time.strftime("%Y-%m-%d")
    yrs = lambda d: (int(today[:4]) - int(d[:4]) + (int(today[5:7]) - int(d[5:7])) / 12) if d else 99
    tv = {str(v.get("title") or "").lower() for v in cat.values() if v.get("media") == "tv"} | {"twin peaks"}
    F = []
    for r in R.values():
        if (r.get("r") or 0) < 3 or str(r.get("t") or "").lower() in tv:   # pilots and series logged as films are TV
            continue
        c = cat.get(f"m{r['id']}") or {}
        g = nextup._lit(c.get("genres"), [])
        if {"Animation", "Family", "Documentary", "TV Movie"} & set(g) or c.get("media") != "movie" or int(c.get("runtime") or 0) < 60 \
                or str(c.get("title") or "").lower() != str(r.get("t") or "").lower():
            continue   # no TV shows, shorts, animation or kids' films
        F.append({**r, "g": g, "vc": int(c.get("vote_count") or 0), "rt": int(c.get("runtime") or 0), "reg": nextup.register(r["id"]) or 0.5,
                  "ago": yrs(r.get("d") or "")})
    used = set()

    def row(key, title, blurb, cond, n=14, order=None):
        pool = [f for f in F if f["id"] not in used and cond(f)]
        pool.sort(key=order or (lambda f: -(f["r"] + 0.15 * min(f["ago"], 6) + rng.random() * 0.6)))
        pick = pool[:n]
        used.update(f["id"] for f in pick)
        if len(pick) >= 4:
            return {"k": key, "title": title, "blurb": blurb, "seen": True, "items": [
                {"id": f["id"], "t": f["t"], "y": f.get("y"), "p": f.get("p"), "mu": f["r"], "lo": f["r"], "hi": f["r"],
                 "dir": f.get("dir") or [], "seen": True,
                 "short": f"your {f['r']:g}★ · " + (f"last seen {f['ago']:.0f} years ago" if f["ago"] >= 1.5 else f"last seen {f.get('d')}")}
                for f in pick]}
    rows = [
        row("share", "Favourites to share", "Films you loved that most people enjoy too. Good for watching together.",
            lambda f: f["r"] >= 4.5 and f["vc"] >= 2000 and f["reg"] >= 0.3 and f["ago"] >= 1),
        row("years", "Haven't seen in years", "4★ and up, last watched three or more years ago.", lambda f: f["r"] >= 4 and f["ago"] >= 3),
        row("fun", "Easy, fun nights", "Crowd-pleasers you rated well: action, comedy, adventure.",
            lambda f: f["r"] >= 3.5 and f["vc"] >= 1000 and bool({"Comedy", "Action", "Adventure"} & set(f["g"])) and f["ago"] >= 0.5),
        row("date", "Date night", "Romance and love stories you rated well.", lambda f: f["r"] >= 3.5 and "Romance" in f["g"] and f["vc"] >= 800 and f["ago"] >= 0.5),
        row("big", "A big night in", "Long, immersive films you loved, for when there's time.", lambda f: f["r"] >= 4.5 and f["rt"] >= 140 and f["ago"] >= 1),
        row("chills", "Something scary together", "Horror and thrillers you rated well.",
            lambda f: f["r"] >= 3.5 and bool({"Horror", "Thriller"} & set(f["g"])) and f["ago"] >= 0.5),
        row("again", "The ones you keep coming back to", "Films you've already rewatched and still love.", lambda f: (f.get("nv") or 1) >= 2 and f["r"] >= 4),
    ]
    return {"lanes": [x for x in rows if x], "n": len(F)}


def _note(ids):
    d = _read(SHOWN, {}); day = time.strftime("%Y%m%d")
    for i in ids:
        a = d.get(str(i), [])
        if not a or a[-1] != day:
            d[str(i)] = (a + [day])[-6:]
    _write(SHOWN, d)


MOODS = {"dark": lambda t: t <= -0.3, "light": lambda t: t >= 0.3, "any": lambda t: True}


def find(mood="any", length="any", era="any", colour="any", genre="any", n=24, seed="", owned_only: bool = False) -> dict:
    """The filter panel: mood, length, era, colour family, genre."""
    with _L:
        B = _base(); cols = nextup._colours()
        lo, hi = {"short": (0, 100), "mid": (100, 140), "long": (140, 999)}.get(length, (0, 999))
        e = {"old": (0, 1960), "mid": (1960, 1990), "new": (1990, 2010), "now": (2010, 3000)}.get(era, (0, 3000))
        mask = (B["rt"] >= lo) & (B["rt"] < hi) & (B["yr"] >= e[0]) & (B["yr"] < e[1])
        if genre != "any":
            mask &= np.array([genre in m["g"] for m in B["meta"]])
        if colour != "any":
            mask &= np.array([(cols.get(str(i)) or {}).get("f") == colour for i in B["ids"]])
        if mood != "any":
            from . import taste
            tone = np.array([nextup._tone(set(taste.features(i))) if mask[k] else 0 for k, i in enumerate(B["ids"])])
            mask &= np.array([MOODS[mood](t) for t in tone])
        pk = _Picker(seed or str(time.time()), owned_only=owned_only)
        idx = pk.take(mask, n=n, temp=0.3, top=400)
        return {"items": [_card(i, _like(i)) for i in idx], "matched": int((mask & pk.ok).sum())}


def surprise(seed="") -> dict:
    with _L:
        pk = _Picker(seed or str(time.time()))
        B = _base()
        i = pk.take(np.ones(len(B["ids"]), bool), n=1, temp=0.45, top=1500)
        return {"item": _card(i[0], _like(i[0])) if i else None}


def duel(seed="") -> dict:
    """Two good films that differ a lot, to pick between."""
    with _L:
        B = _base(); pk = _Picker(seed or str(time.time()))
        a = pk.take(np.ones(len(B["ids"]), bool), n=1, temp=0.4, top=800)
        if not a:
            return {}
        E = nextup._embeddings()["pool"]["E"]
        far = (E @ E[a[0]]) < 0.15
        b = pk.take(far, n=1, temp=0.4, top=600)
        return {"a": _card(a[0], _like(a[0])), "b": _card(b[0], _like(b[0])) if b else None, "n": len(_read(DUELS, []))}


def duel_pick(win: int, lose: int) -> dict:
    """Record a This-or-that choice; after a few, the winner side's genres/countries/decades get a gentle nudge."""
    d = _read(DUELS, []); d.append({"w": int(win), "l": int(lose), "t": time.time()}); _write(DUELS, d[-400:])
    return {"n": len(d)}


def duel_bias() -> dict:
    """Net wins per feature key from This-or-that, used as a small ranking nudge."""
    from . import taste
    c = Counter()
    for x in _read(DUELS, []):
        for k in taste.features(x["w"]):
            if k.startswith(("genre:", "country:", "decade:")):
                c[k] += 1
        for k in taste.features(x["l"]):
            if k.startswith(("genre:", "country:", "decade:")):
                c[k] -= 1
    return dict(c)
