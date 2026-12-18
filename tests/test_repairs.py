"""Regression tests for the December 2026 repair pass: one test (or a few) per repaired behaviour. Offline only."""
import json
import os
import random
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pandas as pd
import pytest

from cinema import io_utils


# ---------------------------------------------------------------- shared atomic JSON

def test_write_json_atomic_replaces_whole_file_and_keeps_a_valid_backup(tmp_path):
    p = tmp_path / "state" / "x.json"
    io_utils.write_json_atomic(p, {"v": 1}, backup=True)
    assert json.loads(p.read_text(encoding="utf-8")) == {"v": 1}
    assert not io_utils.backup_path(p).exists()          # nothing to back up the first time
    io_utils.write_json_atomic(p, {"v": 2, "é": "ü"}, indent=1, backup=True)
    assert json.loads(p.read_text(encoding="utf-8")) == {"v": 2, "é": "ü"}
    assert json.loads(io_utils.backup_path(p).read_text(encoding="utf-8")) == {"v": 1}
    p.write_text("{trunc", encoding="utf-8")              # a damaged file is never copied over the good backup
    io_utils.write_json_atomic(p, {"v": 3}, backup=True)
    assert json.loads(io_utils.backup_path(p).read_text(encoding="utf-8")) == {"v": 1}
    assert [f.name for f in p.parent.iterdir() if f.suffix == ".tmp"] == []
    p.write_text("{trunc", encoding="utf-8")
    assert io_utils.read_json(p) == {"v": 1}


def test_write_json_atomic_honours_json_options(tmp_path):
    p = tmp_path / "b.json"
    io_utils.write_json_atomic(p, {"a": [1, 2]}, separators=(",", ":"))
    assert p.read_text(encoding="utf-8") == '{"a":[1,2]}'
    with pytest.raises(ValueError):
        io_utils.write_json_atomic(p, {"x": float("nan")}, allow_nan=False)
    assert p.read_text(encoding="utf-8") == '{"a":[1,2]}'   # a failed write leaves the old file alone


# ---------------------------------------------------------------- sources: private .torrent wins a hash merge

def test_same_hash_from_a_private_tracker_keeps_its_torrent_file(monkeypatch):
    from cinema.acquire import sources
    pub = {"title": "Film.2020.1080p.BluRay.x264-GRP", "hash": "abc", "private": False, "magnet": "magnet:?xt=urn:btih:abc",
           "torrent_url": None, "source": "Torrentio", "seeders": 9}
    priv = {"title": "Film.2020.1080p.BluRay.x264-GRP", "hash": "abc", "private": True, "magnet": None,
            "torrent_url": "http://example-host/tl.torrent", "tracker": "TorrentLeech", "source": "Prowlarr · TorrentLeech",
            "seeders": 3}
    monkeypatch.setitem(sources.SOURCES, "a", lambda s, f: [dict(pub)])
    monkeypatch.setitem(sources.SOURCES, "b", lambda s, f: [dict(priv)])
    S = type("S", (), {"sources": lambda self: ["a", "b"]})()
    cands, _ = sources.search_all(S, {"title": "Film", "year": 2020}, log=lambda m: None)
    assert len(cands) == 1
    c = cands[0]
    assert c["private"] is True and c["torrent_url"] == "http://example-host/tl.torrent"
    assert c["tracker"] == "TorrentLeech" and c["source"] == "Prowlarr · TorrentLeech"
    assert "Torrentio" in c["also"] and c["seeders"] == 9


def test_knaben_matches_the_title_from_the_start_not_anywhere(monkeypatch):
    from cinema.acquire import sources
    hits = [{"hash": "1", "title": "Rocks.2019.1080p.WEB-DL.x264", "bytes": 4e9, "seeders": 5},
            {"hash": "2", "title": "On.the.Rocks.2020.1080p.WEB-DL.x264", "bytes": 4e9, "seeders": 50},
            {"hash": "3", "title": "Rocks.2010.1080p.BluRay.x264", "bytes": 4e9, "seeders": 5}]
    monkeypatch.setattr(sources, "request", lambda *a, **k: {"hits": hits})
    S = type("S", (), {"knaben_url": "http://example-host/knaben"})()
    got = sources.knaben(S, {"title": "Rocks", "year": 2019})
    assert [c["hash"] for c in got] == ["1"]


