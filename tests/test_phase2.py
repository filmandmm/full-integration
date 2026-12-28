"""Phase 2: SQLite state store, ffprobe inspector, "In My Plex (Unwatched)", hit-and-run shield, live events and
phone alerts, plex-audit and batched subtitle translation."""
import json
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import numpy as np
import pytest

from cinema.acquire import audit, autopilot, home, jobs, notify, probe, store, subtitles, watching
from cinema.config import PATHS


# ------------------------------------------------------------------------------------------ 1. SQLite WAL store
def _old_files(d):
    (d / "plex_jobs.json").write_text(json.dumps([
        {"id": "a1", "tmdb": 157336, "title": "Interstellar", "status": "downloading", "created": 1.0, "progress": 0.7},
        {"id": "b2", "tmdb": 4977, "title": "Paprika", "status": "done", "created": 2.0}]), encoding="utf-8")
    (d / "autopilot.json").write_text(json.dumps({"settings": {"enabled": True, "shelf": 7},
                                                   "history": [{"tmdb": 1, "t": 10}, {"tmdb": 2, "t": 20}]}), encoding="utf-8")
    (d / "watching.json").write_text(json.dumps({"t": 5000.0, "title": "Desperado"}), encoding="utf-8")
    (d / "plex_incidents.jsonl").write_text("\n".join(json.dumps({"t": t, "findings": [{"key": f"buf:{t}"}]})
                                                      for t in (100, 200)) + "\n", encoding="utf-8")


def test_migration_imports_everything_once_and_leaves_the_files_untouched(tmp_path, monkeypatch):
    _old_files(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    from cinema import plexhealth
    monkeypatch.setattr(jobs, "FILE", tmp_path / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    monkeypatch.setattr(autopilot, "STATE", tmp_path / "autopilot.json")
    monkeypatch.setattr(watching, "FILE", tmp_path / "watching.json")
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})
    monkeypatch.setattr(plexhealth, "INCIDENTS_FILE", tmp_path / "plex_incidents.jsonl")

    assert {j["id"]: j["progress"] for j in jobs.list_jobs() if j["id"] == "a1"} == {"a1": 0.7}
    st = autopilot.state()
    assert st["settings"]["shelf"] == 7 and [h["tmdb"] for h in st["history"]] == [1, 2]
    watching.check([], now=5100)
    assert watching.holding(5100) == "Desperado"
    assert [i["t"] for i in plexhealth.incidents()] == [200, 100]

    db = tmp_path / "cinema.db"
    assert db.exists() and store.journal_mode(db) == "wal"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.name in before} == before   # archived as they were

    # idempotent: a second start imports nothing twice
    monkeypatch.setattr(jobs, "_JOBS", {})
    assert not store.ensure_imported(db, "plex_incidents", tmp_path / "plex_incidents.jsonl", store.import_incidents_jsonl)
    assert len(plexhealth.incidents()) == 2 and len(jobs.list_jobs()) == 2


