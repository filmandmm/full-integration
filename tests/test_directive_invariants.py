"""Generalised invariants from the recommendation directive (principles, not memorised titles).

Tests that need your built bundle are skipped on a machine without it."""
import pytest

from cinema import nextup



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


# The page invariants below run on the made-up sample viewer (tests/conftest.py: sample_pages), never on the owner's own
# bundle: they used to read the real viewing history and write the real Discover shown-list on every run on the PC,
# and were skipped everywhere else.

def test_discover_never_shows_watched_films_as_new(sample_pages):
    inv = sample_pages["inv"]
    seen, rated = set(inv["seen"]), set(inv["rated"])
    assert inv["lanes"]
    for L in inv["lanes"]:
        if L["seen"]:
            assert set(L["ids"]) <= rated   # rewatch row holds only films you've seen
        else:
            assert not set(L["ids"]) & seen


def test_no_film_twice_on_a_discover_page(sample_pages):
    ids = [i for L in sample_pages["inv"]["lanes2"] if not L["seen"] for i in L["ids"]]
    assert ids and len(ids) == len(set(ids))


def test_top_row_reaches_many_sides_of_your_taste(sample_pages):
    assert sample_pages["inv"]["top_coverage"] >= 8   # at least 8 of your 17 territories


def test_engaged_films_count_as_wins_whatever_the_stars(sample_pages):
    inv = sample_pages["inv"]
    eng = set(inv["engaged"])
    if not eng:
        pytest.skip("no engaged films recorded")
    assert eng <= set(inv["loved"]) | (eng - set(inv["vec"]))


def test_art_house_cannot_dominate_by_predicted_rating_alone(sample_pages):
    assert sample_pages["inv"]["art_share"] < 0.6


def test_watchlist_row_only_holds_unwatched_watchlist_films(sample_pages):
    inv = sample_pages["inv"]
    row = next((L for L in inv["lanes4"] if L["k"] == "wl"), None)
    if row:
        assert set(row["ids"]) <= set(inv["watchlist"]) and not set(row["ids"]) & set(inv["seen"])


def test_next_keeps_rewatches_apart_from_new_films(sample_pages):
    inv = sample_pages["inv"]
    assert inv["next_last"], "the sample has a last watch"
    seen, rated = set(inv["seen"]), set(inv["rated"])
    for x in inv["next_items"]:
        if x["lane"] == "rewatch":
            assert x["id"] in rated
        else:
            assert x["id"] not in seen and x["id"] != inv["next_last"]