def test_torbox_search_is_off_unless_asked_for(monkeypatch):
    from cinema.acquire import settings
    monkeypatch.delenv("TORBOX_SEARCH", raising=False)
    assert settings.AcquireSettings().torbox_search is False


# ---------------------------------------------------------------- release: format vs source, title words, editions

def test_title_words_never_earn_group_points_and_source_stays_the_indexer():
    from cinema.acquire import release
    a = release.rank([{"title": "The.Lord.of.the.Rings.2001.1080p.WEB-DL.x264", "source": "Knaben", "size": 10e9, "seeders": 20}])[0]
    assert a["group"] is None and a["format"] == "web-dl" and a["source"] == "Knaben"
    assert not [w for w in a["why"] if w.startswith("group")]
    for t in ("Don.2006.1080p.BluRay.x264-Xyzzq", "Kings.of.Summer.2013.1080p.BluRay.x264",
              "Simple.Men.1992.1080p.WEB-DL.x264", "The.Little.Prince.1974.1080p.BluRay.x264",
              "Classic.Albums.1999.1080p.WEB-DL.x264", "Criterion.Story.2010.1080p.WEB-DL.x264"):
        r = release.rank([{"title": t, "source": "Knaben", "size": 10e9, "seeders": 5}])[0]
        assert not [w for w in r["why"] if w.startswith("group")], (t, r["why"])


def test_bracketed_group_is_found_and_best_dv_sees_it():
    from cinema.acquire import release
    b = release.rank([{"title": "Interstellar.2014.2160p.UHD.BluRay.REMUX.DV.HEVC [FraMeSToR]",
                       "source": "Prowlarr · TorrentLeech", "size": 65e9, "seeders": 15}])
    assert b[0]["group"] == "FraMeSToR" and b[0]["format"] == "remux" and b[0]["source"] == "Prowlarr · TorrentLeech"
    assert release.best_dv(b[0]) is True and release.his_group(b[0]) == 1
    spaced = release.rank([{"title": "Heat.1995.1080p.BluRay.x264 DTS FGT", "source": "Knaben", "size": 12e9, "seeders": 5}])[0]
    assert spaced["group"] == "FGT"


def test_parse_keeps_source_for_old_callers_and_adds_format():
    from cinema.acquire import release
    p = release.parse("Interstellar.2014.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToRe")
    assert p["source"] == p["format"] == "remux"
    assert release.parse("Film.2001.1080p.WEB-DL.x264")["group"] is None      # "-DL.x264" is not a group


def test_helpers_read_format_and_fall_back_only_to_known_formats():
    from cinema.acquire import release
    assert release.fmt({"format": "remux", "source": "Knaben"}) == "remux"
    assert release.fmt({"source": "bluray"}) == "bluray"         # older saved candidates
    assert release.fmt({"source": "Knaben"}) is None
    GB = 1e9
    web = {"title": "w", "size": 8 * GB, "res": 1080, "format": "web-dl", "source": "Knaben", "score": 9, "seeders": 5}
    disc = {"title": "d", "size": 9 * GB, "res": 1080, "format": "bluray", "source": "seedpool", "score": 5, "seeders": 5}
    assert release.disc_first([web, disc])[0] is disc


def test_edition_markers_between_title_and_year_still_name_the_film():
    from cinema.acquire import release
    assert release.named("Blade.Runner.The.Final.Cut.1982.2160p.UHD.BluRay", "Blade Runner", 1982)
    assert release.named("Aliens.Directors.Cut.1986.1080p.BluRay", "Aliens", 1986)
    assert release.named("Apocalypse.Now.Redux.1979.1080p", "Apocalypse Now", 1979)
    assert release.named("Amadeus.Directors.Cut.Remastered.1984.1080p", "Amadeus", 1984)
    assert release.named("Brazil.Criterion.1985.1080p", "Brazil", 1985)
    assert not release.named("On the Rocks 2020", "Rocks", 2020)
    assert not release.named("The Call of the Wild 2020", "The Call", 2020)


