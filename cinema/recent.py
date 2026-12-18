"""Streak analysis and next-watch curation: the heart of the app.

What it does
  1. Replays your last N films as genuine forecasts: each prediction comes from a model trained only on
     films you had watched before that film (refitted every 10 films; penalties borrowed from the current
     model, a small disclosed shortcut). If a prediction was frozen in the ledger beforehand, it's shown too.
  2. Explains each result: what the model expected and why, which earlier films it resembled, what you
     wrote about it, and what the rating taught the model.
  3. Reads the run as a streak: which themes and styles are landing, which broke it, momentum.
  4. Curates what to pursue next in lanes (continue / adjacent turn / reset).

Design rule from the user: continuity of THEMES and STYLE, variety of MAKERS. Similarity here uses a
theme space with no people in it; directors watched recently are steered away from, each lane has at most
one film per director, and a shared filmmaker is only ever an "also" footnote.
"""
from __future__ import annotations

import math
import re
from collections import Counter

import numpy as np
import pandas as pd
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer

from . import lexicon
from .analysis import ASPECTS, film_ref
from .countries import country
from .features import FeatureSpace, years_since
from .models import Engine, causal_mean, days
from .recommend import explain

GENERIC_KW = {"duringcreditsstinger", "aftercreditsstinger", "woman director", "based on novel or book",
              "based on true story", "remake", "sequel", "independent film", "biography", "anime"}
SKIP_EXPLAIN_BLOCKS = ("time", "text", "consensus")    # in this view, reasons should be about the film itself


# ----------------------------------------------------------------------------- theme space
class ThemeSpace:
    """TF-IDF over keywords, genres, crowd-derived concepts, synopsis words, country and decade, reduced
    with SVD. Deliberately excludes people and studios."""

    def __init__(self, films: list[dict], dims: int = 64, seed: int = 7):
        self.ids = [f["id"] for f in films]
        docs = [self.doc(f) for f in films]
        self.tf = TfidfVectorizer(token_pattern=r"[^ ]+", min_df=2, max_df=0.4, sublinear_tf=True).fit(docs)
        M = self.tf.transform(docs)
        self.svd = TruncatedSVD(min(dims, M.shape[1] - 1), random_state=seed).fit(M)
        V = self.svd.transform(M)
        self.V = V / np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-9)
        self.row = {i: k for k, i in enumerate(self.ids)}
        kc = Counter(k.lower() for f in films for k in set(f["keywords"]))
        self.kw_df = kc
        self.n = len(films)

    @staticmethod
    def doc(f: dict) -> str:
        t = lambda s: s.lower().replace(" ", "_")
        parts = [f"kw:{t(k)}" for k in f["keywords"] if k.lower() not in GENERIC_KW]
        parts += [f"g:{t(g)}" for g in f["genres"]] * 2
        sc = lexicon.score(f["keywords"], f["genres"])
        parts += [f"c:{c}" for (_, c), v in sc.items() if v >= 0.5] * 3
        parts += [f"country:{c}" for c in f["countries"][:1]] + ([f"dec:{f['year'][:3]}0"] if f.get("year") else [])
        words = re.findall(r"[a-z]{5,}", (f.get("overview") or "").lower())
        parts += [f"w:{w}" for w in words]
        return " ".join(parts)

    def vec(self, f_id: int) -> np.ndarray:
        return self.V[self.row[f_id]]

    def embed(self, films: list[dict]) -> np.ndarray:
        """Theme vectors for any films (also ones the space wasn't fitted on)."""
        V = self.svd.transform(self.tf.transform([self.doc(f) for f in films]))
        return V / np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-9)

    def themes(self, f: dict, k: int = 4) -> list[str]:
        """Human-readable themes: crowd-derived concepts first, then the film's most distinctive keywords."""
        sc = lexicon.score(f["keywords"], f["genres"])
        out = [c.replace("_", " ") for (_, c), v in sorted(sc.items(), key=lambda kv: -kv[1]) if v >= 0.5]
        kws = [kw for kw in f["keywords"] if kw.lower() not in GENERIC_KW and 10 <= self.kw_df.get(kw.lower(), 0) <= self.n * 0.08]
        kws.sort(key=lambda kw: self.kw_df.get(kw.lower(), 0))
        for kw in kws:
            if kw.lower() not in out:
                out.append(kw.lower())
        return out[:k]


