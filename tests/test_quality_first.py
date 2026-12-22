"""2026-12-21: where a film comes from doesn't matter, "i want the highest quality always". A copy that is easier to
get replaces the one picked only when nothing is lost, and a film stuck in TorBox's queue looks for such a copy."""
import os
import sqlite3
import time
import zipfile

import pytest

from cinema import backup
from cinema.acquire import jobs, release, sources, store

GB = 1e9
R4 = "Film.1995.2160p.UHD.BluRay.REMUX.DV.HDR.HEVC.TrueHD.7.1-FraMeSToR"
R1 = "Film.1995.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-{}"
E4 = "Film.1995.2160p.UHD.BluRay.DV.HDR.x265.TrueHD-{}"


def c(title, gb, h=None, **kw):
    return {"title": title, "size": gb * GB, "hash": h or title, "seeders": 20, "source": "x", **kw}


def tl(title, gb, h=None, **kw):
    return c(title, gb, h, private=True, torrent_url="http://example-host/a.torrent", tracker="TorrentLeech", **kw)


@pytest.mark.parametrize("best, other, ok", [
    (c(R1.format("KRaLiMaRKo"), 30), c(R1.format("HiFi"), 28), True),                  # both the untouched disc, both trusted
    (c(R1.format("FraMeSToR"), 30), c(R1.format("HiFi"), 28), False),                  # a group he named stays ahead
    (c(R1.format("HiFi"), 30), c(R1.format("Nobody"), 30), False),                     # a group we don't know
    (c(R1.format("HiFi"), 30), c("Film.1995.1080p.BluRay.x264.DTS-HD.MA-CtrlHD", 25), False),   # remux -> encode
    (c(R4, 40), c(R1.format("FraMeSToR"), 30), False),                                 # 4K -> 1080p
    (c(R4, 40), c("Film.1995.2160p.UHD.BluRay.REMUX.HDR.HEVC.TrueHD.7.1-FraMeSToR", 40), False),    # loses Dolby Vision
    (c(R1.format("HiFi"), 30), c(R1.format("KRaLiMaRKo"), 15), False),                 # half the size: not the same disc
    (c(R1.format("HiFi"), 30), c(R1.format("KRaLiMaRKo"), 48), False),                 # nor one of the big ones by itself
    (c(E4.format("CtrlHD"), 25), c("Film.1995.2160p.UHD.BluRay.DV.HDR.x265.DDP5.1-CtrlHD", 25), False),   # lossy sound
    (c(E4.format("CtrlHD"), 25), c("Film.1995.2160p.WEB-DL.DV.HDR.H265.TrueHD-CtrlHD", 25), False),       # Blu-ray -> web
    (c(R1.format("HiFi"), 30), c("Film.1995.Directors.Cut.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-HiFi", 30), False),
    (c("Film.1995.Directors.Cut.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-HiFi", 30), c(R1.format("HiFi"), 30), False),
    (c(R1.format("HiFi"), 30), c("Film.Noir.1995.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-HiFi", 30), False),    # another film
    (c(R1.format("HiFi"), 30), c("Film.1995.GERMAN.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-HiFi", 30), False),
])
def test_as_good_gives_nothing_up(best, other, ok):
    assert release.as_good(other, best) is ok


def test_titles_with_years_and_other_names_are_still_the_same_film():
    f = release._film
    assert f("Blade.Runner.2049.2017.2160p.REMUX") == ("bladerunner2049", 2017)
    assert f("2001.A.Space.Odyssey.1968.1080p.BluRay") == ("2001aspaceodyssey", 1968)
    assert f("Cross of Iron AKA Steiner 1977 2160p") == f("Cross.of.Iron.1977.1080p.BluRay")
    assert f("The Wild Bunch 1969 Directors Cut 1080p")[0] == "wildbunch"


def test_the_easiest_copy_of_the_same_quality_is_picked():
    pick = tl(R1.format("KRaLiMaRKo"), 30, "tl")
    shared, dead = c(R1.format("HiFi"), 29, "pub"), c(R1.format("HiFi"), 29, "dead", seeders=1)
    ready = c(R1.format("decibeL"), 28, "ready", cached=True)
    small = c("Film.1995.1080p.BluRay.x264-YTS", 2, "small", cached=True)
    order = lambda *cs: [x["hash"] for x in release.prefer_instant(list(cs))]
    assert order(pick, small, shared, ready) == ["ready", "tl", "small", "pub"]
    assert order(pick, small, shared) == ["pub", "tl", "small"]          # public: nothing to seed for days
    assert order(pick, small, dead) == ["tl", "small", "dead"]           # hardly shared: may never finish
    assert order(tl(R4, 40, "tl"), small, shared, ready)[0] == "tl"      # only TorrentLeech has the better copy: take it


