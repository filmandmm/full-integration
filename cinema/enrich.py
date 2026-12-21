"""Metadata enrichment step: match titles, fetch TMDB details (+ Wikidata facts), expand candidates."""
from __future__ import annotations

import json
import time

import pandas as pd

from . import rss
from .catalog import (cat_key, expand_candidates, fetch_details, load_catalog, match_all, save_catalog)
from .config import PATHS
from .dataset import build
from .ingest import load_export, personal_ranked_lists
from .tmdb import TMDB


def run(expand: bool = True, log=print) -> dict:
    t0 = time.time()
    api = TMDB()
    ex = load_export()
    try:
        n_new, _ = rss.sync()
        log(f"RSS: {n_new} new entries")
    except Exception as e:  # network trouble shouldn't block a retrain
        log(f"RSS sync skipped: {e}")
    r = rss.load()
    known = {}
    if len(r):
        for e in r.dropna(subset=["tmdb_id"]).itertuples():
            known[e.key] = {"tmdb_id": int(e.tmdb_id), "media_type": e.media_type, "method": "rss_tmdb_id"}

    # titles to match: watched + watchlist + curated (non-personal) list items
    titles = [ex.watched[["key", "Name", "Year"]].rename(columns={"Name": "name", "Year": "year"})]
    if len(ex.watchlist):
        titles.append(ex.watchlist[["key", "Name", "Year"]].rename(columns={"Name": "name", "Year": "year"}))
    watched_keys = set(ex.watched["key"])
    for L in personal_ranked_lists(ex, watched_keys):
        if not L["personal"]:
            titles.append(pd.DataFrame(L["items"])[["key", "name", "year"]])
    titles = pd.concat(titles).drop_duplicates("key")
    log(f"matching {len(titles)} titles …")
    matches = match_all(api, titles, known)
    log(f"matched in {time.time() - t0:.0f}s; TMDB calls so far {api.calls}")

    # accuracy check against RSS ground truth (RSS carries Letterboxd's own TMDB id)
    acc = None
    if known:
        # re-run the matcher blind on RSS titles to measure accuracy without using the known id
        from .tmdb import match_title
        chk = []
        rr = r.dropna(subset=["tmdb_id"]).drop_duplicates("key")
        for e in rr.itertuples():
            g = match_title(api, e.name, str(e.year))
            chk.append(g["tmdb_id"] == int(e.tmdb_id))
        acc = {"n": len(chk), "correct": int(sum(chk))}
        log(f"blind matching accuracy on RSS ground truth: {acc['correct']}/{acc['n']}")

    from . import imdb
    imdb.refresh(log=log)
    cat = load_catalog()
    ids = [(row.media_type, int(row.tmdb_id)) for row in matches.dropna(subset=["tmdb_id"]).itertuples()]
    n = fetch_details(api, ids, cat)
    log(f"fetched {n} new film records (catalog size {len(cat)}); calls {api.calls}")
    save_catalog(cat)

    if expand:
        films, _ = build(ex, matches)
        cands = expand_candidates(api, films, cat)
        log(f"candidate pool from TMDB recs/similar/filmographies: {len(cands)}")
        n = fetch_details(api, sorted(cands), cat)
        log(f"fetched {n} candidate records (catalog size {len(cat)}); calls {api.calls}")
        save_catalog(cat)
        from . import classics_fetch, pantheon
        cands |= {("movie", int(k[1:])) for k in classics_fetch.run(log=log)}
        if pantheon.names():
            cands |= {("movie", int(k[1:])) for k in pantheon.fetch_films(pantheon.resolve(log=log), log=log)}
        (PATHS.state / "candidates.json").write_text(json.dumps(sorted(cat_key(m, i) for m, i in cands)), encoding="utf-8")

    # new films, tonight's votes, and details that have gone stale. Never blocks a retrain.
    from . import fresh
    try:
        updated = fresh.update(api, cat, log=log)
        save_catalog(cat)
    except Exception as e:
        log(f"catalogue update skipped: {e}")
        updated = {"error": str(e)[:200]}

    # keep the recommendation graph current for every film we might score (cached edges are reused)
    from . import graph
    from .config import SETTINGS
    g = {} if not SETTINGS.use_graph else graph.build(sorted(v["id"] for v in cat.values() if v["media"] == "movie" and (v.get("vote_count") or 0) >= 25),
                    workers=12, log=log)

    stats = {
        "titles": len(titles), "matched": int(matches["tmdb_id"].notna().sum()),
        "conf_lt_0.8": int((matches["confidence"] < 0.8).sum()),
        "methods": matches["method"].value_counts().to_dict(), "rss_accuracy": acc,
        "catalog": len(cat), "updated": updated, "graph_nodes": len(g), "tmdb_calls": api.calls, "seconds": round(time.time() - t0),
    }
    (PATHS.out / "enrich_stats.json").write_text(json.dumps(stats, indent=1, default=str), encoding="utf-8")
    return stats
