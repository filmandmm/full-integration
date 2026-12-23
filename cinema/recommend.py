"""Recommendation engine: score unseen films, explain, diversify, design experiments, keep a ledger."""
from __future__ import annotations

import csv
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from .analysis import film_ref
from .config import PATHS
from .features import Col, block_slices

LEDGER = PATHS.state / "ledger.csv"
SELECTION_SENSITIVE_BLOCKS = ("formal_runtime",)
LEDGER_FIELDS = ["run_ts", "model_version", "tmdb_id", "title", "year", "mode", "mu", "lo80", "hi80",
                 "baseline_mean", "baseline_crowd"]


def eligible(f: dict, watched_ids: set[int], dismissed: dict[int, str], today: str) -> bool:
    if f["media"] != "movie" or f["id"] in watched_ids or f["id"] in dismissed or f.get("adult"):
        return False
    if not f.get("release_date") or f["release_date"] > today:
        return False
    return True


def explain(contrib_row: np.ndarray, cols: list[Col], skip_blocks=("time",), k_pos=4, k_neg=2) -> dict:
    agg: dict[str, list] = {}
    for j, v in enumerate(contrib_row):
        c = cols[j]
        if c.block in skip_blocks or abs(v) < 0.015:
            continue
        lab = c.label if c.block != "text" else "Synopsis themes"
        a = agg.setdefault(lab, [0.0, c.tier, c.lens])
        a[0] += v
    items = sorted(agg.items(), key=lambda kv: -kv[1][0])
    pos = [{"label": k, "v": round(v[0], 2), "tier": v[1], "lens": v[2]} for k, v in items if v[0] > 0.03][:k_pos]
    neg = [{"label": k, "v": round(v[0], 2), "tier": v[1], "lens": v[2]} for k, v in items[::-1] if v[0] < -0.03][:k_neg]
    return {"for": pos, "against": neg}


def mmr(scores: np.ndarray, E: np.ndarray, k: int, lam: float = 0.75, exclude: set[int] | None = None,
        pool: list[dict] | None = None) -> list[int]:
    """Greedy diversification; with `pool`, at most one film per director in the list."""
    chosen: list[int] = []
    used_dirs: set[int] = set()
    cand = [i for i in np.argsort(-scores)[: max(k * 10, 300)] if np.isfinite(scores[i]) and scores[i] > -9
            and (not exclude or i not in exclude)]
    while cand and len(chosen) < k:
        if pool is not None:
            cand = [i for i in cand if not ({p[0] for p in pool[i]["crew"].get("director", [])} & used_dirs)]
            if not cand:
                break
        if not chosen:
            best = cand[0]
        else:
            sim = (E[cand] @ E[chosen].T).max(axis=1)
            val = lam * scores[cand] - (1 - lam) * sim
            best = cand[int(np.argmax(val))]
        chosen.append(best)
        if pool is not None:
            used_dirs |= {p[0] for p in pool[best]["crew"].get("director", [])}
        cand.remove(best)
    return chosen