def test_an_old_app_still_writing_the_json_is_picked_up_at_the_next_start(tmp_path, monkeypatch):
    """The server running the old code keeps writing plex_jobs.json until it restarts: no job progress is lost."""
    _old_files(tmp_path)
    monkeypatch.setattr(jobs, "FILE", tmp_path / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    jobs._load()
    rows = json.loads((tmp_path / "plex_jobs.json").read_text(encoding="utf-8"))
    rows[0].update(status="scanning", progress=0.98)
    rows.append({"id": "c3", "tmdb": 9, "title": "New", "status": "queued", "created": 3.0})
    time.sleep(0.02)
    (tmp_path / "plex_jobs.json").write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(jobs, "_JOBS", {})
    jobs._load()
    assert jobs.get("a1")["status"] == "scanning" and jobs.get("c3")


def test_new_writes_go_to_the_database_not_the_json(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "FILE", tmp_path / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    j = {"id": "x", "tmdb": 1, "title": "X", "status": "queued", "created": 1.0}
    jobs._JOBS["x"] = j
    jobs._upd(j, status="looking", msg="looking up the film")
    assert not (tmp_path / "plex_jobs.json").exists()
    assert store.load_jobs(tmp_path / "cinema.db")[0]["status"] == "looking"


def test_tests_never_touch_the_real_database():
    real = PATHS.state / store.DB_NAME
    assert store.db_for(jobs.FILE) != real and store.db_for(autopilot.STATE) != real
    assert store.db_for(watching.FILE) != real


def test_monkeypatched_state_paths_carry_the_database_with_them(tmp_path, monkeypatch):
    monkeypatch.setattr(autopilot, "STATE", tmp_path / "deep" / "ap.json")
    autopilot.update_settings({"shelf": 4})
    assert (tmp_path / "deep" / "cinema.db").exists()
    assert autopilot.state()["settings"]["shelf"] == 4


# ------------------------------------------------------------------------------------------ 2. ffprobe inspector
def _ff(subs=(), dv=None, compat=None, dur=7200.0, tag="hev1"):
    v = {"codec_type": "video", "codec_name": "hevc", "height": 2160, "codec_tag_string": tag, "color_transfer": "smpte2084"}
    if dv is not None:
        v["side_data_list"] = [{"side_data_type": "DOVI configuration record", "dv_profile": dv,
                                "dv_bl_signal_compatibility_id": compat}]
    return {"streams": [v, {"codec_type": "audio"}, *subs], "format": {"duration": str(dur)}}


def _sub(lang, forced=0, title=""):
    return {"codec_type": "subtitle", "tags": {"language": lang, "title": title}, "disposition": {"forced": forced}}


def test_embedded_english_subtitles_are_seen_and_forced_ones_dont_count():
    assert probe.parse(_ff([_sub("fre"), _sub("eng")]))["english_subs"] is True
    assert probe.parse(_ff([_sub("eng", forced=1)]))["english_subs"] is False
    assert probe.parse(_ff([_sub("und", title="English SDH")]))["english_subs"] is True
    assert probe.parse(_ff([_sub("ita")]))["sub_langs"] == ["ita"]


def test_dolby_vision_profile_5_is_flagged_and_7_8_are_not():
    p5 = probe.parse(_ff(dv=5, compat=0))
    assert p5["dv_profile"] == 5 and "Profile 5" in p5["dv_warning"] and p5["hdr"] == "dv"
    assert probe.parse(_ff(dv=8, compat=1))["dv_warning"] is None
    assert probe.parse(_ff(dv=7, compat=6))["dv_warning"] is None
    assert probe.parse(_ff(tag="dvh1"))["dv_profile"] == 5          # MP4 single-layer DV
    assert probe.parse(_ff())["hdr"] == "hdr10"


def test_without_ffprobe_everything_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "ffprobe_path", lambda: None)
    f = tmp_path / "a.mkv"; f.write_bytes(b"x")
    assert probe.inspect(f) is None and probe.runtime_ok(None, 120) == (True, "length not checked")


def test_upgrade_with_the_wrong_runtime_never_replaces_your_copy(tmp_path, monkeypatch):
    old = tmp_path / "F.1080p.mkv"; old.write_bytes(b"old")
    new = tmp_path / "F.1080p.upgrade.mkv"; new.write_bytes(b"better")
    monkeypatch.setattr(probe, "inspect", lambda p: probe.parse(_ff(dur=25 * 60)))      # a 25-minute sample
    monkeypatch.setattr(jobs, "_runtime_minutes", lambda tid: 118.0)
    with pytest.raises(RuntimeError, match="25 min but the film runs 118 min"):
        jobs._swap_in({"tmdb": 5}, new, 6)
    assert old.read_bytes() == b"old" and new.exists()
    monkeypatch.setattr(probe, "inspect", lambda p: probe.parse(_ff(dur=121 * 60)))     # within 20%
    jobs._swap_in({"tmdb": 5}, new, 6)
    assert old.read_bytes() == b"better" and not new.exists()


def test_inspect_logs_the_dv5_warning_on_the_job(monkeypatch, tmp_path):
    monkeypatch.setattr(probe, "inspect", lambda p: probe.parse(_ff(dv=5, compat=0)))
    j = {"id": "d", "tmdb": 1, "title": "D", "status": "downloading"}
    jobs._inspect(j, tmp_path / "D.2160p.DV.mkv")
    assert j["media"]["dv_profile"] == 5 and "Profile 5" in j["media_warn"] and "warning" in j["log"][-1]


def test_embedded_english_skips_the_plex_wait(monkeypatch, tmp_path):
    v = tmp_path / "Film.mkv"; v.write_bytes(b"x")
    monkeypatch.setattr(probe, "inspect", lambda p: probe.parse(_ff([_sub("eng")])))
    t0 = time.time()
    note = subtitles.ensure_english(None, None, "1", {"tmdb": 1, "title": "Film", "original_language": "fr"}, v, wait=180)
    assert note == "English subtitles are embedded in the file" and time.time() - t0 < 5


# ------------------------------------------------------------------------------------------ 3. In My Plex (Unwatched)
def test_genre_page_in_my_plex_shows_only_unwatched_owned_films(monkeypatch):
    from cinema import genres, nextup
    page = {"g": "Thriller", "recs": [{"id": 1}, {"id": 2}],
            "owned": [{"id": 10}, {"id": 11}, {"id": 12}, {"id": 13}]}
    monkeypatch.setattr(genres, "build", lambda force=False: {"genres": [page]})
    monkeypatch.setattr(nextup, "_seen", lambda: {12})
    monkeypatch.setattr(autopilot, "library", lambda force=False: {"tmdb": {10, 11, 12, 13}, "watched": {11}})
    got = genres.one("Thriller", owned_only=True)
    assert [x["id"] for x in got["recs"]] == [10, 13] and got["owned_only"]
    assert [x["id"] for x in genres.one("Thriller")["recs"]] == [1, 2]


def test_discover_in_my_plex_drops_the_owned_penalty_and_filters(monkeypatch):
    from cinema import explore, nextup, taste
    B = {"ids": [1, 2, 3], "rel": np.array([1.0, 0.9, 0.8]), "generic": np.zeros(3), "app": True}
    monkeypatch.setattr(explore, "_base", lambda: B)
    monkeypatch.setattr(taste, "pool_adjustments", lambda ids: {"adj": {}, "blocked": []})
    monkeypatch.setattr(nextup, "_seen", lambda: set())
    monkeypatch.setattr(nextup, "_plex_ids", lambda: {2, 3})
    monkeypatch.setattr(explore, "_read", lambda p, d: {})
    monkeypatch.setattr(explore, "duel_bias", lambda: {})
    monkeypatch.setattr(explore, "_owned_unwatched", lambda: {2})
    score, ok = explore._scores(owned_only=True)
    assert ok.tolist() == [False, True, False]
    assert score[1] == pytest.approx(0.9)                       # no 0.3 owned penalty


def _serve():
    from cinema.server import Handler
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def test_owned_query_reaches_next_discover_find_and_genre(monkeypatch):
    from cinema import explore, genres, nextup
    seen = {}
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    monkeypatch.setattr(nextup, "report", lambda force=False, owned_only=False: seen.setdefault("next", owned_only) or {})
    monkeypatch.setattr(explore, "lanes", lambda seed="", owned_only=False: seen.setdefault("disc", owned_only) or {})
    monkeypatch.setattr(explore, "find", lambda owned_only=False, **k: seen.setdefault("find", owned_only) or {})
    monkeypatch.setattr(genres, "one", lambda g, owned_only=False: seen.setdefault("genre", owned_only) or {})
    srv, base = _serve()
    try:
        for u in ("/api/next?owned=1", "/api/discover?owned=1", "/api/discover/find?mood=dark&owned=1", "/api/genre?g=Crime&owned=1"):
            urllib.request.urlopen(base + u, timeout=10).read()
    finally:
        srv.shutdown()
    assert seen == {"next": True, "disc": True, "find": True, "genre": True}


def test_plex_link_is_built_from_machine_id_and_rating_key():
    lib = {"rating_keys": {157336: "4242"}, "machine": "abc123"}
    assert autopilot.plex_link(lib, 157336) == \
        "https://app.plex.tv/desktop/#!/server/abc123/details?key=%2Flibrary%2Fmetadata%2F4242"
    assert autopilot.plex_link(lib, 1) is None


# ------------------------------------------------------------------------------------------ 4. hit-and-run shield
class _TB:
    def __init__(self, ts):
        self.ts, self.ops = ts, []

    def mylist(self):
        return self.ts

    def control(self, tid, op):
        self.ops.append((tid, op))


def _privjob(jid="p", tid=77, hours_ago=1.0):
    return {"id": jid, "tmdb": 1, "title": "P", "status": "done", "torbox_id": tid, "created": time.time() - hours_ago * 3600,
            "updated": time.time() - hours_ago * 3600, "chosen": {"title": "P.2160p-GRP", "private": True, "hash": "aa"}}


def test_private_torrents_keep_seeding_through_their_window(monkeypatch):
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    row = {"private": 1, "finished_at": time.time() - 10 * 3600, "required_seed_hours": 240}
    assert jobs.seed_protected(row, {"ratio": 0.3}, min_ratio=1.0)
    assert not jobs.seed_protected(row, {"ratio": 1.0}, min_ratio=1.0)                     # ratio met
    assert not jobs.seed_protected({**row, "finished_at": time.time() - 241 * 3600}, {}, min_ratio=1.0)
    assert not jobs.seed_protected({**row, "private": 0}, {}, min_ratio=1.0)              # public: never owed


def test_free_slots_leaves_a_private_torrent_that_still_owes_its_tracker(monkeypatch):
    jobs._JOBS["p"] = _privjob(hours_ago=5)
    jobs._JOBS["q"] = {**_privjob("q", 78), "chosen": {"title": "Pub", "private": False, "hash": "bb"}}
    tb = _TB([{"id": 77, "hash": "aa", "active": True, "download_finished": True, "ratio": 0.2},
              {"id": 78, "hash": "bb", "active": True, "download_finished": True}])
    jobs.free_slots(tb)
    assert tb.ops == [(78, "stop_seeding")]                     # the public one only


def test_release_seeds_frees_a_private_torrent_only_on_its_ratio_or_seeding_seen_on_torbox(monkeypatch):
    """The calendar alone is no evidence: a torrent finished 300 h ago that TorBox wasn't seen seeding still owes."""
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    monkeypatch.setenv("TORBOX_API_KEY", "test-key")
    jobs._JOBS["old"] = _privjob("old", 1, hours_ago=300)
    jobs._JOBS["new"] = _privjob("new", 2, hours_ago=3)
    jobs._JOBS["rat"] = _privjob("rat", 3, hours_ago=3)
    tb = _TB([{"id": 1, "name": "old", "download_finished": True, "ratio": 0.1},
              {"id": 2, "name": "new", "download_finished": True, "ratio": 0.1},
              {"id": 3, "name": "rat", "download_finished": True, "ratio": 1.4}])
    assert jobs.release_seeds(tb) == ["rat"] and tb.ops == [(3, "stop_seeding")]
    rows = {r["job_id"]: r for r in store.torrents(jobs._db())}
    assert rows["rat"]["freed_why"] == "ratio 1.40" and not rows["old"]["freed_at"] and not rows["new"]["freed_at"]
    tb.ops.clear()
    assert jobs.release_seeds(tb) == [] and tb.ops == []        # done once, never again; "old" still owes

    tb.ts[0]["active"] = True                                   # TorBox seeds it; each pass counts what it saw
    now = time.time()
    store.set_kv(jobs._db(), "meta", "torbox_seen", {rows["old"]["key"]: 239 * 3600, "_t": now - 1800})
    assert jobs.release_seeds(tb, now=now) == []                # 239.5 h seen: not yet
    assert jobs._torbox_seen()[rows["old"]["key"]] == 239.5 * 3600
    assert jobs.release_seeds(tb, now=now + 1800) == ["old"]    # 240 h seen seeding on TorBox
    row = next(r for r in store.torrents(jobs._db()) if r["job_id"] == "old")
    assert row["freed_why"] == "seen seeding 240 h on TorBox"


def _ten_owed_seeds(monkeypatch):
    """The live deadlock of 2026-12-22: all 10 TorBox slots held by finished private films still owed seeding,
    0 peers, and more films waiting in TorBox's queue behind them."""
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    monkeypatch.setenv("TORBOX_API_KEY", "test-key")
    monkeypatch.setenv("TORBOX_SLOTS", "10")
    ts = []
    for i in range(10):
        h = f"{i:040x}"
        jobs._JOBS[f"p{i}"] = {**_privjob(f"p{i}", 100 + i, hours_ago=5), "chosen": {"title": f"P{i}", "private": True,
                                                                                  "hash": h, "tracker": "TorrentLeech"}}
        ts.append({"id": 100 + i, "hash": h, "name": f"P{i}", "active": True, "download_finished": True, "ratio": 0.0,
                   "peers": 0, "upload_speed": 0})
    jobs._JOBS["w"] = {**_privjob("w", None, hours_ago=1), "status": "torbox"}       # waiting in TorBox's own queue
    return _TB(ts)


def test_ten_owed_seeds_block_torbox_and_the_reason_is_named_not_retried(monkeypatch):
    tb = _ten_owed_seeds(monkeypatch)
    assert jobs.free_slots(tb) == [] and tb.ops == []                      # every one still owes its tracker
    why = jobs.slots_why()
    assert why.startswith("all 10 TorBox slots are taken: 10 finished private films still owed seeding")
    assert "set QBIT_URL" in why                                            # the one thing that frees them, named
    listed = []
    tb.mylist = lambda: listed.append(1) or tb.ts
    for _ in range(20):                                                     # 20 waiting films look at once
        assert jobs.free_slots(tb) == []
    assert listed == []                                                     # they share the last look


def test_a_torbox_seed_is_released_only_once_this_pc_seeds_it_with_the_tracker_confirming(monkeypatch):
    tb = _ten_owed_seeds(monkeypatch)
    monkeypatch.setenv("QBIT_URL", "http://127.0.0.1:1")
    assert jobs.free_slots(tb) == []
    assert "this PC is taking those over" in jobs.slots_why()
    home._S["verified"]["0" * 40] = time.time() - 3600                      # confirmed, but an hour ago: proves nothing now
    jobs._SLOTS["t"] -= jobs.SLOTS_LOOK + 1
    assert jobs.free_slots(tb) == []
    home._S["verified"]["0" * 40] = home._S["verified"][f"{1:040x}"] = time.time()
    jobs._SLOTS["t"] -= jobs.SLOTS_LOOK + 1
    assert sorted(jobs.free_slots(tb)) == ["P0", "P1"] and sorted(tb.ops) == [(100, "stop_seeding"), (101, "stop_seeding")]
    assert jobs.slots_why() == ""                                           # two slots freed: the queue moves
    tb.ops.clear()
    assert sorted(jobs.release_seeds(tb)) == ["P0", "P1"]                   # and their records say why
    rows = {r["hash"]: r for r in store.torrents(jobs._db())}
    assert "seeding from this PC instead (tracker confirmed)" in (rows["0" * 40]["freed_why"] or "")
    assert not rows[f"{2:040x}"]["freed_at"]                                # not confirmed on the PC: still protected


def test_qbittorrent_takes_over_the_seeds_holding_torbox_slots_first(monkeypatch):
    s = home.load()
    tb = _TB([{"hash": "a" * 40, "name": "Stopped", "size": 1, "private": True, "download_finished": True, "active": False,
               "ratio": 0.1, "files": [{"name": "a.mkv", "size": 1}]},
              {"hash": "b" * 40, "name": "Holding", "size": 9, "private": True, "download_finished": True, "active": True,
               "ratio": 0.1, "files": [{"name": "b.mkv", "size": 9}]}])
    assert [o["name"] for o in home.owed(s, tb)] == ["Holding", "Stopped"]


def test_each_added_torrent_is_recorded_with_its_obligation(monkeypatch):
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "120")
    from cinema.acquire.settings import load
    j = {"id": "r", "tmdb": 3}
    jobs._track_seed(j, {"title": "R.1080p", "private": True, "tracker": "TorrentLeech", "hash": "CC"}, {"torrent_id": 9}, load())
    jobs._track_seed({"id": "s", "tmdb": 4}, {"title": "S", "hash": "dd", "source": "Knaben"}, {"torrent_id": 10}, load())
    rows = {r["job_id"]: r for r in store.torrents(jobs._db())}
    assert rows["r"]["private"] == 1 and rows["r"]["required_seed_hours"] == 120 and rows["r"]["tracker"] == "TorrentLeech"
    assert rows["s"]["private"] == 0 and rows["s"]["required_seed_hours"] == 0 and rows["r"]["added_at"]


