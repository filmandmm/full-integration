"""Validation against held-out historical ratings.

Protocols
  1. Temporal holdout: train on films first watched before the cutoff (80th percentile of viewing
     dates), test on films watched after it. Closest to real use: predicting films you haven't seen yet.
  2. Repeated K-fold cross-validation (5 folds x 2 repeats) for stability.

All feature vocabularies and model hyper-parameters are fitted on the training portion only.
The content embedding is fitted on catalogue metadata without ratings, so it carries no label leakage.
Known residual leakage, disclosed in the report: TMDB vote averages are *current* values and may
include votes cast after you watched the film.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.linear_model import LinearRegression
from sklearn.model_selection import KFold

from .features import FeatureSpace, block_slices, list_tiebreak_offsets, years_since
from .models import Engine, GroupRidge, ShrunkGroupMean, causal_mean, clip, days, knn_predict, recency_weights

HALF_LIFE_CANDIDATES = (None, 1095, 730, 365)
HALF_LIFE_MARGIN = 0.002
FEATURE_OPTS: dict = {}        # extra FeatureSpace options
ENGINE_OPTS: dict = {}         # extra Engine options (set by the pipeline / experiments)
GRAPH: dict | None = None      # set by the pipeline (TMDB rec graph); None disables the graph block
CALIBRATION_HALF_LIFE = 365   # interval calibration leans on recent errors (taste drift widens them)

LENS_ABLATIONS = {
    "Drift (your changing standards)": ["time"],
    "Crowd consensus": ["consensus"],
    "Era": ["era"],
    "Formal filmmaking": ["formal_runtime", "people_dop", "people_editor", "people_composer", "people_sound",
                          "people_production_design", "concept_formal"],
    "Atmosphere": ["concept_atmosphere"],
    "Emotional & thematic": ["concept_thematic", "concept_intensity", "franchise"],
    "Authorship (directors, writers, studios)": ["people_director", "people_writer", "studio"],
    "Performers": ["people_cast"],
    "Crowd keywords (raw)": ["keywords"],
    "Synopsis text": ["text"],
    "Genre": ["genre"],
    "Origin (country, language)": ["origin"],
    "Viewing context": ["context"],
    "Collaborative (TMDB rec graph)": ["graph"],
    "Curated lists by others": ["curated"],
    "Collaborative filtering (MovieLens)": ["cf"],
}


def metrics(y: np.ndarray, p: np.ndarray, like: float = 4.0, k: int = 50) -> dict:
    p = clip(p)
    order = np.argsort(-p)
    topk = order[: min(k, len(p))]
    pred_like = p >= like - 0.25
    return {
        "mae": float(np.mean(np.abs(y - p))),
        "rmse": float(np.sqrt(np.mean((y - p) ** 2))),
        "spearman": float(spearmanr(y, p).statistic) if len(y) > 2 and np.ptp(p) > 1e-9 else float("nan"),
        "within_half_star": float(np.mean(np.abs(y - p) <= 0.5)),
        "precision_at_k": float(np.mean(y[topk] >= like)),
        "k": int(len(topk)),
        "precision_pred_like": float(np.mean(y[pred_like] >= like)) if pred_like.any() else float("nan"),
        "n": int(len(y)),
    }


@dataclass
class Fold:
    films_tr: list
    films_te: list
    y_tr: np.ndarray
    y_te: np.ndarray
    d_tr: np.ndarray
    d_te: np.ndarray
    th_tr: np.ndarray
    th_te: np.ndarray
    E_tr: np.ndarray
    E_te: np.ndarray
    off_tr: np.ndarray | None = None


def run_fold(f: Fold, tune: bool = True, ablate: bool = False, seed: int = 7, half_life=None) -> dict:
    vy_tr = years_since(pd.to_datetime(f.d_tr, unit="D"))
    vy_te = years_since(pd.to_datetime(f.d_te, unit="D"))
    fs = FeatureSpace(**FEATURE_OPTS).fit(f.films_tr, vy_tr, seed=seed)
    fs.fit_graph(f.films_tr, f.y_tr, GRAPH)
    Xtr, cols = fs.transform(f.films_tr, vy_tr, f.th_tr)
    Xte, _ = fs.transform(f.films_te, vy_te, f.th_te)
    ytr_target = f.y_tr + (f.off_tr if f.off_tr is not None else 0)
    preds: dict[str, np.ndarray] = {}

    # B0 / B1
    preds["B0 global mean"] = np.full(len(f.y_te), f.y_tr.mean())
    b1_te = causal_mean(f.d_tr, f.y_tr, f.d_te)
    b1_tr = causal_mean(f.d_tr, f.y_tr, f.d_tr)
    preds["B1 time-aware personal mean"] = b1_te
    # B2 crowd consensus (+ drift)
    va = lambda fl: np.array([[x["vote_avg"] or 6.5, np.log1p(x["vote_count"] or 0)] for x in fl])
    lr = LinearRegression().fit(np.column_stack([va(f.films_tr), b1_tr]), f.y_tr)
    preds["B2 crowd consensus (TMDB avg) + drift"] = lr.predict(np.column_stack([va(f.films_te), b1_te]))
    # B3 director EB
    dirs = lambda fl: [[p[0] for p in x["crew"].get("director", [])] for x in fl]
    eb = ShrunkGroupMean().fit(dirs(f.films_tr), f.y_tr - b1_tr)
    preds["B3 shrunken director mean"] = b1_te + eb.predict(dirs(f.films_te))
    # B4 kNN
    pk, _ = knn_predict(f.E_tr, f.y_tr - b1_tr, f.E_te)
    preds["B4 content kNN"] = b1_te + pk

    # M1 / M2 / E
    wtr = recency_weights(f.d_tr, half_life)
    eng = Engine(cols, seed=seed, **ENGINE_OPTS).fit(Xtr, f.E_tr, ytr_target, tune=tune, w=wtr,
                                      cal_w=recency_weights(f.d_tr, CALIBRATION_HALF_LIFE), order=f.d_tr)
    out = eng.predict(Xte, f.E_te)
    preds["M1 group ridge (interpretable)"] = out["P"][:, 0]
    preds["M2 gradient boosting"] = out["P"][:, 1]
    preds["E ensemble (M1+M2+kNN)"] = out["mu"]

    res = {"metrics": {k: metrics(f.y_te, v) for k, v in preds.items()}, "preds": preds, "engine": eng,
           "out": out, "cols": cols, "fs": fs, "Xte": Xte, "Xtr_mean": np.asarray(Xtr.mean(axis=0)).ravel()}
    cover80 = np.mean((f.y_te >= out["lo80"] - 1e-9) & (f.y_te <= out["hi80"] + 1e-9))
    cover50 = np.mean((f.y_te >= out["lo50"] - 1e-9) & (f.y_te <= out["hi50"] + 1e-9))
    res["intervals"] = {"coverage80": float(cover80), "coverage50": float(cover50),
                        "mean_width80": float(np.mean(out["hi80"] - out["lo80"]))}
    # error by confidence tercile
    sig = out["sigma"]
    terc = eng.conf_cuts
    lab = np.where(sig <= terc[0], "high", np.where(sig <= terc[1], "medium", "low"))
    res["by_confidence"] = {c: {"mae": float(np.mean(np.abs(f.y_te[lab == c] - out["mu"][lab == c]))) if (lab == c).any() else None,
                                "n": int((lab == c).sum())} for c in ("high", "medium", "low")}
    # calibration
    bins = np.arange(0.5, 5.51, 0.5)
    cal = []
    for lo, hi in zip(bins[:-1], bins[1:]):
        m = (out["mu"] >= lo) & (out["mu"] < hi)
        if m.sum() >= 5:
            cal.append({"pred": float(out["mu"][m].mean()), "actual": float(f.y_te[m].mean()), "n": int(m.sum())})
    res["calibration"] = cal

    if ablate:
        bs = block_slices(cols)
        base = metrics(f.y_te, preds["M1 group ridge (interpretable)"])["mae"]
        abl = {}
        for lens, blocks in LENS_ABLATIONS.items():
            keep = np.ones(len(cols), bool)
            only = np.zeros(len(cols), bool)
            only[bs.get("time", [])] = True
            for b in blocks:
                if b in bs:
                    keep[bs[b]] = False
                    only[bs[b]] = True
            if keep.all():
                continue
            r = GroupRidge([c for c, k in zip(cols, keep) if k], eng.ridge.alpha, eng.ridge.scales)
            r.fit(Xtr[:, keep], ytr_target, wtr)
            drop = metrics(f.y_te, r.predict(Xte[:, keep]))["mae"]
            r2 = GroupRidge([c for c, k in zip(cols, only) if k], eng.ridge.alpha, eng.ridge.scales)
            r2.fit(Xtr[:, only], ytr_target, wtr)
            solo = metrics(f.y_te, r2.predict(Xte[:, only]))["mae"]
            abl[lens] = {"mae_without": drop, "delta_without": drop - base, "mae_only": solo}
        res["ablation"] = {"base_mae": base, "lenses": abl}
    return res


def _inner_windows(d: np.ndarray, idx: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Three forward-in-time (train, test) pairs inside ``idx``. One split alone moves by about 0.01 from luck, more than
    the differences being judged, so choices are made on the average of these."""
    qs = np.r_[np.quantile(d[idx], [0.7, 0.8, 0.9]), d[idx].max() + 1]
    pairs = [(idx[d[idx] < a], idx[(d[idx] >= a) & (d[idx] < b)]) for a, b in zip(qs[:-1], qs[1:])]
    return [(a, b) for a, b in pairs if len(a) and len(b)]