def recommend(engine, fs, cols, X_r, E_r, y_r, films_r, pool: list[dict], b_now: float, crowd_model,
              boot: np.ndarray, hyps: list[dict], watchlist_ids: set[int], curated_ids: dict[int, list[str]],
              model_version: str, log=print, genre_offsets: dict[str, float] | None = None) -> dict:
    """``genre_offsets``: genrebias' correction for where the model has lately missed by genre."""
    n = len(pool)
    log(f"scoring {n} candidate films")
    vy = np.full(n, (pd.Timestamp.now() - pd.Timestamp("2022-01-01")).days / 365.25)
    Xc, _ = fs.transform(pool, vy, np.zeros(n))
    Ec = fs.embed(pool)
    out = engine.predict(Xc, Ec)
    if genre_offsets:
        from . import genrebias
        sh = genrebias.shift([f.get("genres") or [] for f in pool], genre_offsets)
        out = {**out, "mu": out["mu"] + sh, "lo80": out["lo80"] + sh, "hi80": out["hi80"] + sh}
    mu, sig, fam = out["mu"], out["sigma"], out["fam"]
    mean_x = np.asarray(X_r.mean(axis=0)).ravel()
    coef = engine.ridge.coef_
    contrib = (Xc.toarray() - mean_x) * coef
    epi = (Xc @ boot.T).std(axis=1)                      # parameter (epistemic) uncertainty of M1
    va = np.array([[f["vote_avg"] or 6.5, np.log1p(f["vote_count"] or 0), b_now] for f in pool])
    crowd = crowd_model.predict(va)

    # neighbours among rated films
    S = Ec @ E_r.T
    mu_r = y_r.mean()
    liked, disliked = y_r >= mu_r + 0.5, y_r <= mu_r - 0.75

    def neighbours(i):
        s = S[i]
        li = np.where(liked)[0][np.argsort(-s[liked])[:3]]
        di = np.where(disliked)[0][np.argsort(-s[disliked])[:2]]
        return ([dict(film_ref(films_r[j], y_r[j]), s=round(float(s[j]), 2)) for j in li if s[j] > 0.3],
                [dict(film_ref(films_r[j], y_r[j]), s=round(float(s[j]), 2)) for j in di if s[j] > 0.35])

    # confidence from the model's uncertainty (sigma), not the displayed range, which is clipped at 0.5/5★
    q1, q2 = engine.conf_cuts if getattr(engine, "conf_cuts", None) else np.quantile(sig, [1 / 3, 2 / 3])
    conf = np.where(sig <= q1, "high", np.where(sig <= q2, "medium", "low"))
    width = 2 * engine.conformal["q80"] * sig
    novelty = 1 - (fam - fam.min()) / max(np.ptp(fam), 1e-9)
    trust = out["trust"]        # 1 = as familiar as a typical rated film; 0.4 = far outside your history
    # specific evidence: taste-specific features the model has learned (known people, crowd keywords,
    # crowd-derived concepts). Films scored on generic stats alone (runtime, crowd average) don't qualify
    # as safe bets or discoveries.
    bs = block_slices(cols)
    spec_idx = np.concatenate([bs[b] for b in bs if b.startswith("people_") or b == "keywords" or b.startswith("concept_")])
    evidence = np.asarray((Xc[:, spec_idx] > 0.3).sum(axis=1)).ravel()
    # Safe bets must be well supported by your history; discovery needs moderate support;
    # experiments may go anywhere (that is how unfamiliar territory gets tested).
    # Ranking choices were tested on forward-in-time windows (share of top picks you rated 4★+):
    #   the plain prediction was the best "Best for you" ranking; adding similarity to favourites or halving
    #   the runtime effect did not help; subtracting half the uncertainty range slightly reduced duds (Safe).
    sel_idx = np.concatenate([bs[b] for b in SELECTION_SENSITIVE_BLOCKS if b in bs])
    rank_mu = mu
    best_s = np.where(evidence >= 2, mu, -np.inf)
    safe = np.where((conf != "low") & (evidence >= 2), mu - 0.5 * width, -np.inf)
    discovery = np.where((mu >= b_now + 0.25) & (trust >= 0.6) & (evidence >= 3), mu + 0.9 * novelty, -np.inf)

    # experiments: films that discriminate open hypotheses (large epistemic share for that feature)
    col_idx = {c.name: j for j, c in enumerate(cols)}
    boot_sd = boot.std(axis=0)
    C = fs.concept_matrix(pool)
    from . import lexicon
    from .analysis import EXPERIMENTAL, MODULATORS
    cn = {k: i for i, k in enumerate(lexicon.concept_names())}
    e_idx = C[:, [cn[k] for k in EXPERIMENTAL]].max(axis=1)
    experiments = []
    used: set[int] = set()
    for h in [h for h in hyps if h["status"] == "open"]:
        if h["kind"] == "feature" and h["col"] in col_idx:
            j = col_idx[h["col"]]
            xj = Xc[:, j].toarray().ravel()
            info = (xj * boot_sd[j]) ** 2 / np.maximum(sig, 0.2) ** 2
        elif h["kind"] == "interaction":
            mk = MODULATORS.get(h["modulator"])
            if not mk:
                continue
            info = (e_idx > 0.3) * (C[:, cn[mk]] > 0.3) * 1.0
            info = info * (1 + novelty)
        else:
            continue
        if h.get("confound"):
            # isolate the feature: prefer films where everything *except* it is close to your baseline
            other = mu - b_now - contrib[:, sel_idx].sum(axis=1)
            info = info / (1 + 4 * np.abs(other))
        ok = (mu >= b_now - 0.1) & (info > 0)
        cand = [i for i in np.argsort(-(info * ok + 0.05 * mu)) if ok[i] and i not in used][:2]
        for i in cand:
            used.add(i)
            experiments.append((i, h))

    def item(i, mode, h=None):
        f = pool[i]
        fr, ag = neighbours(i)
        d = {**film_ref(f), "mode": mode, "mu": round(float(mu[i]), 2), "lo": round(float(out["lo80"][i]), 2),
             "hi": round(float(out["hi80"][i]), 2), "conf": str(conf[i]), "fam": round(float(fam[i]), 3),
             "novelty": round(float(novelty[i]), 2), "epi": round(float(epi[i]), 3), "crowd": round(float(crowd[i]), 2),
             "trust": round(float(trust[i]), 2), "evidence": int(evidence[i]),
             "explain": explain(contrib[i], cols), "like": fr, "unlike": ag,
             "on_watchlist": f["id"] in watchlist_ids, "lists": curated_ids.get(f["id"], [])}
        if h:
            d["hypothesis"] = {"id": h["id"], "statement": h["statement"], "effect": h["effect"], "ci": h["ci"]}
        return d

    best_idx = mmr(best_s, Ec, 60, lam=0.92, pool=pool)
    safe_idx = mmr(safe, Ec, 60, lam=0.9, pool=pool)
    disc_idx = mmr(discovery, Ec, 40, lam=0.7, exclude=set(best_idx[:20]), pool=pool)
    wl = np.array([f["id"] in watchlist_ids for f in pool])
    wl_idx = [i for i in np.argsort(-mu) if wl[i]][:80]

    feed = {"best": [item(i, "best") for i in best_idx],
            "safe": [item(i, "safe") for i in safe_idx],
            "discovery": [item(i, "discovery") for i in disc_idx],
            "experiments": [item(i, "experiment", h) for i, h in experiments],
            "your_watchlist": [item(i, "watchlist") for i in wl_idx]}
    # automatic watchlist: blend of modes, diversified
    blend_scores = np.full(n, -9.0)
    for rank, i in enumerate(best_idx[:18]):
        blend_scores[i] = 4 - rank * 0.01
    for rank, i in enumerate(safe_idx[:10]):
        blend_scores[i] = max(blend_scores[i], 3 - rank * 0.01)
    for rank, i in enumerate(disc_idx[:12]):
        blend_scores[i] = max(blend_scores[i], 2 - rank * 0.01)
    for rank, (i, _) in enumerate(experiments[:8]):
        blend_scores[i] = max(blend_scores[i], 1 - rank * 0.01)
    auto = [i for i in np.argsort(-blend_scores) if blend_scores[i] > -9][:40]
    hmap = {i: h for i, h in experiments}
    mode_of = {**{i: "experiment" for i, _ in experiments}, **{i: "discovery" for i in disc_idx},
               **{i: "safe" for i in safe_idx}, **{i: "best" for i in best_idx}}
    feed["auto_watchlist"] = [item(i, mode_of.get(i, "safe"), hmap.get(i)) for i in auto]

    # compact scores for every candidate (search + on-device updates)
    feed["all"] = {"ids": [f["id"] for f in pool], "mu": np.round(mu, 2).tolist(), "lo": np.round(out["lo80"], 2).tolist(),
                   "hi": np.round(out["hi80"], 2).tolist(), "sig": np.round(sig, 3).tolist()}
    feed["pool_films"] = pool
    feed["rank_mu"] = rank_mu
    feed["evidence"] = evidence
    feed["pool_E"] = Ec
    feed["b_now"] = b_now

    # ledger: freeze predictions for everything surfaced + your own watchlist
    surfaced = set(best_idx) | set(safe_idx) | set(disc_idx) | {i for i, _ in experiments} | set(np.where(wl)[0]) | set(auto)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = not LEDGER.exists()
    with LEDGER.open("a", newline="") as fh:
        w = csv.DictWriter(fh, LEDGER_FIELDS)
        if new:
            w.writeheader()
        for i in sorted(surfaced):
            w.writerow({"run_ts": ts, "model_version": model_version, "tmdb_id": pool[i]["id"], "title": pool[i]["title"],
                        "year": pool[i]["year"], "mode": mode_of.get(i, "watchlist"), "mu": round(float(mu[i]), 3),
                        "lo80": round(float(out["lo80"][i]), 3), "hi80": round(float(out["hi80"][i]), 3),
                        "baseline_mean": round(b_now, 3), "baseline_crowd": round(float(crowd[i]), 3)})
    log(f"ledger: {len(surfaced)} predictions frozen")
    return feed