# ------------------------------------------------------------------------------------------ 5. live events + ntfy
def test_alerts_go_out_only_for_asking_done_and_failed(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "test-topic-xyz")
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example.test")
    sent = []
    monkeypatch.setattr(notify, "_post", lambda url, data, headers, timeout=15: sent.append((url, data.decode(), headers)) or 200)
    base = {"id": "n1", "title": "Klute", "year": 1971}
    for st in ("downloading", "scanning"):
        assert not notify.alert({**base, "status": st}, background=False)
    assert notify.alert({**base, "status": "done"}, background=False)
    assert notify.alert({**base, "id": "n2", "status": "asking", "ask": {"big": {"gb": 78}}}, background=False)
    assert notify.alert({**base, "id": "n3", "status": "failed", "error": "no usable release found"}, background=False)
    assert not notify.alert({**base, "status": "done"}, background=False)            # never twice
    assert [s[0] for s in sent] == ["https://ntfy.example.test/test-topic-xyz"] * 3
    assert sent[0][2]["Title"] == "Ready in Plex" and "Klute (1971) is ready" in sent[0][1]
    assert "78 GB" in sent[1][1] and sent[1][2]["Priority"] == "high"
    assert "no usable release found" in sent[2][1]


def test_no_topic_no_alerts(monkeypatch):
    called = []
    monkeypatch.setattr(notify, "_post", lambda *a, **k: called.append(1) or 200)
    assert not notify.alert({"id": "z", "status": "done", "title": "Z"}, background=False) and not called


