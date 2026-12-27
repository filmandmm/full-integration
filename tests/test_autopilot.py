from collections import Counter

from cinema.acquire import autopilot


def _setup(monkeypatch, tmp_path, pool):
    lib = {"n": 300, "tmdb": {1}, "keys": set(), "countries": Counter({"United States of America": 250, "France": 40}),
           "decades": Counter({2010: 200, 2020: 80}), "genres": Counter()}
    monkeypatch.setattr(autopilot, "STATE", tmp_path / "ap.json")
    monkeypatch.setattr(autopilot, "library", lambda force=False: lib)
    monkeypatch.setattr(autopilot, "_pool", lambda: pool)
    monkeypatch.setattr(autopilot, "_pages", lambda: [])
    monkeypatch.setattr(autopilot, "_excluded_ids", lambda: set())
    from cinema import nextup   # no bundle here: an unreadable seen-list now stops autopilot, so give it an empty one
    monkeypatch.setattr(nextup, "_seen", lambda: set())
    from cinema import guide
    monkeypatch.setattr(guide, "load", lambda: {"recs": {}, "avoid": {}})
    monkeypatch.setattr(autopilot.jobs, "list_jobs", lambda: [])
    from cinema import taste   # fake ids collide with real films; keep the user's real taste rules out of these tests
    monkeypatch.setattr(taste, "load", lambda: {"rules": [], "bad": [], "updated": None})


def f(i, mu, c, y, d, g=("Drama",)):
    return {"id": i, "t": f"Film {i}", "y": y, "mu": mu, "lo": mu - 1, "hi": mu + 1, "c": [c], "g": list(g), "dir": [d], "l": "xx"}


def test_variety_beats_a_slightly_higher_rating(monkeypatch, tmp_path):
    pool = [f(10 + k, 4.3 - k * 0.01, "US", 2015, f"US dir {k}") for k in range(8)] + [f(99, 4.1, "SN", 1968, "Sembène")]
    _setup(monkeypatch, tmp_path, pool)
    picks = autopilot.plan(3)
    assert 99 in [p["id"] for p in picks[:2]]
    assert "none in your Plex yet" in next(p for p in picks if p["id"] == 99)["why"]


def test_no_variety_follows_the_ratings(monkeypatch, tmp_path):
    pool = [f(10 + k, 4.3 - k * 0.01, "US", 2015, f"US dir {k}") for k in range(8)] + [f(99, 4.1, "SN", 1968, "Sembène")]
    _setup(monkeypatch, tmp_path, pool)
    picks = autopilot.plan(3, {**autopilot.DEFAULTS, "variety": 0.0})
    assert [p["id"] for p in picks] == [10, 11, 12]


def test_same_director_is_spread_out_and_library_films_skipped(monkeypatch, tmp_path):
    pool = [f(1, 4.9, "JP", 1973, "Ozu"), f(2, 4.6, "JP", 1979, "Ozu"), f(3, 4.5, "JP", 1971, "Ozu"),
            f(4, 4.2, "IT", 1970, "Antonioni")]
    _setup(monkeypatch, tmp_path, pool)
    picks = [p["id"] for p in autopilot.plan(2)]
    assert 1 not in picks                      # already in Plex (tmdb 1)
    assert picks[0] == 2 and picks[1] == 4     # not a second Ozu in a row


def test_quality_floor(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [f(5, 2.4, "US", 2000, "x")])
    assert autopilot.plan(3) == []


def test_films_on_a_removed_drive_do_not_count_as_in_plex(monkeypatch):
    m = lambda *f: {"Media": [{"Part": [{"file": x} for x in f]}]}
    monkeypatch.setattr(autopilot.os, "name", "nt")
    monkeypatch.setattr(autopilot.os.path, "splitdrive", lambda p: (p[:2], p[2:]))
    roots = {"D:": True, "E:": False}
    assert autopilot._on_disk(m(r"D:\a.mkv"), roots)
    assert not autopilot._on_disk(m(r"E:\a.mkv"), roots)
    assert autopilot._on_disk(m(r"E:\a.mkv", r"D:\a.mkv"), roots)