def ledger_outcomes(films_df: pd.DataFrame) -> dict:
    """Match frozen predictions to ratings you gave AFTER the prediction was made (true out-of-sample)."""
    if not LEDGER.exists():
        return {"n": 0, "rows": []}
    L = pd.read_csv(LEDGER)
    L["tmdb_id"] = pd.to_numeric(L["tmdb_id"], errors="coerce")
    L = L.dropna(subset=["tmdb_id"])
    L["tmdb_id"] = L["tmdb_id"].astype(int)
    L["run_ts"] = pd.to_datetime(L["run_ts"], utc=True).dt.tz_localize(None)
    r = films_df.dropna(subset=["tmdb_id", "rating"]).copy()
    r["tmdb_id"] = r["tmdb_id"].astype(int)
    r["when"] = pd.to_datetime(r["last_watch"]).fillna(pd.to_datetime(r["rating_date"]))
    m = L.merge(r[["tmdb_id", "rating", "when", "name"]], on="tmdb_id")
    m = m[m["run_ts"] <= m["when"] + pd.Timedelta(days=1)]
    m = m.sort_values("run_ts").groupby("tmdb_id").tail(1)       # latest prediction before you watched
    rows = []
    for x in m.itertuples():
        rows.append({"id": int(x.tmdb_id), "t": x.title, "y": str(x.year), "mode": x.mode, "pred": x.mu, "lo": x.lo80,
                     "hi": x.hi80, "actual": x.rating, "err": round(x.rating - x.mu, 2),
                     "b_mean": x.baseline_mean, "b_crowd": x.baseline_crowd, "predicted_at": str(x.run_ts.date()),
                     "watched": str(pd.Timestamp(x.when).date()), "version": x.model_version})
    if not rows:
        return {"n": 0, "rows": [], "n_predictions": int(len(L)), "runs": int(L["run_ts"].nunique())}
    a = np.array([[r["actual"], r["pred"], r["b_mean"], r["b_crowd"], r["lo"], r["hi"]] for r in rows])
    return {"n": len(rows), "rows": sorted(rows, key=lambda r: r["watched"], reverse=True),
            "mae_model": float(np.mean(np.abs(a[:, 0] - a[:, 1]))), "mae_mean": float(np.mean(np.abs(a[:, 0] - a[:, 2]))),
            "mae_crowd": float(np.mean(np.abs(a[:, 0] - a[:, 3]))),
            "coverage80": float(np.mean((a[:, 0] >= a[:, 4]) & (a[:, 0] <= a[:, 5]))),
            "n_predictions": int(len(L)), "runs": int(L["run_ts"].nunique())}