def test_job_updates_reach_the_live_feed():
    seq = notify.current_seq()
    j = {"id": "e1", "tmdb": 5, "title": "E", "status": "torbox", "progress": 0.1}
    jobs._JOBS["e1"] = j
    jobs._upd(j, progress=0.2)
    jobs._upd(j, progress=0.2)                                  # nothing visible changed: no second event
    evs = [e for _, e in notify.since(seq, timeout=1) if e["job"]["id"] == "e1"]
    assert len(evs) == 1 and evs[0]["job"]["progress"] == 0.2


def test_sse_endpoint_streams_job_events(monkeypatch):
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    srv, base = _serve()
    try:
        r = urllib.request.urlopen(base + "/api/plex/events", timeout=10)
        assert r.headers["Content-Type"].startswith("text/event-stream")
        assert r.readline().startswith(b"retry:") and r.readline().startswith(b"event: hello")
        notify.publish({"type": "job", "job": {"id": "s1", "tmdb": 7, "status": "done"}})
        got = b""
        for _ in range(12):
            got += r.readline()
            if b'"s1"' in got:
                break
        assert b"event: job" in got and b'"status": "done"' in got
        r.close()
    finally:
        srv.shutdown()


def test_sse_needs_the_token_when_one_is_set(monkeypatch):
    monkeypatch.setenv("CINEMA_TOKEN", "secret-test-token")
    srv, base = _serve()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/plex/events", timeout=10)
        assert e.value.code == 401
        r = urllib.request.urlopen(base + "/api/plex/events?token=secret-test-token", timeout=10)
        assert r.status == 200
        r.close()
    finally:
        srv.shutdown()


