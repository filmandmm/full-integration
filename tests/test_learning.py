"""Points 4 and 5 of the 2026-12-21 review: the lists you use are scored by what you rated afterwards, and the
catalogue keeps itself current."""
import json
import time
from datetime import date

import numpy as np
import pandas as pd
import pytest

from cinema import fresh, nextup, shown
from cinema.acquire import store

NOW = time.mktime((2026, 12, 20, 21, 0, 0, 0, 0, -1))
DAY = 86400


def _rated(*rows):
    return pd.DataFrame([{"tmdb_id": i, "rating": r, "last_watch": pd.Timestamp(d), "rating_date": d, "media_type": "movie"}
                         for i, r, d in rows])


def _film(i, mu=3.5, **kw):
    return {"id": i, "mu": mu, **kw}


def test_lists_are_scored_by_what_you_rated_afterwards():
    shown.note([("Next: Close match", _film(1, 3.0)), ("Next: Close match", _film(2)), ("Discover: Moods", _film(1, 3.4))], 3.2, NOW)
    shown.note([("Next: Close match", _film(1, 4.2))], 3.2, NOW + 2 * DAY)              # shown again, better forecast
    shown.note([("Next: Close match", _film(1, 1.0))], 3.2, NOW + 9 * DAY)              # after you watched it: doesn't count
    r = shown.outcomes(_rated((1, 4.5, "2026-12-24"), (2, 5.0, "2026-12-01"), (9, 3.0, "2026-12-23")))
    L = {x["list"]: x for x in r["lists"]}
    assert L["Next: Close match"] == {"list": "Next: Close match", "shown": 2, "rated": 1, "avg": 4.5, "liked": 1.0,
                                      "lift": round(1.3 / 9, 3), "error": 0.3}           # film 2 was rated before it was shown
    assert L["Discover: Moods"]["error"] == 1.1
    assert r["all"]["rated"] == 1 and r["own"] == {"rated": 1, "avg": 3.0, "liked": 0.0}


def test_a_film_watched_the_evening_it_was_shown_counts():
    shown.note([("Discover: Tonight", _film(5))], 3.0, NOW)
    assert shown.outcomes(_rated((5, 4.0, "2026-12-20")))["all"]["rated"] == 1


def test_only_the_first_showing_of_a_day_is_kept():
    shown.note([("A", _film(1, 3.0))], 3.0, NOW)
    shown.note([("A", _film(1, 4.0))], 3.0, NOW + 60)
    assert [(r["tmdb"], r["mu"]) for r in shown._rows()] == [(1, 3.0)]


def test_autopilot_history_counts_from_the_start():
    store.save_autopilot(shown._db(), {"history": [{"tmdb": 7, "t": NOW, "mu": 3.6}, {"tmdb": 8, "t": NOW}]})
    r = shown.outcomes(_rated((7, 4.5, "2026-12-22"), (8, 2.0, "2026-12-22")))
    x = r["lists"][0]
    assert x["list"] == "Autopilot" and x["rated"] == 2 and x["error"] == 0.9            # film 8 had no forecast


def test_pages_name_their_lists_and_leave_rewatches_out(monkeypatch):
    monkeypatch.setattr(shown, "_avg", lambda: 3.1)
    shown.page("next", {"items": [_film(1, lane="similar"), _film(2, lane="rewatch")]})
    shown.page("discover", {"secs": [["moods", "Moods"]], "lanes": [{"sec": "moods", "items": [_film(3)]},
                                                                    {"sec": "lists", "seen": True, "items": [_film(4)]}]})
    shown.page("genre", {"label": "Horror", "recs": [_film(100 + i) for i in range(150)]})
    shown.page("find", {"item": _film(5)})
    shown.page("next", {"items": [_film(6, lane="flip")]}, owned=True)
    got = {}
    for r in shown._rows():
        got.setdefault(r["list"], []).append(r["tmdb"])
    assert len(got.pop("Genre: Horror")) == shown.GENRE_TOP
    assert got == {"Next: Close match": [1], "Discover: Moods": [3], "Discover: Search and surprise": [5], "In my Plex": [6]}


def test_a_broken_database_never_breaks_a_page(monkeypatch):
    monkeypatch.setattr(shown, "_db", lambda: (_ for _ in ()).throw(OSError("gone")))
    monkeypatch.setattr(shown, "_avg", lambda: 3.1)
    shown.page("next", {"items": [_film(1, lane="similar")]})


def test_a_row_moves_up_only_on_clear_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(shown, "PATHS", type("P", (), {"out": tmp_path})())
    monkeypatch.setattr(shown, "_C", {"t": None, "d": {}})
    usual = ["similar", "inspired", "flip"]
    assert shown.best_first(usual) == usual                                               # nothing scored yet

    def lists(**kw):
        shown.save({"lists": [{"list": f"Next: {shown.NEXT[k]}", "rated": n, "lift": v} for k, (n, v) in kw.items()]})
        shown._C["t"] = None
        return shown.best_first(usual)
    assert lists(similar=(20, 0.0), inspired=(20, 0.1), flip=(20, 0.5)) == ["flip", "similar", "inspired"]
    assert lists(similar=(20, 0.0), inspired=(20, 0.1), flip=(5, 0.9)) == usual           # five films prove nothing
    assert lists(similar=(20, 0.0), inspired=(20, 0.2), flip=(20, 0.2)) == usual          # too close to call


