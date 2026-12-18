import pytest

from cinema import genres, nextup


@pytest.mark.parametrize("g,kw,rr,want", [
    (["Drama", "Western"], [], -0.2, "Adventure"),
    (["Music", "Drama"], [], 0.2, "Music-driven"),
    (["Drama", "Thriller"], ["french resistance"], 0.1, "War"),
    (["Action", "Drama", "History"], [], 0.9, "History"),
    (["Comedy", "Crime", "Action"], ["buddy cop", "absurd"], 1.9, "In-your-face comedy"),
    (["Drama", "Comedy"], [], 0.0, "Dark comedy"),
    (["Action", "Crime", "Drama", "Thriller"], ["hostage"], 1.8, "Thriller"),
    (["Drama"], ["slow cinema"], -1.6, "Slow cinema"),
])
def test_one_sensible_genre_per_film(monkeypatch, g, kw, rr, want):
    monkeypatch.setattr(nextup, "_cat", lambda: {"m1": {"genres": g, "keywords": kw, "lang": "en"}})
    assert genres._genres_of(1, {1: rr}) == {want}
