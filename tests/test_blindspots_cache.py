"""Unit tests for cinema.blindspots.schemas and cinema.blindspots.credits_cache (fully isolated)."""
from __future__ import annotations

import json
import sqlite3
import urllib.parse

from cinema.blindspots.credits_cache import CreditsCache, extract_movie_credits


def _raw_movie(mid: int, *, title="Film", year="1975", cast=None, crew=None, genres=None):
    return {
        "id": mid,
        "title": title,
        "release_date": f"{year}-05-01",
        "poster_path": f"/{mid}.jpg",
        "genres": [{"id": 18, "name": g} for g in (genres or ["Drama"])],
        "production_countries": [{"iso_3166_1": "JP", "name": "Japan"}],
        "credits": {
            "cast": cast if cast is not None else [
                {"id": 1001, "name": "Lead Actor", "gender": 2, "order": 0, "profile_path": "/a.jpg"},
                {"id": 1002, "name": "Lead Actress", "gender": 1, "order": 1, "profile_path": "/b.jpg"},
                {"id": 1003, "name": "Co-Lead 4th", "gender": 2, "order": 3, "profile_path": None},
                {"id": 1004, "name": "Cameo Actor", "gender": 2, "order": 8, "profile_path": "/c.jpg"},
                {"id": 1005, "name": "Small Role Actress", "gender": 1, "order": 4, "profile_path": "/d.jpg"},
            ],
            "crew": crew if crew is not None else [
                {"id": 2001, "name": "Yasujirō Ozu", "job": "Director", "gender": 2, "profile_path": "/ozu.jpg"},
                {"id": 3001, "name": "Ennio Morricone", "job": "Original Music Composer", "gender": 2, "profile_path": "/em.jpg"},
                {"id": 3002, "name": "Needle Drop Guy", "job": "Music", "gender": 2, "profile_path": None},
                {"id": 3003, "name": "Songs Credit", "job": "Songs", "gender": 2, "profile_path": None},
            ],
        },
    }


def test_extract_credits_enforces_order_and_composer_and_valid_state():
    rec = extract_movie_credits(501, _raw_movie(501))
    assert rec.status == "valid"
    assert rec.anomalies == []
    assert [d.id for d in rec.directors] == [2001]
    assert [a.id for a in rec.lead_actors] == [1001, 1003]      # order 0 and 3 included; order 8 excluded
    assert [a.id for a in rec.lead_actresses] == [1002]         # order 1 included; order 4 excluded
    assert [c.id for c in rec.original_composers] == [3001]     # generic "Music" & "Songs" excluded


def test_extract_credits_classifies_partial_on_gender_zero_or_missing_order():
    raw = _raw_movie(
        502,
        cast=[
            {"id": 1010, "name": "Mystery Lead", "gender": 0, "order": 0},
            {"id": 1011, "name": "No Order Lead", "gender": 2, "order": None},
        ],
    )
    rec = extract_movie_credits(502, raw)
    assert rec.status == "partial"
    assert "unspecified_lead_gender" in rec.anomalies
    assert "missing_cast_order" in rec.anomalies
    assert [p.id for p in rec.unspecified_leads] == [1010]
    assert rec.lead_actors == []
    assert rec.lead_actresses == []


def test_extract_credits_classifies_failed_on_none_or_mismatch():
    r_none = extract_movie_credits(601, None)
    assert r_none.status == "failed"
    assert "empty_or_not_found" in r_none.anomalies

    r_mis = extract_movie_credits(602, _raw_movie(999))
    assert r_mis.status == "failed"
    assert "id_mismatch" in r_mis.anomalies


def test_credits_cache_ingests_from_local_tmdb_sqlite_and_backfills_missing(tmp_path):
    tmdb_db = tmp_path / "tmdb.sqlite"
    conn = sqlite3.connect(tmdb_db)
    conn.execute("CREATE TABLE cache (k TEXT PRIMARY KEY, v TEXT, t REAL)")
    suffix = urllib.parse.urlencode([("append_to_response", "credits,keywords,release_dates")])
    conn.execute("INSERT INTO cache VALUES (?, ?, ?)", (f"/movie/501?{suffix}", json.dumps(_raw_movie(501)), 1000.0))
    conn.commit()
    conn.close()

    class FakeAPI:
        def __init__(self):
            self.calls = []

        def movie(self, mid: int):
            self.calls.append(mid)
            if mid == 502:
                return _raw_movie(502, cast=[{"id": 9, "name": "Unk", "gender": 0, "order": 0}])
            if mid == 503:
                return None
            raise RuntimeError("boom")

    cache = CreditsCache(tmp_path / "blindspots_credits.sqlite")
    try:
        api = FakeAPI()
        res = cache.backfill({501, 502, 503, 504}, api=api, tmdb_sqlite_path=tmdb_db, workers=2)
        assert res["from_tmdb_sqlite"] == 1
        assert sorted(api.calls) == [502, 503, 504]  # 501 served locally with zero API call

        health = cache.health_summary({501, 502, 503, 504, 505})
        assert health["watched_count"] == 5
        assert health["cached_credits_count"] == 4
        assert health["missing_credits_count"] == 1
        assert health["valid_count"] == 1
        assert health["partial_count"] == 1
        assert health["failed_count"] == 2
        assert health["last_sync_at"] is not None
    finally:
        cache.close()
