"""End-to-end training run: dataset -> features -> validation -> final model -> analysis -> recs -> bundle."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression

from . import analysis as A
from . import imdb
from . import lexicon
from .catalog import cat_key, load_catalog
from .config import PATHS, SETTINGS
from .io_utils import write_json_atomic
from .dataset import build, dismissed_ids
from .features import FeatureSpace, block_slices, list_tiebreak_offsets, years_since
from .ingest import personal_ranked_lists
from .models import Engine, bootstrap_ridge, causal_mean, days, recency_weights
from .validate import select_half_life
from .plugins import registry
from .recommend import eligible, ledger_outcomes, recommend
from .validate import validate


def clean(o):
    """JSON-safe: numpy scalars -> python, NaN/inf -> None (browsers reject NaN in JSON)."""
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, (np.floating, float)):
        f = float(o)
        return f if np.isfinite(f) else None
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def q8(E: np.ndarray) -> str:
    return base64.b64encode(np.clip(np.round(E * 127), -127, 127).astype(np.int8).tobytes()).decode()


def register_slices(mu: np.ndarray, regs: np.ndarray, per: int = 3000) -> list[np.ndarray]:
    """Pool indexes split by pace register (slow/art-house, middle-ground, kinetic genre), each best-first."""
    return [np.where(m)[0][np.argsort(-mu[m], kind="stable")[:per]]
            for m in (regs < 0.4, (regs >= 0.4) & (regs <= 1.3), regs > 1.3)]


def round_robin(slices: list) -> list[int]:
    """One from each slice in turn, so no register's higher average rating crowds the others out of a cut-off."""
    out: list[int] = []
    for k in range(max((len(s) for s in slices), default=0)):
        out += [int(s[k]) for s in slices if k < len(s)]
    return out


def append_version(hist, row: dict) -> None:
    """Add one row to model_versions.csv; an older file without the newer columns is rewritten with them."""
    new = pd.DataFrame([row])
    if hist.exists():
        try:
            old = pd.read_csv(hist)
            if list(old.columns) != list(new.columns):
                pd.concat([old, new], ignore_index=True).reindex(columns=list(dict.fromkeys([*old.columns, *new.columns]))) \
                    .to_csv(hist, index=False)
                return
        except (OSError, ValueError, pd.errors.ParserError):
            pass
    new.to_csv(hist, mode="a", header=not hist.exists(), index=False)


def fit_kernel(E: np.ndarray, resid: np.ndarray, seed: int = 7) -> dict:
    """Empirical GP kernel for on-device updates: cov(r_i, r_j) ≈ s2 * exp((sim_ij - 1)/ell)."""
    rng = np.random.default_rng(seed)
    n = len(resid)
    var = float(np.var(resid)) if n else 0.0
    flat = {"ell": 0.2, "s2": 1e-4, "noise": round(max(var, 0.05), 4), "bins": []}
    if n < 2:
        return flat
    i = rng.integers(0, n, 200000)
    j = rng.integers(0, n, 200000)
    m = i != j
    i, j = i[m], j[m]
    sim = np.einsum("ij,ij->i", E[i], E[j])
    prod = resid[i] * resid[j]
    bins = np.linspace(-0.2, 1.0, 25)
    b = np.digitize(sim, bins)
    xs, cs, ws = [], [], []
    for k in np.unique(b):
        mk = b == k
        if mk.sum() >= 30:
            xs.append(sim[mk].mean()); cs.append(prod[mk].mean()); ws.append(mk.sum())
    xs, cs, ws = map(np.array, (xs, cs, ws))
    if not len(xs):                  # no similarity bin had 30 pairs (a tiny history): nothing to fit
        return flat
    best = None
    for ell in (0.05, 0.1, 0.15, 0.2, 0.3, 0.5):
        f = np.exp((xs - 1) / ell)
        s2 = max(1e-4, float(np.sum(ws * f * cs) / np.sum(ws * f * f)))
        err = float(np.sum(ws * (cs - s2 * f) ** 2))
        if best is None or err < best[0]:
            best = (err, ell, s2)
    _, ell, s2 = best
    s2 = min(s2, 0.6 * var)
    return {"ell": ell, "s2": round(s2, 4), "noise": round(max(var - s2, 0.05), 4),
            "bins": [{"sim": round(float(x), 3), "cov": round(float(c), 4)} for x, c in zip(xs, cs)]}