# ------------------------------------------------------------------------------------------ 6. plex-audit + subtitles
def test_audit_finds_leftovers_not_tied_to_a_running_job(tmp_path):
    a = tmp_path / "Alien (1979)"; a.mkdir()
    (a / "Alien.1979.mkv").write_bytes(b"v")
    (a / "Alien.1979.2160p.upgrade.mkv").write_bytes(b"u" * 10)
    b = tmp_path / "Heat (1995)"; b.mkdir()
    (b / "Heat.1995.mkv.part").write_bytes(b"p")
    (b / "Heat.1995.mkv.part.json").write_text("{}")
    c = tmp_path / "Ran (1985)"; c.mkdir()
    (c / "Ran.1985.mkv.part").write_bytes(b"p")                 # a job is copying this one right now
    got = sorted(o["path"].replace(str(tmp_path), "").lstrip("\\/") for o in audit.find_orphans(tmp_path, {str(c)}))
    assert [g.replace("\\", "/") for g in got] == ["Alien (1979)/Alien.1979.2160p.upgrade.mkv",
                                                   "Heat (1995)/Heat.1995.mkv.part", "Heat (1995)/Heat.1995.mkv.part.json"]


def test_audit_active_folders_come_from_running_jobs(tmp_path):
    jobs._JOBS["run"] = {"id": "run", "tmdb": 1, "title": "Ran", "status": "downloading", "folder": str(tmp_path / "Ran (1985)")}
    jobs._JOBS["end"] = {"id": "end", "tmdb": 2, "title": "Heat", "status": "done", "folder": str(tmp_path / "Heat (1995)")}
    assert audit.active_folders() == {str(tmp_path / "Ran (1985)")}


