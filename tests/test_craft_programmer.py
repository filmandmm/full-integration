"""Double bills, chains, the attention filter and the dossier, on a made-up catalogue."""
import json

import pytest

from craft_world import BAD, craft_db, world  # noqa: F401
from cinema.craft import programmer as P


def ids(x):
    """Every film id anywhere in an answer's cards."""
    if isinstance(x, dict):
        return ({x["id"]} if "genres" in x and "id" in x else set()).union(*(ids(v) for v in x.values()), set())
    return set().union(*(ids(v) for v in x), set()) if isinstance(x, list) else set()


def test_every_hard_exclusion_holds(world):
    assert set(P.eligible()) == {f for f in world["pool"]["ids"]} - BAD


def test_no_answer_ever_recommends_an_excluded_film(world):
    for mode in P.MODES:
        assert not ids(P.double_bills(400, mode)) & BAD, mode
    assert not ids(P.route(400)) & BAD
    got = P.chain(1)
    assert got["films"][0]["seen"] and not ids(got["films"][1:]) & BAD
    assert not ids(P.path(2, 12)) & (BAD - {1})


def test_a_seen_film_added_to_your_history_drops_out_at_once(world, monkeypatch):
    from cinema import nextup
    assert 3 in P.eligible()
    monkeypatch.setattr(nextup, "_seen", lambda: {1, 3})
    assert 3 not in P.eligible()


def test_double_bill_sums_links_and_limits(world):
    r = P.double_bills(240, "lineage", 20)
    assert r["pairs"]
    for p in r["pairs"]:
        a, b = p["first"], p["second"]
        assert p["total_min"] == a["rt"] + 20 + b["rt"] <= 240 and p["spare_min"] == 240 - p["total_min"]
        assert not P.directors(a["id"]) & P.directors(b["id"]), "never two films by one director"
        link = p["links"][0]
        assert link["type"] == "crew" and all(link["person_id"] in {x for ps in P.crew(P.record(i)).values() for x, _ in ps} for i in (a["id"], b["id"]))
    assert P.double_bills(200, "lineage", 20)["pairs"] == [], "95 + 100 + 20 doesn't fit in 200"
    assert all(p["sub_min"] == 0 for p in P.double_bills(400, "lineage", max_sub_min=0)["pairs"])


def test_an_anthology_links_nothing(world):
    assert P.craft_in_common(2, 10) == {} and 10 not in ids(P.double_bills(400, "lineage"))


def test_two_films_of_one_series_are_not_a_double_bill(world):
    P.record(2)["collection"] = P.record(3)["collection"] = [7, "Lamps"]
    try:
        assert not P.may_pair(2, 3) and P.may_pair(3, 8)
    finally:
        P.record(2)["collection"] = P.record(3)["collection"] = None


def test_the_palate_cleanser_comes_second(world, monkeypatch):
    monkeypatch.setattr(P, "tone", lambda i: 1.0 if i == 3 else -0.5)
    (p,) = P.double_bills(300, "formal_plus_palate_cleanser")["pairs"]
    assert (p["first"]["id"], p["second"]["id"]) == (2, 3)
    (q,) = P.double_bills(230, "shared_craft_opposite_tone")["pairs"][:1]
    assert q["contrast"]["tone"][0] * q["contrast"]["tone"][1] < 0


def test_building_around_a_film(world):
    assert {8} <= set.intersection(*({p["first"]["id"], p["second"]["id"]} for p in P.double_bills(400, "lineage", with_film=8)["pairs"]))
    with pytest.raises(P.Unknown):
        P.double_bills(400, with_film=999)
    with pytest.raises(P.Invalid):
        P.double_bills(400, with_film=5)


def test_a_path_names_every_credit(world):
    r = P.path(2, 12)
    assert [f["id"] for f in r["films"]] == [2, 8, 11, 12]
    assert [x["person_id"] for x in r["links"]] == [20, 31, 50] and [x["years_apart"] for x in r["links"]] == [6, 7, 1]
    last = P.path(11, 13)
    assert [x["type"] for x in last["links"]] == ["crew", "graph"], "the graph is used where no credit helps"
    assert not P.path(2, 12, longest=2)["found"]


def test_a_chain_never_repeats_a_director_or_a_person(world):
    r = P.chain(2, 6)
    dirs = [d for f in r["films"] for d in P.directors(f["id"])]
    people = [x["person_id"] for x in r["links"] if x["type"] == "crew"]
    assert len(dirs) == len(set(dirs)) and len(people) == len(set(people)) and len(r["films"]) > 2


def test_route_filters_and_says_what_is_measured(world, monkeypatch):
    assert ids(P.route(96)) == {3, 4}
    assert ids(P.route(400, load="none")) == {3, 4, 10, 11, 12, 13}, "English only, and of director 11's two films the better predicted one"
    assert ids(P.route(400, want_pace="slow")) == {2, 8} and P.route(400)["items"][0]["pace"]["basis"].startswith("estimated")
    lampe = next(i for i in P.route(400)["items"] if i["id"] == 8)
    assert lampe["load"]["basis"] == "estimated from pace and genre" and lampe["dark"]["basis"] == "unverified"
    own = {"subs": {"words_per_film_min": 80, "wpm": 200, "cps": 17, "no_subs_pct": 40}, "deep": {"shot_median_s": 2.0, "dark_pct": 70, "hdr_scale": False},
           "rooms": [{"state": "ready", "grade": "C", "score": 70, "name": "Room"}]}
    monkeypatch.setattr(P, "_measured", lambda i: own if i == 8 else None)
    assert 8 not in ids(P.route(400, load="medium")) and 8 in ids(P.route(400, want_pace="fast")) and 8 not in ids(P.route(400, avoid_dark=True))
    assert ids(P.route(400, min_grade="C")) == {8} and ids(P.route(400, min_grade="B")) == set()


def test_plex_only_says_when_plex_cant_be_read(world, monkeypatch):
    from cinema.acquire import autopilot
    monkeypatch.setattr(autopilot, "owned_unwatched", lambda: {2, 5})
    assert P.eligible("plex_only") == [2], "an animation you own is still never suggested"
    monkeypatch.setattr(P, "_measured", lambda i: {"facts": {"blank_pct": 90}})
    assert P.eligible("plex_only") == [], "nor a copy that's mostly empty"

    def away():
        raise ConnectionError("away")
    monkeypatch.setattr(autopilot, "owned_unwatched", away)
    with pytest.raises(ConnectionError):
        P.eligible("plex_only")


def test_the_dossier_gives_nothing_away(world):
    d = P.dossier(2)
    s = json.dumps(d)
    assert "SPOILER" not in s and "TAGLINE" not in s and "secret plot word" not in s
    cam = next(p for p in d["people"] if p["role"] == "cinematographer")
    assert [(a["t"], a["r"]) for a in cam["anchors"]] == [("Seen One", 5.0)]
    assert "unverified" in d["original_ratio"] and not d["owned"] and "sound mixer" in d["missing_roles"]
    with pytest.raises(P.Unknown):
        P.dossier(999)
