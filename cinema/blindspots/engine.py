"""100% deterministic Film Savant & Blindspots analytics engine.

Strictly cross-references watched TMDB Movie IDs and locally cached TMDB credits
(`blindspots_credits.sqlite`) against the versioned canonical reference dataset
(`canon_reference.json`) by integer TMDB Movie ID and TMDB Person ID.
Never invokes an LLM or live TMDB API during report generation.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from .canon import DEFAULT_CANON_PATH, film_lookup, load_canon
from .credits_cache import CreditsCache
from .prefs import DEFAULT_PREFS_PATH, load_prefs
from .schemas import BlindspotsHealth, CanonDataset, FilmStub, MovieCreditsRecord

DECADES = ["1920s", "1930s", "1940s", "1950s", "1960s", "1970s", "1980s", "1990s", "2000s", "2010s", "2020s"]

TARGET_DIRECTORS = 100
TARGET_ACTORS = 50
TARGET_ACTRESSES = 50
TARGET_COMPOSERS = 50


def _film_card(fid: int, lookup: dict[int, FilmStub], canon_by_id: dict[int, dict]) -> dict:
    cf = canon_by_id.get(fid)
    if cf:
        return {
            "tmdb_id": fid,
            "title": cf["title"],
            "year": cf["year"],
            "poster_path": cf["poster_path"],
            "director_names": cf["director_names"],
            "genres": cf["genres"],
            "countries": cf["countries"],
            "canon_rank": cf["canon_rank"],
            "craft_significance": cf["craft_significance"],
        }
    stub = lookup.get(fid)
    if stub:
        return {
            "tmdb_id": stub.tmdb_id,
            "title": stub.title,
            "year": stub.year,
            "poster_path": stub.poster_path,
            "director_names": list(stub.director_names),
            "genres": list(stub.genres),
            "countries": list(stub.countries),
            "canon_rank": None,
            "craft_significance": "",
        }
    return {
        "tmdb_id": fid,
        "title": f"Film #{fid}",
        "year": None,
        "poster_path": None,
        "director_names": [],
        "genres": [],
        "countries": [],
        "canon_rank": None,
        "craft_significance": "",
    }


def _load_user_watch_data() -> tuple[set[int], dict[int, float]]:
    """Read the user's unified watched TMDB movie IDs and ratings locally (zero live TMDB calls)."""
    from .. import nextup

    watched = set(nextup._seen())
    ratings: dict[int, float] = {}
    try:
        emb = nextup._embeddings()
        for tid, row in (emb.get("rated") or {}).items():
            if row.get("r") is not None:
                ratings[int(tid)] = float(row["r"])
    except Exception:
        pass
    try:
        from ..dataset import replay_feedback
        for ev in replay_feedback():
            if ev.get("type") == "rate" and ev.get("tmdb_id") and ev.get("rating") is not None:
                ratings[int(ev["tmdb_id"])] = float(ev["rating"])
    except Exception:
        pass
    return watched, ratings