def film_detail(f: dict) -> dict:
    sc = lexicon.score(f["keywords"], f["genres"])
    concepts = sorted(((k, v) for k, v in sc.items() if v > 0.3), key=lambda kv: -kv[1])[:8]
    crew = {r: [p[1] for p in f["crew"].get(r, [])][:3] for r in ("director", "writer", "dop", "editor", "composer")}
    return {"id": f["id"], "t": f["title"], "ot": f.get("original_title"), "y": f.get("year"), "p": f.get("poster"),
            "b": f.get("backdrop"), "rt": f.get("runtime"), "g": f["genres"], "c": f["countries"][:3], "l": f.get("lang"),
            "ov": (f.get("overview") or "")[:600], "kw": f["keywords"][:14], "crew": crew,
            "cast": [p[1] for p in f["cast"][:5]], "va": f.get("vote_avg"), "vc": f.get("vote_count"),
            "concepts": [{"lens": k[0], "c": k[1].replace("_", " "), "v": round(v, 2),
                          "ev": lexicon.evidence(f["keywords"], *k)[:4]} for k, v in concepts]}


def set_list_members(lists: list[dict]) -> None:
    """Membership of films in curated lists made by others (not your own rankings)."""
    from . import features as F
    from .catalog import load_matches
    mt = load_matches()
    key2id = dict(zip(mt["key"], mt["tmdb_id"]))
    F.LIST_MEMBERS.clear()
    if not SETTINGS.use_curated_lists:
        return
    for L in lists:
        # only lists that are clearly someone else's curation (mostly unwatched by you); lists you built
        # from your own viewing would leak your judgement back into the features
        if L.get("personal") or L.get("watched_share", 1) >= 0.3:
            continue
        for it in L["items"]:
            tid = key2id.get(it["key"])
            if pd.notna(tid):
                F.LIST_MEMBERS.setdefault(int(tid), []).append(L["title"])


def prepare(log=print) -> dict:
    """Everything a validation experiment needs, without training anything."""
    films_df, ex = build()
    cat = load_catalog()
    imdb.augment(cat)
    lists = personal_ranked_lists(ex, set(films_df["key"]))
    films_df["ck"] = [cat_key(m, int(i)) if pd.notna(i) and isinstance(m, str) else None
                      for m, i in zip(films_df["media_type"], films_df["tmdb_id"])]
    conf_ok = films_df["match_conf"].fillna(0) >= SETTINGS.min_match_confidence
    rated = films_df[films_df["rating"].notna() & (films_df["media_type"] == "movie") & conf_ok &
                     films_df["ck"].isin(cat.keys())].copy().sort_values("view_date").reset_index(drop=True)
    films = [cat[k] for k in rated["ck"]]
    y = rated["rating"].to_numpy(float)
    keys = rated["key"].tolist()
    off_map = list_tiebreak_offsets(lists, dict(zip(keys, y)))
    set_list_members(lists)
    fs = FeatureSpace()
    fs.fit_embedding([v for v in cat.values() if v["media"] == "movie"], seed=SETTINGS.seed)
    return {"films": films, "keys": keys, "y": y, "dates": rated["view_date"], "rated": rated,
            "th": rated["theatrical"].fillna(False).to_numpy(bool), "E": fs.embed(films), "lists": lists,
            "offsets": np.array([off_map.get(k, 0.0) for k in keys]), "cat": cat}


