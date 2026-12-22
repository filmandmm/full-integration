"""Autopilot's picks and safeguards: what it may never fetch, when it must hold still, and what it may never overwrite."""
import json
from collections import Counter

import pytest

from cinema import nextup, taste
from cinema.acquire import autopilot as A
from cinema.acquire import hold, jobs, store


def film(i, t="Film", y=2001, **k):
    return {"id": i, "t": f"{t} {i}", "y": y, "mu": 4.0, "lo": 3.0, "hi": 5.0, "c": ["US"], "g": ["Drama"], "l": "en", "dir": [f"d{i}"], **k}


@pytest.fixture
def ap(monkeypatch, tmp_path):
    lib = {"n": 9, "tmdb": set(), "watched": set(), "watched_keys": {}, "keys": set(), "countries": Counter(US=9), "decades": Counter(),
           "genres": Counter()}
    monkeypatch.setattr(A, "library", lambda force=False: lib)
    monkeypatch.setattr(A, "_pages", lambda: [])
    monkeypatch.setattr(A, "OLD", tmp_path / "old.json")
    monkeypatch.setattr(A, "FILL", tmp_path / "fill.json")
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    monkeypatch.setattr(A, "_kind", lambda i: "Action")
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    monkeypatch.setattr(nextup, "feedback_ids", lambda types: set())
    monkeypatch.setattr(taste, "STATE", tmp_path / "taste.json")
    monkeypatch.setattr(taste, "features", lambda i: set())
    from cinema import guide
    monkeypatch.setattr(guide, "load", lambda: {"recs": {}, "avoid": {}})
    lib["use"] = lambda *films: monkeypatch.setattr(A, "_pool", lambda: list(films))
    return lib


def ids(n=9):
    return {p["id"] for p in A.plan(n)}


def test_banned_kinds_are_never_picked_even_without_a_profile_rule(ap, monkeypatch):
    ap["use"](film(901), film(902, g=["Animation", "Action"]), film(903, g=["Adventure", "Family"]), film(904, c=["IN"], l="hi"),
              film(905, c=["GB", "IN"]), film(906), film(A.RRR, c=["IN"], l="te"), film(908, "WrestleMania"), film(909, vc=12))
    monkeypatch.setattr(taste, "features", lambda i: {"combo:modern-superhero"} if i == 906 else set())
    monkeypatch.setattr(nextup, "_cat", lambda: {"m906": {"keywords": ["superhero", "based on comic"]}})
    assert ids() == {901, 905, A.RRR}
    taste.save({"rules": [{"id": "a", "key": "genre:Animation", "label": "Animation", "w": 1}], "notes": [], "bad": []})
    assert 902 in ids()                                 # you asked for more of it


def test_nothing_is_added_while_the_profile_rules_cant_be_read(ap):
    ap["use"](film(901))
    assert ids() == {901}
    taste.STATE.write_text("{broken")
    assert ids() == set() and "Profile rules" in A._T["blind"]
    (A.FILL).write_text(json.dumps([{"id": 5, "t": "Listed", "y": 1990}]))
    with pytest.raises(RuntimeError):
        A._next_listed({"history": []})
    taste.add_rule("genre:Horror", -1)                  # saving rules again makes them whole
    assert ids() == {901}


def test_a_bad_suggestion_leaves_your_list_too(ap):
    A.FILL.write_text(json.dumps([{"id": 5, "t": "Bad", "y": 1990}, {"id": 6, "t": "Good", "y": 1990}]))
    taste.save({"rules": [], "notes": [], "bad": [{"id": 5, "t": "Bad"}]})
    assert A._next_listed({"history": []})["id"] == 6


def test_films_on_an_unplugged_drive_and_films_you_cancelled_stay_away(ap, monkeypatch):
    ap["use"](film(1), film(2), film(3), film(4))
    ap["away"] = {1}
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [{"id": "a", "tmdb": 2, "status": "cancelled"}, {"id": "b", "tmdb": 3, "status": "asking"}])
    assert ids() == {4}
    A.OLD.write_text("{broken")
    assert ids() == set()


