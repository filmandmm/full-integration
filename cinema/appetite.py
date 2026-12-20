"""Your taste as several separate appetites, not one average.

Root cause this fixes: films were ranked by predicted Letterboxd rating. You rate art-house films higher on average
(3.71★, 53% at 4★+) than kinetic genre films (3.08★, 26%), so the predicted-rating top 500 was 85% art-house and a
Gamer or Hardcore Henry could never surface, even though you clearly enjoy that territory.

Here the films you loved (4★+, plus films you said engaged you whatever the stars, like Pressure and Vice) are grouped
by what they are like into appetites (k-means on the theme/style embedding). Every film, seen or not, belongs to its
nearest appetite. A film is then scored against *its own appetite*: predicted rating minus your average rating for
that kind of film. A 3.6★ prediction for a kinetic action film beats your 3.1★ norm there by as much as a 4.2★
art film beats your art-house norm, so both can reach the top. Slates draw from every appetite in turn.
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter

import numpy as np

from . import nextup
from .config import PATHS

K = 8
_L = threading.Lock()
_C: dict = {"sig": None}
JUDGMENT = PATHS.state / "film_judgment.json"


def judgment() -> dict:
    """Your explicit judgments (private file): engaged-despite-stars films, explicit dislikes, rules, plus films your
    own Letterboxd reviews say you enjoyed even though the stars were modest."""
    try:
        j = json.loads(JUDGMENT.read_text(encoding="utf-8"))
    except Exception:
        j = {}
    j["engaged"] = sorted(set(j.get("engaged", [])) | set(review_engaged()))
    return j


_ENJOY = re.compile(r"engaged me|kept me engaged|engaging (?:from|the whole|throughout)|had a blast|so much fun|a blast|"
                    r"entertaining as|enjoyed (?:every|it|this|the hell)|damn good|thoroughly enjoy|really enjoyed|"
                    r"genuinely enjoy|never bored|riveting|gripping", re.I)
_HEDGE = re.compile(r"(would have|wouldn't|didn't|can't|cannot|not|never|dnf)\W+(?:\w+\W+){0,3}$", re.I)


def review_engaged() -> list[int]:
    """Films rated 3.5★ or lower whose review plainly says you enjoyed or were gripped by them (hedged or DNF
    reviews don't count). Ratings aren't enjoyment: these count as wins when learning what you like."""
    if "rev" in _C:
        return _C["rev"]
    out = []
    try:
        import pandas as pd
        r = pd.read_csv(PATHS.raw / "export" / "reviews.csv")
        r["Rating"] = pd.to_numeric(r["Rating"], errors="coerce")
        R = nextup._embeddings()["rated"]
        key = {((x.get("t") or "").lower(), str(x.get("y") or "")[:4]): i for i, x in R.items()}
        for _, x in r[r["Rating"] <= 3.5].iterrows():
            t = str(x["Review"] or "")
            m = _ENJOY.search(t)
            if not m or "dnf" in t.lower() or _HEDGE.search(t[max(0, m.start() - 40):m.start()]):
                continue
            i = key.get((str(x["Name"]).lower(), str(x["Year"])[:4]))
            if i:
                out.append(int(i))
    except Exception:
        pass
    _C["rev"] = out
    return out


def _kmeans(X: np.ndarray, k: int, seed: int = 7, it: int = 40) -> np.ndarray:
    rng = np.random.default_rng(seed)
    C = X[rng.choice(len(X), 1)]
    while len(C) < k:   # k-means++ seeding
        d = np.clip(1 - (X @ C.T).max(1), 0, None) + 1e-9
        C = np.vstack([C, X[rng.choice(len(X), p=d / d.sum())]])
    for _ in range(it):
        a = (X @ C.T).argmax(1)
        C = np.stack([X[a == j].mean(0) if (a == j).any() else C[j] for j in range(k)])
        C /= np.maximum(np.linalg.norm(C, axis=1, keepdims=True), 1e-6)
    return C


def _fresh(emb) -> bool:
    """True when the cache matches this bundle; otherwise forget the per-register means and review wins it derived."""
    if _C.get("sig") == id(emb):
        return True
    for k in ("bn", "rev"):
        _C.pop(k, None)
    return False


def model() -> dict:
    with _L:
        emb = nextup._embeddings()
        if _fresh(emb):
            return _C
        R = emb["rated"]; vec = emb["vec"]
        engaged = {int(i) for i in judgment().get("engaged", [])}
        loved = [i for i, r in R.items() if i in vec and ((r.get("r") or 0) >= 4 or i in engaged)]
        X = np.stack([vec[i] for i in loved])
        C = _kmeans(X, K)
        rid = [i for i in R if i in vec and R[i].get("r") is not None]
        ra = (np.stack([vec[i] for i in rid]) @ C.T).argmax(1)
        ry = np.array([R[i]["r"] for i in rid], float)
        overall = float(ry.mean())
        stats = []
        cat = nextup._cat()
        for j in range(K):
            m = ra == j
            ys = ry[m]
            n = int(m.sum())
            avg = float((ys.sum() + 5 * overall) / (n + 5))   # shrunk toward your overall mean
            members = [rid[t] for t in np.where(m)[0]]
            lov = [i for i in loved if (vec[i] @ C.T).argmax() == j]
            g = Counter(x for i in lov for x in nextup._lit((cat.get(f"m{i}") or {}).get("genres"), []))
            ex = sorted(lov, key=lambda i: -(R[i]["r"] + 0.5 * float(vec[i] @ C[j])))[:4]
            reg = [nextup.register(i) or 0 for i in members]
            stats.append({"j": j, "n": n, "avg": round(avg, 2), "hit": round(float((ys >= 4).mean()) if n else 0, 2),
                          "genres": [x for x, _ in g.most_common(3)], "examples": [R[i]["t"] for i in ex],
                          "pace": round(float(np.median(reg)) if reg else 0, 2)})
        _C.update(sig=id(emb), C=C, stats=stats, overall=overall, loved=loved)
        return _C


def name(j: int) -> str:
    s = model()["stats"][j]
    return " / ".join(s["genres"][:2]) + f" ({', '.join(s['examples'][:2])})"


def _bucket(r) -> int:
    r = r or 0.0
    return 0 if r < 0.4 else 2 if r > 1.3 else 1


def assign(ids) -> dict:
    M = model(); vec = nextup._embeddings()["vec"]
    return {int(i): int((vec[i] @ M["C"].T).argmax()) for i in ids if i in vec}


def relative(ids, E: np.ndarray, mu: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For pool films (embedding rows E, predicted rating mu): their appetite, and predicted rating relative to your
    norm for that appetite."""
    M = model()
    a = (E @ M["C"].T).argmax(1)
    norm = np.array([M["stats"][j]["avg"] for j in a])
    # and against your norm for its pace register: you rate art-house ~0.6★ higher than kinetic genre films on average
    if "bn" not in M:
        R = nextup._embeddings()["rated"]
        rb = [(_bucket(nextup.register(i)), r["r"]) for i, r in R.items() if r.get("r") is not None]
        M["bn"] = {b: float(np.mean([y for k, y in rb if k == b] or [M["overall"]])) for b in (0, 1, 2)}
    bn = np.array([M["bn"][_bucket(nextup.register(int(i)))] for i in ids])
    # weight 0.75 of the norms: chosen on your last 150 diary films (keeps the 4★+ hit rate, top 300 goes 85% -> 47% art-house)
    return a, mu - 0.375 * norm - 0.375 * bn