# ---------------------------------------------------------------- downloader: holes in a .part without its list

class _Blob(BaseHTTPRequestHandler):
    data = b""
    ranges: list = []

    def do_GET(self):
        rng = self.headers.get("Range")
        a, b = 0, len(self.data) - 1
        if rng:
            a, b = (int(x) for x in rng.split("=")[1].split("-"))
        type(self).ranges.append((a, b))
        body = self.data[a:b + 1]
        self.send_response(206 if rng else 200)
        if rng:
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(self.data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def blob_server():
    rnd = random.Random(7)
    _Blob.data = bytes(rnd.randrange(1, 256) for _ in range(4 * 8192))
    _Blob.ranges = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Blob)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/f.mkv"
    srv.shutdown()


def test_sparse_part_without_its_list_refetches_only_the_holes(tmp_path, blob_server):
    from cinema.acquire import http
    P = 8192
    dest = tmp_path / "film.mkv"
    part = dest.with_name(dest.name + ".part")
    d = _Blob.data
    part.write_bytes(d[:P] + bytes(P) + d[2 * P:3 * P] + bytes(P))      # pieces 0 and 2 written, 1 and 3 still holes
    http.fetch(lambda: blob_server, dest, connections=2, piece=P)
    assert dest.read_bytes() == d
    fetched = {a // P for a, b in _Blob.ranges if b - a + 1 == P}
    assert fetched == {1, 3}                                              # the written pieces were trusted, the holes not
    assert not part.exists() and not dest.with_name(dest.name + ".part.json").exists()


def test_legacy_sequential_part_resumes_after_its_length(tmp_path, blob_server):
    from cinema.acquire import http
    P = 8192
    dest = tmp_path / "old.mkv"
    dest.with_name(dest.name + ".part").write_bytes(_Blob.data[:2 * P])
    http.fetch(lambda: blob_server, dest, connections=2, piece=P)
    assert dest.read_bytes() == _Blob.data
    assert {a // P for a, b in _Blob.ranges if b - a + 1 == P} == {2, 3}


def test_probe_is_retried_and_expired_links_refresh_outside_the_lock(tmp_path, blob_server, monkeypatch):
    from cinema.acquire import http
    monkeypatch.setattr(http, "PROBE_WAIT", 0.01)
    real = urllib.request.urlopen
    calls = {"probe": 0}

    def flaky(req, *a, **k):
        if req.headers.get("Range") == "bytes=0-0":
            calls["probe"] += 1
            if calls["probe"] == 1:
                raise ConnectionError("blip")
        return real(req, *a, **k)
    monkeypatch.setattr(http.urllib.request, "urlopen", flaky)
    dest = tmp_path / "p.mkv"
    http.fetch(lambda: blob_server, dest, connections=2, piece=8192)
    assert calls["probe"] == 2 and dest.read_bytes() == _Blob.data


# ---------------------------------------------------------------- jobs: one run per job, safe free space

@pytest.fixture
def jq(monkeypatch, tmp_path):
    from cinema.acquire import jobs
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    for n, v in (("_JOBS", {}), ("_HOLD", set()), ("_WAIT", {}), ("_STOP", set()), ("_PAUSE", set()),
                 ("_SPACE", {}), ("_COPYING", set()), ("_ACTIVE_RUN", {}), ("_RUN_DONE", {})):
        monkeypatch.setattr(jobs, n, v)
    return jobs


def test_a_second_resume_never_runs_the_same_job_twice(jq, monkeypatch):
    jobs = jq
    j = {"id": "x", "tmdb": 1, "title": "x", "status": "downloading", "created": 0}
    jobs._JOBS["x"] = j
    live, peak, runs = [0], [0], []
    lock = threading.Lock()

    def pipe(job):
        me = len(runs)
        runs.append(me)
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        try:
            if me == 0:
                jobs._SPACE["x"] = 5.0                     # the first run claimed space on the drive
            while not jobs._stopped(job):
                time.sleep(0.01)
            raise InterruptedError
        finally:
            with lock:
                live[0] -= 1
    monkeypatch.setattr(jobs, "_pipeline", pipe)
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))
    t1 = threading.Thread(target=jobs._run, args=("x",), daemon=True)
    t1.start()
    time.sleep(0.2)
    t2 = threading.Thread(target=jobs._run, args=("x",), daemon=True)      # e.g. resume() pressed again
    t2.start()
    t1.join(5)
    assert not t1.is_alive() and peak[0] == 1
    time.sleep(0.2)
    assert runs == [0, 1] and live[0] == 1
    assert j["status"] == "downloading"                  # the superseded run didn't mark it cancelled
    jobs._STOP.add("x")
    t2.join(5)
    assert not t2.is_alive() and jobs._ACTIVE_RUN == {} and "x" not in jobs._SPACE