def test_library_remembers_films_on_an_unplugged_drive(monkeypatch):
    from cinema.acquire import plex
    rows = [{"title": t, "year": 1990, "Guid": [{"id": f"tmdb://{i}"}]} for i, t in ((1, "Here"), (2, "Away"))]
    answers = {"/library/sections/1/all": {"MediaContainer": {"Metadata": rows}}}
    monkeypatch.setenv("PLEX_TOKEN", "x")
    monkeypatch.setattr(plex.Plex, "sections", lambda self: [{"id": "1", "type": "movie", "paths": []}])
    monkeypatch.setattr(plex.Plex, "_get", lambda self, p, **k: answers.get(p, {}))
    monkeypatch.setattr(A, "_on_disk", lambda m, roots: m["title"] == "Here")
    monkeypatch.setitem(A._T, "lib", None)
    monkeypatch.setitem(A._T, "lib_t", 0.0)
    lib = A.library(force=True)
    assert lib["tmdb"] == {1} and lib["away"] == {2} and ("away", 1990) in lib["keys"]


def test_a_coproduction_counts_for_its_own_country():
    assert A._home_first(["FR", "US"], "en")[0] == "US"               # Terminator 2
    assert A._home_first(["BE", "FR"], "fr")[0] == "FR"
    assert A._home_first(["SN"], "wo") == ["SN"]


def test_english_language_films_lead_even_when_plex_is_full_of_them(ap):
    far = ["FR", "IT", "JP", "KR", "ES", "SE", "DK", "PL", "TH", "IR"]
    ap["use"](*[film(100 + k) for k in range(20)], *[film(200 + k, c=[far[k % 10]], l="xx") for k in range(20)])
    got = [i < 200 for i in (p["id"] for p in A.plan(20))]
    assert 9 <= sum(got) <= 15


@pytest.fixture
def stepping(ap, monkeypatch):
    ap["use"](film(901))
    got, drive = [], {"free": 9000, "used": 1.0, "coming": 0.0}
    monkeypatch.setattr(A, "load", lambda: type("S", (), {"missing": lambda s: []})())
    monkeypatch.setattr(A, "_free_gb", lambda: drive["free"])
    monkeypatch.setattr(A, "_used_tb", lambda: drive["used"])
    monkeypatch.setattr(A, "_coming_tb", lambda: drive["coming"])
    monkeypatch.setattr(A.jobs, "submit", lambda i, *a, **k: got.append(i) or {"id": str(i)})
    A.update_settings({"enabled": True, "target_tb": 8.5, "min_free_gb": 1500})
    return drive, got


@pytest.mark.parametrize("drive_is, says", [
    ({"free": None, "used": None}, "can't be read"),
    ({"free": 1700, "used": 6.0, "coming": 0.16}, "paused"),          # films on their way already need that room
    ({"free": 1580, "used": 6.0}, "paused"),                          # the largest copy would go under 1.5 TB
    ({"free": 9000, "used": 8.45}, "done")])                          # and past 8.5 TB here
def test_the_drive_limits_hold_for_the_largest_copy(stepping, drive_is, says):
    drive, got = stepping
    drive.update(drive_is)
    assert says in A.step() and not got
    drive.update(free=3000, used=6.0, coming=0.0)
    A.step()
    assert got == [901]


def test_a_copy_of_unknown_size_never_slips_under_the_cap(monkeypatch):
    big = "Film.2001.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-GRP"
    cands = [{"title": big, "hash": "a", "size": 0, "seeders": 9}, {"title": big + "X", "hash": "b", "size": 30e9, "seeders": 9}]
    monkeypatch.setattr(jobs.sources, "search_all", lambda s, f, log=None: ([dict(c) for c in cands], {}))
    s = type("S", (), {"torbox_key": "", "min_seeders": 0, "max_resolution": 2160, "max_size_gb": 120})()
    assert [c["hash"] for c in jobs.find_candidates(s, {"title": "Film", "year": 2001}, max_gb=35)[0]] == ["b"]


