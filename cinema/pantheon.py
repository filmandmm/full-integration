"""Your pantheon: the filmmakers who made you love cinema (config/pantheon.txt, one name per line;
a copy in data/state/pantheon.txt takes priority).

Used for CURATION, not as a model feature: the list was written after watching, so feeding it into the
rating model would leak your own judgements into its validation. Instead it drives
  * "From your pantheon": unseen features by these directors,
  * "Kindred spirits": other filmmakers whose body of work is closest to your pantheon's,
  * families (clusters) of your pantheon and the signature traits that unite them.
"""
from __future__ import annotations

import json
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .analysis import film_ref
from .catalog import fetch_details, load_catalog, save_catalog
from .config import PATHS
from .tmdb import TMDB

LIST_FILE = PATHS.state / "pantheon.txt"
RESOLVED = PATHS.state / "pantheon_resolved.json"


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().replace(".", "").replace("-", " ").strip()


DEFAULT_FILE = PATHS.root / "config" / "pantheon.txt"


def names() -> list[str]:
    """Your edited copy (data/state/pantheon.txt) wins; otherwise the list kept in the repository."""
    f = LIST_FILE if LIST_FILE.exists() else DEFAULT_FILE
    if not f.exists():
        return []
    return [l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]


def resolve(log=print, workers: int = 8) -> list[dict]:
    """Match each name to a TMDB person who has directing credits; cache the result."""
    api = TMDB()
    old = {r["name"]: r for r in json.loads(RESOLVED.read_text(encoding="utf-8"))} if RESOLVED.exists() else {}

    def one(name):
        if name in old and old[name].get("person_id"):
            return old[name]
        res = (api.get("/search/person", query=name, include_adult="false") or {}).get("results", [])[:6]
        best = None
        for p in res:
            credits = api.person_movies(p["id"])
            directed = [c for c in credits.get("crew", []) if c.get("job") == "Director"]
            if not directed:
                continue
            score = (2 if _norm(p["name"]) == _norm(name) else 0) + (1 if p.get("known_for_department") == "Directing" else 0) \
                + min(len(directed), 10) / 10 + min(p.get("popularity") or 0, 50) / 100
            if best is None or score > best[0]:
                best = (score, p, directed)
        if not best:
            return {"name": name, "person_id": None}
        _, p, directed = best
        return {"name": name, "person_id": p["id"], "matched": p["name"],
                "films": sorted({c["id"] for c in directed})}

    with ThreadPoolExecutor(workers) as ex:
        out = list(ex.map(one, names()))
    RESOLVED.write_text(json.dumps(out, ensure_ascii=False, indent=0), encoding="utf-8")
    miss = [r["name"] for r in out if not r.get("person_id")]
    log(f"pantheon: {len(out) - len(miss)}/{len(out)} directors matched on TMDB" + (f"; not found: {', '.join(miss)}" if miss else ""))
    return out


def fetch_films(resolved: list[dict], log=print) -> set[str]:
    api = TMDB()
    cat = load_catalog()
    ids = sorted({i for r in resolved for i in r.get("films", [])})
    n = fetch_details(api, [("movie", i) for i in ids], cat, workers=12)
    save_catalog(cat)
    log(f"pantheon: {len(ids)} films directed by your pantheon ({n} newly fetched)")
    return {f"m{i}" for i in ids}


def load() -> list[dict]:
    return json.loads(RESOLVED.read_text(encoding="utf-8")) if RESOLVED.exists() else []


# ----------------------------------------------------------------------------- analysis
NOISE = {"short film", "anthology", "documentary", "based on tv series", "sequel", "remake", "duringcreditsstinger",
         "aftercreditsstinger", "woman director", "based on novel or book", "excited", "admiring", "amused", "drama"}


def _is_feature(f: dict) -> bool:
    """A single-author feature: 60+ minutes, not TV, not an anthology of shorts by many directors."""
    return (f.get("media") == "movie" and (f.get("runtime") or 0) >= 60 and "TV Movie" not in f["genres"]
            and len(f["crew"].get("director", [])) <= 2 and "anthology" not in {k.lower() for k in f["keywords"]})