def compute_blindspots(
    watched_ids: set[int],
    credits_by_movie: dict[int, MovieCreditsRecord],
    canon: CanonDataset,
    *,
    ratings_by_movie: dict[int, float] | None = None,
    max_watches: int = 0,
    muted_genres: list[str] | None = None,
) -> dict:
    """Pure deterministic computation of all 6 Film Savant & Blindspots sections + telemetry."""
    ratings = ratings_by_movie or {}
    max_w = 1 if int(max_watches) >= 1 else 0
    muted_set = {g.strip() for g in (muted_genres or []) if g.strip()}

    # Count distinct watched films per TMDB Person ID strictly by validated role/billing rules
    dir_movies: dict[int, set[int]] = defaultdict(set)
    actor_movies: dict[int, set[int]] = defaultdict(set)
    actress_movies: dict[int, set[int]] = defaultdict(set)
    composer_movies: dict[int, set[int]] = defaultdict(set)

    user_genre_counts: Counter[str] = Counter()
    user_genre_ratings: dict[str, list[float]] = defaultdict(list)
    user_cell_counts: Counter[tuple[str, str]] = Counter()
    watched_with_genres = 0

    for mid in watched_ids:
        rec = credits_by_movie.get(mid)
        if not rec or rec.status == "failed":
            continue
        for p in rec.directors:
            dir_movies[p.id].add(mid)
        for p in rec.lead_actors:
            # Guardrail: strict gender==2 and order<=3 (re-checked defensively even if loaded from fixture)
            if p.gender == 2 and p.order is not None and p.order <= 3:
                actor_movies[p.id].add(mid)
        for p in rec.lead_actresses:
            if p.gender == 1 and p.order is not None and p.order <= 3:
                actress_movies[p.id].add(mid)
        for p in rec.original_composers:
            composer_movies[p.id].add(mid)

        if rec.genres:
            watched_with_genres += 1
            dec = f"{(rec.year // 10) * 10}s" if rec.year and 1920 <= rec.year <= 2029 else None
            r_val = ratings.get(mid)
            for g in set(rec.genres):
                user_genre_counts[g] += 1
                if r_val is not None:
                    user_genre_ratings[g].append(r_val)
                if dec:
                    user_cell_counts[(g, dec)] += 1

    lookup = film_lookup(canon)
    canon_films_dicts = [f.model_dump() for f in canon.films]
    canon_by_id = {f["tmdb_id"]: f for f in canon_films_dicts}

    # ---- Telemetry (always measures strict >=1 watched coverage against the full canon)
    films_seen = sum(1 for f in canon.films if f.tmdb_id in watched_ids)
    dirs_seen = sum(1 for d in canon.directors if len(dir_movies.get(d.tmdb_person_id, ())) >= 1)
    actors_seen = sum(1 for a in canon.actors if len(actor_movies.get(a.tmdb_person_id, ())) >= 1)
    actresses_seen = sum(1 for a in canon.actresses if len(actress_movies.get(a.tmdb_person_id, ())) >= 1)
    comps_seen = sum(1 for c in canon.composers if len(composer_movies.get(c.tmdb_person_id, ())) >= 1)

    def _cov(seen_n: int, tot_n: int) -> dict:
        return {"watched": seen_n, "total": tot_n, "pct": round(100.0 * seen_n / max(1, tot_n), 1)}

    t_films = _cov(films_seen, len(canon.films))
    t_dirs = _cov(dirs_seen, len(canon.directors))
    t_actors = _cov(actors_seen, len(canon.actors))
    t_actresses = _cov(actresses_seen, len(canon.actresses))
    t_comps = _cov(comps_seen, len(canon.composers))
    overall_pct = round(
        (t_films["pct"] + t_dirs["pct"] + t_actors["pct"] + t_actresses["pct"] + t_comps["pct"]) / 5.0, 1
    )

    telemetry = {
        "overall_pct": overall_pct,
        "watched_library_total": len(watched_ids),
        "films": t_films,
        "directors": t_dirs,
        "actors": t_actors,
        "actresses": t_actresses,
        "composers": t_comps,
    }

    # ---- Section A: Biggest Overall Blindspots + Magnum Opus Gaps
    overall_blindspots = [
        {
            "rank": idx,
            **f,
        }
        for idx, f in enumerate((f for f in canon_films_dicts if f["tmdb_id"] not in watched_ids), 1)
    ]

    magnum_opus_gaps = []
    seen_gap_films: set[int] = set()
    for d in canon.directors:
        dmids = dir_movies.get(d.tmdb_person_id, set())
        if not dmids:
            continue
        drats = [ratings[m] for m in dmids if m in ratings]
        avg_r = round(sum(drats) / len(drats), 2) if drats else None
        # Director the user has watched & liked (>=3.75★) or explored (>=2 films)
        if not ((avg_r is not None and avg_r >= 3.75) or len(dmids) >= 2):
            continue
        candidates = [(1, d.magnum_opus_id, "Magnum Opus (#1)")]
        for ef in d.essential_film_ids:
            if ef != d.magnum_opus_id:
                candidates.append((2, ef, "Essential Landmark (#2)"))
                break
        for gap_pos, fid, gap_label in candidates:
            if fid not in watched_ids and fid not in seen_gap_films:
                seen_gap_films.add(fid)
                card = _film_card(fid, lookup, canon_by_id)
                magnum_opus_gaps.append({
                    "director_id": d.tmdb_person_id,
                    "director_name": d.name,
                    "director_rank": d.canon_rank,
                    "director_watched": len(dmids),
                    "director_avg_rating": avg_r,
                    "movement": d.movement,
                    "gap_label": gap_label,
                    "gap_pos": gap_pos,
                    "film": card,
                    "craft_significance": card.get("craft_significance") or d.craft_signature,
                })
                break
    magnum_opus_gaps.sort(
        key=lambda x: (
            -(x["director_avg_rating"] or 3.8),
            x["gap_pos"],
            x["director_rank"],
        )
    )

    # ---- Section B: Top 100 Directors Yet to See
    unseen_directors = []
    seen_dir_ids: set[int] = set()
    for d in canon.directors:
        if d.tmdb_person_id in seen_dir_ids:
            continue
        wc = len(dir_movies.get(d.tmdb_person_id, ()))
        if wc <= max_w:
            seen_dir_ids.add(d.tmdb_person_id)
            unseen_directors.append({
                "rank": len(unseen_directors) + 1,
                "canon_rank": d.canon_rank,
                "tmdb_person_id": d.tmdb_person_id,
                "name": d.name,
                "profile_path": d.profile_path,
                "nationality": d.nationality,
                "era": d.era,
                "movement": d.movement,
                "craft_signature": d.craft_signature,
                "watched_count": wc,
                "entry_film": _film_card(d.entry_film_id, lookup, canon_by_id),
                "magnum_opus": _film_card(d.magnum_opus_id, lookup, canon_by_id),
            })
            if len(unseen_directors) >= TARGET_DIRECTORS:
                break

    # ---- Section C: Top 50 Actors Yet to See (gender == 2, order <= 3)
    unseen_actors = []
    seen_act_ids: set[int] = set()
    for a in canon.actors:
        if a.gender != 2 or a.tmdb_person_id in seen_act_ids:
            continue
        wc = len(actor_movies.get(a.tmdb_person_id, ()))
        if wc <= max_w:
            seen_act_ids.add(a.tmdb_person_id)
            unseen_actors.append({
                "rank": len(unseen_actors) + 1,
                "canon_rank": a.canon_rank,
                "tmdb_person_id": a.tmdb_person_id,
                "name": a.name,
                "profile_path": a.profile_path,
                "era": a.era,
                "craft_note": a.craft_note,
                "watched_count": wc,
                "essential_films": [_film_card(fid, lookup, canon_by_id) for fid in a.essential_film_ids[:2]],
            })
            if len(unseen_actors) >= TARGET_ACTORS:
                break

    # ---- Section D: Top 50 Actresses Yet to See (gender == 1, order <= 3)
    unseen_actresses = []
    seen_actr_ids: set[int] = set()
    for a in canon.actresses:
        if a.gender != 1 or a.tmdb_person_id in seen_actr_ids:
            continue
        wc = len(actress_movies.get(a.tmdb_person_id, ()))
        if wc <= max_w:
            seen_actr_ids.add(a.tmdb_person_id)
            unseen_actresses.append({
                "rank": len(unseen_actresses) + 1,
                "canon_rank": a.canon_rank,
                "tmdb_person_id": a.tmdb_person_id,
                "name": a.name,
                "profile_path": a.profile_path,
                "era": a.era,
                "craft_note": a.craft_note,
                "watched_count": wc,
                "essential_films": [_film_card(fid, lookup, canon_by_id) for fid in a.essential_film_ids[:2]],
            })
            if len(unseen_actresses) >= TARGET_ACTRESSES:
                break

    # ---- Section E: Top 50 Composers Yet to See/Hear (Original Music Composer strictly)
    unseen_composers = []
    seen_comp_ids: set[int] = set()
    for c in canon.composers:
        if c.tmdb_person_id in seen_comp_ids:
            continue
        wc = len(composer_movies.get(c.tmdb_person_id, ()))
        if wc <= max_w:
            seen_comp_ids.add(c.tmdb_person_id)
            unseen_composers.append({
                "rank": len(unseen_composers) + 1,
                "canon_rank": c.canon_rank,
                "tmdb_person_id": c.tmdb_person_id,
                "name": c.name,
                "profile_path": c.profile_path,
                "era": c.era,
                "sonic_signature": c.sonic_signature,
                "watched_count": wc,
                "essential_films": [_film_card(fid, lookup, canon_by_id) for fid in c.essential_film_ids[:2]],
            })
            if len(unseen_composers) >= TARGET_COMPOSERS:
                break

    # ---- Section F: Weakest Genres, Eras & Movements Matrix
    canon_genre_films: dict[str, list[dict]] = defaultdict(list)
    canon_cell_films: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for f in canon_films_dicts:
        for g in f["genres"]:
            canon_genre_films[g].append(f)
            if f["decade"] in DECADES:
                canon_cell_films[(g, f["decade"])].append(f)

    def _crash_course(pool: list[dict], fallback: list[dict] | None = None, limit: int = 5) -> list[dict]:
        unseen = [f for f in pool if f["tmdb_id"] not in watched_ids]
        picks = unseen[:limit]
        if len(picks) < limit and fallback:
            have = {p["tmdb_id"] for p in picks}
            for f in fallback:
                if f["tmdb_id"] not in watched_ids and f["tmdb_id"] not in have:
                    picks.append(f)
                    have.add(f["tmdb_id"])
                    if len(picks) >= limit:
                        break
        # Order chronologically so the crash course builds historical progression
        picks.sort(key=lambda x: (x["year"], x["canon_rank"]))
        return [
            {
                "tmdb_id": f["tmdb_id"],
                "title": f["title"],
                "year": f["year"],
                "decade": f["decade"],
                "director_names": f["director_names"],
                "poster_path": f["poster_path"],
                "canon_rank": f["canon_rank"],
                "movement": f["movement"],
                "craft_significance": f["craft_significance"],
            }
            for f in picks
        ]

    denom_user = max(1, watched_with_genres)
    denom_canon = max(1, len(canon.films))
    baseline = canon.genre_baseline or {g: len(fl) / denom_canon for g, fl in canon_genre_films.items()}

    all_genre_rows = []
    for g, c_pct_raw in baseline.items():
        if c_pct_raw <= 0:
            continue
        u_cnt = user_genre_counts.get(g, 0)
        u_pct = u_cnt / denom_user
        c_pct = float(c_pct_raw)
        deficit_score = round((c_pct - u_pct) * 100.0, 2)
        cov_ratio = round(u_pct / max(c_pct, 1e-6), 2)
        rs = user_genre_ratings.get(g, [])
        avg_r = round(sum(rs) / len(rs), 2) if rs else None
        all_genre_rows.append({
            "genre": g,
            "watched_count": u_cnt,
            "user_pct": round(u_pct * 100.0, 1),
            "canon_pct": round(c_pct * 100.0, 1),
            "deficit_score": deficit_score,
            "coverage_ratio": cov_ratio,
            "avg_rating": avg_r,
            "muted": g in muted_set,
            "crash_course": _crash_course(canon_genre_films.get(g, [])),
        })

    all_genre_rows.sort(key=lambda r: (-r["deficit_score"], r["genre"]))
    weakest_genres = [r for r in all_genre_rows if not r["muted"]]

    # Decade x Genre Heatmap (top 12 active non-muted canonical genres with highest canonical presence)
    active_genres_for_map = [
        r["genre"] for r in sorted(weakest_genres, key=lambda x: -x["canon_pct"])[:12]
    ]
    heatmap_rows = []
    for g in active_genres_for_map:
        cells = []
        g_pool = canon_genre_films.get(g, [])
        for dec in DECADES:
            c_films = canon_cell_films.get((g, dec), [])
            c_n = len(c_films)
            u_n = user_cell_counts.get((g, dec), 0)
            cov_pct = round(100.0 * min(u_n, c_n) / c_n, 1) if c_n > 0 else None
            if c_n == 0:
                level = "none"
            elif u_n == 0 and c_n >= 3:
                level = "severe"
            elif u_n == 0:
                level = "high"
            elif u_n < max(2, c_n * 0.25):
                level = "moderate"
            else:
                level = "covered"
            cells.append({
                "decade": dec,
                "genre": g,
                "watched_count": u_n,
                "canon_count": c_n,
                "coverage_pct": cov_pct,
                "deficit_level": level,
                "crash_course": _crash_course(c_films, fallback=g_pool, limit=5) if c_n > 0 else [],
            })
        heatmap_rows.append({"genre": g, "cells": cells})

    # Distinct filter facets for instant client-side filtering
    eras = sorted({f["decade"] for f in canon_films_dicts})
    movements = sorted({d["movement"] for d in unseen_directors if d.get("movement")} | {f["movement"] for f in overall_blindspots[:250] if f.get("movement")})
    countries = sorted({c for f in overall_blindspots[:300] for c in (f.get("countries") or [])[:1]})

    return {
        "canon_version": canon.version,
        "max_watches": max_w,
        "telemetry": telemetry,
        "overall_blindspots": overall_blindspots[:250],
        "overall_total_unseen": len(overall_blindspots),
        "magnum_opus_gaps": magnum_opus_gaps[:60],
        "directors": unseen_directors,
        "actors": unseen_actors,
        "actresses": unseen_actresses,
        "composers": unseen_composers,
        "genres_matrix": {
            "weakest_genres": weakest_genres,
            "all_genres": all_genre_rows,
            "muted_genres": sorted(muted_set),
            "decades": DECADES,
            "heatmap": heatmap_rows,
        },
        "filters": {
            "eras": eras,
            "movements": movements,
            "countries": countries,
        },
    }


