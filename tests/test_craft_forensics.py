"""Chemistry, taste over time, second looks and debriefs."""
from datetime import date, timedelta

import pytest

from craft_world import craft_db, film, world  # noqa: F401
from cinema.craft import forensics as F


def viewer(monkeypatch, films, ratings):
    """ratings: {film id: (stars, date, held-out prediction)}"""
    from cinema import nextup
    cat = {f"m{f['id']}": f for f in films}
    emb = {"pool": {"ids": [], "mu": []}, "rated": {i: {"id": i, "t": cat[f"m{i}"]["title"], "y": cat[f"m{i}"]["year"], "p": None, "r": r, "d": d, "oof": o}
                                                    for i, (r, d, o) in ratings.items()}}
    monkeypatch.setattr(nextup, "_cat", lambda: cat)
    monkeypatch.setattr(nextup, "_embeddings", lambda: emb)
    monkeypatch.setattr(nextup, "_seen", lambda: set(ratings))


def test_chemistry_needs_three_films_and_says_what_it_cannot_tell(world, monkeypatch):
    films = [film(i, f"F{i}", 2000 + i, 10, dop=20, editor=30) for i in range(1, 5)] + [film(i, f"G{i}", 2000 + i, 11, dop=20) for i in range(5, 7)] \
        + [film(i, f"H{i}", 2000 + i, 40 + i, dop=60 + i) for i in range(7, 20)]
    viewer(monkeypatch, films, {f["id"]: (4.5 if f["id"] < 5 else 3.0 if f["id"] % 2 else 2.0, "2024-01-01", 3.0) for f in films})
    r = F.chemistry()
    rows = {x["person_id"]: x for x in r["rows"]}
    assert set(rows) == {20, 30} and rows[20]["n"] == 4, "two films together aren't a pattern"
    assert rows[20]["separable"] and rows[20]["person_elsewhere"]["n"] == 2 and not rows[30]["separable"]
    assert all(x["ci"][0] <= x["effect"] <= x["ci"][1] and abs(x["effect"]) < 1.5 for x in r["rows"]) and "not a cause" in r["note"]
    assert [x["person_id"] for x in F.chemistry(role="editor")["rows"]] == [30]
    with pytest.raises(F.Invalid):
        F.chemistry(role="caterer")


def test_drift_sums_add_up(world, monkeypatch):
    films = [film(1, "A", 1999, 10, 80), film(2, "B", 2005, 11, 100), film(3, "C", 2005, 12, 160), film(4, "D", 2005, 13, 100)]
    viewer(monkeypatch, films, {1: (4.0, "2024-02-01", 3.0), 2: (2.0, "2024-08-09", 3.0), 3: (5.0, "2024-08-10", None), 4: (3.0, None, 3.0)})
    d = F.drift()
    assert d["quarters"] == ["2024Q1", "2024Q2", "2024Q3"] and d["undated"] == 1
    g = {x["label"]: x["cells"] for x in d["groups"]}
    assert g["All films"] == [[1, 4.0, 1, 1.0], None, [2, 7.0, 1, -1.0]] and g["under 90 min"][0][0] == 1 and g["2000s"][2][0] == 2


TODAY = date(2026, 6, 1)


def ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


def looks(monkeypatch, films, ratings, canon=()):
    from cinema.blindspots import canon as C
    from types import SimpleNamespace
    viewer(monkeypatch, films, ratings)
    monkeypatch.setattr(C, "load_canon", lambda: SimpleNamespace(films=[SimpleNamespace(tmdb_id=i) for i in canon]))
    return F.reevaluate(TODAY)


def test_context_catch_up_needs_every_part(world, monkeypatch):
    films = [film(i, f"F{i}", 2000 + i, 10 + i, dop=20) for i in range(1, 6)]
    later = {i: (4.5, ago(100), 4.0) for i in (2, 3, 4)}
    assert [x["id"] for x in looks(monkeypatch, films, {1: (3.0, ago(800), 3.0), **later})["context"]["items"]] == [1]
    for old in ((3.0, ago(700), 3.0), (2.0, ago(800), 3.0), (4.0, ago(800), 3.0)):
        assert looks(monkeypatch, films, {1: old, **later})["context"]["total"] == 0, old
    assert looks(monkeypatch, films, {1: (3.0, ago(800), 3.0), 2: later[2], 3: later[3]})["context"]["total"] == 0, "two loved films aren't three"
    assert looks(monkeypatch, films, {1: (3.0, ago(800), 3.0), 2: later[2], 3: later[3], 4: (4.5, ago(900), 4.0)})["context"]["total"] == 0, "one came first"