def test_audit_duplicates_storage_rank_and_missing_subs():
    items = [{"tmdb": 1, "title": "Alien", "year": 1979, "file": "D:/A/a.mkv", "size": 60e9, "duration_ms": 117 * 60000},
             {"tmdb": 1, "title": "Alien", "year": 1979, "file": "D:/A/b.mkv", "size": 20e9, "duration_ms": 117 * 60000},
             {"tmdb": 2, "title": "Heat", "year": 1995, "file": "D:/H/h.mkv", "size": 30e9, "duration_ms": 170 * 60000},
             {"tmdb": 3, "title": "Ran", "year": 1985, "file": "D:/R/r.mkv", "size": 40e9, "duration_ms": 0}]
    d = audit.find_duplicates(items)
    assert len(d) == 1 and d[0]["tmdb"] == 1 and d[0]["extra_gb"] == 20.0
    r = audit.gb_per_hour(items, top=3, runtime_of=lambda t: 162 if t == 3 else None)
    assert [x["title"] for x in r] == ["Alien", "Ran", "Heat"] and r[0]["gb_per_hour"] == pytest.approx(30.8, abs=0.1)
    m = audit.missing_english(items, {1: "en", 2: "en", 3: "ja"}.get, lambda it: False)
    assert [x["title"] for x in m] == ["Ran"]


def test_translation_batches_cues_instead_of_one_request_each(monkeypatch):
    srt = "\n\n".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\nfrase numero {i}" for i in range(1, 41))
    calls = []

    def fake(method, url, params=None, timeout=30, **k):
        calls.append(params["q"])
        return {"responseStatus": 200, "responseData": {"translatedText": "\n".join(
            l.replace("frase numero", "sentence number") for l in params["q"].split("\n"))}}
    monkeypatch.setattr(subtitles, "request", fake)
    monkeypatch.setattr(subtitles, "_argos", lambda lang: None)
    monkeypatch.setattr(subtitles.time, "sleep", lambda s: None)
    out = subtitles.translate_srt(srt, "it")
    assert len(calls) < 6 and all(len(q.encode("utf-8")) <= subtitles.BATCH_BYTES for q in calls)
    assert "sentence number 40" in out and out.count("-->") == 40 and "00:00:07,000 --> 00:00:07,900" in out


def test_translation_falls_back_cue_by_cue_when_lines_merge(monkeypatch):
    srt = "1\n00:00:01,000 --> 00:00:02,000\nciao\n\n2\n00:00:03,000 --> 00:00:04,000\naddio"
    monkeypatch.setattr(subtitles, "_argos", lambda lang: None)
    monkeypatch.setattr(subtitles.time, "sleep", lambda s: None)
    tr = {"ciao": "hello", "addio": "goodbye", "ciao\naddio": "hello goodbye"}          # the batch came back as one line
    monkeypatch.setattr(subtitles, "request", lambda m, u, params=None, **k:
                        {"responseStatus": 200, "responseData": {"translatedText": tr[params["q"]]}})
    out = subtitles.translate_srt(srt, "it")
    assert "hello" in out and "goodbye" in out and "hello goodbye" not in out


def test_translation_prefers_offline_argos(monkeypatch):
    monkeypatch.setattr(subtitles, "_argos", lambda lang: (lambda t: t.upper()))
    monkeypatch.setattr(subtitles, "request", lambda *a, **k: pytest.fail("no network when argostranslate works"))
    out = subtitles.translate_srt("1\n00:00:01,000 --> 00:00:02,000\nciao", "it")
    assert "CIAO" in out


def test_a_private_torrent_waiting_in_torboxs_own_queue_keeps_its_protection(monkeypatch):
    """TorBox doesn't list queued torrents in mylist. One that hasn't started yet isn't "gone": marking it freed let
    free_slots stop it at ratio 0 the moment it finished (Brazil, Black Box, 2026-12-20)."""
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    monkeypatch.setenv("TORBOX_API_KEY", "test-key")
    jobs._JOBS["w"] = {**_privjob("w", 5, hours_ago=2), "status": "torbox"}
    tb = _TB([])                                                # still in TorBox's queue, so not listed yet
    assert jobs.release_seeds(tb) == []
    row = next(r for r in store.torrents(jobs._db()) if r["job_id"] == "w")
    assert not row["freed_at"]
    tb.ts = [{"id": 5, "hash": "aa", "active": True, "download_finished": True, "ratio": 0.0}]
    jobs._JOBS["w"]["status"] = "done"
    jobs.free_slots(tb)
    assert tb.ops == []                                         # finished now, and still owes its tracker


def test_a_finished_torrent_that_left_torbox_is_marked_freed(monkeypatch):
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    monkeypatch.setenv("TORBOX_API_KEY", "test-key")
    jobs._JOBS["g"] = _privjob("g", 6, hours_ago=3)             # done: its record counts as finished
    row = lambda: next(r for r in store.torrents(jobs._db()) if r["job_id"] == "g")
    for _ in range(jobs.GONE_AFTER + 1):
        jobs.release_seeds(_TB([]))                             # nothing listed at all: TorBox's answer is the problem
    assert not row()["freed_at"]
    other = {"id": 99, "hash": "zz", "download_finished": True}
    for _ in range(jobs.GONE_AFTER - 1):
        jobs.release_seeds(_TB([other]))
    assert not row()["freed_at"]                                # a few short answers don't end its protection
    jobs.release_seeds(_TB([other, {"id": 6, "hash": "aa", "download_finished": True, "ratio": 0.0}]))
    for _ in range(jobs.GONE_AFTER - 1):
        jobs.release_seeds(_TB([other]))
    assert not row()["freed_at"]                                # seen again meanwhile: the count starts over
    jobs.release_seeds(_TB([other]))
    row = row()
    assert row["freed_why"] == "no longer on TorBox"