def select_half_life(films, y, d, th, E, idx, off=None, seed=7, log=print) -> tuple:
    """Pick the recency half-life with inner temporal splits of the given (training) indices only: fit on the past, score
    on what came next, averaged over three windows. The outer test set is never touched. Recent ratings only count for
    more when that helps by more than noise (HALF_LIFE_MARGIN); otherwise every rating counts the same."""
    idx = np.asarray(idx)
    wins = _inner_windows(d, idx)
    scores = {}
    for hl in HALF_LIFE_CANDIDATES:
        scores[str(hl)] = float(np.mean([run_fold(make_fold(films, y, d, th, E, a, b, off), tune=True, seed=seed, half_life=hl)
                                         ["metrics"]["E ensemble (M1+M2+kNN)"]["mae"] for a, b in wins]))
        log(f"  inner temporal check: half-life {hl} -> MAE {scores[str(hl)]:.4f}")
    best = min(HALF_LIFE_CANDIDATES, key=lambda hl: scores[str(hl)] + (HALF_LIFE_MARGIN if hl else 0))
    return best, scores


def inner_gate(name: str, films, y, d, th, E, idx, opts_on: dict, off=None, seed=7, log=print) -> dict:
    """Decide whether an optional feature source helps, using only inner temporal splits of `idx`
    (three forward windows, averaged). Returns {'use': bool, 'mae_on', 'mae_off'}."""
    global FEATURE_OPTS
    idx = np.asarray(idx)
    wins = _inner_windows(d, idx)
    saved = dict(FEATURE_OPTS)
    res = {}
    for label, opts in (("off", saved), ("on", {**saved, **opts_on})):
        FEATURE_OPTS = opts
        res[label] = float(np.mean([run_fold(make_fold(films, y, d, th, E, a, b, off), tune=True, seed=seed)
                                    ["metrics"]["E ensemble (M1+M2+kNN)"]["mae"] for a, b in wins]))
    FEATURE_OPTS = saved
    use = res["on"] < res["off"] - 0.002
    log(f"  inner check {name}: off {res['off']:.4f} / on {res['on']:.4f} -> {'use' if use else 'skip'}")
    return {"use": bool(use), "mae_on": res["on"], "mae_off": res["off"]}


