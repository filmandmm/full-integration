"""Where the model has lately missed by genre, and the correction for it (2026-12-23 review).

The model learns from every rating since 2018 equally, but your taste moved: lately it underrated action, comedy and
science fiction by about half a star and drama hardly at all, so dramas were ranked ahead of the films you reach for.
Recency weighting fixed some of that but ranked worse overall. This instead fits the model on the older 80% of your
ratings, sees how it missed on the newest 20% in each genre, and shifts every prediction by its genres' average
miss, shrunk towards zero for genres with few films (K). Tested on three forward windows of your own ratings: the share
of top picks you rated 4★+ went from 50.7% to 53.3%, the rank correlation from 0.300 to 0.311, the error from 0.744 to 0.738.
"""
from __future__ import annotations

from collections import defaultdict

import numpy as np

K = 25              # a genre with n recent films keeps n / (n + K) of its average miss
RECENT = 0.2        # the newest share of your ratings the misses are read from
MAX_SHIFT = 0.5     # never moves a film by more than half a star


def offsets(genres: list[list[str]], resid: np.ndarray, k: float = K) -> dict[str, float]:
    """Average miss (actual minus predicted) per genre, shrunk towards 0."""
    by: dict[str, list[float]] = defaultdict(list)
    for gs, r in zip(genres, resid):
        for g in gs or []:
            by[g].append(float(r))
    return {g: round(float(np.sum(v) / (len(v) + k)), 4) for g, v in by.items()}


def shift(genres: list[list[str]], off: dict[str, float] | None) -> np.ndarray:
    """How far to move each film: the average correction of its genres (0 for none known)."""
    out = np.zeros(len(genres))
    if not off:
        return out
    for i, gs in enumerate(genres):
        v = [off[g] for g in gs or [] if g in off]
        if v:
            out[i] = float(np.mean(v))
    return np.clip(out, -MAX_SHIFT, MAX_SHIFT)


def learn(films: list[dict], y: np.ndarray, d: np.ndarray, th: np.ndarray, E: np.ndarray, off=None, seed: int = 7,
          log=print) -> dict[str, float]:
    """Fit on the older ratings, read the genre misses on the newest RECENT share. Empty when there are too few."""
    from . import validate as V
    d = np.asarray(d)
    cut = np.quantile(d, 1 - RECENT)
    tr, te = np.where(d < cut)[0], np.where(d >= cut)[0]
    if len(tr) < 200 or len(te) < 50:
        return {}
    mu = V.run_fold(V.make_fold(films, y, d, th, E, tr, te, off), tune=True, seed=seed)["out"]["mu"]
    o = offsets([films[i].get("genres") or [] for i in te], y[te] - mu)
    top = sorted(o.items(), key=lambda kv: -abs(kv[1]))[:5]
    log("genre correction from your newest ratings: " + ", ".join(f"{g} {v:+.2f}" for g, v in top))
    return o