def run(validate_model: bool = True, log=print) -> dict:
    t0 = time.time()
    films_df, ex = build()
    cat = load_catalog()
    log(f"IMDb ratings matched: {imdb.augment(cat)}")
    watched_keys = set(films_df["key"])
    lists = personal_ranked_lists(ex, watched_keys)
    set_list_members(lists)

    # ---------------- training set: rated feature films with catalogue metadata
    films_df["ck"] = [cat_key(m, int(i)) if pd.notna(i) and isinstance(m, str) else None
                      for m, i in zip(films_df["media_type"], films_df["tmdb_id"])]
    conf_ok = films_df["match_conf"].fillna(0) >= SETTINGS.min_match_confidence
    rated = films_df[films_df["rating"].notna() & (films_df["media_type"] == "movie") & conf_ok &
                     films_df["ck"].isin(cat.keys())].copy().sort_values("view_date").reset_index(drop=True)
    review = films_df[(films_df["match_conf"].fillna(0) < SETTINGS.min_match_confidence)][
        ["name", "year", "rating", "tmdb_id", "media_type", "match_conf"]]
    films = [cat[k] for k in rated["ck"]]
    y = rated["rating"].to_numpy(float)
    th = rated["theatrical"].fillna(False).to_numpy(bool)
    keys = rated["key"].tolist()
    log(f"training films: {len(y)} (of {films_df['rating'].notna().sum()} rated; excluded TV/unmatched)")
    rb = dict(zip(rated["key"], y))
    off_map = list_tiebreak_offsets(lists, rb)
    offsets = np.array([off_map.get(k, 0.0) for k in keys])

    # content embedding fitted on all catalogue metadata (no ratings)
    cand_keys = set(json.loads((PATHS.state / "candidates.json").read_text(encoding="utf-8"))) if (PATHS.state / "candidates.json").exists() else set()
    all_movies = [v for v in cat.values() if v["media"] == "movie"]
    fs = FeatureSpace()
    fs.fit_embedding(all_movies, seed=SETTINGS.seed)
    E = fs.embed(films)

    from . import graph as graph_mod, validate as validate_mod
    graph = graph_mod.load_graph() if SETTINGS.use_graph else None
    validate_mod.GRAPH = graph
    # optional MovieLens collaborative filtering (only where the data exists; gated by a nested check)
    from . import movielens
    cf_decision = None
    validate_mod.FEATURE_OPTS = {}
    if SETTINGS.use_movielens and movielens.available():
        factors = movielens.build_factors(log=log)
        if factors:
            prev = PATHS.state / "cf_decision.json"
            if validate_model or not prev.exists():
                d_tmp = days(rated["view_date"].to_numpy())
                cut = np.quantile(d_tmp, 0.8)
                cf_decision = validate_mod.inner_gate("MovieLens", films, y, d_tmp, th, E, np.where(d_tmp < cut)[0],
                                                      {"cf_factors": factors}, offsets, seed=SETTINGS.seed, log=log)
                prev.write_text(json.dumps(cf_decision), encoding="utf-8")
            else:
                cf_decision = json.loads(prev.read_text(encoding="utf-8"))
            if cf_decision["use"]:
                validate_mod.FEATURE_OPTS = {"cf_factors": factors}
                fs.cf_factors = factors
    report = None
    if validate_model:
        report = validate(films, keys, y, rated["view_date"], th, E, lists, offsets, seed=SETTINGS.seed, log=log)
        use_lists = True
        tb = report["temporal"].get("list_tiebreak_ablation")
        if tb and tb["with_lists_mae"] > tb["without_lists_mae"]:
            use_lists = False
        report["uses_list_tiebreaks"] = use_lists
    else:
        use_lists = True
        prev = PATHS.out / "validation.json"
        if prev.exists() and prev.read_text(encoding="utf-8").strip() not in ("", "{}"):
            report = json.loads(prev.read_text(encoding="utf-8"))     # keep the last full validation (marked as such)
            report["stale"] = True
            use_lists = report.get("uses_list_tiebreaks", True)
    target = y + (offsets if use_lists else 0)

    # ---------------- final model on all ratings
    vy = years_since(rated["view_date"])
    fs.fit(films, vy, seed=SETTINGS.seed)
    fs.fit_graph(films, y, graph)
    X, cols = fs.transform(films, vy, th)
    log(f"design matrix: {X.shape[0]} x {X.shape[1]}")
    d_all = days(rated["view_date"].to_numpy())
    if report:
        hl = report["temporal"]["half_life_days"]
    else:
        hl, _ = select_half_life(films, y, d_all, th, E, np.arange(len(y)), offsets if use_lists else None,
                                 seed=SETTINGS.seed, log=log)
    w = recency_weights(d_all, hl)
    from .validate import CALIBRATION_HALF_LIFE
    eng = Engine(cols, seed=SETTINGS.seed).fit(X, E, target, tune=True, w=w,
                                               cal_w=recency_weights(d_all, CALIBRATION_HALF_LIFE), order=d_all)
    log(f"final model: half-life {hl}, alpha {eng.ridge.alpha}")
    from . import genrebias
    try:
        genre_off = genrebias.learn(films, y, d_all, th, E, offsets if use_lists else None, seed=SETTINGS.seed, log=log)
    except Exception as e:                     # a correction, not the model: recommendations go ahead without it
        log(f"genre correction skipped: {e}")
        genre_off = {}
    log("bootstrapping coefficients …")
    boot = bootstrap_ridge(X, target, eng.ridge, B=200, seed=SETTINGS.seed, w=w)
    oof = eng.oof_ens
    version = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M") + "-" + hashlib.sha1(
        f"{len(y)}{y.sum()}{X.shape}{lexicon.LEXICON_VERSION}".encode()).hexdigest()[:6]

    # ---------------- analysis
    d = days(rated["view_date"].to_numpy())
    base = causal_mean(d, y, d)
    tb_idx = block_slices(cols)["time"]
    time_contrib = X[:, tb_idx] @ eng.ridge.coef_[tb_idx] + eng.ridge.intercept_
    crowd_X = np.array([[f["vote_avg"] or 6.5, np.log1p(f["vote_count"] or 0)] for f in films])
    crowd_model = LinearRegression().fit(np.column_stack([crowd_X, base]), y)
    crowd_pred = crowd_model.predict(np.column_stack([crowd_X, base]))
    effects = A.lens_effects(cols, eng.ridge.coef_, boot, X, y, films, fs)
    mean_x = np.asarray(X.mean(axis=0)).ravel()
    contrib = (X.toarray() - mean_x) * eng.ridge.coef_
    people = {role: A.people_table(films, y, base, role, cols=cols, coef=eng.ridge.coef_, boot=boot)
              for role in ("director", "dop", "composer", "writer", "editor", "cast")}
    drift = A.drift_analysis(rated["view_date"], y, time_contrib, rated)
    neg = A.negative_analysis(cols, X, y, films, oof, E, contrib, crowd_pred)
    amb = A.ambition_analysis(films, y, base, fs)
    rev = A.review_analysis(rated)
    hyps = A.hypotheses(effects, amb)
    lens = A.lens_summary(effects, report["temporal"]["ablation"] if report else None)
    fp = A.fingerprint(effects, people["director"], drift, amb, neg["crowd"], rev, y)

    # ---------------- recommendations
    watched_ids = set(films_df.dropna(subset=["tmdb_id"])["tmdb_id"].astype(int))
    dismissed = dismissed_ids()
    today = date.today().isoformat()
    wl_keys = set(ex.watchlist.get("key", []))
    from .catalog import load_matches
    mt = load_matches()
    wl_ids = set(mt[mt["key"].isin(wl_keys) & (mt["media_type"] == "movie")]["tmdb_id"].dropna().astype(int))
    curated_ids: dict[int, list[str]] = {}
    key2id = dict(zip(mt["key"], mt["tmdb_id"]))
    for L in lists:
        if not L["personal"]:
            for it in L["items"]:
                tid = key2id.get(it["key"])
                if pd.notna(tid):
                    curated_ids.setdefault(int(tid), []).append(L["title"])
    pool_keys = cand_keys | {cat_key("movie", i) for i in wl_ids} | {cat_key("movie", i) for i in curated_ids}
    # every well-known film the catalogue already holds is a candidate too (Doom, Timecop and the like were sitting there unused)
    pool_keys |= {k for k, v in cat.items() if v.get("media") == "movie" and int(v.get("vote_count") or 0) >= 800}
    try:                                   # every film in your discovery guide is a candidate
        from . import guide
        pool_keys |= {cat_key("movie", i) for i in list(guide.load()["recs"]) if cat_key("movie", i) in cat}
    except Exception:
        pass
    from .poolrules import Rules
    rules = Rules(cat, watched_ids)
    pool, excluded = [], {}
    for k in sorted(pool_keys):
        f = cat.get(k)
        if not f or not eligible(f, watched_ids, dismissed, today):
            continue
        why = rules.reason_excluded(f, on_watchlist=f["id"] in wl_ids)
        if why:
            excluded[why] = excluded.get(why, 0) + 1
        else:
            pool.append(f)
    log(f"pool: {len(pool)} films; excluded {excluded}")
    b_now = float(causal_mean(d, y, np.array([days(np.array([np.datetime64(today)]))[0]]))[0])
    feed = recommend(eng, fs, cols, X, E, y, films, pool, b_now, crowd_model, boot, hyps, wl_ids, curated_ids, version, log,
                     genre_offsets=genre_off)
    outcomes = ledger_outcomes(films_df)
    from . import shown as shown_mod
    try:                                   # how each list you actually use has done, from what you rated afterwards
        lists_an = shown_mod.outcomes(films_df)
        shown_mod.save(lists_an)
        log(f"picks the app showed and you rated: {(lists_an.get('all') or {}).get('rated', 0)}")
    except Exception as e:
        log(f"list scores skipped: {e}")
        lists_an = {"lists": []}

    # recent watches: forecasts made from what you'd seen before each film, explanations, what's next
    from . import recent as recent_mod
    from .recommend import LEDGER
    ledger_df = None
    if LEDGER.exists():
        ledger_df = pd.read_csv(LEDGER)
        ledger_df["tmdb_id"] = pd.to_numeric(ledger_df["tmdb_id"], errors="coerce")
    ts = recent_mod.ThemeSpace(films + feed["pool_films"], seed=SETTINGS.seed)
    from . import pantheon as pantheon_mod
    try:
        pantheon_an = pantheon_mod.analyse(cat, films, y, oof, fs, ts, feed["pool_films"], np.array(feed["all"]["mu"]),
                                           np.array(feed["all"]["lo"]), np.array(feed["all"]["hi"]), b_now, seed=SETTINGS.seed)
    except Exception as e:
        import traceback
        log(f"pantheon analysis skipped: {e}\n{traceback.format_exc()[-1500:]}")
        pantheon_an = {"members": [], "note": str(e)}
    pan_ids = set(pantheon_an.get("ids", []))
    kin_label = {}
    for k_ in pantheon_an.get("kindred", []):
        kin_label[k_["id"]] = "kin to " + ", ".join(k_["kin_of"][:2])
    for row in people["director"]:
        row["pantheon"] = row["id"] in pan_ids
    try:
        recent_an = recent_mod.analyse(rated, films, y, th, E, eng, cols, X, feed["pool_films"], feed["pool_E"],
                                       np.array(feed["all"]["mu"]), np.array(feed["all"]["lo"]),
                                       np.array(feed["all"]["hi"]), b_now, fs, ledger_df, seed=SETTINGS.seed, log=log,
                                       pool_rank_mu=feed["rank_mu"], pool_evidence=feed["evidence"],
                                       calibration=report.get("temporal_backtest") if report else None, ts=ts,
                                       pantheon_ids=pan_ids, kin_label=kin_label)
    except Exception as e:   # never let the extra view break a retrain
        import traceback
        log(f"recent analysis skipped: {e}\n{traceback.format_exc()[-1500:]}")
        recent_an = {"films": [], "note": f"Recent analysis failed: {e}"}
    from . import classics as classics_mod, profile as profile_mod
    pmu = np.array(feed["all"]["mu"])
    try:
        classics_an = classics_mod.build(films, y, ts, feed["pool_films"], pmu, np.array(feed["all"]["lo"]),
                                         np.array(feed["all"]["hi"]), feed["rank_mu"], feed["evidence"], b_now, effects)
    except Exception as e:
        log(f"classics skipped: {e}")
        classics_an = {"items": [], "note": str(e)}
    profile_an = profile_mod.build(films, y, rated, ex.favorites, effects, people, feed["pool_films"], pmu, b_now)
    traits_an = profile_mod.traits(films, y, effects, feed["pool_films"], pmu)

    # director -> best unseen films
    pid_best: dict[int, list] = {}
    mu_all = np.array(feed["all"]["mu"])
    for i in np.argsort(-mu_all):
        f = feed["pool_films"][i]
        for pid, _ in f["crew"].get("director", []):
            lst = pid_best.setdefault(pid, [])
            if len(lst) < 4:
                lst.append({**A.film_ref(f), "mu": float(mu_all[i]), "lo": feed["all"]["lo"][i], "hi": feed["all"]["hi"][i]})
    for row in people["director"]:
        row["unseen"] = pid_best.get(row["id"], [])
    from . import favorites as favorites_mod
    try:
        favorites_an = favorites_mod.build(films, y, rated, base, oof, people, ex.lists, pan_ids)
    except Exception as e:  # never block a retrain on the favorites view
        log(f"favorites analysis skipped: {e}")
        favorites_an = {"roles": {}, "halls": [], "note": str(e)}
    # keep the app bundle light: strongest/most-evidenced people, capped film lists
    for role, rows in people.items():
        mn = 4 if role == "cast" else 2
        rows = [r for r in rows if r["n"] >= mn]
        if len(rows) > 300:
            rows = sorted(rows, key=lambda r: -abs(r["effect"]))[:300]
            rows.sort(key=lambda r: -r["effect"])
        for r in rows:
            r["films"] = r["films"][:12]
        people[role] = rows

    # ---------------- device-learning payload (GP residual updates)
    kern = fit_kernel(E, y - oof)
    # The phone/server pool is the best ~1,200 of each kind of film (art-house, middle-ground, kinetic genre), not the
    # overall top 3,500 by predicted rating, which was 85% art-house because you rate art films higher on average.
    from .nextup import register as _reg
    regs = np.array([_reg(f["id"]) or 0.0 for f in feed["pool_films"]])
    slices = register_slices(np.asarray(mu_all), regs)
    order = np.concatenate(slices)
    order = order[np.argsort(-mu_all[order])]
    # plus well-known films the ranking would otherwise drop: every film with 1,500+ votes and every kinetic genre film with
    # 800+ (Doom, Timecop, Universal Soldier sat below the cut), so popular genre cinema is always in reach
    _vc = np.array([int(f.get("vote_count") or 0) for f in feed["pool_films"]])
    known = set(np.where((_vc >= 1500) | ((regs > 1.3) & (_vc >= 800)))[0].tolist())
    pool_sel = sorted(set(order.tolist()) | known | {i for i, f in enumerate(feed["pool_films"]) if f["id"] in wl_ids})
    device = {"kernel": kern, "dims": int(E.shape[1]),
              "rated": {"ids": [f["id"] for f in films], "E": q8(E), "res": np.round(y - oof, 3).tolist()},
              "pool": {"ids": [feed["pool_films"][i]["id"] for i in pool_sel], "E": q8(feed["pool_E"][pool_sel]),
                       "mu": [feed["all"]["mu"][i] for i in pool_sel], "sig": [feed["all"]["sig"][i] for i in pool_sel],
                       "lo": [feed["all"]["lo"][i] for i in pool_sel], "hi": [feed["all"]["hi"][i] for i in pool_sel],
                       "t": [feed["pool_films"][i]["title"] for i in pool_sel],
                       "y": [feed["pool_films"][i]["year"] for i in pool_sel],
                       "p": [feed["pool_films"][i].get("poster") for i in pool_sel]}}

    # ---------------- Plex autopilot payload: the ranked unseen pool with what variety needs
    try:
        auto_pool = []
        for i in round_robin(slices)[:1500]:      # balanced across the three registers, best-first within each
            f = feed["pool_films"][i]
            auto_pool.append({"id": f["id"], "t": f["title"], "ot": f.get("original_title"), "y": f.get("year"),
                              "p": f.get("poster"), "g": f["genres"][:4], "c": f["countries"][:3], "l": f.get("lang"),
                              "rt": f.get("runtime"), "dir": [p[1] for p in f["crew"].get("director", [])][:2],
                              "vc": f.get("vote_count"), "mu": round(float(feed["all"]["mu"][i]), 3),
                              "lo": round(float(feed["all"]["lo"][i]), 3), "hi": round(float(feed["all"]["hi"][i]), 3),
                              "wl": f["id"] in wl_ids})
        write_json_atomic(PATHS.out / "autopilot_pool.json", clean(auto_pool), ensure_ascii=False)
    except Exception as e:   # never block a retrain on it
        log(f"autopilot pool skipped: {e}")

    # ---------------- the whole ranked pool, for server-side features (Genres, Discover)
    try:
        np.savez_compressed(PATHS.out / "pool_all.npz", ids=np.array([f["id"] for f in feed["pool_films"]]),
                            E=np.asarray(feed["pool_E"], dtype=np.float16), mu=np.asarray(feed["all"]["mu"], dtype=np.float32),
                            lo=np.asarray(feed["all"]["lo"], dtype=np.float32), hi=np.asarray(feed["all"]["hi"], dtype=np.float32))
        rE = np.asarray(E, dtype=np.float16)
        np.savez_compressed(PATHS.out / "rated_all.npz", ids=np.array([f["id"] for f in films]), E=rE, y=np.asarray(y, dtype=np.float32),
                            oof=np.asarray(oof, dtype=np.float32))
    except Exception as e:
        log(f"pool_all skipped: {e}")

    referenced = {}
    by_id = {f["id"]: f for f in feed["pool_films"]}
    by_id.update({f["id"]: f for f in films})

    def ref(i):
        if i in by_id and i not in referenced:
            referenced[i] = film_detail(by_id[i])
    for k in ("best", "safe", "discovery", "experiments", "your_watchlist", "auto_watchlist"):
        for it in feed[k]:
            ref(it["id"])
    rated_out = [{"id": f["id"], "t": f["title"], "y": f.get("year"), "p": f.get("poster"), "r": float(y[i]),
                  "oof": round(float(oof[i]), 2), "d": str(rated["view_date"].iloc[i].date()),
                  "dir": [p[1] for p in f["crew"].get("director", [])][:2],
                  "nv": int(rated["n_views"].iloc[i] or 1), "rv": bool(isinstance(rated["review"].iloc[i], str) and rated["review"].iloc[i].strip())}
                 for i, f in enumerate(films)]

    for L in recent_an.get("lanes", []):
        for it in L["items"]:
            ref(it["id"])
    for it in recent_an.get("films", [])[:50]:
        ref(it["id"])
        for nx in ((it.get("next") or {}).get("items", []) + (it.get("next") or {}).get("skip", [])):
            ref(nx["id"])
    for k_ in ("from_pantheon", "kindred"):
        for it in pantheon_an.get(k_, [])[:60]:
            ref(it["id"])
    for it in classics_an.get("items", []):
        ref(it["id"])
    for d_ in profile_an.get("defining", []):
        for it in d_.get("next", []):
            ref(it["id"])
    bundle = {
        "meta": {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": version,
                 "user": SETTINGS.letterboxd_user, "n_watched": int(len(films_df)), "n_rated": int(films_df["rating"].notna().sum()),
                 "n_train": int(len(y)), "n_pool": len(pool), "b_now": round(b_now, 3),
                 "mean_rating": round(float(y.mean()), 3), "lexicon_version": lexicon.LEXICON_VERSION,
                 "uses_list_tiebreaks": bool(use_lists), "pool_excluded": excluded, "recency_half_life_days": hl, "genre_offsets": genre_off, "movielens": cf_decision, "seconds": round(time.time() - t0),
                 "features": registry.describe(),
                 "sources": [
                     {"name": "Your Letterboxd export + RSS", "tier": "T0", "use": "ratings, dates, reviews, lists"},
                     {"name": "TMDB API", "tier": "T1/T2", "use": "credits, runtime, countries, genres, keywords, crowd ratings",
                      "attribution": "This product uses the TMDB API but is not endorsed or certified by TMDB."},
                     {"name": "Concept lexicon", "tier": "T2d", "use": "atmosphere/theme/form scores derived from TMDB keywords"},
                 ]},
        "validation": report, "fingerprint": fp, "lenses": lens, "people": people,
        "drift": drift, "negative": neg, "ambition": amb, "reviews": rev, "hypotheses": hyps,
        "feed": {k: feed[k] for k in ("best", "safe", "discovery", "experiments", "your_watchlist", "auto_watchlist")},
        "films": referenced, "rated": rated_out, "ledger": outcomes, "shown": lists_an, "device": device, "recent": recent_an,
        "classics": classics_an, "profile": profile_an, "traits": traits_an, "pantheon": pantheon_an,
        "favorites": favorites_an,
        "match_review": [{"t": r.name, "y": r.year, "r": None if pd.isna(r.rating) else float(r.rating),
                          "id": None if pd.isna(r.tmdb_id) else int(r.tmdb_id), "media": r.media_type if isinstance(r.media_type, str) else None,
                          "conf": float(r.match_conf) if pd.notna(r.match_conf) else 0.0} for r in review.itertuples()],
    }
    if report:
        idmap = {k: f for k, f in zip(keys, films)}
        for r in report["temporal_backtest"]:
            f = idmap.get(r["key"])
            if f:
                r.update({"id": f["id"], "t": f["title"], "y": f["year"], "p": f.get("poster")})
    write_json_atomic(PATHS.bundle, clean(bundle), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    write_json_atomic(PATHS.out / "effects.json", clean(effects), allow_nan=False)
    if report and not report.get("stale"):
        report["validated_version"] = version
        write_json_atomic(PATHS.out / "validation.json", clean(report), indent=1, allow_nan=False)
    hist = PATHS.state / "model_versions.csv"
    stale = bool(report and report.get("stale"))    # a reused old report: its error isn't this model's
    append_version(hist, {"version": version, "trained_at": bundle["meta"]["generated"], "n_train": len(y),
                          "temporal_mae": report["temporal"]["metrics"]["E ensemble (M1+M2+kNN)"]["mae"] if report and not stale else None,
                          "ledger_n": outcomes.get("n", 0), "ledger_mae": outcomes.get("mae_model"), "stale": stale})
    log(f"bundle written ({PATHS.bundle.stat().st_size / 1e6:.1f} MB) in {time.time() - t0:.0f}s, version {version}")
    return bundle