def test_a_film_already_in_the_folder_is_never_written_over(monkeypatch, tmp_path):
    s = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": True})()
    name = "Film.2001.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-GRP"
    j = {"id": "x", "title": "Film", "year": 2001, "tmdb": 1, "torbox_id": 1, "chosen": {"title": name},
         "files": [{"id": 1, "name": f"{name}/{name}.mkv", "short_name": f"{name}.mkv", "size": 500_000_000}]}
    have = jobs._dest(j, s, j["files"][0])
    have.parent.mkdir()
    have.write_bytes(b"your film")
    monkeypatch.setattr(jobs, "fetch", lambda *a, **k: pytest.fail("copied over it"))
    with pytest.raises(RuntimeError, match="was kept"):
        jobs._copy_files(j, s, None)
    assert have.read_bytes() == b"your film"


def test_pause_all_holds_while_the_switch_cant_be_read(monkeypatch):
    real = store.get_kv
    store.set_kv(store.db_for(hold.FILE), "meta", hold.KEY, 0.0)

    def locked(*a, **k):
        raise OSError("database is locked")
    monkeypatch.setattr(store, "get_kv", locked)
    assert hold.on()
    monkeypatch.setattr(store, "get_kv", real)
    hold._S["again"] = 0
    assert not hold.on()                                              # readable again, and it was never paused
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})
    monkeypatch.setattr(store, "get_kv", locked)
    hold.switch(True)                                                 # pressing Pause meanwhile is saved
    assert real(store.db_for(hold.FILE), "meta", hold.KEY) > 0


def test_a_busy_seen_file_is_never_replaced_by_the_latest_fifty(monkeypatch, tmp_path):
    monkeypatch.setattr(nextup, "LIVE", tmp_path / "live.json")
    nextup._remember({1, 2, 3})
    real = type(nextup.LIVE).read_text

    def busy(self, *a, **k):
        if self.name == "live.json":
            raise PermissionError("in use")
        return real(self, *a, **k)
    monkeypatch.setattr(type(nextup.LIVE), "read_text", busy)
    nextup._remember({4})
    monkeypatch.setattr(type(nextup.LIVE), "read_text", real)
    assert nextup._live_file() == {1, 2, 3}
    nextup._remember({4})
    nextup.LIVE.write_text("[1, 2")                                   # damaged: the copy before the last write is used
    assert nextup._live_file() == {1, 2, 3}


def test_seen_strict_refuses_when_a_record_of_seen_films_cant_be_read(monkeypatch, tmp_path):
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": {}})
    monkeypatch.setattr(nextup, "_from_rss", lambda: None)
    monkeypatch.setattr(nextup, "_watched_ids", lambda: {1})
    monkeypatch.setattr(A, "library", lambda force=False: {"watched": set()})
    monkeypatch.setattr(nextup, "LIVE", tmp_path / "live.json")
    monkeypatch.setitem(nextup._C, "_live_err", "")                   # put back afterwards
    nextup._C.pop("_wids_err", None)
    assert 1 in nextup.seen_strict()
    nextup.LIVE.mkdir()                                               # there, but it can't be opened
    with pytest.raises(RuntimeError):
        nextup.seen_strict()


def test_a_missing_letterboxd_export_isnt_seen_nothing(monkeypatch, tmp_path):
    for k in ("_wids", "_wids_err"):
        nextup._C.pop(k, None)
    monkeypatch.setattr(nextup, "PATHS", type("P", (), {"raw": tmp_path})())
    nextup._watched_ids()
    assert "_wids_err" in nextup._C
    nextup._C.pop("_wids_err", None)


def test_lists_of_the_same_length_keep_their_own_blocked_films(monkeypatch, tmp_path):
    monkeypatch.setattr(taste, "STATE", tmp_path / "t.json")
    monkeypatch.setattr(taste, "features", lambda i: {"genre:Horror"} if i == 3 else set())
    monkeypatch.setitem(taste._C, "adjc", {})
    taste.add_rule("genre:Horror", -3)
    assert taste.pool_adjustments([1, 2])["blocked"] == []
    assert taste.pool_adjustments([1, 3])["blocked"] == [3]