class TB:
    def __init__(self, ready=()):
        self.ready, self.deleted = set(ready), []

    def cached(self, hashes):
        return {h for h in hashes if h in self.ready}

    def delete_queued(self, qid):
        self.deleted.append(qid)


def _stuck(**kw):
    pick, alt = tl(R1.format("KRaLiMaRKo"), 30, "tl"), c(R1.format("HiFi"), 29, "alt", seeders=2)
    j = {"id": "s", "tmdb": 1, "title": "Film", "year": 1995, "status": "torbox", "created": 1, "log": [], "torbox_queued": 7,
         "torbox_hash": "tl", "candidates": [pick, c("Film.1995.1080p.WEB-DL.H264-FLUX", 8, "web"), alt], "chosen": dict(pick), **kw}
    jobs._JOBS["s"] = j
    return j


def test_a_film_stuck_in_torboxs_queue_takes_a_ready_copy_as_good():
    j = _stuck()
    j["seed_key"] = store.track_torrent(jobs._db(), job_id="s", hash_="tl", name="x", tracker="TorrentLeech", private=True,
                                        required_seed_hours=240)
    q = {"id": 7, "hash": "tl"}
    assert not jobs._switch(j, None, TB(ready=["web"]), q)               # ready, but a lesser copy: keep waiting
    tb = TB(ready=["web", "alt"])                                        # ready now, though it wasn't when searched
    assert jobs._switch(j, None, tb, q)
    assert tb.deleted == [7] and j["status"] == "adding" and j["candidates"][0]["hash"] == "alt"
    assert [x["hash"] for x in j["candidates"]] == ["alt", "tl", "web"] and "chosen" not in j
    assert "never started" in store.torrents(jobs._db(), "s")[0]["freed_why"]      # it owes its tracker nothing


@pytest.mark.parametrize("kw, queued", [
    ({"pick": "tl"}, {"id": 7, "hash": "tl"}),                           # you chose this release
    ({"upgrade": ["x"]}, {"id": 7, "hash": "tl"}),
    ({}, {"id": 8, "hash": "other"}),                                    # found by name: maybe another film's torrent
    ({}, None),
    ({"stalled": ["alt"]}, {"id": 7, "hash": "tl"}),                     # that copy already failed once
    ({"switched": [{"hash": "alt", "title": "x"}]}, {"id": 7, "hash": "tl"}),
])
def test_when_a_stuck_film_must_stay_put(kw, queued):
    j, tb = _stuck(**kw), TB(ready=["alt"])
    assert not jobs._switch(j, None, tb, queued)
    assert tb.deleted == [] and j["status"] == "torbox"


def test_nothing_changes_when_torbox_wont_let_go_of_the_queued_copy():
    j, tb = _stuck(), TB(ready=["alt"])
    tb.delete_queued = lambda q: (_ for _ in ()).throw(RuntimeError("already started"))
    assert not jobs._switch(j, None, tb, {"id": 7, "hash": "tl"})
    assert j["status"] == "torbox" and j["candidates"][0]["hash"] == "tl"


def test_a_stuck_film_searches_again_but_not_all_the_time(monkeypatch):
    j, n = _stuck(candidates=[tl(R1.format("KRaLiMaRKo"), 30, "tl")]), []
    monkeypatch.setattr(jobs, "film_info", lambda *a: {})
    big = c("Film.1995.2160p.UHD.BluRay.REMUX.HEVC.DTS-HD.MA-HiFi", 70, "big")
    found = [[big], [big, c(R1.format("HiFi"), 29, "new")]]
    monkeypatch.setattr(jobs, "find_candidates", lambda *a, **k: (n.append(1), ([{**x, "score": 1.0} for x in found[len(n) - 1]], {}))[1])
    q = {"id": 7, "hash": "tl"}
    assert not jobs._switch(j, None, TB(ready=["big"]), q, search=True)          # over 50 GB: never without asking
    assert not jobs._switch(j, None, TB(ready=["new"]), q, search=True) and len(n) == 1
    j["searched_again"] = time.time() - jobs.SEARCH_EVERY - 1
    assert jobs._switch(j, None, TB(ready=["new"]), q, search=True) and j["candidates"][0]["hash"] == "new"


def test_a_ready_film_doesnt_wait_behind_stuck_ones(monkeypatch):
    monkeypatch.setattr(jobs, "_room", lambda s: 500 * GB)
    monkeypatch.setattr(jobs, "_HOLD", {"a", "b", "c"})
    monkeypatch.setattr(jobs, "TB_MAX", 3)                                # all three places are taken
    monkeypatch.setattr(jobs, "_WAIT", {})
    monkeypatch.setattr(jobs, "_SPACE", {})
    j = {"id": "r", "tmdb": 1, "status": "adding", "created": 9, "log": [], "candidates": [c("F", 20, cached=True)]}
    jobs._JOBS["r"] = j
    jobs._take_turn(j)
    assert "r" in jobs._HOLD