# ---------------------------------------------------------------- the catalogue

class Api:
    """20 films a page; ids 1..45 in 2026, one in 2025."""
    calls = 0

    def __init__(self):
        self.asked, self.gone = [], set()

    def discover(self, max_age_days=30, **q):
        assert max_age_days < 1 and q["sort_by"] == "vote_count.desc"
        ids = {2026: range(1, 46), 2025: [500]}.get(q["primary_release_year"], [])
        return [{"id": i, "vote_count": 1000 - i, "vote_average": 7.0, "popularity": 1.0} for i in ids][(q["page"] - 1) * 20:q["page"] * 20]

    def movie(self, i, max_age_days=None):
        self.asked.append((i, max_age_days))
        return None if i in self.gone else {"id": i, "title": f"F{i}", "release_date": "2026-05-01", "vote_count": 3, "vote_average": 5.0}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(fresh, "PATHS", type("P", (), {"state": tmp_path})())
    return tmp_path


def _rec(i, rel, **kw):
    return {"id": i, "media": "movie", "title": "old", "release_date": rel, "vote_count": 10, "vote_avg": 6.0, **kw}


def test_new_films_join_and_votes_move(home):
    today = date(2026, 12, 21)
    old = 90 * 1000 + today.toordinal() % fresh.SLICES
    cat = {"m1": _rec(1, "2026-05-01", imdb_rating=7.7), "m500": _rec(500, "2025-02-01"), "m600": _rec(600, "2026-01-01"),
           f"m{old}": _rec(old, "1980-01-01"), f"m{old + 1}": _rec(old + 1, "1980-01-01"), "t9": {"id": 9, "media": "tv"}}
    (home / "candidates.json").write_text(json.dumps(["m777"]))
    api = Api(); api.gone = {500}
    r = fresh.update(api, cat, today, log=lambda m: None)
    assert r["new_films"] == 44 and r["seen"] == 46
    assert cat["m1"]["vote_count"] == 999 and cat["m1"]["title"] == "F1" and cat["m1"]["imdb_rating"] == 7.7
    assert cat["m500"]["title"] == "old" and cat["m500"]["vote_count"] == 500             # details unavailable: record kept
    ages = dict(api.asked)
    assert ages[600] == fresh.RECENT_DAYS and ages[old] == fresh.OLD_DAYS and old + 1 not in ages
    have = json.loads((home / "candidates.json").read_text())
    assert "m777" in have and "m45" in have and "m500" in have and "m600" not in have     # 600 has no following


def test_a_damaged_candidate_list_is_left_for_a_full_rebuild(home):
    (home / "candidates.json").write_text("[broken")
    fresh.update(Api(), {}, date(2026, 12, 21), log=lambda m: None)
    assert (home / "candidates.json").read_text() == "[broken"


def test_new_releases_need_fewer_votes():
    rel = lambda days: {"release_date": str(date.fromordinal(date.today().toordinal() - days))}
    assert nextup.findable({**rel(60), "vote_count": 60}) and not nextup.findable({**rel(60), "vote_count": 59})
    assert nextup.findable({**rel(400), "vote_count": 105}) and not nextup.findable({**rel(400), "vote_count": 60})
    assert not nextup.findable({**rel(900), "vote_count": 149}) and not nextup.findable({"vote_count": 149})


def test_the_catalogue_is_read_again_after_a_retrain(tmp_path, monkeypatch):
    from cinema import catalog
    monkeypatch.setattr(catalog, "CATALOG_FILE", tmp_path / "films.json.gz")
    monkeypatch.setattr(nextup, "_C", {**nextup._C, "cat": None, "cat_t": None, "cat_look": 0.0})
    catalog.save_catalog({"m1": {"vote_count": 1}})
    first = nextup._cat()
    assert first["m1"]["vote_count"] == 1
    catalog.save_catalog({"m1": {"vote_count": 222222}})
    import os
    os.utime(catalog.CATALOG_FILE, (1, 1))
    assert nextup._cat() is first                          # looked at once a minute, not on every call
    nextup._C["cat_look"] = 0.0
    assert nextup._cat()["m1"]["vote_count"] == 222222
    catalog.CATALOG_FILE.write_bytes(b"half written")
    nextup._C["cat_look"] = 0.0
    assert nextup._cat()["m1"]["vote_count"] == 222222     # unreadable: the copy in memory stays
    from cinema.acquire import jobs
    assert jobs._catalog() is nextup._cat()                # one copy for the whole app


def test_choices_are_made_on_several_windows(monkeypatch):
    from cinema import validate
    d = np.arange(100.0)
    wins = validate._inner_windows(d, np.arange(100))
    assert len(wins) == 3 and all(d[a].max() < d[b].min() for a, b in wins)
    gain = [0.001]

    def run_fold(f, half_life=None, **kw):
        return {"metrics": {"E ensemble (M1+M2+kNN)": {"mae": 0.75 - (gain[0] if half_life == 365 else 0)}}}
    monkeypatch.setattr(validate, "make_fold", lambda *a: None)
    monkeypatch.setattr(validate, "run_fold", run_fold)
    pick = lambda: validate.select_half_life(None, None, d, None, None, np.arange(100), log=lambda m: None)[0]
    assert pick() is None                                  # a gain this small is luck
    gain[0] = 0.01
    assert pick() == 365
