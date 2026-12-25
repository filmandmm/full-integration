"""The recommender pages' hot paths keep their answers but stop redoing work (2026-12-25): register() and the title index
are worked out once per catalogue, territory words are compiled once, and the Letterboxd RSS isn't asked when no user
is set (it used to fetch letterboxd.com//rss/ on every page) nor again straight after it answered nothing."""
import itertools
import re
import types

import pytest

from cinema import nextup, rss, territories


def _has_reference(kw, *words):
    """territories._has as it was before its patterns were compiled once."""
    return any(re.search(r"(?<![a-z])" + re.escape(w), k) and (not w.isalpha() or re.search(re.escape(w) + r"(?![a-z])", k) or w.endswith(("philosoph", "metaphys", "hallucinat", "spiritual", "unemploy", "existential")))
               for k in kw for w in words)


def test_territory_words_match_exactly_as_before():
    keywords = ["husband", "band", "rock band", "godfather", "god", "philosophy", "philosopher", "hip-hop", "hip hop music",
                "unemployment", "dj", "djinn", "anti-god", "ex-cult member", "cults", "dreams", "dreamlike", "", "working class hero"]
    words = sorted({c for _, _, f in territories.T for c in f.__code__.co_consts if isinstance(c, str)}
                   | {"band", "god", "philosoph", "hip-hop", "dj", "cult", "dream", "working class", "unemploy"})
    assert len(words) > 60      # every word the territories use, plus a few edge cases
    for k, w in itertools.product(keywords, words):
        assert bool(territories._has([k], w)) == bool(_has_reference([k], w)), (k, w)
    assert territories._has(["rock band"], "band") and not territories._has(["husband"], "band")
    assert not territories._has(["godfather"], "god") and territories._has(["philosophy"], "philosoph")


def _cat(monkeypatch, cat):
    monkeypatch.setattr(nextup, "_cat", lambda: cat)


def test_register_is_worked_out_once_per_catalogue(monkeypatch):
    calls = []
    real = nextup._register
    monkeypatch.setattr(nextup, "_register", lambda c: calls.append(c) or real(c))
    film = {"genres": "['Action']", "keywords": "['car chase']", "runtime": 95, "lang": "en", "vote_count": 5000, "budget": 0}
    cat = {"m7": film}
    _cat(monkeypatch, cat)
    first = nextup.register(7)
    assert first is not None and nextup.register(7) == first and len(calls) == 1
    assert nextup.register(8) is None and nextup.register(8) is None and len(calls) == 2
    # a retrain swaps the catalogue: the film is worked out again from its new entry
    _cat(monkeypatch, {"m7": {**film, "genres": "['Drama']", "keywords": "['minimalism']"}})
    assert nextup.register(7) < first and len(calls) == 3


def test_title_index_is_built_once_per_catalogue(monkeypatch):
    cat = {"m1": {"media": "movie", "title": "Beast", "original_title": "Beast", "year": 2017},
           "m2": {"media": "tv", "title": "Beast", "year": 2018}}
    _cat(monkeypatch, cat)
    idx = nextup._title_index()
    assert idx == {"beast": [(2017, 1)]} and nextup._title_index() is idx
    _cat(monkeypatch, {"m3": {"media": "movie", "title": "Klute", "original_title": "Klute", "year": 1971}})
    assert nextup._title_index() == {"klute": [(1971, 3)]}


def test_rss_never_asks_letterboxd_without_a_user(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no user set, yet Letterboxd was asked")
    monkeypatch.setattr(rss.urllib.request, "urlopen", boom)
    monkeypatch.setattr(rss, "SETTINGS", types.SimpleNamespace(letterboxd_user=""))
    with pytest.raises(ValueError):
        rss.fetch()


def test_an_empty_rss_answer_is_kept_for_a_minute(monkeypatch):
    asked = []
    monkeypatch.setattr(rss, "fetch", lambda user=None: asked.append(1) or [])
    monkeypatch.setitem(nextup._C, "rss", None)
    monkeypatch.setitem(nextup._C, "rss_t", 0.0)
    assert nextup._from_rss() is None and nextup._from_rss() is None
    assert len(asked) == 1
    nextup._C["rss_t"] -= 61          # a minute on, it asks again
    nextup._from_rss()
    assert len(asked) == 2