def test_autopilot_skips_films_played_in_plex(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [f(5, 4.6, "US", 2000, "x"), f(6, 4.2, "US", 2001, "y")])
    lib = autopilot.library()
    lib["watched_keys"] = {"film 5": {2001}, "film 6": {1950}}            # a year apart is the same film, 51 aren't
    assert [p["id"] for p in autopilot.plan(3)] == [6]
    lib["watched_keys"] = None                                            # the history couldn't be read: add nothing
    assert autopilot.plan(3) == []


def _sim_reference(a, b):
    """_sim as it was before plan() worked out each film's features once (2026-12-25)."""
    s = 0.0
    if set(a.get("dir") or []) & set(b.get("dir") or []):
        s += 1.0
    ca, cb = (a.get("c") or [None])[0], (b.get("c") or [None])[0]
    if ca and ca == cb and ca != "US":
        s += 0.45
    ya, yb = autopilot._year_int(a.get("y")), autopilot._year_int(b.get("y"))
    if ya and yb and ya // 10 == yb // 10:
        s += 0.3
    if a.get("l") and a.get("l") == b.get("l"):
        s += 0.2
    ga, gb = set(a.get("g") or []), set(b.get("g") or [])
    if ga and gb:
        s += 0.5 * len(ga & gb) / len(ga | gb)
    return s


def test_sim_on_precomputed_features_matches_the_original_formula():
    import itertools
    import random
    rnd = random.Random(7)
    pick = lambda xs: rnd.choice(xs)  # noqa: E731
    films = [{"dir": pick([[], None, ["A"], ["B"], ["A", "C"]]), "c": pick([[], None, ["US"], ["FR"], ["FR", "US"]]),
              "y": pick([None, "", 0, 1968, 1975, "1979", "2024-05-01", 2021.0, "n/a"]), "l": pick([None, "", "en", "fr"]),
              "g": pick([[], None, ["Drama"], ["Drama", "Crime"], ["Horror"]])} for _ in range(60)]
    films.append({})   # history entries may lack every field
    for a, b in itertools.product(films, repeat=2):
        assert autopilot._sim(a, b) == _sim_reference(a, b)


def test_each_pick_steers_away_from_the_one_before_it(monkeypatch, tmp_path):
    # 11 and 12 share a director, decade and genre: once 11 is picked, 13 (a little lower rated, unlike 11) goes next
    pool = [f(11, 4.40, "DE", 1975, "Same"), f(12, 4.39, "DE", 1976, "Same"), f(13, 4.30, "DE", 1995, "Other", ("Comedy",))]
    _setup(monkeypatch, tmp_path, pool)
    assert [p["id"] for p in autopilot.plan(2)] == [11, 13]


def test_autopilot_skips_sequels_with_unseen_prequels(monkeypatch, tmp_path):
    from cinema import nextup
    fake_cat = {
        "m100": {"title": "The Accountant", "year": 2016, "media": "movie", "collection": "The Accountant Collection"},
        "m101": {"title": "The Accountant²", "year": 2025, "media": "movie", "collection": "The Accountant Collection"},
        "m200": {"title": "Original Film", "year": 1990, "media": "movie"},
        "m201": {"title": "Original Film 2", "year": 1995, "media": "movie"},
        "m300": {"title": "Standalone", "year": 2020, "media": "movie"},
    }
    pool = [
        {**f(101, 4.5, "US", 2025, "Dir A"), "t": "The Accountant²"},
        {**f(201, 4.4, "US", 1995, "Dir B"), "t": "Original Film 2"},
        {**f(300, 4.2, "FR", 2020, "Dir C"), "t": "Standalone"},
    ]
    _setup(monkeypatch, tmp_path, pool)
    monkeypatch.setattr(nextup, "_cat", lambda: fake_cat)
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    assert [p["id"] for p in autopilot.plan(3)] == [300]
    # Once the first film is seen, the sequel becomes eligible
    monkeypatch.setattr(nextup, "seen_strict", lambda: {100, 200})
    assert set(p["id"] for p in autopilot.plan(3)) == {101, 201, 300}