def report(
    *,
    max_watches: int = 0,
    canon_path: Path | None = None,
    credits_db_path: Path | None = None,
    prefs_path: Path | None = None,
) -> dict:
    """Build the full Film Savant & Blindspots API payload strictly from local caches (zero live TMDB calls)."""
    canon = load_canon(canon_path or DEFAULT_CANON_PATH)
    prefs = load_prefs(prefs_path or DEFAULT_PREFS_PATH)
    watched_ids, ratings = _load_user_watch_data()
    cache = CreditsCache(credits_db_path)
    try:
        # Opportunistically ingest from local tmdb.sqlite ONLY (zero network calls) if any watched IDs aren't cached yet
        credits_map = cache.get_many(watched_ids)
        missing = watched_ids - set(credits_map)
        if missing:
            cache.ingest_from_tmdb_sqlite(missing)
            credits_map = cache.get_many(watched_ids)
    finally:
        cache.close()

    return compute_blindspots(
        watched_ids,
        credits_map,
        canon,
        ratings_by_movie=ratings,
        max_watches=max_watches,
        muted_genres=prefs.muted_genres,
    )


def health(
    *,
    canon_path: Path | None = None,
    credits_db_path: Path | None = None,
) -> dict:
    """Return validated observability telemetry for `/api/blindspots/health`."""
    canon = load_canon(canon_path or DEFAULT_CANON_PATH)
    watched_ids, _ = _load_user_watch_data()
    cache = CreditsCache(credits_db_path)
    try:
        summary = cache.health_summary(watched_ids)
    finally:
        cache.close()

    h = BlindspotsHealth(
        watched_count=int(summary["watched_count"] or 0),
        cached_credits_count=int(summary["cached_credits_count"] or 0),
        missing_credits_count=int(summary["missing_credits_count"] or 0),
        valid_count=int(summary["valid_count"] or 0),
        partial_count=int(summary["partial_count"] or 0),
        failed_count=int(summary["failed_count"] or 0),
        canon_version=canon.version,
        canon_counts={
            "films": len(canon.films),
            "directors": len(canon.directors),
            "actors": len(canon.actors),
            "actresses": len(canon.actresses),
            "composers": len(canon.composers),
        },
        last_sync_at=summary["last_sync_at"],
    )
    return h.model_dump()
