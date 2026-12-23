"""The 2026-12-23 review of what autopilot puts in Plex: films new on digital get a share, watchlist films count for
more, genre-page films face the star floor and are ranked by their rating too, and films you stopped early aren't
fetched again."""
import time

import pytest

from cinema.acquire import autopilot
from tests.test_autopilot import _setup, f

THIS_YEAR = int(time.strftime("%Y"))


@pytest.fixture(autouse=True)
def offline_tmdb(monkeypatch):
    """Which films are out digitally, without asking TMDB."""
    out: set[int] = set()
    monkeypatch.setattr(autopilot, "_digital", lambda tid: tid in out)
    return out


def test_a_film_new_on_digital_gets_its_share_despite_a_full_decade(monkeypatch, tmp_path, offline_tmdb):
    pool = [f(10 + k, 4.3 - k * 0.01, "US", 2015, f"US dir {k}") for k in range(8)] + [f(50, 4.0, "US", THIS_YEAR, "New dir")]
    offline_tmdb.add(50)
    _setup(monkeypatch, tmp_path, pool)
    picks = autopilot.plan(3)
    assert 50 in [p["id"] for p in picks[:2]]
    new = next(p for p in picks if p["id"] == 50)
    assert new["new"] and "new on digital" in new["why"]


def test_a_new_film_not_out_digitally_yet_gets_no_lift(monkeypatch, tmp_path, offline_tmdb):
    pool = [f(10 + k, 4.3 - k * 0.01, "US", 2015, f"US dir {k}") for k in range(8)] + [f(50, 3.5, "US", THIS_YEAR, "New dir")]
    _setup(monkeypatch, tmp_path, pool)
    picks = autopilot.plan(3)
    assert 50 not in [p["id"] for p in picks]       # only camera copies exist before a digital release
    offline_tmdb.add(50)
    assert 50 in [p["id"] for p in autopilot.plan(3)]


def test_new_films_stop_being_owed_once_they_have_their_share():
    assert autopilot._owed_new(True, []) == 1.0
    assert autopilot._owed_new(True, [True] * 6 + [False] * 6) < 0       # half the recent picks were new: more than a quarter
    assert autopilot._owed_new(False, []) == 0.0


def test_a_watchlist_film_beats_a_slightly_higher_prediction(monkeypatch, tmp_path):
    a, b = f(1, 4.2, "US", 2001, "x"), {**f(2, 4.0, "US", 2003, "y"), "wl": True}
    _setup(monkeypatch, tmp_path, [a, b])
    assert [p["id"] for p in autopilot.plan(1, {**autopilot.DEFAULTS, "variety": 0.0})] == [2]


def _page(i, mu, page):
    return {**f(i, mu, "US", 2001, f"dir {i}"), "page": page, "ready": True}


def test_genre_page_films_face_the_star_floor(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [])
    monkeypatch.setattr(autopilot, "_pages", lambda: [_page(1, 2.6, 1.0), _page(2, 3.6, 0.5)])
    assert [p["id"] for p in autopilot.plan(3)] == [2]   # first on its page, but predicted 2.6: not added


def test_a_page_s_top_film_is_only_as_good_as_its_rating(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [])
    monkeypatch.setattr(autopilot, "_pages", lambda: [_page(1, 3.4, 1.0), _page(2, 4.6, 0.9)])
    assert [p["id"] for p in autopilot.plan(1, {**autopilot.DEFAULTS, "variety": 0.0})] == [2]


def test_stopped_early_means_early_and_not_just_last_night():
    now = 1_000_000_000
    old = now - 5 * 86400
    assert autopilot._stopped_early({"viewOffset": 4 * 60_000, "lastViewedAt": old}, now)
    assert not autopilot._stopped_early({"viewOffset": 45 * 60_000, "lastViewedAt": old}, now)    # well into it
    assert not autopilot._stopped_early({"viewOffset": 4 * 60_000, "lastViewedAt": now - 3600}, now)  # paused tonight
    assert not autopilot._stopped_early({"lastViewedAt": old}, now)


def test_films_you_stopped_early_are_remembered_and_never_fetched_again(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [f(5, 4.6, "US", 2000, "x"), f(6, 4.2, "US", 2001, "y")])
    autopilot._remember_abandoned({5: {"t": "Film 5", "y": 2000, "at": 1, "min": 4}})
    autopilot._remember_abandoned({5: {"t": "Film 5", "y": 2000, "at": 2, "min": 9}})   # kept as first seen
    assert autopilot.abandoned() == {5}
    assert [p["id"] for p in autopilot.plan(3)] == [6]


def test_the_library_scan_records_films_stopped_early_but_not_ones_finished(monkeypatch, tmp_path):
    monkeypatch.setattr(autopilot, "STATE", tmp_path / "ap.json")
    old = time.time() - 9 * 86400
    items = [{"title": "Left", "year": 2022, "Guid": [{"id": "tmdb://7"}], "viewOffset": 240_000, "lastViewedAt": old},
             {"title": "Done", "year": 2020, "Guid": [{"id": "tmdb://8"}], "viewOffset": 300_000, "lastViewedAt": old}]

    class P:
        def __init__(self, *a):
            pass

        def sections(self):
            return [{"id": "1", "type": "movie"}]

        def _get(self, path, **kw):
            if "history" in path:   # watched to the end once, then started again
                return {"MediaContainer": {"Metadata": [{"type": "movie", "title": "Done", "year": 2020}]}}
            if path.endswith("/all"):
                return {"MediaContainer": {"Metadata": items}}
            return {}
    from cinema.acquire import plex
    monkeypatch.setattr(plex, "Plex", P)
    monkeypatch.setattr(autopilot, "_on_disk", lambda m, roots: True)
    autopilot.library(force=True)
    assert autopilot.abandoned() == {7}