def trait_set(f: dict, ts: ThemeSpace) -> set[str]:
    sc = lexicon.score(f["keywords"], f["genres"])
    s = {c.replace("_", " ") for (_, c), v in sc.items() if v >= 0.5}
    s |= {kw.lower() for kw in f["keywords"] if kw.lower() not in GENERIC_KW and ts.kw_df.get(kw.lower(), 0) >= 10}
    return s


def shared_story(a: dict, b: dict, ts: ThemeSpace) -> list[str]:
    """What two films share, themes and style first; people only as an 'also' footnote."""
    out = []
    common = [t for t in ts.themes(a, 8) if t in trait_set(b, ts)]
    if common:
        out.append("shares " + ", ".join(common[:3]))
    g = [x for x in a["genres"] if x in b["genres"]]
    if g and not common:
        out.append("also " + " / ".join(g[:2]).lower())
    people = []
    for role, lab in (("director", "director"), ("composer", "composer"), ("dop", "cinematographer")):
        same = {p[1] for p in a["crew"].get(role, [])} & {p[1] for p in b["crew"].get(role, [])}
        people += [f"{lab} {n}" for n in sorted(same)]
    if people:
        out.append("also same " + people[0])
    return out


def directors(f: dict) -> set[int]:
    return {p[0] for p in f["crew"].get("director", [])}


def review_quotes(text: str, sia) -> dict:
    if not isinstance(text, str) or not text:
        return {}
    best, worst, aspects = None, None, set()
    for s in re.split(r"(?<=[.!?])\s+", text.replace("\n", " ")):
        if len(s) < 20:
            continue
        asp = [a for a, rx in ASPECTS.items() if re.search(rx, s, re.I)]
        if not asp:
            continue
        aspects.update(asp)
        c = sia.polarity_scores(s)["compound"]
        if best is None or c > best[0]:
            best = (c, s, asp)
        if worst is None or c < worst[0]:
            worst = (c, s, asp)
    out = {"aspects": sorted(aspects)}
    if best and best[0] > 0.3:
        out["praise"] = {"q": best[1][:260], "about": best[2][:2]}
    if worst and worst[0] < -0.1:
        out["criticism"] = {"q": worst[1][:260], "about": worst[2][:2]}
    return out