def test_cancelling_a_film_in_torboxs_waiting_line_takes_it_out_of_that_line(monkeypatch):
    gone = []

    class TB:
        def __init__(self, key):
            pass

        def delete_queued(self, qid):
            gone.append(qid)
    monkeypatch.setattr(jobs, "TorBox", TB)
    jobs._JOBS["cq"] = {"id": "cq", "tmdb": 1, "title": "C", "status": "torbox", "torbox_queued": 6288613, "log": []}
    jobs._JOBS["cs"] = {"id": "cs", "tmdb": 2, "title": "S", "status": "torbox", "torbox_id": 55, "torbox_queued": 7, "log": []}
    assert jobs.cancel("cq") and jobs.cancel("cs")
    assert gone == [6288613]                    # a torrent TorBox already started is left for free_slots


def test_add_can_name_the_exact_release_to_upgrade_to(monkeypatch):
    """The Raid 2 (2026-12-21): the FraMeSToR uncut remux had no hash in the listings, so only its name can pick it."""
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    got = {}

    def submit(tid, title="", year=None, pick_hash=None, **kw):
        got.update(tid=tid, hash=pick_hash, **kw)
        return {"id": "x", "tmdb": tid, "status": "queued"}
    monkeypatch.setattr(jobs, "submit", submit)
    srv, base = _serve()
    try:
        name = "The Raid 2 2014 Uncut BluRay 1080p DTS-HD MA 5 1 AVC REMUX-FraMeSToR"
        req = urllib.request.Request(base + "/api/plex/add", method="POST", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"tmdb_id": 180299, "title": "The Raid 2", "year": 2014,
                                                      "upgrade": [name, "  "]}).encode())
        assert urllib.request.urlopen(req, timeout=10).status == 202
        assert got["tid"] == 180299 and got["upgrade"] == [name] and got["hash"] is None
        req.data = json.dumps({"tmdb_id": 5, "upgrade": "not a list", "seen_ok": True}).encode()
        urllib.request.urlopen(req, timeout=10)
        assert got["upgrade"] is None                       # anything but a list of names is ignored
    finally:
        srv.shutdown()


def test_torrents_wrongly_marked_gone_while_queued_get_their_protection_back(monkeypatch):
    """29 private torrents waiting in TorBox's queue were marked "no longer on TorBox" by the old bug (2026-12-21)."""
    monkeypatch.setenv("PRIVATE_SEED_HOURS", "240")
    monkeypatch.setenv("TORBOX_API_KEY", "test-key")
    db = jobs._db()
    k1 = store.track_torrent(db, job_id="q1", tmdb=1, torbox_id=None, hash_="aa", name="Q", tracker="TorrentLeech",
                             private=True, required_seed_hours=240)
    k2 = store.track_torrent(db, job_id="q2", tmdb=2, torbox_id=9, hash_="bb", name="G", tracker="TorrentLeech",
                             private=True, required_seed_hours=240)
    store.update_torrent(db, k1, freed_at=time.time(), freed_why="no longer on TorBox")
    store.update_torrent(db, k2, finished_at=time.time() - 300 * 3600, freed_at=time.time(), freed_why="no longer on TorBox")
    tb = _TB([{"id": 5, "hash": "aa", "active": True, "download_finished": True, "ratio": 0.0, "name": "Q"}])
    assert jobs.release_seeds(tb) == [] and tb.ops == []      # it finished now: it owes its tracker, so it keeps seeding
    rows = {r["job_id"]: r for r in store.torrents(db)}
    assert not rows["q1"]["freed_at"] and rows["q1"]["finished_at"]
    assert rows["q2"]["freed_why"] == "no longer on TorBox"   # it had finished and then left TorBox: really gone


def _post(base, body):
    req = urllib.request.Request(base + "/api/plex/add", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps(body).encode())
    try:
        r = urllib.request.urlopen(req, timeout=10)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_add_refuses_a_film_you_have_seen_unless_told_to(monkeypatch):
    """Cedric (2026-12-22): "you have downloads queued for shit I have already seen, do not do that unless instructed".
    Bone Tomahawk and Jesse James got in because Add never checked."""
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    added = []
    monkeypatch.setattr(jobs, "submit", lambda tid, *a, **k: added.append(tid) or {"id": "x", "tmdb": tid, "status": "queued"})
    monkeypatch.setattr(jobs, "seen_already", lambda tid, title="", year=None: tid == 1)
    srv, base = _serve()
    try:
        code, d = _post(base, {"tmdb_id": 1, "title": "Bone Tomahawk", "year": 2015})
        assert code == 409 and d["seen"] and added == []
        assert _post(base, {"tmdb_id": 1, "title": "Bone Tomahawk", "seen_ok": True})[0] == 202       # a click in the app
        assert _post(base, {"tmdb_id": 1, "upgrade": ["Better.Copy-GRP"]})[0] == 202                  # a better copy of one he has
        assert _post(base, {"tmdb_id": 2, "title": "Unseen"})[0] == 202
        assert added == [1, 1, 2]

        def unknown(*a, **k):
            raise RuntimeError("export unreadable")
        monkeypatch.setattr(jobs, "seen_already", unknown)
        assert _post(base, {"tmdb_id": 3})[0] == 503 and added == [1, 1, 2]     # can't tell: don't guess
    finally:
        srv.shutdown()


