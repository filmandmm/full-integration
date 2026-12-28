"""Comprehensive deterministic unit & HTTP tests for Film Savant & Blindspots (strictly isolated)."""
from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from cinema.blindspots.canon import load_canon
from cinema.blindspots.credits_cache import CreditsCache, extract_movie_credits
from cinema.blindspots.engine import compute_blindspots
from cinema.blindspots.prefs import load_prefs, save_prefs
from cinema.blindspots.schemas import (
    CanonComposer,
    CanonDataset,
    CanonDirector,
    CanonFilm,
    CanonPerformer,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "blindspots_fixture.json"


def _load_fixture():
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    watched_ids = set()
    ratings = {}
    credits = {}
    for m in raw["watched_movies"]:
        tid = int(m["tmdb_id"])
        watched_ids.add(tid)
        ratings[tid] = float(m["rating"])
        credits[tid] = extract_movie_credits(tid, m["raw_tmdb"], fetched_at=1000.0)
    return raw["canon_entities"], watched_ids, ratings, credits


def _synthetic_canon(ids: dict) -> CanonDataset:
    films = [
        CanonFilm(
            tmdb_id=800001, canon_rank=1, title="Tokyo Story", year=1953, decade="1950s",
            director_ids=[ids["ozu_person_id"]], director_names=["Yasujirō Ozu"],
            countries=["JP"], genres=["Drama"], movement="Japanese Golden Age",
            poster_path="/ts.jpg", sources=["TSPDT #4"],
            craft_significance="Static tatami framing and elliptical cuts distill generational drift without melodrama.",
        ),
        CanonFilm(
            tmdb_id=800002, canon_rank=2, title="Sátántangó", year=1994, decade="1990s",
            director_ids=[ids["tarr_person_id"]], director_names=["Béla Tarr"],
            countries=["HU"], genres=["Drama"], movement="Hungarian Slow Cinema",
            poster_path="/st.jpg", sources=["TSPDT #58"],
            craft_significance="Seven hours of hypnotic rain-soaked monochrome long takes across desolate rural Hungary.",
        ),
        CanonFilm(
            tmdb_id=800003, canon_rank=3, title="The 400 Blows", year=1959, decade="1950s",
            director_ids=[ids["truffaut_real_person_id"]], director_names=["François Truffaut"],
            countries=["FR"], genres=["Drama", "Crime"], movement="French New Wave",
            poster_path="/400.jpg", sources=["TSPDT #28"],
            craft_significance="Location-shot Parisian youth drama capped by film history's defining freeze-frame.",
        ),
        CanonFilm(
            tmdb_id=800004, canon_rank=4, title="Classic Western Landmark", year=1956, decade="1950s",
            director_ids=[ids["truffaut_real_person_id"]], director_names=["François Truffaut"],
            countries=["US"], genres=["Western"], movement="Classical Western",
            poster_path="/west.jpg", sources=["TSPDT #11"],
            craft_significance="Doorway silhouettes and widescreen horizons turn Western myth into haunting moral study.",
        ),
        CanonFilm(
            tmdb_id=800005, canon_rank=5, title="Horror Landmark", year=1977, decade="1970s",
            director_ids=[ids["tarr_person_id"]], director_names=["Béla Tarr"],
            countries=["IT"], genres=["Horror"], movement="Italian Giallo",
            poster_path="/hor.jpg", sources=["TSPDT #122"],
            craft_significance="Primary-color expressionist lighting and relentless rhythmic sound craft pure terror.",
        ),
    ]
    directors = [
        CanonDirector(
            tmdb_person_id=ids["ozu_person_id"], canon_rank=1, name="Yasujirō Ozu",
            nationality="Japan", era="1920s–1960s", movement="Japanese Golden Age",
            craft_signature="Low static framing and elliptical cutting capture quiet family transition with unmatched purity.",
            entry_film_id=800001, magnum_opus_id=800001, essential_film_ids=[800001],
        ),
        CanonDirector(
            tmdb_person_id=ids["tarr_person_id"], canon_rank=2, name="Béla Tarr",
            nationality="Hungary", era="1970s–2010s", movement="Hungarian Slow Cinema",
            craft_signature="Unbroken monochrome sequence shots turn weather, mud, and rural decay into hypnotic cinema.",
            entry_film_id=800002, magnum_opus_id=800002, essential_film_ids=[800002],
        ),
        CanonDirector(
            tmdb_person_id=ids["truffaut_real_person_id"], canon_rank=3, name="François Truffaut",
            nationality="France", era="1950s–1980s", movement="French New Wave",
            craft_signature="Playful New Wave editing and literary empathy illuminate restless youth and romantic obsession.",
            entry_film_id=800003, magnum_opus_id=800003, essential_film_ids=[800003, 800004],
        ),
    ]
    actors = [
        CanonPerformer(
            tmdb_person_id=ids["lead_actor_seen_id"], canon_rank=1, name="Lead Actor Seen", gender=2,
            era="1950s–1970s", craft_note="Commanding lead presence across mid-century dramatic masterpieces.",
            essential_film_ids=[800001, 800003],
        ),
        CanonPerformer(
            tmdb_person_id=ids["cameo_actor_order8_id"], canon_rank=2, name="Cameo Actor Unseen", gender=2,
            era="1950s–1970s", craft_note="Billed at order 8 in a watched film so must still count as unseen lead.",
            essential_film_ids=[800001, 800002],
        ),
        CanonPerformer(
            tmdb_person_id=ids["order3_actor_seen_id"], canon_rank=3, name="Co-Lead Order 3 Seen", gender=2,
            era="1990s–2010s", craft_note="Billed at order 3 (inclusive boundary) so counts as seen lead.",
            essential_film_ids=[800002, 800003],
        ),
        CanonPerformer(
            tmdb_person_id=ids["order4_actor_unseen_id"], canon_rank=4, name="Order 4 Unseen Actor", gender=2,
            era="1990s–2010s", craft_note="Billed at order 4 (outside <=3 threshold) so remains unseen lead.",
            essential_film_ids=[800002, 800004],
        ),
    ]
    actresses = [
        CanonPerformer(
            tmdb_person_id=ids["lead_actress_seen_id"], canon_rank=1, name="Lead Actress Seen", gender=1,
            era="1950s–1970s", craft_note="Radiant lead restraint across golden-age international cinema.",
            essential_film_ids=[800001, 800003],
        ),
        CanonPerformer(
            tmdb_person_id=ids["small_role_actress_order5_id"], canon_rank=2, name="Small Role Actress", gender=1,
            era="1950s–1970s", craft_note="Billed at order 5 in watched film so must remain in unseen actresses.",
            essential_film_ids=[800001, 800004],
        ),
        CanonPerformer(
            tmdb_person_id=ids["one_watch_actress_id"], canon_rank=3, name="One-Watch Actress", gender=1,
            era="1960s–1980s", craft_note="Seen once at order 2; appears only when max_watches toggles to 1.",
            essential_film_ids=[800003, 800004],
        ),
    ]
    composers = [
        CanonComposer(
            tmdb_person_id=ids["true_composer_seen_id"], canon_rank=1, name="True Original Composer",
            era="1950s–1980s", sonic_signature="Scored original orchestral leitmotifs with unmistakable dramatic clarity.",
            essential_film_ids=[800001, 800003],
        ),
        CanonComposer(
            tmdb_person_id=ids["generic_music_unseen_id"], canon_rank=2, name="Generic Music Credit Only",
            era="1950s–1980s", sonic_signature="Only credited as generic Music in watched film, so still unseen composer.",
            essential_film_ids=[800001, 800002],
        ),
        CanonComposer(
            tmdb_person_id=ids["songs_credit_unseen_id"], canon_rank=3, name="Songs Credit Only",
            era="1960s–1990s", sonic_signature="Only credited for Songs in watched film, so still unseen composer.",
            essential_film_ids=[800002, 800004],
        ),
    ]
    return CanonDataset(
        version="synthetic-test-v1",
        generated_at="2026-12-27T00:00:00Z",
        sources=["Synthetic Test"],
        films=films,
        directors=directors,
        actors=actors,
        actresses=actresses,
        composers=composers,
        genre_baseline={"Drama": 0.60, "Western": 0.20, "Horror": 0.20},
    )


def test_strict_tmdb_id_matching_billing_composer_and_gender_zero_safety():
    ids, watched, ratings, credits = _load_fixture()
    # Movie 900002 has gender==0 lead -> classified as partial, never crashes
    assert credits[900002].status == "partial"
    assert "unspecified_lead_gender" in credits[900002].anomalies

    canon = _synthetic_canon(ids)
    res0 = compute_blindspots(watched, credits, canon, ratings_by_movie=ratings, max_watches=0, muted_genres=["Horror"])

    # 1. Exact TMDB Person ID matching: watched film 900003 has "François Truffaut" with fake ID 999999,
    #    so real Truffaut (ID 50003) MUST still appear as unseen; Ozu (50001) and Tarr (50002) are seen (1 watch)
    assert [d["tmdb_person_id"] for d in res0["directors"]] == [ids["truffaut_real_person_id"]]

    # 2. Depth toggle (<= 1 watch): Ozu & Tarr now surface alongside Truffaut
    res1 = compute_blindspots(watched, credits, canon, ratings_by_movie=ratings, max_watches=1, muted_genres=["Horror"])
    assert {d["tmdb_person_id"] for d in res1["directors"]} == {
        ids["ozu_person_id"], ids["tarr_person_id"], ids["truffaut_real_person_id"]
    }

    # 3. Billing rule (order <= 3):
    #    - order 1 (10001) & order 3 (10004) are EXCLUDED from unseen actors
    #    - order 8 (10002) & order 4 (10005) STILL APPEAR in unseen actors
    assert [a["tmdb_person_id"] for a in res0["actors"]] == [
        ids["cameo_actor_order8_id"], ids["order4_actor_unseen_id"]
    ]
    #    - order 0 (20001) & order 2 (20003) excluded at max_watches=0; order 5 (20002) remains unseen
    assert [a["tmdb_person_id"] for a in res0["actresses"]] == [ids["small_role_actress_order5_id"]]
    #    - At max_watches=1, one-watch actress (20003) surfaces too
    assert set(a["tmdb_person_id"] for a in res1["actresses"]) == {
        ids["small_role_actress_order5_id"], ids["one_watch_actress_id"], ids["lead_actress_seen_id"]
    }

    # 4. Composer rule: Original Music Composer (30001) excluded; generic "Music" (30002) & "Songs" (30003) STAY unseen
    assert [c["tmdb_person_id"] for c in res0["composers"]] == [
        ids["generic_music_unseen_id"], ids["songs_credit_unseen_id"]
    ]

    # 5. Magnum Opus Gaps: Ozu (5.0★) and Tarr (4.5★) were watched & loved, yet Tokyo Story & Sátántangó are unseen
    gap_ids = {g["film"]["tmdb_id"] for g in res0["magnum_opus_gaps"]}
    assert {800001, 800002} <= gap_ids

    # 6. Muted genre ("Horror") excluded from weakest_genres while still present in all_genres as muted=True
    weak_names = [g["genre"] for g in res0["genres_matrix"]["weakest_genres"]]
    assert "Horror" not in weak_names
    assert "Western" in weak_names
    horror_row = next(g for g in res0["genres_matrix"]["all_genres"] if g["genre"] == "Horror")
    assert horror_row["muted"] is True


def test_exact_top_n_list_lengths_and_zero_duplicates_on_full_canon():
    _, watched, ratings, credits = _load_fixture()
    full_canon = load_canon()
    res = compute_blindspots(watched, credits, full_canon, ratings_by_movie=ratings, max_watches=0)

    assert len(res["directors"]) == 100
    assert len(res["actors"]) == 50
    assert len(res["actresses"]) == 50
    assert len(res["composers"]) == 50

    assert len({d["tmdb_person_id"] for d in res["directors"]}) == 100
    assert len({a["tmdb_person_id"] for a in res["actors"]}) == 50
    assert len({a["tmdb_person_id"] for a in res["actresses"]}) == 50
    assert len({c["tmdb_person_id"] for c in res["composers"]}) == 50
    assert len({f["tmdb_id"] for f in res["overall_blindspots"]}) == len(res["overall_blindspots"])


def test_prefs_persistence_and_server_endpoints(tmp_path, monkeypatch):
    from cinema.blindspots import engine, prefs
    from cinema.server import Handler, _Server

    _, watched, ratings, credits = _load_fixture()
    cache_path = tmp_path / "credits.sqlite"
    c = CreditsCache(cache_path)
    c.put_many(list(credits.values()))
    c.set_meta("last_sync_at", "1700000000.0")
    c.close()

    prefs_path = tmp_path / "prefs.json"
    save_prefs(["Horror", "Music"], prefs_path)
    assert load_prefs(prefs_path).muted_genres == ["Horror", "Music"]

    monkeypatch.setattr(engine, "_load_user_watch_data", lambda: (watched, ratings))
    monkeypatch.setattr(engine, "DEFAULT_PREFS_PATH", prefs_path)
    monkeypatch.setattr(prefs, "DEFAULT_PREFS_PATH", prefs_path)
    monkeypatch.setattr("cinema.blindspots.credits_cache.DEFAULT_DB", cache_path)
    orig_report = engine.report
    orig_health = engine.health
    monkeypatch.setattr(engine, "report", lambda max_watches=0: orig_report(max_watches=max_watches, credits_db_path=cache_path, prefs_path=prefs_path))
    monkeypatch.setattr(engine, "health", lambda: orig_health(credits_db_path=cache_path))

    srv = _Server(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/api/blindspots/health", timeout=10) as r:
            h = json.loads(r.read())
        assert h["watched_count"] == 3
        assert h["cached_credits_count"] == 3
        assert h["valid_count"] == 2
        assert h["partial_count"] == 1
        assert h["failed_count"] == 0
        assert h["canon_counts"]["films"] >= 900

        with urllib.request.urlopen(f"{base}/api/blindspots?max_watches=0", timeout=10) as r:
            b = json.loads(r.read())
        assert len(b["directors"]) == 100
        assert len(b["actors"]) == 50
        assert len(b["actresses"]) == 50
        assert len(b["composers"]) == 50
        assert "Horror" in b["genres_matrix"]["muted_genres"]

        req = urllib.request.Request(
            f"{base}/api/blindspots/prefs",
            data=json.dumps({"muted_genres": ["Comedy"]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            p = json.loads(r.read())
        assert p["muted_genres"] == ["Comedy"]
    finally:
        srv.shutdown()
        srv.server_close()
