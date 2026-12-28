"""The reasons under Inspired picks say only what was measured: pace in its real direction, closeness as it is."""
import numpy as np
import pytest

from cinema import nextup, taste

LAST = {"id": 1, "t": "Last Film", "y": 2005, "c": ["US"], "g": ["Drama"], "kw": []}
CAND = {"id": 2, "t": "Next Film", "y": 1990, "c": ["KR"], "g": ["Drama"], "kw": [], "dir": ["Someone"], "ov": "A story."}


@pytest.fixture
def quiet(monkeypatch):
    """No catalogue, crew, crowd or shared themes, so each test switches on just the link it is about."""
    monkeypatch.setattr(nextup, "_cat", lambda: {})
    monkeypatch.setattr(nextup, "_kw_df", lambda: {})
    monkeypatch.setattr(nextup, "_people", lambda i: {})
    monkeypatch.setattr(nextup, "_crowd_recs", lambda i: [])
    monkeypatch.setattr(taste, "features", lambda i: set())


def reason(cand=CAND, kreg=(0.0, 0.0), rated=None, vec=None, a=(1.0, 0.0), b=(0.0, 1.0)):
    return nextup._connection(LAST, cand, 0.2, {"rated": rated or {}, "vec": vec or {}}, np.array(a), np.array(b), kreg, {})


@pytest.mark.parametrize("kreg, word", [((2.0, -0.5), "much slower"), ((1.2, 0.2), "slower"),
                                        ((-0.5, 2.0), "much faster"), ((0.2, 1.2), "faster")])
def test_shared_theme_names_the_real_pace_change(quiet, monkeypatch, kreg, word):
    monkeypatch.setattr(taste, "features", lambda i: {"concept:thematic.love_romance"})
    kind, why, _, short = reason(kreg=kreg)
    assert kind == "mirror"
    assert f"(South Korea, 1990) is {word}." in why and short == f"same theme (love and romance), {word}"


@pytest.mark.parametrize("to_last, to_next, said", [
    (0.90, 0.60, "closer to Last Film (90% theme match) than to Next Film (60%)"),
    (0.60, 0.90, "closer to Next Film (90% theme match) than to Last Film (60%)"),
    (0.70, 0.65, "about equally close to both (70% and 65% theme match)")])
def test_linking_film_is_only_called_equal_when_it_is(quiet, monkeypatch, to_last, to_next, said):
    monkeypatch.setattr(nextup, "details", lambda i: {"id": i, "t": "Loved"})
    monkeypatch.setattr(nextup, "_shared", lambda a, b: ["dread"])
    kind, why, *_ = reason(rated={9: {"id": 9, "t": "Loved", "r": 5.0}}, vec={9: np.array([to_last, to_next])})
    assert kind == "bridge" and said in why


def test_same_year_claims_no_contrast_or_unknown_country(quiet):
    kind, why, _, short = reason({**CAND, "y": 2005})
    assert kind == "year" and "similar in pace to Last Film" in why and short == "also from 2005 (South Korea)"
    _, why, _, short = reason({**CAND, "y": 2005, "c": []})
    assert "Next Film (2005)" in why and short == "also from 2005"


@pytest.mark.parametrize("overview, end", [("Who did it?", "it?"), ("x" * 300, "…"), ("Plain ending", "ending."), (None, "Last Film.")])
def test_one_closing_mark(quiet, overview, end):
    _, why, *_ = reason({**CAND, "y": 2005, "ov": overview})
    assert why.endswith(end)