def _line(monkeypatch, js, tb, room=500 * GB):
    """These films wait, every runner is taken, and TorBox answers with ``tb``. Returns the ids started past the cap."""
    from types import SimpleNamespace
    for n, v in (("_HOLD", set()), ("_WAIT", {}), ("_SPACE", {}), ("_READY", set()), ("_RUNNERS", [jobs.MAX_RUNNERS]),
                 ("_PENDING", [j["id"] for j in js]), ("_JOBS", {j["id"]: j for j in js})):
        monkeypatch.setattr(jobs, n, v)
    monkeypatch.setattr(jobs, "_room", lambda s: room)
    monkeypatch.setattr(jobs, "load", lambda: SimpleNamespace(torbox_key="k"))
    monkeypatch.setattr(jobs, "TorBox", type("T", (), {"__new__": lambda cls, key: tb, "ready": staticmethod(lambda t: t["done"])}))
    began = []
    monkeypatch.setattr(jobs, "start", lambda i, now=False: (began.append(i), now)[1])
    jobs.start_ready()
    return began


def _adding(i, *cands, **kw):
    return {"id": i, "tmdb": i, "title": i, "status": "adding", "created": 1, "log": [], "candidates": list(cands), **kw}


def test_ready_films_start_even_when_waiting_films_fill_every_runner(monkeypatch):
    pick, alt = tl(R1.format("KRaLiMaRKo"), 30, "tl"), c(R1.format("HiFi"), 29, "alt", seeders=2)
    web = c("Film.1995.1080p.WEB-DL.H264-FLUX", 8, "web")
    js = [_adding("own", tl("F", 30, "own")), _adding("as_good", {**pick, "hash": "tl2"}, web, alt),
          _adding("lesser", {**pick, "hash": "tl3"}, web), _adding("picked", {**pick, "hash": "tl4"}, alt, pick="tl4"),
          _adding("failed_before", {**pick, "hash": "tl5"}, alt, stalled=["alt"]),
          _stuck(id="stuck"), _stuck(id="done_there", torbox_hash="fin", chosen={**pick, "hash": "fin"}, candidates=[web]),
          _stuck(id="busy", torbox_id=5), {**_adding("paused", alt), "status": "paused"}]
    tb = TB(ready=["own", "alt", "web"])
    tb.mylist = lambda: [{"hash": "FIN", "done": True}, {"hash": "tl3", "done": False}]
    assert set(_line(monkeypatch, js, tb)) == {"own", "as_good", "stuck", "done_there"}
    assert js[1]["candidates"][0]["hash"] == "alt" and js[3]["candidates"][0]["hash"] == "tl4"
    assert jobs._READY == {"own", "as_good", "stuck", "done_there"}


def test_ready_films_wait_for_space_and_never_flood_the_pc(monkeypatch):
    js = [_adding(f"f{i:02}", c("F", 20, f"h{i}")) for i in range(40)]
    tb = TB(ready=[f"h{i}" for i in range(40)])
    tb.mylist = lambda: []
    assert _line(monkeypatch, js, tb, room=10 * GB) == []                 # no room on the drive
    monkeypatch.setattr(jobs, "MAX_RUNNERS", 0)
    assert _line(monkeypatch, js, tb) == []                               # twice the cap is the most


def test_a_film_already_in_line_leaves_it_when_its_copy_turns_up(monkeypatch):
    import threading
    j = _adding("w", c("F", 20, "h"))
    for n, v in (("_HOLD", {"a", "b", "c"}), ("_WAIT", {}), ("_SPACE", {}), ("_READY", set()), ("_JOBS", {"w": j}),
                 ("TB_MAX", 3)):
        monkeypatch.setattr(jobs, n, v)
    monkeypatch.setattr(jobs, "_room", lambda s: 500 * GB)
    t = threading.Thread(target=jobs._take_turn, args=(j,), daemon=True)
    t.start()
    t.join(0.5)
    assert t.is_alive()                                                   # three films hold the places
    with jobs._TURN:
        jobs._READY.add("w")
        jobs._TURN.notify_all()
    t.join(3)
    assert not t.is_alive() and "w" in jobs._HOLD and "w" not in jobs._READY