def test_superseded_run_leaves_the_new_runs_places_alone(jq):
    jobs = jq
    jobs._ACTIVE_RUN["x"] = "new"
    assert jobs._superseded("x", "old") and not jobs._superseded("x", "new") and not jobs._superseded("x", None)


def test_an_unreadable_movies_drive_has_no_room(jq):
    S = type("S", (), {"movies_dir": "Q:\\no-such-drive\\Movies", "min_free_gb": 50})()
    jq.shutil.disk_usage = jq.shutil.disk_usage        # (module attribute stays the real one)

    def boom(_):
        raise OSError("drive unplugged")
    real = jq.shutil.disk_usage
    try:
        jq.shutil.disk_usage = boom
        assert jq._room(S) == 0.0
    finally:
        jq.shutil.disk_usage = real


def test_chosen_keeps_indexer_and_format_apart(jq, monkeypatch):
    jobs = jq
    c = {"title": "Film.2020.1080p.BluRay.REMUX.AVC-FraMeSToR", "hash": "h1", "magnet": "magnet:?xt=urn:btih:h1",
         "source": "Knaben", "format": "remux", "res": 1080, "group": "FraMeSToR", "size": 30e9}
    j = {"id": "c", "tmdb": 1, "title": "Film", "status": "adding", "candidates": [c], "created": 0}
    jobs._JOBS["c"] = j
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))

    class TB:
        def add(self, **k):
            return {"torrent_id": 9}

        def mylist(self):
            return []

        def info(self, i):
            return {"download_finished": True, "download_present": True, "files": [{"id": 1, "name": "f.mkv", "size": 1}],
                    "progress": 1}
    monkeypatch.setattr(jobs.TorBox, "ready", staticmethod(lambda t: True))
    jobs._torbox(j, type("S", (), {"stall_hours": 3, "wait_hours": 48})(), TB())
    assert j["chosen"]["source"] == "Knaben" and j["chosen"]["format"] == "remux"
    assert j["status"] == "downloading"


def test_stall_list_never_holds_an_empty_hash(jq):
    jobs = jq
    j = {"stalled": ["", None, "ABC"]}
    assert jobs._stalled_hashes(j) == {"abc"}


def test_plex_away_but_film_on_disk_is_not_fetched_again(jq, tmp_path):
    jobs = jq
    S = type("S", (), {"movies_dir": str(tmp_path)})()
    folder = tmp_path / jobs.folder_name("Klute", 1971)
    folder.mkdir()
    (folder / "Klute.1971.1080p.BluRay.mkv.part").write_bytes(b"x")
    assert jobs._on_disk(S, "Klute", 1971) is None                    # a partial copy doesn't count
    (folder / "Klute.1971.1080p.BluRay.mkv").write_bytes(b"")
    assert jobs._on_disk(S, "Klute", 1971) is None                    # nor an empty file
    (folder / "Klute.1971.1080p.BluRay.mkv").write_bytes(b"video")
    assert jobs._on_disk(S, "Klute", 1971).name == "Klute.1971.1080p.BluRay.mkv"