# ----------------------------------------------------------------------------- main
def analyse(rated: pd.DataFrame, films: list[dict], y: np.ndarray, th: np.ndarray, E: np.ndarray,
            eng_final, cols_final, X_final, pool: list[dict], pool_E: np.ndarray, pool_mu: np.ndarray,
            pool_lo: np.ndarray, pool_hi: np.ndarray, b_now: float, fs_final, ledger: pd.DataFrame | None,
            n: int = 50, chunk: int = 10, seed: int = 7, log=print, pool_rank_mu=None, pool_evidence=None,
            calibration=None, ts=None, pantheon_ids=frozenset(), kin_label=None) -> dict:
    N = len(y)
    n = min(n, max(0, N - 300))
    if n < 10:
        return {"films": [], "note": "Not enough history yet."}
    d = days(rated["view_date"].to_numpy())
    vy = years_since(rated["view_date"])
    ts = ts or ThemeSpace(films + pool, seed=seed)
    T_pool = np.vstack([ts.vec(p["id"]) for p in pool])
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    sia = SentimentIntensityAnalyzer()
    mean_x_final = np.asarray(X_final.mean(axis=0)).ravel()
    name_idx_final = {c.name: j for j, c in enumerate(cols_final)}
    params = {"alpha": eng_final.ridge.alpha, "scales": dict(eng_final.ridge.scales)}
    items = []
    log(f"recent analysis: forecasting your last {n} films from what you'd seen before each")
    for start in range(N - n, N, chunk):
        te = np.arange(start, min(start + chunk, N))
        tr = np.arange(0, start)
        fs = FeatureSpace().fit([films[i] for i in tr], vy[tr], seed=seed)
        Xtr, cols = fs.transform([films[i] for i in tr], vy[tr], th[tr])
        Xte, _ = fs.transform([films[i] for i in te], vy[te], th[te])
        eng = Engine(cols, seed=seed, forward_cal=False).fit(Xtr, E[tr], y[tr], tune=False, ridge_params=params)
        out = eng.predict(Xte, E[te])
        contrib = (Xte.toarray() - np.asarray(Xtr.mean(axis=0)).ravel()) * eng.ridge.coef_
        Ttr = np.vstack([ts.vec(films[i]["id"]) for i in tr])
        base = causal_mean(d[tr], y[tr], d[te])
        for k, i in enumerate(te):
            f = films[i]
            mu_i = float(out["mu"][k])
            row_final = (X_final[i].toarray().ravel() - mean_x_final) * eng_final.ridge.coef_
            learned = []
            for j, c in enumerate(cols):
                jf = name_idx_final.get(c.name)
                if jf is None or c.block in ("time", "text") or abs(Xte[k, j]) < 0.3:
                    continue
                delta = row_final[jf] - contrib[k, j]
                if abs(delta) >= 0.04:
                    learned.append({"label": c.label, "tier": c.tier, "delta": round(float(delta), 2)})
            learned.sort(key=lambda r: -abs(r["delta"]))
            s = Ttr @ ts.vec(f["id"])
            liked_m, disliked_m = y[tr] >= base[k] + 0.5, y[tr] <= base[k] - 0.75
            like = [dict(film_ref(films[tr[j]], y[tr[j]]), s=round(float(s[j]), 2), why=shared_story(f, films[tr[j]], ts)[:1])
                    for j in np.where(liked_m)[0][np.argsort(-s[liked_m])[:3]] if s[j] > 0.3]
            unlike = [dict(film_ref(films[tr[j]], y[tr[j]]), s=round(float(s[j]), 2), why=shared_story(f, films[tr[j]], ts)[:1])
                      for j in np.where(disliked_m)[0][np.argsort(-s[disliked_m])[:2]] if s[j] > 0.35]
            actual = float(y[i])
            surprise = actual - mu_i
            lp = None
            if ledger is not None and len(ledger):
                L = ledger[ledger["tmdb_id"] == f["id"]]
                L = L[pd.to_datetime(L["run_ts"], utc=True).dt.tz_localize(None) <= rated["view_date"].iloc[i] + pd.Timedelta(days=1)]
                if len(L):
                    r = L.iloc[-1]
                    lp = {"pred": float(r["mu"]), "lo": float(r["lo80"]), "hi": float(r["hi80"]), "at": str(r["run_ts"])[:10]}
            items.append({
                **film_ref(f, actual), "i": int(i), "d": str(rated["view_date"].iloc[i].date()),
                "pred": round(mu_i, 2), "lo": round(float(out["lo80"][k]), 2), "hi": round(float(out["hi80"][k]), 2),
                "base": round(float(base[k]), 2), "surprise": round(surprise, 2),
                "verdict": "beat" if surprise >= 0.75 else "short" if surprise <= -0.75 else "close",
                "worked": "worked" if actual >= base[k] + 0.5 else ("didnt" if actual <= base[k] - 0.5 else "neutral"),
                "themes": ts.themes(f, 4), "g": f["genres"][:2],
                "why": explain(contrib[k], cols, skip_blocks=SKIP_EXPLAIN_BLOCKS, k_pos=4, k_neg=3),
                "like": like, "unlike": unlike, "words": review_quotes(rated["review"].iloc[i], sia),
                "learned": learned[:4], "ledger": lp, "dir": [p[1] for p in f["crew"].get("director", [])][:2],
                "crowd": f.get("vote_avg"),
            })
    items.reverse()   # newest first
    F = {it["i"]: films[it["i"]] for it in items}
    recent_dirs = set().union(*[directors(F[it["i"]]) for it in items[:12]])

    def pick(j, reasons, extra=None):
        c = pool[j]
        out = {**film_ref(c), "mu": round(float(pool_mu[j]), 2), "lo": round(float(pool_lo[j]), 2),
               "hi": round(float(pool_hi[j]), 2), "reasons": [r for r in reasons if r],
               "themes": ts.themes(c, 3), "dir": [p[1] for p in c["crew"].get("director", [])][:1]}
        if extra:
            out.update(extra)
        return out

    # the same rules as every other page: nothing too obscure to find, no serials, nothing your Profile rules block
    from . import taste
    from .nextup import findable
    blocked = set(taste.pool_adjustments([int(p["id"]) for p in pool])["blocked"])
    off = {j for j, p in enumerate(pool) if int(p["id"]) in blocked or not findable(p)}

    def select(score, k, exclude: set, lam=0.75, avoid_dirs: set = frozenset()):
        """MMR in theme space with one film per director and no recently-watched directors (soft)."""
        chosen, dirs_used = [], set()
        order = [j for j in np.argsort(-score)[:3000] if j not in exclude and j not in off and np.isfinite(score[j])]
        while order and len(chosen) < k:
            best, bj = -1e9, None
            for j in order[:200]:
                dj = directors(pool[j])
                if dj & dirs_used:
                    continue
                pen = 0.5 if dj & avoid_dirs else 0.0
                red = max((float(T_pool[j] @ T_pool[c]) for c in chosen), default=0.0)
                v = lam * (score[j] - pen) - (1 - lam) * red
                if v > best:
                    best, bj = v, j
            if bj is None:
                break
            chosen.append(bj)
            dirs_used |= directors(pool[bj])
            order.remove(bj)
        return chosen

    # ---- per-film "what next" (themes, different makers) --------------------------------------
    for it in items:
        f = F[it["i"]]
        tv = ts.vec(f["id"])
        sims = T_pool @ tv
        if it["worked"] == "worked":
            sc = np.where(pool_mu >= b_now + 0.1, sims + 0.5 * (pool_mu - b_now), -np.inf)
            sel = select(sc, 3, set(), avoid_dirs=recent_dirs | directors(f))
            it["next"] = {"kind": "more", "items": [pick(j, shared_story(f, pool[j], ts)[:2]) for j in sel]}
        elif it["worked"] == "didnt":
            bad = trait_set(f, ts)
            sc = np.where((sims >= 0.2) & (pool_mu >= b_now + 0.4), pool_mu + 0.5 * sims, -np.inf)
            sel = select(sc, 3, set(), avoid_dirs=recent_dirs | directors(f))
            insts = []
            for j in sel:
                keep = [t for t in ts.themes(f, 8) if t in trait_set(pool[j], ts)][:2]
                drop = [t for t in ts.themes(f, 8) if t not in trait_set(pool[j], ts)][:2]
                why = []
                if keep:
                    why.append("keeps " + ", ".join(keep))
                if drop:
                    why.append("without " + ", ".join(drop))
                insts.append(pick(j, why or ["same territory, predicted higher for you"]))
            skip = [j for j in np.argsort(-sims)[:80] if pool_mu[j] < b_now - 0.1][:2]
            it["next"] = {"kind": "instead", "items": insts,
                          "skip": [pick(j, shared_story(f, pool[j], ts)[:1] + [f"predicted only {pool_mu[j]:.1f}★"]) for j in skip]}
        else:
            it["next"] = None

    # ---- streak reading: the last 12 films drive the recommendations ----------------------------
    WIN = 12
    win = items[:WIN]
    r10 = np.array([x["r"] for x in items[:10]])
    last5 = float(np.mean([x["r"] for x in items[:5]]))
    low10, high10 = int((r10 <= 2.5).sum()), int((r10 >= 3.5).sum())
    last3 = [x["r"] for x in items[:3]]
    if low10 >= 5 or last5 <= 2.75 or all(r <= 2.5 for r in last3):
        mode = "rough"
    elif high10 >= 7 or (all(r >= 3.5 for r in last3) and last5 >= 3.5):
        mode = "hot"
    else:
        mode = "mixed"
    run = 0
    for x in items:
        if x["r"] >= 3.5:
            run += 1
        else:
            break

    wts = np.array([0.88 ** k for k in range(len(win))])
    hits = [x for x in win if x["r"] >= 3.5 or x["worked"] == "worked"]
    misses = [x for x in win if x["r"] <= 2.5 or x["worked"] == "didnt"]
    tvec = lambda x: ts.vec(F[x["i"]]["id"])
    unit = lambda v: v / max(np.linalg.norm(v), 1e-9)
    pos = unit(sum(wts[win.index(x)] * (x["r"] - 2.75) * tvec(x) for x in hits)) if hits else None
    neg = unit(sum(wts[win.index(x)] * (3.25 - x["r"]) * tvec(x) for x in misses)) if misses else None
    s_pos = T_pool @ pos if pos is not None else np.zeros(len(pool))
    s_neg = T_pool @ neg if neg is not None else np.zeros(len(pool))

    # what's landing / missing in the window (themes and genres seen at least twice)
    stats: dict[str, list[float]] = {}
    for x in win:
        for t in set(ts.themes(F[x["i"]], 6)) | {g.lower() for g in F[x["i"]]["genres"][:2]}:
            stats.setdefault(t, []).append(x["r"])
    landing = sorted([(t, len(v), float(np.mean(v))) for t, v in stats.items() if len(v) >= 2 and np.mean(v) >= 3.5],
                     key=lambda r: -(r[2] * math.sqrt(r[1])))[:6]
    missing = sorted([(t, len(v), float(np.mean(v))) for t, v in stats.items() if len(v) >= 2 and np.mean(v) <= 2.75],
                     key=lambda r: r[2] / math.sqrt(r[1]))[:6]
    landing_t, missing_t = [t for t, _, _ in landing], [t for t, _, _ in missing]

    # probability of reaching a rating, from the calibrated 80% range (lower side; half-star rounding)
    from scipy.stats import norm
    sig = np.maximum((pool_mu - pool_lo) / 1.2816, 0.15)
    p3 = 1 - norm.cdf((2.75 - pool_mu) / sig)
    p35 = 1 - norm.cdf((3.25 - pool_mu) / sig)

    def closest_hit(j):
        if not hits:
            return None, []
        H = np.vstack([tvec(x) for x in hits])
        k = int(np.argmax(H @ T_pool[j]))
        x = hits[k]
        common = [t for t in ts.themes(F[x["i"]], 8) if t in trait_set(pool[j], ts)][:3]
        return x, common

    kin_label = kin_label or {}

    def lineage(j):
        """Pantheon / kindred note for a pick (who made it matters to you even when it isn't the focus)."""
        f = pool[j]
        pd_ = [p_[1] for p_ in f["crew"].get("director", []) if p_[0] in pantheon_ids]
        if pd_:
            return [f"by {pd_[0]}, from your pantheon"]
        if f["id"] in kin_label:
            return [kin_label[f["id"]]]
        return []

    def reasons(j, lane):
        out = lineage(j)
        x, common = closest_hit(j)
        if x is not None and (lane != "back" or common):
            out.append(f"carries on from {x['t']} ({x['r']:.1f}★)" + (f": {', '.join(common)}" if common else ""))
        if lane in ("back", "steady"):
            out.append(f"{p3[j]:.0%} est. chance of 3★ or better (range {pool_lo[j]:.1f}–{pool_hi[j]:.1f})")
        elif lane == "keep":
            out.append(f"{p35[j]:.0%} est. chance of 3.5★ or better")
        if lane in ("back", "steady") and missing_t:
            clear = [t for t in missing_t if t not in trait_set(pool[j], ts) and t not in [g.lower() for g in pool[j]["genres"]]]
            if clear:
                out.append("away from what's been missing: " + ", ".join(clear[:2]))
        same = [t for t in shared_story(F[x["i"]], pool[j], ts) if t.startswith("also same")] if x is not None else []
        out += same[:1]
        return out

    def turn_reasons(j):
        p = pool[j]
        tj = trait_set(p, ts)
        keep = [t for t in landing_t if t in tj][:2]
        turn = []
        if p["genres"][:1] and p["genres"][0] not in top_g:
            turn.append(p["genres"][0].lower())
        if p.get("year") and p["year"][:3] != top_dec:
            turn.append(f"the {p['year'][:3]}0s")
        if p["countries"][:1] and p["countries"][0] != top_c:
            turn.append(country(p["countries"][0]))
        out = (["keeps " + ", ".join(keep)] if keep else []) + (["turns to " + ", ".join(turn[:2])] if turn else []) + lineage(j)
        x, common = closest_hit(j)
        if x is not None:
            out.append(f"thread from {x['t']} ({x['r']:.1f}★)" + (f": {', '.join(common[:2])}" if common else ""))
        return out

    top_g = {g for g, _ in Counter(g for x in win for g in F[x["i"]]["genres"][:1]).most_common(2)}
    top_dec = Counter((F[x["i"]].get("year") or "")[:3] for x in win).most_common(1)[0][0]
    top_c = Counter((F[x["i"]]["countries"] or [""])[0] for x in win).most_common(1)[0][0]
    shifted = np.array([bool((p["genres"][:1] and p["genres"][0] not in top_g) or (p.get("year") or "")[:3] != top_dec
                             or (p["countries"] or [""])[0] != top_c) for p in pool])
    width = pool_hi - pool_lo
    confident = width <= np.quantile(width, 0.5)
    rmu = np.asarray(pool_rank_mu) if pool_rank_mu is not None else pool_mu     # runtime effect halved (see METHODS)
    evid = np.asarray(pool_evidence) if pool_evidence is not None else np.full(len(pool), 9)
    p3_rank = 1 - norm.cdf((2.75 - rmu) / sig)
    ok = evid >= 3
    exclude: set = set()
    lanes = []

    def lane(key, title, blurb, score, k, kind):
        sel = select(score, k, exclude, avoid_dirs=recent_dirs)
        exclude.update(sel)
        if sel:
            lanes.append({"key": key, "title": title, "blurb": blurb,
                          "items": [pick(j, turn_reasons(j) if kind == "turn" else reasons(j, kind),
                                         {"p3": round(float(p3[j]), 2), "p35": round(float(p35[j]), 2)}) for j in sel]})

    n_low = low10
    if mode == "rough":
        lane("back", "Back on track",
             f"{n_low} of your last 10 were 2.5★ or lower. These are the most dependable picks for a 3★-or-better night, "
             "chosen to be unlike what just missed.",
             np.where(ok & (p3 >= 0.8) & confident, p3_rank + 0.15 * s_pos - 0.35 * np.clip(s_neg, 0, None), -np.inf), 6, "back")
        if hits:
            lane("bright", "Build on the bright spots",
                 "Themes from the few recent films that did work, with a high chance of 3★ or better.",
                 np.where(ok & (p3 >= 0.7), s_pos + 0.3 * (rmu - b_now) - 0.4 * np.clip(s_neg, 0, None), -np.inf), 4, "steady")
    elif mode == "hot":
        lane("keep", "Keep it going",
             f"You're on a run: {run} straight at 3.5★ or better" if run >= 2 else "Your recent films have mostly been 3.5★ or better.",
             np.where(ok & (p35 >= 0.5), 1.0 * s_pos + 0.25 * (rmu - b_now) - 0.3 * np.clip(s_neg, 0, None), -np.inf), 8, "keep")
        lane("turn", "Adjacent turn",
             "Keeps a thread of the run but changes genre, era or country so it stays fresh.",
             np.where(ok & shifted & (p35 >= 0.45) & (s_pos >= np.quantile(s_pos, 0.7)), 0.7 * s_pos + 0.4 * (rmu - b_now), -np.inf), 4, "turn")
    else:
        lane("keep", "Continue what's landing",
             "Themes from your recent 3.5★+ films, from different filmmakers.",
             np.where(ok & (p35 >= 0.45), 1.0 * s_pos + 0.25 * (rmu - b_now) - 0.5 * np.clip(s_neg, 0, None), -np.inf), 6, "keep")
        lane("turn", "Adjacent turn", "Keeps a thread but changes genre, era or country.",
             np.where(ok & shifted & (p35 >= 0.4) & (s_pos >= np.quantile(s_pos, 0.7)), 0.7 * s_pos + 0.4 * (rmu - b_now), -np.inf), 3, "turn")
        lane("steady", "Steady picks", "High-confidence 3★-or-better choices if you want a sure thing tonight.",
             np.where(ok & (p3 >= 0.8) & confident, p3_rank - 0.3 * np.clip(s_neg, 0, None), -np.inf), 3, "steady")

    st = {"mode": mode, "window": WIN, "run": run, "last5": round(last5, 2), "low10": low10, "high10": high10,
          "landing": [{"t": t, "n": n_, "avg": round(m, 2)} for t, n_, m in landing],
          "missing": [{"t": t, "n": n_, "avg": round(m, 2)} for t, n_, m in missing],
          "hits": [film_ref(F[x["i"]], x["r"]) for x in hits[:6]],
          "misses": [film_ref(F[x["i"]], x["r"]) for x in misses[:6]]}

    # ---- summaries -----------------------------------------------------------------------------
    def summary(sub):
        if not sub:
            return None
        a = np.array([x["r"] for x in sub]); p = np.array([x["pred"] for x in sub]); b = np.array([x["base"] for x in sub])
        groups = {}
        for x in sub:
            f = F[x["i"]]
            keys = [("Theme", t) for t in trait_set(f, ts) if ts.kw_df.get(t, 99) >= 3] + \
                   [("Genre", g) for g in f["genres"][:3]] + [("Country", c) for c in f["countries"][:1]] + \
                   [("Era", (f.get("year") or "")[:3] + "0s")]
            for k in keys:
                groups.setdefault(k, []).append(x["r"] - x["base"])
        rows = [{"kind": k[0], "name": k[1], "n": len(v), "diff": round(float(np.mean(v)), 2)}
                for k, v in groups.items() if len(v) >= 3]
        rows.sort(key=lambda r: -r["diff"])
        return {"n": len(sub), "mean_actual": round(float(a.mean()), 2), "mean_pred": round(float(p.mean()), 2),
                "mae": round(float(np.abs(a - p).mean()), 3), "mae_base": round(float(np.abs(a - b).mean()), 3),
                "within_range": round(float(np.mean([(x["lo"] <= x["r"] <= x["hi"]) for x in sub])), 2),
                "worked": sum(x["worked"] == "worked" for x in sub), "didnt": sum(x["worked"] == "didnt" for x in sub),
                "beat": sum(x["verdict"] == "beat" for x in sub), "short": sum(x["verdict"] == "short" for x in sub),
                "strengths": [r for r in rows if r["diff"] > 0.15][:8], "weak": [r for r in rows[::-1] if r["diff"] < -0.15][:8]}

    calib = []
    if calibration:
        cmu = np.array([r["pred"] for r in calibration]); clo = np.array([r["lo80"] for r in calibration])
        cy = np.array([r["actual"] for r in calibration])
        cp = 1 - norm.cdf((2.75 - cmu) / np.maximum((cmu - clo) / 1.2816, 0.15))
        for a_, b_ in ((0.5, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)):
            m = (cp >= a_) & (cp < b_)
            if m.sum() >= 5:
                calib.append({"said": round(float(cp[m].mean()), 2), "reached": round(float(np.mean(cy[m] >= 3.0)), 2), "n": int(m.sum())})
    st["p3_calibration"] = calib
    summaries = {"30": summary(items[:30]), "50": summary(items[:50])}
    for it in items:
        it.pop("i", None)
    return {"films": items, "summary": summaries, "streak": st, "lanes": lanes,
            "method": "Each 'predicted' score comes from a model trained only on films you had watched before that "
                      "film (refitted every 10 films), so it never saw the rating it's compared with. 'Your usual' is "
                      "your own running average at the time. Similarity in this view uses themes and style only "
                      "(keywords, genres, mood/form traits, synopsis, country, era), never people."}