def test_public_trackers_found_through_prowlarr_are_not_private(monkeypatch):
    rows = [{"title": R1.format("A"), "infoHash": "a", "indexer": "The Pirate Bay", "indexerId": 1},
            {"title": R1.format("B"), "infoHash": "b", "indexer": "TorrentLeech", "indexerId": 2},
            {"title": R1.format("C"), "infoHash": "c", "indexer": "Some Tracker", "indexerId": 3},
            {"title": R1.format("D"), "infoHash": "d", "indexer": "Half Open", "indexerId": 4}]
    kinds = [{"id": 1, "privacy": "public"}, {"id": 2, "privacy": "private"}, {"id": 3, "privacy": "public"},
             {"id": 4, "privacy": "semiPrivate"}]
    s = type("S", (), {"prowlarr_url": "http://example-host", "prowlarr_key": "k", "prowlarr_indexers": ""})()
    film = {"title": "Film", "year": 1995}
    up = [True]

    def request(m, url, **kw):
        if url.endswith("/indexer") and not up[0]:
            raise OSError("away")
        return kinds if url.endswith("/indexer") else rows
    monkeypatch.setattr(sources, "request", request)
    monkeypatch.setattr(sources, "_PRIVACY", {"t": 0.0, "url": None, "by_id": {}})
    assert [x["private"] for x in sources.prowlarr(s, film)] == [False, True, False, True]
    up[0] = False                                        # Prowlarr won't say: only well-known public names count
    monkeypatch.setattr(sources, "_PRIVACY", {"t": 0.0, "url": None, "by_id": {}})
    assert [x["private"] for x in sources.prowlarr(s, film)] == [False, True, True, True]


def test_seeding_records_are_repaired():
    db, now = jobs._db(), time.time()
    late = store.track_torrent(db, job_id="late", hash_="aa", name="L", tracker="TorrentLeech", private=True, required_seed_hours=240)
    store.update_torrent(db, late, freed_at=now - 9000, freed_why="no longer on TorBox", finished_at=now - 100)
    store.track_torrent(db, job_id="tpb", hash_="bb", name="T", tracker="The Pirate Bay", private=True, required_seed_hours=240)
    jobs._backfill_seeds(None)
    rows = {r["job_id"]: r for r in store.torrents(db)}
    assert not rows["late"]["freed_at"] and jobs.seed_protected(rows["late"], {}, min_ratio=1.0)   # it finished after it was "gone"
    assert not rows["tpb"]["private"]


# ---------------------------------------------------------------- nightly backup

@pytest.fixture
def home(tmp_path, monkeypatch):
    st, ex = tmp_path / "app/data/state", tmp_path / "app/data/raw/export"
    st.mkdir(parents=True); ex.mkdir(parents=True)
    monkeypatch.setattr(backup, "HOME", tmp_path / "app")
    monkeypatch.setattr(backup, "PATHS", type("P", (), {"state": st, "export": ex})())
    monkeypatch.setitem(backup._T, "error", None)
    con = sqlite3.connect(st / "cinema.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE jobs(id TEXT)"); con.execute("INSERT INTO jobs VALUES('a')"); con.commit()
    (st / "taste_overrides.json").write_text("{}"); (st / ".pipeline.lock").write_text("1"); (ex / "ratings.csv").write_text("x")
    (tmp_path / "app/.env").write_text("SECRET=1")
    yield tmp_path
    con.close()


def test_backup_holds_the_live_database_and_no_keys(home):
    out = backup.run(home / "b")                         # the database is open and its last change is still in the WAL
    with zipfile.ZipFile(out) as z:
        assert sorted(z.namelist()) == ["data/raw/export/ratings.csv", "data/state/cinema.db", "data/state/taste_overrides.json"]
        z.extractall(home / "r")
    con = sqlite3.connect(home / "r/data/state/cinema.db")
    assert con.execute("SELECT id FROM jobs").fetchall() == [("a",)]
    con.close()
    assert [p.name for p in (home / "b").iterdir()] == [out.name]


def test_backup_keeps_the_newest_and_never_removes_other_files(home):
    d = home / "b"; d.mkdir()
    for n in range(1, 17):
        (d / f"cinema-2020-01-{n:02}.zip").write_bytes(b"old")
    (d / "holiday-photos.zip").write_bytes(b"mine")
    backup.run(d)
    assert len(backup.existing(d)) == backup.KEEP and (d / "holiday-photos.zip").exists()


def test_a_damaged_database_is_reported_and_old_backups_stay(home, monkeypatch):
    d = home / "b"; d.mkdir()
    monkeypatch.setenv("BACKUP_DIR", str(d))
    (d / "cinema-2020-01-01.zip").write_bytes(b"old")
    os.utime(d / "cinema-2020-01-01.zip", (1.6e9, 1.6e9))    # really old, so a backup is due before 4 AM too
    (home / "app/data/state/other.db").write_bytes(b"not a database, just bytes " * 200)
    backup._pass()
    assert backup.problem() and [p.name for p in backup.existing(d)] == ["cinema-2020-01-01.zip"]
    from cinema import server
    assert "nightly backup" in server._problems()
    (home / "app/data/state/other.db").unlink()
    backup._pass()
    assert backup.problem() is None and len(backup.existing(d)) == 2 and not backup.due()