LIST_CONTEXT: dict = {}        # {"lists": [...], "keys": [...]} so tie-breaks can be recomputed per fold


def make_fold(films, y, d, th, E, tr, te, off=None) -> Fold:
    """`off` (precomputed list tie-breaks) is only used as an on/off switch when LIST_CONTEXT is set:
    the offsets are then recomputed from TRAINING films alone, so test ratings can't leak into them."""
    off_tr = None
    if off is not None:
        if LIST_CONTEXT:
            keys = LIST_CONTEXT["keys"]
            m = list_tiebreak_offsets(LIST_CONTEXT["lists"], {keys[i]: float(y[i]) for i in tr})
            off_tr = np.array([m.get(keys[i], 0.0) for i in tr])
        else:
            off_tr = off[tr]
    return Fold([films[i] for i in tr], [films[i] for i in te], y[tr], y[te], d[tr], d[te], th[tr], th[te],
                E[tr], E[te], off_tr)


def list_concordance(keys_te: list[str], pred: np.ndarray, y: np.ndarray, lists: list[dict]) -> dict:
    """Agreement of predicted order with your own ranked-list order, for test-film pairs in the same list."""
    pos = {k: i for i, k in enumerate(keys_te)}
    agree = total = r_agree = r_total = 0
    for L in lists:
        if not L.get("personal") or len(L["items"]) > 100:
            continue
        its = [(it["position"], pos[it["key"]]) for it in L["items"] if it["key"] in pos]
        for a in range(len(its)):
            for b in range(a + 1, len(its)):
                (pa, ia), (pb, ib) = its[a], its[b]
                better, worse = (ia, ib) if pa < pb else (ib, ia)
                if pred[better] != pred[worse]:
                    total += 1
                    agree += pred[better] > pred[worse]
                if y[better] != y[worse]:
                    r_total += 1
                    r_agree += y[better] > y[worse]
    return {"pairs": total, "model_agreement": agree / total if total else None,
            "your_ratings_agreement": r_agree / r_total if r_total else None}