# ---------------------------------------------------------------- autopilot: damaged state, real sizes, undo

@pytest.fixture
def ap(monkeypatch, tmp_path):
    from cinema.acquire import autopilot as A
    monkeypatch.setattr(A, "STATE", tmp_path / "autopilot.json")
    return A


def test_damaged_autopilot_state_recovers_from_its_backup(ap):
    # Phase 2: state lives in SQLite; this covers the one-time import of a crash-damaged autopilot.json, written
    # by the pre-database app with its .backup beside it
    from cinema.io_utils import write_json_atomic
    A = ap
    write_json_atomic(A.STATE, {"settings": {"enabled": True, "shelf": 12}, "history": [{"tmdb": 1}]}, backup=True)
    write_json_atomic(A.STATE, {"settings": {"enabled": True, "shelf": 12}, "history": [{"tmdb": 1}, {"tmdb": 2}]}, backup=True)
    A.STATE.write_text('{"settings": {"ena', encoding="utf-8")          # a crash mid-write
    st = A.state()
    assert st["settings"]["shelf"] == 12 and [h["tmdb"] for h in st["history"]] == [1]
    A._write(st)                                                         # allowed: it came from the backup
    assert A.STATE.with_name(A.STATE.name + ".corrupt").exists()        # the broken original is kept aside


def test_damaged_autopilot_state_without_backup_is_never_overwritten(ap, caplog):
    A = ap
    A.STATE.write_text("{not json", encoding="utf-8")
    st = A.state()
    assert st.get("_corrupt") and st["settings"]["enabled"] is False
    assert any("damaged" in r.message for r in caplog.records)
    with pytest.raises(A.StateCorrupt):
        A._write({"settings": {}, "history": []})
    with pytest.raises(A.StateCorrupt):
        A.update_settings({"shelf": 3})
    assert A.STATE.read_text(encoding="utf-8") == "{not json"
    assert "damaged" in A.step(force=True)


def test_queued_films_report_their_candidate_size(ap, jq):
    A, jobs = ap, jq
    jobs._JOBS["q"] = {"id": "q", "tmdb": 5, "status": "queued", "candidates": [{"size": 10e9}], "created": 0}
    jobs._JOBS["d"] = {"id": "d", "tmdb": 6, "status": "downloading", "total_bytes": 20e9, "bytes": 5e9, "created": 0}
    jobs._JOBS["n"] = {"id": "n", "tmdb": 7, "status": "looking", "created": 0}
    jobs._JOBS["x"] = {"id": "x", "tmdb": 8, "status": "done", "candidates": [{"size": 99e9}], "created": 0}
    assert jobs.active_size_remaining() == {"q": 10e9, "d": 15e9, "n": None}
    assert A._coming_tb() == pytest.approx(0.010 + 0.015 + A.TYPICAL_TB)


def test_finishing_a_film_invalidates_the_cached_library(ap):
    A = ap
    A._T.update(lib={"tmdb": set()}, lib_t=time.time())
    A.invalidate_library()
    assert A._T["lib_t"] == 0.0


def _feedback(monkeypatch, tmp_path, events):
    from cinema import dataset
    f = tmp_path / "feedback.jsonl"
    f.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    monkeypatch.setattr(dataset, "FEEDBACK_FILE", f)


UNDONE = [{"type": "rate", "tmdb_id": 550, "rating": 2.0, "ts": "2026-12-17T10:00:00Z"},
          {"type": "undo", "tmdb_id": 550, "ts": "2026-12-17T10:01:00Z"},
          {"type": "not_interested", "tmdb_id": 77, "ts": "2026-12-17T10:02:00Z"}]


def test_undo_is_replayed_everywhere(monkeypatch, tmp_path):
    from cinema import dataset, nextup
    from cinema.acquire import autopilot
    _feedback(monkeypatch, tmp_path, UNDONE)
    assert [e["tmdb_id"] for e in dataset.replay_feedback()] == [77]
    assert autopilot._excluded_ids() == {77}
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": {}})
    monkeypatch.setattr(nextup, "_watched_ids", lambda: set())
    monkeypatch.setattr(nextup, "live_seen", lambda: set())
    assert nextup._seen() == {77}
    _feedback(monkeypatch, tmp_path, UNDONE[:1] + UNDONE[1:2] + [{"type": "seen", "tmdb_id": 550}])
    assert nextup._seen() == {550}                       # an event after the undo counts again