def test_the_app_button_says_a_click_is_an_instruction():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    assert "seen_ok: true" in js.split("async function plexAdd", 1)[1].split("\n  }\n", 1)[0]


def test_seen_counts_plex_history_and_titles_of_deleted_films(monkeypatch):
    from cinema import nextup
    from cinema.acquire import autopilot
    monkeypatch.setattr(nextup, "seen_strict", lambda: {10})
    monkeypatch.setattr(autopilot, "library", lambda force=False: {"watched": {20}, "watched_keys": {"ravenous": {1999}}})
    assert jobs.seen_already(10) and jobs.seen_already(20)
    assert jobs.seen_already(99, "Ravenous", 1999) and jobs.seen_already(99, "ravenous", 2000)    # deleted from Plex: by title
    assert not jobs.seen_already(99, "Ravenous", 2010) and not jobs.seen_already(98, "Hard Target", 1993)
    monkeypatch.setattr(autopilot, "library", lambda force=False: {"watched": set(), "watched_keys": None})
    with pytest.raises(RuntimeError):                      # the history couldn't be read: refuse rather than guess
        jobs.seen_already(98, "Hard Target", 1993)


def test_library_reads_plex_play_history(monkeypatch):
    """Plays by another Plex user leave a film's own viewCount at 0 (all 133 films showed 0 on 2026-12-22)."""
    from cinema.acquire import autopilot, plex as plexmod
    monkeypatch.setenv("PLEX_TOKEN", "test-token")

    class P:
        def __init__(self, *a):
            pass

        def sections(self):
            return [{"id": "1", "type": "movie"}]

        def _get(self, path, **kw):
            if path.startswith("/library/sections/"):
                return {"MediaContainer": {"Metadata": [
                    {"ratingKey": "500", "title": "The Proposition", "year": 2005, "viewCount": 0,
                     "Guid": [{"id": "tmdb://16608"}]},
                    {"ratingKey": "501", "title": "Hard Target", "year": 1993, "Guid": [{"id": "tmdb://2"}]}]}}
            if path == "/status/sessions/history/all" and down:
                raise OSError("Plex is busy")
            if path == "/status/sessions/history/all":
                if "type" in kw:              # as the real server answers (2026-12-22): 2 plays instead of 1,059
                    return {"MediaContainer": {"Metadata": []}}
                return {"MediaContainer": {"Metadata": [
                    {"type": "episode", "title": "Hard Target", "originallyAvailableAt": "1993-01-01"},
                    {"type": "movie", "title": "The Proposition", "originallyAvailableAt": "2005-10-06"},
                    {"type": "movie", "title": "Ravenous", "year": 1999}]}}
            return {}
    down = []
    monkeypatch.setattr(plexmod, "Plex", P)
    lib = autopilot.library(force=True)
    assert lib["watched"] == {16608}                       # the real history doesn't say which library film was played
    assert lib["watched_keys"] == {"the proposition": {2005}, "ravenous": {1999}}
    down.append(1)
    assert autopilot.library(force=True)["watched_keys"] is None
    autopilot.invalidate_library()


def test_an_unreadable_letterboxd_export_stops_strict_callers(monkeypatch):
    from cinema import nextup
    nextup._C.pop("_wids", None)
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": []})
    monkeypatch.setattr(nextup, "live_seen", lambda: set())
    monkeypatch.setattr(nextup, "feedback_ids", lambda t: set())
    import cinema.catalog as cat
    monkeypatch.setattr(cat, "load_matches", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(nextup, "_cat", lambda: (_ for _ in ()).throw(RuntimeError("catalogue unreadable")))
    try:
        assert nextup._seen() == set()                      # pages still work
        with pytest.raises(RuntimeError):
            nextup.seen_strict()                            # fetching doesn't guess
    finally:
        nextup._C.pop("_wids_err", None)
        nextup._C.pop("_wids", None)


def test_autopilot_names_what_holds_torbox_instead_of_adding_films_that_cant_start(monkeypatch):
    tb = _ten_owed_seeds(monkeypatch)
    jobs.free_slots(tb)
    st = {"settings": {**autopilot.DEFAULTS, "enabled": True, "max_active": 1, "night_max_active": 1},
          "history": [{"tmdb": 1, "title": "W", "job": "w", "t": time.time()}]}
    monkeypatch.setattr(autopilot, "state", lambda: st)
    monkeypatch.setattr(autopilot, "library", lambda force=False: {"tmdb": set(), "watched": set(), "n": 0})
    monkeypatch.setattr(autopilot, "load", lambda: type("S", (), {"missing": lambda self: []})())
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: pytest.fail("added a film TorBox can't start"))
    said = autopilot.step()
    assert said.startswith("waiting: 1 autopilot download(s) on the way; all 10 TorBox slots are taken: 10 finished")
