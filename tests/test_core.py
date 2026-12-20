import json

import numpy as np
import pandas as pd
import pytest
import scipy.sparse as sp

from cinema import lexicon
from cinema.features import Col, list_tiebreak_offsets
from cinema.ingest import film_key, norm_title, read_list
from cinema.models import GroupRidge, ShrunkGroupMean, causal_mean
from cinema.tmdb import score_candidate


def test_norm_title_and_key():
    assert norm_title("Amélie") == "amelie"
    assert norm_title("Mission: Impossible – Fallout") == "mission impossible fallout"
    assert film_key("Brothers & Sisters", 2001) == "brothers and sisters|2001"


def test_read_list(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("Letterboxd list export v7\nDate,Name,Tags,URL,Description\n2024-01-09,Lynch Ranked,\"a, b\",https://boxd.it/x,\n\n"
                 "Position,Name,Year,URL,Description\n1,Inland Empire,2006,https://boxd.it/a,\n2,Lost Highway,1997,https://boxd.it/b,\n")
    L = read_list(p)
    assert L["title"] == "Lynch Ranked"
    assert [i["position"] for i in L["items"]] == [1, 2]
    assert L["items"][0]["key"] == "inland empire|2006"


def test_tiebreak_offsets_only_break_ties():
    lists = [{"personal": True, "items": [{"position": i + 1, "key": k} for i, k in enumerate("abcd")]}]
    off = list_tiebreak_offsets(lists, {"a": 4.0, "b": 4.0, "c": 3.0, "d": 4.0}, spread=0.2)
    assert off["a"] == pytest.approx(0.2) and off["d"] == pytest.approx(-0.2) and off["b"] == pytest.approx(0.0)
    assert "c" not in off  # no tie to break


def test_causal_mean_uses_only_the_past():
    d = np.array([0, 10, 20, 30], float)
    y = np.array([5, 5, 1, 1], float)
    m = causal_mean(d, y, np.array([15.0]), half_life_days=1e9, prior_n=0)
    assert m[0] == pytest.approx(5.0)


def test_shrinkage_pulls_small_groups_toward_zero():
    groups = [["a"]] * 20 + [["b"]] * 1
    resid = np.r_[np.full(20, 1.0) + np.random.default_rng(0).normal(0, .5, 20), [1.0]]
    eb = ShrunkGroupMean().fit(groups, resid, tau2=0.25)
    assert abs(eb.effects["b"][0]) < abs(eb.effects["a"][0])


def test_group_ridge_scale_is_block_penalty():
    rng = np.random.default_rng(1)
    X = sp.csr_matrix(rng.normal(size=(200, 4)))
    y = X @ np.array([1.0, 1.0, 0.0, 0.0]) + rng.normal(0, .1, 200)
    cols = [Col(f"c{i}", "A" if i < 2 else "B", "l", "T1", "") for i in range(4)]
    loose = GroupRidge(cols, alpha=50, scales={"A": 10}).fit(X, y)
    tight = GroupRidge(cols, alpha=50, scales={"A": 0.1}).fit(X, y)
    assert abs(loose.coef_[0]) > abs(tight.coef_[0])


def test_lexicon_scores_and_evidence():
    s = lexicon.score(["surrealism", "dream", "grief"], ["Drama"])
    assert s[("atmosphere", "surreal_dream")] > 0.8
    assert s[("thematic", "grief_loss")] > 0.6
    assert s[("formal", "long_take")] == 0
    assert lexicon.evidence(["surrealism", "cat"], "atmosphere", "surreal_dream") == ["surrealism"]


def test_matching_prefers_exact_title_and_year():
    a = score_candidate("Solaris", "1972", {"title": "Solaris", "release_date": "1972-03-20", "vote_count": 900})
    b = score_candidate("Solaris", "1972", {"title": "Solaris", "release_date": "2002-11-27", "vote_count": 2000})
    assert a > b


def test_feedback_validation(tmp_path, monkeypatch):
    from cinema import dataset
    monkeypatch.setattr(dataset, "FEEDBACK_FILE", tmp_path / "fb.jsonl")
    n = dataset.append_feedback([
        {"type": "rate", "tmdb_id": 1, "rating": 4.5},
        {"type": "rate", "tmdb_id": 2, "rating": 4.3},      # not a half-star
        {"type": "rate", "tmdb_id": "3", "rating": 4},       # id not int
        {"type": "drop_table", "tmdb_id": 4},                # unknown type
        {"type": "not_interested", "tmdb_id": 5, "reason": "Too slow"},
    ])
    assert n == 2
    assert dataset.dismissed_ids() == {5: "Too slow"}


def test_paid_plugins_refuse_without_approval(monkeypatch):
    from cinema.plugins import registry

    class Paid:
        name, cost = "paid", "paid-external"
        def features(self, films): return {}
    registry.register("paid", Paid)
    with pytest.raises(PermissionError):
        registry.run_provider("paid", [])                  # not enabled
    monkeypatch.setattr(registry.SETTINGS, "enabled_plugins", ["paid"])
    with pytest.raises(PermissionError):
        registry.run_provider("paid", [])                  # enabled but no explicit approval
    assert all(c.active is False for c in registry.CAPABILITIES if c.cost != "free")


def test_movielens_factors_and_features(tmp_path, monkeypatch):
    """Synthetic MovieLens: two taste clusters. Films in the same cluster must get similar vectors,
    and the feature space must expose them as a 'cf' block."""
    from cinema import movielens
    from cinema.features import FeatureSpace
    d = tmp_path / "ml-test"; d.mkdir()
    rng = np.random.default_rng(0)
    rows = []
    for u in range(300):
        likes_a = u % 2 == 0
        for m in range(40):
            in_a = m < 20
            r = 4.5 if in_a == likes_a else 1.5
            rows.append((u, m, float(np.clip(r + rng.normal(0, .3), .5, 5))))
    pd.DataFrame(rows, columns=["userId", "movieId", "rating"]).to_csv(d / "ratings.csv", index=False)
    pd.DataFrame({"movieId": range(40), "imdbId": range(40), "tmdbId": [1000 + m for m in range(40)]}).to_csv(d / "links.csv", index=False)
    monkeypatch.setattr(movielens, "ML_DIR", tmp_path)
    monkeypatch.setattr(movielens, "FACTORS", tmp_path / "f.npz")
    F = movielens.build_factors(k=4, log=lambda *a: None)
    assert len(F) == 40
    same = F[1000] @ F[1001]; diff = F[1000] @ F[1030]
    assert same > 0.8 and diff < 0.2
    film = lambda i: {"id": i, "title": "x", "year": "2000", "genres": [], "countries": [], "lang": "en", "keywords": [],
                      "companies": [], "crew": {}, "cast": [], "vote_avg": 7, "vote_count": 100, "runtime": 100,
                      "overview": f"story of topic{i % 5} and theme{i % 4} with motif{i % 3}", "tagline": "", "collection": None}
    films = [film(1000 + i) for i in range(40)]
    fs = FeatureSpace(cf_factors=F)
    fs.fit(films, np.zeros(40))
    X, cols = fs.transform(films, np.zeros(40))
    assert sum(c.block == "cf" for c in cols) == 5


def test_graph_features_never_use_the_films_own_rating():
    from cinema.features import FeatureSpace
    films = [{"id": 1}, {"id": 2}, {"id": 3}]
    graph = {1: [(1, 1.0), (2, 1.0)], 2: [(1, 1.0)], 3: [(1, 0.5)]}     # includes a self-link 1 -> 1
    fs = FeatureSpace()
    fs.fit_graph(films, np.array([5.0, 1.0, 3.0]), graph)
    # in-links to film 1 come only from films 2 and 3, never from itself
    assert sorted(w for _, w in fs.graph_index[1]) == [0.5, 1.0]
    # changing film 1's own rating changes its in-link feature only through the training mean
    a = fs.graph_feats([{"id": 1}])[0]
    fs.fit_graph(films, np.array([2.0, 1.0, 3.0]), graph)
    b = fs.graph_feats([{"id": 1}])[0]
    shift = np.mean([5.0, 1.0, 3.0]) - np.mean([2.0, 1.0, 3.0])          # mean drop -> residuals rise
    assert b[0] - a[0] == pytest.approx(shift * 1.5 / (1.5 + 2.0))
    # out-link features skip the self-link too
    assert b[4] == pytest.approx(np.log1p(1.0))


def _film(i, title, year="2000", rt=100, genres=("Drama",), kw=(), votes=500, dirs=((1, "A"),), companies=()):
    return {"id": i, "media": "movie", "title": title, "year": year, "runtime": rt, "genres": list(genres),
            "keywords": list(kw), "vote_count": votes, "crew": {"director": [list(d) for d in dirs]},
            "companies": list(companies), "countries": ["US"], "cast": []}


def test_pool_rules_keep_films_and_drop_non_films():
    from cinema.poolrules import Rules
    seen = _film(1, "Kill Bill: Vol. 1", rt=111, dirs=((7, "QT"),))
    cat = {f"m{f['id']}": f for f in [
        seen,
        _film(2, "Kill Bill: The Whole Bloody Affair", rt=247, dirs=((7, "QT"),)),
        _film(3, "Kill Bill: Vol. 2", rt=137, dirs=((7, "QT"),)),                     # a sequel is a real film
        _film(4, "A Short", rt=20),
        _film(5, "Some Show: Season 2 Finale", rt=90),
        _film(6, "Band Live", genres=("Music", "Documentary"), kw=("concert film",)),
        _film(7, "Celebrity Story", genres=("Documentary",), kw=("biographical documentary",), dirs=((9, "X"),)),
        _film(8, "Sans Soleil", genres=("Documentary",), kw=("essay film",), dirs=((9, "X"),)),
        _film(9, "Streetcar", kw=("filmed theater",)),
        _film(10, "The Kingdom", rt=275, companies=("DR", "SVT")),
        _film(11, "Satantango", rt=439, dirs=((5, "Tarr"),)),
        _film(12, "Obscure Gem", votes=25),
    ]}
    R = Rules(cat, watched_ids={1})
    why = {f["title"]: R.reason_excluded(f) for f in cat.values()}
    assert why["Kill Bill: The Whole Bloody Affair"].startswith("re-edit")
    assert why["Kill Bill: Vol. 2"] is None
    assert why["A Short"] and why["Some Show: Season 2 Finale"] == "television"
    assert why["Band Live"] and why["Celebrity Story"] == "conventional documentary"
    assert why["Sans Soleil"] is None and why["Streetcar"] == "filmed stage production"
    assert why["The Kingdom"].startswith("television") and why["Satantango"] is None
    assert why["Obscure Gem"] is None                                    # few votes is fine
    assert R.reason_excluded(cat["m4"], on_watchlist=True)               # shorts never, even if saved
    assert R.reason_excluded(cat["m7"], on_watchlist=True) is None       # a saved documentary is fine
    assert R.reason_excluded(cat["m2"], on_watchlist=True).startswith("re-edit")   # ...but never re-edits


def test_favorites_rank_steady_above_erratic_and_need_four_films():
    from cinema import favorites
    def f(i, d):
        return {"id": i, "title": f"f{i}", "year": "2000", "crew": {"director": [[d, f"D{d}"]]}, "cast": [],
                "vote_avg": 7.0, "vote_count": 100, "runtime": 100, "genres": [], "countries": [], "keywords": []}
    films = [f(i, 1) for i in range(4)] + [f(10 + i, 2) for i in range(4)] + [f(20 + i, 3) for i in range(3)] + [f(30 + i, 4) for i in range(6)]
    y = np.array([4.5] * 4 + [5, 5, 5, 3] + [5] * 3 + [3] * 6, float)
    rated = pd.DataFrame({"key": [str(x["id"]) for x in films], "n_views": 1, "review": "",
                          "view_date": pd.date_range("2020-01-01", periods=len(films))})
    out = favorites.build(films, y, rated, np.full(len(y), 3.5), np.full(len(y), 3.5), {}, [], set())
    rows = {r["name"]: r for r in out["roles"]["director"]["rows"]}
    assert "D3" not in rows                                   # three films: not ranked
    assert rows["D1"]["mean"] == rows["D2"]["mean"] == 4.5
    assert rows["D1"]["score"] > rows["D2"]["score"]          # same average, steadier ranks higher
    assert rows["D1"]["rank"] == 1 and out["roles"]["director"]["bottom"][0] == 4