def test_undone_rating_never_reaches_training(monkeypatch, tmp_path):
    from cinema import dataset
    _feedback(monkeypatch, tmp_path, UNDONE[:2])
    cols = dict(key="k|2001", name="K", year="2001", uri="", rating=4.0, rating_date="2026-11-01",
                first_watch=pd.Timestamp("2026-11-01"), last_watch=pd.Timestamp("2026-11-01"),
                view_date=pd.Timestamp("2026-11-01"), view_date_source="export", n_views=1, n_rewatch=0, tags="",
                theatrical=False, favorite=False, review="", on_watchlist_export=False)
    monkeypatch.setattr(dataset, "film_table", lambda ex: pd.DataFrame([cols]))
    monkeypatch.setattr(dataset.rss, "load", lambda: pd.DataFrame())
    monkeypatch.setattr(dataset, "load_catalog", lambda: {})
    m = pd.DataFrame([{"key": "k|2001", "tmdb_id": 13, "media_type": "movie", "confidence": 1.0}])
    films, _ = dataset.build(ex=object(), matches=m)
    assert 550 not in set(films["tmdb_id"].dropna().astype(int))
    _feedback(monkeypatch, tmp_path, UNDONE[:1])
    films, _ = dataset.build(ex=object(), matches=m)
    assert 550 in set(films["tmdb_id"].dropna().astype(int))


# ---------------------------------------------------------------- server: CSRF, status, retry

@pytest.fixture
def srv(monkeypatch):
    from cinema import server
    s = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}", server
    s.shutdown()


def _call(url, path, body=None, headers=None):
    req = urllib.request.Request(url + path, data=None if body is None else body.encode(), headers=headers or {},
                                 method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_every_post_needs_json_from_this_origin(srv, monkeypatch):
    url, server = srv
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    monkeypatch.setattr(server, "append_feedback", lambda evs: len(evs))
    J = {"Content-Type": "application/json"}
    assert _call(url, "/api/feedback", '{"events": [{}]}', {"Content-Type": "text/plain"})[0] == 403
    assert _call(url, "/api/feedback", '{"events": [{}]}', {**J, "Origin": "https://evil.example"})[0] == 403
    assert _call(url, "/api/next/last", "{}", {"Content-Type": "text/plain"})[0] == 403
    assert _call(url, "/api/retrain", "{}", {"Content-Type": "application/x-www-form-urlencoded"})[0] == 403
    code, d = _call(url, "/api/feedback", '{"events": [{}]}', J)
    assert code == 200 and d == {"saved": 1}


def test_status_tells_strangers_only_that_the_server_is_up(srv, monkeypatch):
    url, server = srv
    monkeypatch.setenv("CINEMA_TOKEN", "test-token-value")
    assert _call(url, "/api/status") == (200, {"server": True})
    code, d = _call(url, "/api/status", headers={"X-Cinema-Token": "test-token-value"})
    assert code == 200 and d["server"] is True and {"running", "last", "log"} <= set(d)


def test_job_slot_is_claimed_before_the_thread_starts(monkeypatch):
    from cinema import server
    started = []
    monkeypatch.setattr(server, "_job", lambda kind: started.append(kind))
    monkeypatch.setitem(server.STATE, "running", False)
    assert server._start_job("retrain") is True
    assert server.STATE["running"] == "retrain"
    assert server._start_job("sync") is False
    server.STATE["running"] = False


def test_retry_keeps_the_original_requests_choices(srv, monkeypatch):
    url, server = srv
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    from cinema.acquire import jobs
    old = {"id": "o", "tmdb": 9, "title": "Film", "year": 1990, "pick": "abc", "max_gb": 35.0, "origin": "autopilot",
           "why": "variety", "compact": True, "upgrade": None, "status": "failed"}
    got = {}
    monkeypatch.setattr(jobs, "get", lambda i: old if i == "o" else None)
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: got.update(a=a, k=k) or {"id": "n", "status": "queued"})
    code, _ = _call(url, "/api/plex/retry", '{"id": "o"}', {"Content-Type": "application/json"})
    assert code == 202
    assert got["a"] == (9, "Film", 1990)
    assert got["k"] == {"pick_hash": "abc", "max_gb": 35.0, "origin": "autopilot", "why": "variety", "upgrade": None,
                        "compact": True}


