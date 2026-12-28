"""A small made-up catalogue for the Craft Studio tests: invented films and people, no network, no real state."""
from __future__ import annotations

import pytest


def film(i, title, y, director, rt=100, lang="en", genres=("Drama",), **crew):
    return {"id": i, "media": "movie", "title": title, "original_title": title, "year": str(y), "release_date": f"{y}-05-01", "runtime": rt,
            "lang": lang, "genres": list(genres), "countries": ["US" if lang == "en" else "FR"], "keywords": ["secret plot word"], "adult": False,
            "overview": f"SPOILER about {title}", "tagline": f"TAGLINE of {title}", "vote_count": 5000, "vote_avg": 7.0, "budget": 0, "poster": None,
            "companies": [], "collection": None, "cast": [],
            "crew": {"director": [[p, f"Person {p}"] for p in ([director] if isinstance(director, int) else director)],
                     **{r: [[p, f"Person {p}"] for p in ([v] if isinstance(v, int) else v)] for r, v in crew.items()}}}


FILMS = [
    film(1, "Seen One", 2001, 10, dop=20),
    film(2, "Slow Lamp", 2002, 11, 100, dop=20, editor=30),
    film(3, "Quick Lamp", 2004, 12, 95, dop=20, genres=("Comedy",)),
    film(4, "Same Boss", 2005, 11, 90, dop=20, editor=30),            # same director as 2
    film(5, "Toon Lamp", 2006, 13, 90, dop=20, genres=("Animation",)),
    film(6, "Family Lamp", 2006, 14, 90, dop=20, genres=("Family",)),
    film(7, "Short Lamp", 2007, 15, 30, dop=20),
    film(8, "Lampe", 2008, 16, 120, "fr", dop=20, editor=31),
    film(9, "Blocked Lamp", 2009, 17, 100, dop=20),
    film(10, "Many Hands", 2010, [18, 19, 40], 100, dop=20),           # an anthology
    film(11, "Far Away", 2015, 41, 110, editor=31, composer=50),
    film(12, "Farther", 2016, 42, 105, composer=50),
    film(13, "Alone", 2017, 43, 100),
    film(14, "Concert Lamp", 2011, 44, 100, dop=20) | {"keywords": ["concert film"]},
]
BAD = {1, 5, 6, 7, 9, 14}                 # seen, animation, family, a short, blocked by the Profile, a concert


@pytest.fixture
def craft_db(tmp_path, monkeypatch):
    from cinema.craft import bitstream, db, programmer
    monkeypatch.setattr(db, "FILE", tmp_path / "craft_lab.sqlite")
    monkeypatch.setattr(bitstream, "_S", {"thread": None, "now": None})
    monkeypatch.setattr(bitstream, "start", lambda force=False: None)          # no worker in tests unless one is asked for
    monkeypatch.setattr(programmer, "_C", {})
    yield db
    db.close_all()


@pytest.fixture
def world(craft_db, monkeypatch):
    from cinema import explore, nextup, taste
    from cinema.craft import programmer
    cat = {f"m{f['id']}": f for f in FILMS}
    pool = [f["id"] for f in FILMS if f["id"] != 1]
    emb = {"pool": {"ids": pool, "mu": [3.0 + i / 20 for i in range(len(pool))]},
           "rated": {1: {"id": 1, "t": "Seen One", "y": "2001", "r": 5.0, "oof": 4.0, "d": "2024-01-01", "p": None}}}
    monkeypatch.setattr(nextup, "_cat", lambda: cat)
    monkeypatch.setattr(nextup, "_embeddings", lambda: emb)
    monkeypatch.setattr(nextup, "_seen", lambda: {1})
    monkeypatch.setattr(nextup, "register", lambda i: {2: -0.5, 3: 1.6, 8: 0.1}.get(i, 0.8))
    monkeypatch.setattr(nextup, "_tone", lambda fe: 0.0)
    monkeypatch.setattr(taste, "features", lambda i: set())
    monkeypatch.setattr(taste, "load", lambda: {"rules": [], "updated": 1, "bad": []})
    monkeypatch.setattr(taste, "pool_adjustments", lambda ids: {"blocked": [9], "adj": {}})
    monkeypatch.setattr(explore, "_watchlist", lambda: set())
    monkeypatch.setattr(programmer, "_graph", lambda: {12: {13: .5}, 13: {12: .5}})
    return emb
