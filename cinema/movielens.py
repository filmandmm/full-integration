"""Optional collaborative filtering from MovieLens (GroupLens, University of Minnesota; free for
non-commercial use, not redistributable, so never committed).

How to enable on your own machine:
    1. Download https://files.grouplens.org/datasets/movielens/ml-32m.zip in a browser.
    2. Put the zip (or the extracted ml-32m folder) in data/movielens/.
    3. Run `python -m cinema full`. The pipeline builds item factors once (a few minutes) and keeps
       the collaborative block only if a nested temporal check on *your* ratings says it helps.

Method: ratings are centred by user mean; a truncated SVD of the sparse user x film matrix gives
each film a latent vector ("people who rate X highly also rate Y highly"). A ridge over those vectors
is the classic way of learning your personal taste vector in that space.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import scipy.sparse as sp
from scipy.sparse.linalg import svds

from .config import PATHS

ML_DIR = PATHS.data / "movielens"
FACTORS = PATHS.cache / "ml_item_factors.npz"


def _source() -> Path | None:
    if not ML_DIR.exists():
        return None
    for d in sorted(ML_DIR.glob("ml-*")):
        if d.is_dir() and (d / "ratings.csv").exists() and (d / "links.csv").exists():
            return d
    for z in sorted(ML_DIR.glob("ml-*.zip")):
        with zipfile.ZipFile(z) as f:
            for m in f.infolist():
                if not (ML_DIR / m.filename).resolve().is_relative_to(ML_DIR.resolve()):
                    raise ValueError(f"unsafe path in zip: {m.filename}")
            f.extractall(ML_DIR)
        return _source()
    return None


def available() -> bool:
    return FACTORS.exists() or _source() is not None


def build_factors(k: int = 48, min_item: int = 20, min_user: int = 20, log=print) -> dict[int, np.ndarray]:
    if FACTORS.exists():
        z = np.load(FACTORS)
        return dict(zip(z["tmdb"].tolist(), z["V"]))
    src = _source()
    if src is None:
        return {}
    log(f"MovieLens: reading {src.name} …")
    r = pd.read_csv(src / "ratings.csv", usecols=[0, 1, 2], dtype={"userId": np.int32, "movieId": np.int32,
                                                                   "rating": np.float32})
    links = pd.read_csv(src / "links.csv", usecols=["movieId", "tmdbId"]).dropna()
    ic = r["movieId"].value_counts()
    r = r[r["movieId"].isin(ic[ic >= min_item].index)]
    uc = r["userId"].value_counts()
    r = r[r["userId"].isin(uc[uc >= min_user].index)]
    r["rating"] -= r.groupby("userId")["rating"].transform("mean")
    ui, users = pd.factorize(r["userId"])
    mi, movies = pd.factorize(r["movieId"])
    M = sp.csr_matrix((r["rating"].to_numpy(np.float32), (ui, mi)), shape=(len(users), len(movies)))
    log(f"MovieLens: {M.nnz:,} ratings, {len(users):,} users, {len(movies):,} films; SVD k={k} …")
    U, S, Vt = svds(M.astype(np.float64), k=k)
    V = (Vt.T * np.sqrt(S)).astype(np.float32)
    V /= np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-9)
    m2t = dict(zip(links["movieId"].astype(int), links["tmdbId"].astype(int)))
    keep = [i for i, m in enumerate(movies) if int(m) in m2t]
    tmdb = np.array([m2t[int(movies[i])] for i in keep])
    np.savez_compressed(FACTORS, tmdb=tmdb, V=V[keep])
    log(f"MovieLens: factors for {len(keep):,} films saved")
    return dict(zip(tmdb.tolist(), V[keep]))
