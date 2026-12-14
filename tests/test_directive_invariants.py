"""Generalised invariants from the recommendation directive (principles, not memorised titles).

Tests that need your built bundle are skipped on a machine without it."""
import numpy as np
import pytest

from cinema import nextup
from cinema.config import PATHS

needs_bundle = pytest.mark.skipif(not PATHS.bundle.exists(), reason="no built bundle on this machine")


def _rows(rs, start="2026-01-01"):
    return {i: {"id": i, "t": f"f{i}", "r": r, "d": f"2026-01-{i + 1:02d}"} for i, r in enumerate(rs)}


def test_a_streak_you_enjoyed_is_not_a_rut(monkeypatch):
    # five-plus films of one genre that all landed must never trigger recovery
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": _rows([4, 4.5, 4, 4, 3.5, 4, 4.5, 4] + [3.4] * 20)})
    hist = _rows([3.4] * 20 + [4, 4.5, 4, 4, 3.5, 4, 4.5, 4])
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": hist})
    assert not nextup.rut_state()["rut"]


def test_a_run_of_disappointments_is_a_rut(monkeypatch):
    hist = _rows([3.5] * 20 + [2, 4, 2.5, 1, 3, 2, 2, 4])
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": hist})
    assert nextup.rut_state()["rut"]


def test_one_film_cannot_make_a_genre_rule(monkeypatch):
    # creative affiliation: a person/feature that appears in fewer than 3 of your films carries no effect
    from cinema import genres
    films = [(1, 5.0), (2, 2.0), (3, 3.0), (4, 3.0)]
    monkeypatch.setattr(genres, "_keys", lambda tid: {"person:Only Once"} if tid == 1 else {"kw:common"})
    assert all(k != "person:Only Once" for k, _, _ in genres._effects(films, 3.25))


@needs_bundle
def test_discover_never_shows_watched_films_as_new():
    from cinema import explore
    d = explore.lanes("invariant")
    seen = nextup._seen()
    for L in d["lanes"]:
        ids = [x["id"] for x in L["items"]]
        if L.get("seen"):
            assert all(i in nextup._embeddings()["rated"] for i in ids)   # rewatch row holds only films you've seen
        else:
            assert not set(ids) & seen


@needs_bundle
def test_no_film_twice_on_a_discover_page():
    from cinema import explore
    ids = [x["id"] for L in explore.lanes("invariant2")["lanes"] if not L.get("seen") for x in L["items"]]
    assert len(ids) == len(set(ids))


@needs_bundle
def test_top_row_reaches_many_sides_of_your_taste():
    from cinema import explore, territories
    top = explore.lanes("invariant3")["lanes"]
    row = next(L for L in top if L["k"] == "top")
    assert territories.coverage([x["id"] for x in row["items"]]) >= 8   # at least 8 of your 17 territories


@needs_bundle
def test_engaged_films_count_as_wins_whatever_the_stars():
    from cinema import appetite
    eng = set(appetite.judgment().get("engaged", []))
    if not eng:
        pytest.skip("no engaged films recorded")
    assert eng <= set(appetite.model()["loved"]) | (eng - set(nextup._embeddings()["vec"]))


@needs_bundle
def test_art_house_cannot_dominate_by_predicted_rating_alone():
    from cinema import appetite
    P = nextup._embeddings()["pool"]
    _, rel = appetite.relative(P["ids"], P["E"], np.asarray(P["mu"]))
    top = np.argsort(-rel)[:300]
    art = sum((nextup.register(int(P["ids"][i])) or 0) < 0.4 for i in top)
    assert art / 300 < 0.6


@needs_bundle
def test_watchlist_row_only_holds_unwatched_watchlist_films():
    from cinema import explore
    row = next((L for L in explore.lanes("invariant4")["lanes"] if L["k"] == "wl"), None)
    if row:
        ids = {x["id"] for x in row["items"]}
        assert ids <= explore._watchlist() and not ids & nextup._seen()


@needs_bundle
def test_next_keeps_rewatches_apart_from_new_films():
    r = nextup.report()
    if not r.get("last"):
        pytest.skip("no last watch")
    seen = nextup._seen()
    for x in r["items"]:
        if x.get("lane") == "rewatch":
            assert x["id"] in nextup._embeddings()["rated"]
        else:
            assert x["id"] not in seen and x["id"] != r["last"]["id"]