def validate(films: list[dict], keys: list[str], y: np.ndarray, view_dates: pd.Series, theatrical: np.ndarray,
             E: np.ndarray, lists: list[dict], offsets: np.ndarray | None = None, seed: int = 7,
             log=print) -> dict:
    d = days(view_dates.to_numpy())
    LIST_CONTEXT.update({"lists": lists, "keys": keys})
    report: dict = {"n_rated": int(len(y))}
    # ---- temporal holdout
    cutoff = np.quantile(d, 0.8)
    tr = np.where(d < cutoff)[0]
    te = np.where(d >= cutoff)[0]
    log(f"temporal holdout: train {len(tr)} / test {len(te)}")
    hl, hl_scores = select_half_life(films, y, d, theatrical, E, tr, offsets, seed=seed, log=log)
    t = run_fold(make_fold(films, y, d, theatrical, E, tr, te, offsets), ablate=True, seed=seed, half_life=hl)
    t_flat = run_fold(make_fold(films, y, d, theatrical, E, tr, te, offsets), seed=seed, half_life=None) if hl else t
    report["temporal"] = {
        "cutoff": str(pd.to_datetime(cutoff, unit="D").date()), "n_train": int(len(tr)), "n_test": int(len(te)),
        "train_period": [str(pd.to_datetime(d[tr].min(), unit="D").date()), str(pd.to_datetime(d[tr].max(), unit="D").date())],
        "test_period": [str(pd.to_datetime(d[te].min(), unit="D").date()), str(pd.to_datetime(d[te].max(), unit="D").date())],
        "metrics": t["metrics"], "intervals": t["intervals"], "by_confidence": t["by_confidence"],
        "calibration": t["calibration"], "ablation": t["ablation"],
        "list_concordance": list_concordance([keys[i] for i in te], t["out"]["mu"], y[te], lists),
        "test_mean_actual": float(y[te].mean()), "train_mean": float(y[tr].mean()),
        "ensemble_weights": dict(zip(["M1", "M2", "kNN"], map(float, t["engine"].weights))),
        "ridge_alpha": t["engine"].ridge.alpha,
        "half_life_days": hl, "half_life_inner_scores": hl_scores,
        "recency_ablation": {"with_selected_mae": t["metrics"]["E ensemble (M1+M2+kNN)"]["mae"],
                             "unweighted_mae": t_flat["metrics"]["E ensemble (M1+M2+kNN)"]["mae"],
                             "unweighted_coverage80": t_flat["intervals"]["coverage80"]},
    }
    report["temporal_backtest"] = [
        {"key": keys[i], "actual": float(y[i]), "pred": float(t["out"]["mu"][j]),
         "lo80": float(t["out"]["lo80"][j]), "hi80": float(t["out"]["hi80"][j]),
         "b1": float(t["preds"]["B1 time-aware personal mean"][j]),
         "b2": float(t["preds"]["B2 crowd consensus (TMDB avg) + drift"][j]),
         "date": str(pd.to_datetime(d[i], unit="D").date())}
        for j, i in enumerate(te)]
    # tie-break ablation (does using your ranked lists as training signal help?)
    if offsets is not None and np.any(offsets):
        t0 = run_fold(make_fold(films, y, d, theatrical, E, tr, te, None), seed=seed, half_life=hl)
        report["temporal"]["list_tiebreak_ablation"] = {
            "with_lists_mae": t["metrics"]["E ensemble (M1+M2+kNN)"]["mae"],
            "without_lists_mae": t0["metrics"]["E ensemble (M1+M2+kNN)"]["mae"]}

    # ---- rolling origin: four forward-in-time windows (the most robust estimate; single splits vary ±0.01)
    qs = np.r_[np.quantile(d, [0.6, 0.7, 0.8, 0.9]), d.max() + 1]
    wins = []
    for a, b in zip(qs[:-1], qs[1:]):
        tr_w, te_w = np.where(d < a)[0], np.where((d >= a) & (d < b))[0]
        log(f"rolling window: train {len(tr_w)} / test {len(te_w)}")
        r = run_fold(make_fold(films, y, d, theatrical, E, tr_w, te_w, offsets), seed=seed, half_life=hl)
        top = np.argsort(-r["out"]["mu"])[:20]
        wins.append({"from": str(pd.to_datetime(a, unit="D").date()), "n_train": int(len(tr_w)), "n_test": int(len(te_w)),
                     "mae": {k: v["mae"] for k, v in r["metrics"].items()},
                     "spearman": r["metrics"]["E ensemble (M1+M2+kNN)"]["spearman"],
                     "top20_hit": float(np.mean(y[te_w][top] >= 4.0)),
                     "top20_hit_b1": float(np.mean(y[te_w] >= 4.0)),
                     "coverage80": r["intervals"]["coverage80"]})
    models = list(wins[0]["mae"])
    report["rolling"] = {"windows": wins,
                         "mean_mae": {m: float(np.mean([w["mae"][m] for w in wins])) for m in models},
                         "mean_top20_hit": float(np.mean([w["top20_hit"] for w in wins])),
                         "base_rate_4plus": float(np.mean([w["top20_hit_b1"] for w in wins])),
                         "mean_spearman": float(np.mean([w["spearman"] for w in wins])),
                         "mean_coverage80": float(np.mean([w["coverage80"] for w in wins]))}

    # ---- repeated K-fold
    cv: dict[str, list] = {}
    cov = []
    for rep in range(2):
        for k, (a, b) in enumerate(KFold(5, shuffle=True, random_state=seed + rep).split(y)):
            log(f"cv repeat {rep + 1} fold {k + 1}/5")
            r = run_fold(make_fold(films, y, d, theatrical, E, a, b, offsets), tune=(k == 0), seed=seed, half_life=hl)
            for m, v in r["metrics"].items():
                cv.setdefault(m, []).append(v)
            cov.append(r["intervals"]["coverage80"])
    report["cv"] = {m: {k: [float(np.mean([x[k] for x in v])), float(np.std([x[k] for x in v]))]
                        for k in ("mae", "rmse", "spearman", "precision_at_k")} for m, v in cv.items()}
    report["cv"]["_coverage80"] = [float(np.mean(cov)), float(np.std(cov))]
    report["cv"]["_note"] = ("Random folds mix past and future viewings; B1 uses only earlier ratings "
                             "within the training folds.")
    return report