def test_deviation_only_for_films_held_up_as_great(world, monkeypatch):
    films = [film(i, f"F{i}", 2000 + i, 10 + i) for i in range(1, 5)] + [film(5, "Toon", 2005, 15, genres=("Animation",))]
    r = {1: (2.0, ago(9), 3.6), 2: (2.0, ago(9), 3.6), 3: (2.0, ago(9), 3.4), 4: (5.0, ago(9), 3.5), 5: (1.0, ago(9), 4.0)}
    d = looks(monkeypatch, films, r, canon=(1, 3, 4, 5))["deviation"]
    assert [(x["id"], x["gap"]) for x in d["items"]] == [(1, -1.6), (4, 1.5)], "2 isn't canon, 3 is only 1.4 off, 5 is an animation"


def copy_of(monkeypatch, grade, state="ready"):
    from cinema.craft import auditor
    monkeypatch.setattr(auditor, "library", lambda: [{"tmdb": 1, "rooms": [{"state": state, "grade": grade, "score": 85, "name": "Room", "confidence": "high"}]}])


def test_a_better_copy(world, craft_db, monkeypatch):
    films = [film(1, "F1", 2001, 11)]
    copy_of(monkeypatch, "B")
    (x,) = looks(monkeypatch, films, {1: (3.5, ago(9), 3.0)})["presentation"]["items"]
    assert x["text"] == "You now own a grade B copy; how you first saw it is unverified."
    assert looks(monkeypatch, films, {1: (4.5, ago(9), 3.0)})["presentation"]["total"] == 0
    row = {"tmdb": 1, "watched_on": "2026-01-02", "scores": {"sound_score": 4}, "tags": [], "note": "", "file_name": "a.mkv", "profile": "Room"}
    craft_db.add_debrief({**row, "file_grade": "D"})
    assert "was grade D" in looks(monkeypatch, films, {1: (3.5, ago(9), 3.0)})["presentation"]["items"][0]["text"]
    copy_of(monkeypatch, "B", "planned")
    assert looks(monkeypatch, films, {1: (3.5, ago(9), 3.0)})["presentation"]["total"] == 0, "a room that isn't set up can't show it to you"
    copy_of(monkeypatch, "C")
    assert looks(monkeypatch, films, {1: (3.5, ago(9), 3.0)})["presentation"]["total"] == 0


def test_a_debrief_is_kept_as_given(world, craft_db):
    r = F.save_debrief({"tmdb": 1, "scores": {k: 4 for k in F.SCORES}, "tags": ["rewatch_target", "fresh"], "note": " good ", "watched_on": "2026-01-02"})
    (d,) = F.debriefs()["items"]
    assert (d["id"], d["tags"], d["note"], d["film"]["t"], d["file_grade"]) == (r["id"], ["fresh", "rewatch_target"], "good", "Seen One", None)
    assert F.debriefs()["means"]["sound_score"] == {"n": 1, "mean": 4.0}


@pytest.mark.parametrize("bad", [{}, {"tmdb": "1", "scores": {"sound_score": 3}}, {"tmdb": 1}, {"tmdb": 1, "scores": {}}, {"tmdb": 1, "scores": {"plot": 3}},
                                 {"tmdb": 1, "scores": {"sound_score": 6}}, {"tmdb": 1, "scores": {"sound_score": 3.5}}, {"tmdb": 1, "scores": {"sound_score": True}},
                                 {"tmdb": 1, "scores": {"sound_score": 3}, "tags": ["bored"]}, {"tmdb": 1, "scores": {"sound_score": 3}, "tags": ["fresh", "fatigued"]},
                                 {"tmdb": 1, "scores": {"sound_score": 3}, "watched_on": "yesterday"}, {"tmdb": 1, "scores": {"sound_score": 3}, "watched_on": "2999-01-01"},
                                 {"tmdb": 1, "scores": {"sound_score": 3}, "note": 5}, {"tmdb": 1, "scores": {"sound_score": 3}, "profile_id": "x"}])
def test_a_debrief_that_makes_no_sense_is_refused(world, craft_db, bad):
    with pytest.raises(F.Invalid):
        F.save_debrief(bad)
    assert craft_db.debriefs() == []