# ---------------------------------------------------------------- recommender caches, pool balance, kernel

def test_a_new_bundle_drops_derived_discover_and_appetite_caches(monkeypatch):
    from cinema import appetite, explore
    a, b = object(), object()
    monkeypatch.setattr(explore, "_C", {"sig": id(a), "app": [1], "rel": [2], "wl": {3}, "ids": [1]})
    assert explore._fresh(a) and "app" in explore._C
    assert not explore._fresh(b)
    assert not {"app", "rel", "wl"} & set(explore._C) and explore._C["ids"] == [1]
    monkeypatch.setattr(appetite, "_C", {"sig": id(a), "bn": {0: 3.0}, "rev": [1]})
    assert not appetite._fresh(b) and not {"bn", "rev"} & set(appetite._C)


def test_autopilot_pool_takes_turns_between_registers():
    from cinema import pipeline
    mu = np.array([4.5, 4.4, 4.3, 4.2, 3.0, 2.9, 2.8, 2.7, 3.5])     # art-house rated highest
    regs = np.array([0.1, 0.2, 0.1, 0.3, 1.5, 1.6, 1.4, 1.7, 0.8])
    order = pipeline.round_robin(pipeline.register_slices(mu, regs))
    assert order[:3] == [0, 8, 4]                    # best slow, best middle, best kinetic
    assert sorted(order) == list(range(9))
    assert pipeline.round_robin([]) == []


def test_kernel_fit_survives_too_little_history():
    from cinema import pipeline
    k = pipeline.fit_kernel(np.ones((1, 4)), np.array([0.3]))
    assert k["bins"] == [] and k["s2"] > 0
    with np.errstate(all="raise"):
        k = pipeline.fit_kernel(np.eye(3), np.array([0.1, -0.2, 0.3]))
    assert k["ell"] > 0


def test_model_versions_marks_stale_reports_and_upgrades_old_files(tmp_path):
    from cinema import pipeline
    hist = tmp_path / "model_versions.csv"
    pd.DataFrame([{"version": "a", "temporal_mae": 0.6}]).to_csv(hist, index=False)
    pipeline.append_version(hist, {"version": "b", "temporal_mae": None, "stale": True})
    d = pd.read_csv(hist)
    assert list(d["version"]) == ["a", "b"] and "stale" in d.columns and pd.isna(d["temporal_mae"].iloc[1])


def test_all_missing_column_gives_no_numpy_warning():
    from cinema import features
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        m, s = features._mean_std(np.array([np.nan, np.nan]))
    assert np.isnan(m) and s == 1.0
    assert features._mean_std(np.array([1.0, 3.0, np.nan])) == (2.0, 1.0)


# ---------------------------------------------------------------- Plex: health, by_file, lock

def test_4k_source_scaled_down_is_explained():
    from cinema import plexhealth
    x = {"source": {"res": "4k", "vcodec": "hevc"}, "target": {"vcodec": "hevc", "height": 1080}}
    assert "lower quality (1080p)" in plexhealth._why_transcode(x)
    x = {"source": {"res": "1080", "vcodec": "h264"}, "target": {"vcodec": "h264", "height": 1080}}
    assert "lower quality" not in plexhealth._why_transcode(x)