def analyse(cat: dict, films: list[dict], y: np.ndarray, oof: np.ndarray, fs, ts, pool: list[dict],
            pool_mu: np.ndarray, pool_lo: np.ndarray, pool_hi: np.ndarray, b_now: float, k_families: int = 8,
            seed: int = 7) -> dict:
    from sklearn.cluster import KMeans
    from . import lexicon
    resolved = [r for r in load() if r.get("person_id")]
    if not resolved:
        return {"members": [], "note": "Add names to data/state/pantheon.txt"}
    pid_name = {r["person_id"]: r["name"] for r in resolved}
    P = set(pid_name)

    # every feature in the catalogue, grouped by director
    feats = [f for f in cat.values() if _is_feature(f)]
    by_dir: dict[int, list[dict]] = {}
    names: dict[int, str] = {}
    for f in feats:
        for pid, nm in f["crew"].get("director", []):
            by_dir.setdefault(pid, []).append(f)
            names[pid] = nm
    idx = {f["id"]: i for i, f in enumerate(feats)}
    Ec = fs.embed(feats)
    Tc = ts.embed(feats)
    C = np.hstack([Ec, Tc]) / np.sqrt(2)                 # people-aware content + theme/style

    def dir_vec(pid):
        v = C[[idx[f["id"]] for f in by_dir[pid]]].mean(axis=0)
        return v / max(np.linalg.norm(v), 1e-9)

    rated = {f["id"]: (r, o) for f, r, o in zip(films, y, oof)}
    members = []
    for pid in P:
        fl = by_dir.get(pid, [])
        mine = [(f, rated[f["id"]][0]) for f in fl if f["id"] in rated]
        members.append({"id": pid, "name": pid_name[pid], "n_films": len(fl), "n_rated": len(mine),
                        "avg": round(float(np.mean([r for _, r in mine])), 2) if mine else None,
                        "films": [film_ref(f, r) for f, r in sorted(mine, key=lambda t: -t[1])[:6]]})
    vec_ids = [pid for pid in P if len(by_dir.get(pid, [])) >= 2]
    PV = np.vstack([dir_vec(pid) for pid in vec_ids]) if vec_ids else np.zeros((0, C.shape[1]))

    # signature traits: concepts/keywords/genres over-represented in pantheon films vs all features
    def trait_counts(fl):
        c = Counter()
        for f in fl:
            sc = lexicon.score(f["keywords"], f["genres"])
            c.update({f"{n.replace('_', ' ')}" for (_, n), v in sc.items() if v >= 0.5})
            c.update({k.lower() for k in f["keywords"] if ts.kw_df.get(k.lower(), 0) >= 15 and "," not in k
                      and k.lower() not in NOISE})
            c.update({g.lower() for g in f["genres"] if g.lower() not in NOISE})
        return c
    base_c, base_n = trait_counts(feats), len(feats)

    def distinctive(fl, k=6):
        c, n = trait_counts(fl), max(len(fl), 1)
        rows = []
        for t, m in c.items():
            if m < 3:
                continue
            a, b = (m + .5) / (n + 1), (base_c[t] + .5) / (base_n + 1)
            rows.append((np.log(a / b) * np.sqrt(m), t))
        return [t for _, t in sorted(rows, reverse=True)[:k]]

    pan_films = [f for pid in P for f in by_dir.get(pid, [])]
    signature = distinctive(pan_films, 10)

    # families
    families = []
    k = min(k_families, max(2, len(vec_ids) // 12), len(vec_ids))
    if len(vec_ids) < 2:             # fewer than two directors with 2+ features: nothing to cluster
        k = 0
    km = KMeans(n_clusters=k, n_init=10, random_state=seed).fit(PV) if k else None
    for c_ in range(k):
        mem = [vec_ids[i] for i in np.where(km.labels_ == c_)[0]]
        fl = [f for pid in mem for f in by_dir[pid]]
        mine = [rated[f["id"]][0] for f in fl if f["id"] in rated]
        mem.sort(key=lambda pid: -sum(1 for f in by_dir[pid] if f["id"] in rated))
        families.append({"traits": distinctive(fl, 5), "directors": [pid_name[p_] for p_ in mem],
                         "n": len(mem), "avg": round(float(np.mean(mine)), 2) if mine else None, "n_rated": len(mine)})
    families.sort(key=lambda f: -(f["avg"] or 0))

    # pool-level lookups
    pool_idx = {p["id"]: j for j, p in enumerate(pool) if _is_feature(p)}
    pool_dirs = [{p_[0] for p_ in f["crew"].get("director", [])} if _is_feature(f) else set() for f in pool]

    def reasons_for(j, kin=None):
        out = []
        f = pool[j]
        pdirs = pool_dirs[j] & P
        if pdirs:
            d = next(iter(pdirs))
            m = next((m for m in members if m["id"] == d), None)
            out.append(f"by {pid_name[d]}, from your pantheon" +
                       (f": you've rated {m['n_rated']} of theirs, avg {m['avg']:.1f}★" if m and m["n_rated"] else ""))
        if kin:
            out.append("kin to " + ", ".join(kin["near"][:2]) + (f": {', '.join(kin['shared'][:3])}" if kin["shared"] else ""))
        out.append(f"predicted {pool_mu[j]:.1f}★ (range {pool_lo[j]:.1f}–{pool_hi[j]:.1f})")
        return out

    def item(j, reasons):
        f = pool[j]
        dirs = f["crew"].get("director", [])
        pan_first = sorted(dirs, key=lambda p_: p_[0] not in P)
        return {**film_ref(f), "mu": round(float(pool_mu[j]), 2), "lo": round(float(pool_lo[j]), 2),
                "hi": round(float(pool_hi[j]), 2), "reasons": reasons, "themes": ts.themes(f, 3),
                "dir": [p_[1] for p_ in pan_first][:1], "pantheon": any(p_[0] in P for p_ in dirs)}

    # from your pantheon: best predicted unseen feature per pantheon director
    best_by_dir = {}
    for j, f in enumerate(pool):
        for d in pool_dirs[j] & P:
            if d not in best_by_dir or pool_mu[j] > pool_mu[best_by_dir[d]]:
                best_by_dir[d] = j
    pan_items = sorted(best_by_dir.items(), key=lambda kv: -pool_mu[kv[1]])
    seen_j: set[int] = set()
    from_pantheon = []
    for d, j in pan_items:
        if j in seen_j:
            continue
        seen_j.add(j)
        from_pantheon.append(item(j, reasons_for(j)))
    # all unseen pantheon films per director (for the Directors tab)
    unseen_by_dir = {}
    for j, f in enumerate(pool):
        for d in pool_dirs[j] & P:
            unseen_by_dir.setdefault(d, []).append(j)
    for m in members:
        js = sorted(unseen_by_dir.get(m["id"], []), key=lambda j: -pool_mu[j])[:8]
        m["unseen"] = [{**film_ref(pool[j]), "mu": round(float(pool_mu[j]), 2)} for j in js]

    # kindred spirits: other directors whose work sits closest to your pantheon
    cand_dirs = [pid for pid, fl in by_dir.items() if pid not in P and len(fl) >= 2
                 and any(f["id"] in pool_idx for f in fl)]
    kin = []
    if cand_dirs and len(vec_ids):
        KV = np.vstack([dir_vec(pid) for pid in cand_dirs])
        S = KV @ PV.T
        for r, pid in enumerate(cand_dirs):
            top = np.argsort(-S[r])[:3]
            sim = float(S[r, top].mean())
            js = [pool_idx[f["id"]] for f in by_dir[pid] if f["id"] in pool_idx]
            j = max(js, key=lambda j: pool_mu[j])
            kin.append((0.65 * sim + 0.35 * (pool_mu[j] - b_now) / 1.5, pid, j, [vec_ids[t] for t in top], sim))
        kin.sort(key=lambda t: -t[0])
    kindred, used = [], set()
    for score, pid, j, near, sim in kin:
        if j in used or j in seen_j or pool_mu[j] < b_now + 0.1:
            continue
        used.add(j)
        my_themes = set(distinctive(by_dir[pid], 8))
        near_themes = set(distinctive([f for p_ in near for f in by_dir[p_]], 12))
        info = {"near": [pid_name[p_] for p_ in near], "shared": sorted(my_themes & near_themes)}
        kindred.append({**item(j, reasons_for(j, info)), "kin_of": info["near"], "kin_dir": names[pid],
                        "kin_sim": round(sim, 3)})
        if len(kindred) >= 40:
            break

    # how well the model reads your pantheon (out-of-fold, so honest)
    pan_rated = [(r, o) for f, r, o in zip(films, y, oof) if {p_[0] for p_ in f["crew"].get("director", [])} & P]
    other = [(r, o) for f, r, o in zip(films, y, oof) if not ({p_[0] for p_ in f["crew"].get("director", [])} & P)]
    acc = {"pantheon": {"n": len(pan_rated), "mae": round(float(np.mean([abs(r - o) for r, o in pan_rated])), 3) if pan_rated else None,
                        "avg": round(float(np.mean([r for r, _ in pan_rated])), 2) if pan_rated else None},
           "others": {"n": len(other), "mae": round(float(np.mean([abs(r - o) for r, o in other])), 3) if other else None,
                      "avg": round(float(np.mean([r for r, _ in other])), 2) if other else None}}

    members.sort(key=lambda m: (-(m["n_rated"]), m["name"]))
    return {"members": members, "families": families, "signature": signature, "from_pantheon": from_pantheon[:60],
            "kindred": kindred, "accuracy": acc, "ids": sorted(P),
            "method": "Your pantheon steers curation only; it is never fed into the rating model, because you wrote "
                      "it after watching and that would make the accuracy tests dishonest. Families are clusters of "
                      "your directors' bodies of work (who made them + themes and style). Kindred spirits are "
                      "directors outside the list whose work sits closest to it."}
