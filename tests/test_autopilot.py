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
