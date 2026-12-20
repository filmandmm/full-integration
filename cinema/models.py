"""Prediction models. All local, free, deterministic (fixed seeds).

B0  global mean
B1  time-aware personal mean (causal, exponentially weighted)
B2  crowd consensus: linear calibration of TMDB average rating (+ drift)
B3  shrunken director mean (empirical Bayes)
B4  item-kNN on the content embedding
M1  group-penalised ridge over all interpretable blocks (the primary, explainable model)
M2  gradient-boosted trees on dense features (non-linear check)
E   stacked ensemble of M1, M2, B4 (non-negative weights learned on out-of-fold predictions)

Uncertainty: locally-adaptive split-conformal intervals on out-of-fold residuals, scaled by a
difficulty model (familiarity, crowd-data coverage, model disagreement).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import scipy.sparse as sp
from scipy.optimize import nnls
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import Ridge
from sklearn.model_selection import KFold

from .features import Col, block_slices

RATING_MIN, RATING_MAX = 0.5, 5.0


def clip(y):
    return np.clip(y, RATING_MIN, RATING_MAX)


# ----------------------------------------------------------------------------- baselines
def causal_mean(dates_train: np.ndarray, y_train: np.ndarray, dates_query: np.ndarray,
                half_life_days: float = 240, prior_n: float = 2.0) -> np.ndarray:
    """Exponentially-weighted mean of ratings strictly before each query date."""
    order = np.argsort(dates_train)
    dt, yt = dates_train[order], y_train[order]
    g = yt.mean()
    out = np.empty(len(dates_query))
    lam = np.log(2) / half_life_days
    for i, d in enumerate(dates_query):
        m = dt < d
        if not m.any():
            out[i] = g
            continue
        w = np.exp(-lam * (d - dt[m]).astype(float))
        out[i] = (np.sum(w * yt[m]) + prior_n * g) / (np.sum(w) + prior_n)
    return out


def days(ts) -> np.ndarray:
    return (np.asarray(ts, dtype="datetime64[D]").astype("int64")).astype(float)


@dataclass
class ShrunkGroupMean:
    """Empirical-Bayes (normal-normal) group effect on residuals: effect_g = n_g/(n_g+k) * mean_res_g."""
    k: float = 3.0
    effects: dict = field(default_factory=dict)

    def fit(self, groups: list[list], resid: np.ndarray, tau2: float | None = None) -> "ShrunkGroupMean":
        acc: dict = {}
        for gs, r in zip(groups, resid):
            for g in gs:
                acc.setdefault(g, []).append(r)
        s2 = float(np.var(resid)) or 1.0
        if tau2 is None:   # method-of-moments between-group variance
            means = np.array([np.mean(v) for v in acc.values() if len(v) >= 2])
            ns = np.array([len(v) for v in acc.values() if len(v) >= 2])
            tau2 = max(1e-3, float(np.var(means) - np.mean(s2 / ns))) if len(means) > 3 else 0.05
        self.k = s2 / tau2
        self.effects = {}
        for g, v in acc.items():
            n = len(v)
            shrink = n / (n + self.k)
            post_var = 1 / (n / s2 + 1 / tau2)
            self.effects[g] = (shrink * float(np.mean(v)), float(np.sqrt(post_var)), n, float(np.mean(v)))
        return self

    def predict(self, groups: list[list]) -> np.ndarray:
        return np.array([np.mean([self.effects[g][0] for g in gs if g in self.effects]) if any(
            g in self.effects for g in gs) else 0.0 for gs in groups])


# ----------------------------------------------------------------------------- group ridge
@dataclass
class GroupRidge:
    """Ridge regression with a separate penalty per feature block (implemented by column scaling:
    penalty on block b is alpha / s_b^2). Equivalent to a Gaussian prior with block-specific variance,
    i.e. random-effects-style shrinkage for people/keyword indicators."""
    cols: list[Col]
    alpha: float = 10.0
    scales: dict = field(default_factory=dict)
    model: Ridge | None = None

    def _scale_vec(self) -> np.ndarray:
        s = np.ones(len(self.cols))
        for b, idx in block_slices(self.cols).items():
            s[idx] = self.scales.get(b, 1.0)
        return s

    def fit(self, X, y, w=None) -> "GroupRidge":
        self.sv = self._scale_vec()
        self.model = Ridge(alpha=self.alpha, solver="auto").fit(X @ sp.diags(self.sv), y, sample_weight=w)
        self.coef_ = self.model.coef_ * self.sv
        self.intercept_ = self.model.intercept_
        return self

    def predict(self, X) -> np.ndarray:
        return X @ self.coef_ + self.intercept_

    def contributions(self, X, mean_x: np.ndarray) -> sp.csr_matrix:
        """Per-feature contribution relative to the average rated film: coef * (x - mean)."""
        D = (X.toarray() - mean_x) * self.coef_
        return D

    def tune(self, X, y, folds: int = 5, seed: int = 7, grid=(0.25, 0.5, 1, 2, 4), passes: int = 2,
             alphas=(10, 30, 100, 300), w=None) -> "GroupRidge":
        kf = list(KFold(folds, shuffle=True, random_state=seed).split(X))

        def cv_mae():
            err = 0.0
            for tr, te in kf:
                self.fit(X[tr], y[tr], None if w is None else w[tr])
                ww = 1.0 if w is None else w[te]
                err += (ww * np.abs(clip(self.predict(X[te])) - y[te])).sum()
            return err / (len(y) if w is None else w.sum())

        best_a, best = self.alpha, np.inf
        for a in alphas:
            self.alpha = a
            e = cv_mae()
            if e < best:
                best, best_a = e, a
        self.alpha = best_a
        blocks = list(block_slices(self.cols))
        for _ in range(passes):
            for b in blocks:
                cur = self.scales.get(b, 1.0)
                best_s = cur
                for g in grid:
                    self.scales[b] = cur * g
                    e = cv_mae()
                    if e < best - 1e-5:
                        best, best_s = e, cur * g
                self.scales[b] = best_s
        self.cv_mae_ = best
        return self


# ----------------------------------------------------------------------------- kNN
def knn_predict(E_train: np.ndarray, y_train: np.ndarray, E_query: np.ndarray, k: int = 25,
                exclude_self: bool = False, temp: float = 0.08):
    S = E_query @ E_train.T
    if exclude_self:
        np.fill_diagonal(S, -np.inf)
    idx = np.argpartition(-S, kth=min(k, S.shape[1] - 1), axis=1)[:, :k]
    sims = np.take_along_axis(S, idx, axis=1)
    w = np.exp((sims - sims.max(axis=1, keepdims=True)) / temp)
    pred = (w * y_train[idx]).sum(1) / w.sum(1)
    fam = np.sort(sims, axis=1)[:, ::-1][:, :10].mean(1)   # familiarity: mean sim of 10 nearest
    return pred, fam


# ----------------------------------------------------------------------------- full engine
DENSE_BLOCKS = ("time", "context", "consensus", "era", "formal_runtime", "genre", "text", "origin", "graph", "cf",
                "concept_formal", "concept_atmosphere", "concept_thematic", "concept_intensity")


@dataclass
class Engine:
    cols: list[Col]
    seed: int = 7
    calibrate: bool = False          # isotonic calibration of the stacked prediction on out-of-fold data
    gbm_params: dict = field(default_factory=dict)
    knn_k: int = 25
    forward_cal: bool = True         # calibrate intervals on forward-chained (past -> future) residuals
    ridge: GroupRidge | None = None
    gbm: HistGradientBoostingRegressor | None = None
    weights: np.ndarray | None = None
    conformal: dict = field(default_factory=dict)

    def _dense_idx(self):
        bs = block_slices(self.cols)
        return np.concatenate([bs[b] for b in DENSE_BLOCKS if b in bs])

    def _base_preds(self, X, E, Xtr, Etr, ytr, fit: bool, exclude_self=False, wtr=None):
        if fit:
            self.ridge.fit(Xtr, ytr, wtr)
            gp = dict(max_iter=300, learning_rate=0.04, max_leaf_nodes=15, min_samples_leaf=25, l2_regularization=1.0)
            gp.update(self.gbm_params)
            self.gbm = HistGradientBoostingRegressor(random_state=self.seed, **gp)
            self.gbm.fit(Xtr[:, self.didx].toarray(), ytr, sample_weight=wtr)
        p1 = self.ridge.predict(X)
        p2 = self.gbm.predict(X[:, self.didx].toarray())
        # kNN on residuals of the ridge time trend: rating minus the drift component
        tb = block_slices(self.cols)["time"]
        drift_tr = Xtr[:, tb] @ self.ridge.coef_[tb]
        drift_q = X[:, tb] @ self.ridge.coef_[tb]
        p3, fam = knn_predict(Etr, ytr - drift_tr, E, k=self.knn_k, exclude_self=exclude_self)
        return np.column_stack([p1, p2, p3 + drift_q]), fam

    def fit(self, X, E, y, tune: bool = True, folds: int = 5, w=None, ridge_params: dict | None = None, cal_w=None,
            order=None):
        """order: training rows' viewing order (e.g. dates). With forward_cal, interval calibration uses
        residuals from models trained only on earlier films, which is how predictions are used."""
        """w: optional per-film weights (recency weighting); also used to weight conformal calibration."""
        self.didx = self._dense_idx()
        self.ridge = GroupRidge(self.cols)
        if ridge_params:
            self.ridge.alpha, self.ridge.scales = ridge_params["alpha"], dict(ridge_params["scales"])
        if tune:
            self.ridge.tune(X, y, seed=self.seed, w=w)
        self.w = w
        self.cal_w = cal_w if cal_w is not None else w
        # out-of-fold base predictions -> stacking weights + conformal calibration
        oof = np.zeros((len(y), 3))
        fam = np.zeros(len(y))
        for tr, te in KFold(folds, shuffle=True, random_state=self.seed).split(X):
            P, f = self._base_preds(X[te], E[te], X[tr], E[tr], y[tr], fit=True, wtr=None if w is None else w[tr])
            oof[te], fam[te] = P, f
        sw = np.ones(len(y)) if w is None else np.sqrt(w)
        cw, _ = nnls(np.column_stack([oof - y.mean(), np.ones(len(y))]) * sw[:, None], (y - y.mean()) * sw)
        self.weights = cw[:3] / max(cw[:3].sum(), 1e-9)
        self.oof = oof
        ens = clip(oof @ self.weights)
        self.iso = None
        if self.calibrate:
            self.iso = IsotonicRegression(y_min=RATING_MIN, y_max=RATING_MAX, out_of_bounds="clip").fit(
                ens, y, sample_weight=None if w is None else w)
            ens = self.iso.predict(ens)
        self.oof_ens = ens
        # familiarity reference for the extrapolation guard (distribution of out-of-fold familiarity)
        self.fam_q = (float(np.quantile(fam, 0.05)), float(np.quantile(fam, 0.5)))
        if self.forward_cal and order is not None and len(y) >= 300:
            fy, fens, fP, ffam, fidx = self._forward_residuals(X, E, y, np.asarray(order), w)
            self.cal_w = None if self.cal_w is None else self.cal_w[fidx]
            self._fit_conformal(fy, fens, fP, ffam, X[fidx])
        else:
            self._fit_conformal(y, ens, oof, fam, X)
        # final fit on all data
        self.Xtr, self.Etr, self.ytr = X, E, y
        self._base_preds(X[:1], E[:1], X, E, y, fit=True, wtr=w)
        return self

    def _forward_residuals(self, X, E, y, order, w, chunks: int = 5):
        """Expanding-window predictions: train on chunks < k (by viewing order), predict chunk k."""
        idx = np.argsort(order, kind="stable")
        parts = np.array_split(idx, chunks)
        ys, ens, Ps, fams, used = [], [], [], [], []
        for k in range(1, chunks):
            tr = np.concatenate(parts[:k]); te = parts[k]
            P, f = self._base_preds(X[te], E[te], X[tr], E[tr], y[tr], fit=True, wtr=None if w is None else w[tr])
            raw = clip(P @ self.weights)
            ys.append(y[te]); ens.append(raw); Ps.append(P); fams.append(f); used.append(te)
        return (np.concatenate(ys), np.concatenate(ens), np.vstack(Ps), np.concatenate(fams), np.concatenate(used))

    def _difficulty_feats(self, P, fam, X):
        cov = X[:, [j for j, c in enumerate(self.cols) if c.name == "kw_coverage"]].toarray().ravel()
        lv = X[:, [j for j, c in enumerate(self.cols) if c.name == "log_votes"]].toarray().ravel()
        spread = P.std(axis=1)
        return np.column_stack([np.ones(len(fam)), 1 - fam, spread, -cov, -lv])

    def _fit_conformal(self, y, ens, P, fam, X):
        res = np.abs(y - ens)
        D = self._difficulty_feats(P, fam, X)
        w = np.ones(len(y)) if self.cal_w is None else self.cal_w
        sw = np.sqrt(w)
        beta, *_ = np.linalg.lstsq(D * sw[:, None], res * sw, rcond=None)
        sig = np.maximum(D @ beta, 0.25 * res.mean())
        score = res / sig
        self.conf_cuts = (float(np.quantile(sig, 1 / 3)), float(np.quantile(sig, 2 / 3)))
        self.conformal = {"beta": beta, "floor": 0.25 * res.mean(),
                          "q80": wquantile(score, w, 0.8), "q50": wquantile(score, w, 0.5),
                          "q95": wquantile(score, w, 0.95)}

    def predict(self, X, E, exclude_self=False):
        P, fam = self._base_preds(X, E, self.Xtr, self.Etr, self.ytr, fit=False, exclude_self=exclude_self)
        raw = P @ self.weights
        if getattr(self, "iso", None) is not None:
            raw = self.iso.predict(clip(raw))
        # Extrapolation guard: far from anything you've rated, shrink toward your current baseline
        # (drift term + intercept). Full trust at/above median familiarity, 40% at the 5th percentile or below.
        tb = block_slices(self.cols)["time"]
        base = X[:, tb] @ self.ridge.coef_[tb] + self.ridge.intercept_
        lo_f, mid_f = self.fam_q
        g = np.clip((fam - lo_f) / max(mid_f - lo_f, 1e-6), 0, 1)
        trust = 0.4 + 0.6 * g
        mu = clip(base + (raw - base) * trust)
        c = self.conformal
        sig = np.maximum(self._difficulty_feats(P, fam, X) @ c["beta"], c["floor"])
        out = {"mu": mu, "sigma": sig, "fam": fam, "P": P, "trust": trust,
               "lo80": clip(mu - c["q80"] * sig), "hi80": clip(mu + c["q80"] * sig),
               "lo50": clip(mu - c["q50"] * sig), "hi50": clip(mu + c["q50"] * sig)}
        return out


def wquantile(x: np.ndarray, w: np.ndarray, q: float) -> float:
    """Weighted quantile (recency-weighted conformal calibration)."""
    o = np.argsort(x)
    cw = np.cumsum(w[o]) / w.sum()
    return float(x[o][np.searchsorted(cw, q)])


def recency_weights(days_arr: np.ndarray, half_life_days: float | None) -> np.ndarray | None:
    if not half_life_days:
        return None
    return 0.5 ** ((days_arr.max() - days_arr) / half_life_days)


def bootstrap_ridge(X, y, ridge: GroupRidge, B: int = 200, seed: int = 7, w=None) -> np.ndarray:
    """Coefficient bootstrap (rows resampled) with the tuned penalties fixed. Returns B x p."""
    rng = np.random.default_rng(seed)
    n = len(y)
    out = np.zeros((B, X.shape[1]))
    for b in range(B):
        idx = rng.integers(0, n, n)
        r = GroupRidge(ridge.cols, ridge.alpha, dict(ridge.scales)).fit(X[idx], y[idx], None if w is None else w[idx])
        out[b] = r.coef_
    return out
