"""The genre correction (2026-12-23): lately the model underrated action, comedy and sci-fi by about half a star."""
import numpy as np

from cinema import genrebias, validate


def test_misses_are_averaged_per_genre_and_shrunk_when_few():
    o = genrebias.offsets([["Action"], ["Action", "Comedy"], ["Drama"]] * 25, np.array([0.5, 0.5, 0.0] * 25), k=25)
    assert o["Action"] == 0.3333        # 50 films each missed by +0.5: 25 / (50 + 25)
    assert 0.1 < o["Comedy"] < o["Action"]   # fewer films, shrunk more
    assert o["Drama"] == 0.0


def test_a_film_moves_by_its_genres_average_and_never_more_than_half_a_star():
    off = {"Action": 0.3, "Drama": -0.1, "Wild": 2.0}
    s = genrebias.shift([["Action", "Drama"], ["Unknown"], [], ["Wild"]], off)
    assert np.allclose(s, [0.1, 0.0, 0.0, genrebias.MAX_SHIFT])
    assert not genrebias.shift([["Action"]], {}).any()


def test_learning_reads_the_misses_from_the_newest_ratings_only(monkeypatch):
    n = 400
    films = [{"genres": ["Action"] if i % 2 else ["Drama"]} for i in range(n)]
    y = np.where(np.arange(n) % 2, 4.0, 3.0)
    d = np.arange(n, dtype=float)
    seen = {}

    def fold(f, tune=True, seed=7):
        seen["te"] = f
        return {"out": {"mu": np.full(len(f), 3.0)}}
    monkeypatch.setattr(validate, "make_fold", lambda films, y, d, th, E, tr, te, off: te)
    monkeypatch.setattr(validate, "run_fold", fold)
    o = genrebias.learn(films, y, d, np.zeros(n), np.zeros((n, 2)), log=lambda m: None)
    assert seen["te"].min() >= 320                  # the newest 20%
    assert o["Action"] > 0.5 and o["Drama"] == 0.0


def test_too_few_ratings_learn_nothing():
    assert genrebias.learn([{}] * 50, np.ones(50), np.arange(50.0), np.zeros(50), np.zeros((50, 2))) == {}