def test_an_outage_is_one_incident_not_one_per_tick(monkeypatch, tmp_path):
    from cinema import plexhealth
    monkeypatch.setattr(plexhealth, "INCIDENTS_FILE", tmp_path / "inc.jsonl")
    monkeypatch.setattr(plexhealth, "_INC_SEEN", {})
    down = [{"level": "bad", "key": "down", "title": "Plex isn't answering"}]
    t0 = 1_000_000.0
    for k in range(0, 8 * 3600, 15):                   # all night
        plexhealth._incident({"t": t0 + k}, down)
    assert len(plexhealth.incidents()) == 1           # (Phase 2: incidents live in the state database)
    plexhealth._incident({"t": t0 + 8 * 3600 + 3600}, down)     # back after an hour up: a new incident
    assert len(plexhealth.incidents()) == 2


def test_downloads_count_only_copies_writing_to_this_pc(monkeypatch):
    from cinema import plexhealth
    from cinema.acquire import jobs, watching
    monkeypatch.setattr(jobs, "list_jobs", lambda: [{"title": "A", "status": "torbox"}, {"title": "B", "status": "downloading"},
                                                   {"title": "C", "status": "scanning"}])
    monkeypatch.setattr(watching, "holding", lambda now=None: "")
    assert [d["title"] for d in plexhealth._downloads()] == ["B"]
    monkeypatch.setattr(watching, "holding", lambda now=None: "Heat")
    assert plexhealth._downloads() == []


def test_plex_cpu_keeps_process_objects_between_ticks(monkeypatch):
    from cinema import plexhealth

    class P:
        def __init__(self, pid, name, pct):
            self.pid, self.info, self._pct, self.calls = pid, {"name": name}, pct, 0

        def cpu_percent(self, interval):
            self.calls += 1
            return 0.0 if self.calls == 1 else self._pct
    procs = {1: P(1, "Plex Media Server.exe", 40.0), 2: P(2, "Plex Transcoder.exe", 80.0), 3: P(3, "explorer.exe", 99.0)}
    fake = type("ps", (), {"process_iter": staticmethod(lambda attrs: [P(p.pid, p.info["name"], p._pct) for p in procs.values()]),
                           "cpu_count": staticmethod(lambda: 4)})
    monkeypatch.setattr(plexhealth, "psutil", fake)
    monkeypatch.setattr(plexhealth, "_PROCS", {})
    assert plexhealth._plex_cpu() == (0.0, 1)            # first look primes the counters
    assert plexhealth._plex_cpu() == (30.0, 1)           # (40 + 80) / 4 cores: the same objects were asked again


def test_by_file_looks_at_recent_additions_first(monkeypatch):
    from cinema.acquire.plex import Plex
    asked = []
    item = {"ratingKey": "5", "title": "Klute", "year": 1971, "Guid": [{"id": "tmdb://466"}],
            "Media": [{"Part": [{"file": "D:\\Movies\\Klute (1971)\\k.mkv"}]}]}

    def get(self, path, **params):
        asked.append((path, params))
        return {"MediaContainer": {"Metadata": [item] if path.endswith("recentlyAdded") else []}}
    monkeypatch.setattr(Plex, "_get", get)
    m = Plex("http://example-host:32400", "x").by_file("3", "D:/Movies/Klute (1971)/k.mkv")
    assert m["ids"] == {"tmdb://466"} and len(asked) == 1
    assert asked[0] == ("/library/sections/3/recentlyAdded", {"includeGuids": 1})
    assert Plex("http://example-host:32400", "x").by_file("3", "D:/elsewhere.mkv") is None
    assert asked[-1][0] == "/library/sections/3/all"


def test_a_lock_left_by_a_crashed_run_clears_at_once(monkeypatch, tmp_path):
    from cinema import lock
    import psutil
    monkeypatch.setattr(lock, "LOCK", tmp_path / ".pipeline.lock")
    dead = 999_999
    while psutil.pid_exists(dead):
        dead += 1
    lock.LOCK.write_text(str(dead))
    with lock.pipeline_lock() as got:
        assert got is True
    lock.LOCK.write_text(str(os.getppid()))               # a live holder still blocks
    with lock.pipeline_lock() as got:
        assert got is False
