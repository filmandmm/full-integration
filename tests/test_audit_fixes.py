"""Regression tests for the handoff-audit findings fixed in this pass (F8, F13, F15, F16, F17). Offline only."""
import json
import logging
import threading
import time

import pytest

from cinema.acquire import jobs


# ---------------------------------------------------------------- F13: runner threads are capped

@pytest.fixture
def runners(monkeypatch):
    for n, v in (("_HOLD", set()), ("_WAIT", {}), ("_STOP", set()), ("_PAUSE", set()), ("_SPACE", {}),
                 ("_COPYING", set()), ("_ACTIVE_RUN", {}), ("_RUN_DONE", {}), ("MAX_RUNNERS", 2)):
        monkeypatch.setattr(jobs, n, v)
    gate, started = threading.Event(), []

    def run(job_id):
        started.append(job_id)
        gate.wait(5)
    monkeypatch.setattr(jobs, "_run", run)
    return gate, started


def _wait_for(cond, t=3.0):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_autopilot_films_past_the_cap_wait_without_a_thread(runners):
    gate, started = runners
    js = [jobs.submit(100 + i, f"film {i}", 2000, origin="autopilot") for i in range(5)]
    assert _wait_for(lambda: len(started) == 2)
    time.sleep(0.1)
    assert len(started) == 2 and jobs._RUNNERS[0] == 2
    assert jobs._PENDING == [j["id"] for j in js[2:]]
    gate.set()                                     # the running films end: the waiting ones take their places
    assert _wait_for(lambda: len(started) == 5 and jobs._RUNNERS[0] == 0)
    assert jobs._PENDING == []


def test_a_film_you_click_never_waits_behind_the_cap(runners):
    gate, started = runners
    for i in range(3):
        jobs.submit(200 + i, f"auto {i}", 2000, origin="autopilot")
    assert _wait_for(lambda: len(started) == 2)
    j = jobs.submit(300, "mine", 2001)             # origin "button"
    assert _wait_for(lambda: j["id"] in started)
    assert jobs._RUNNERS[0] == 3
    gate.set()
    assert _wait_for(lambda: jobs._RUNNERS[0] == 0)


def test_a_waiting_film_cancelled_meanwhile_is_dropped(runners):
    gate, started = runners
    js = [jobs.submit(400 + i, f"film {i}", 2000, origin="autopilot") for i in range(3)]
    assert _wait_for(lambda: len(started) == 2)
    assert jobs.cancel(js[2]["id"])
    gate.set()
    assert _wait_for(lambda: jobs._RUNNERS[0] == 0)
    assert js[2]["id"] not in started and jobs._PENDING == []


def test_resume_unfinished_and_self_heal_go_through_the_cap(runners):
    gate, started = runners
    for i in range(4):
        jobs._JOBS[f"r{i}"] = {"id": f"r{i}", "tmdb": i, "title": "x", "status": "torbox", "created": i}
    assert jobs.resume_unfinished() == 4
    assert _wait_for(lambda: len(started) == 2)
    assert sorted(jobs._PENDING) == ["r2", "r3"]
    from cinema.acquire import selfheal
    jobs._JOBS["h"] = {"id": "h", "tmdb": 9, "title": "h", "status": "queued", "created": 9}
    selfheal._start("h")
    assert "h" in jobs._PENDING
    gate.set()
    assert _wait_for(lambda: len(started) == 5)


def test_the_pending_order_is_rush_then_clicked_then_autopilot():
    jobs._JOBS.update({"a": {"origin": "autopilot", "created": 1}, "b": {"origin": "button", "created": 5},
                       "c": {"origin": "autopilot", "created": 0, "rush": True}})
    assert sorted("abc", key=jobs._pending_key) == ["c", "b", "a"]


# ---------------------------------------------------------------- F16: Plex away when a film starts

class _S:
    torbox_key = plex_url = plex_token = "x"
    plex_section = None

    def __init__(self, d):
        self.movies_dir = str(d)

    def missing(self):
        return []

    def sources(self):
        return ["fake"]


@pytest.fixture
def pipe(monkeypatch, tmp_path):
    for n, v in (("_STOP", set()), ("_PAUSE", set()), ("PLEX_RETRY_S", 0)):
        monkeypatch.setattr(jobs, n, v)
    monkeypatch.setattr(jobs, "load", lambda: _S(tmp_path))
    monkeypatch.setattr(jobs, "TorBox", lambda key: object())
    monkeypatch.setattr(jobs, "film_info", lambda tid, t="", y=None: {"tmdb": tid, "imdb": None, "title": "Klute", "year": 1971})
    searched = []

    def find(*a, **k):
        searched.append(1)
        return [], {}
    monkeypatch.setattr(jobs, "find_candidates", find)
    return searched


def _plex(answers):
    class P:
        calls = 0

        def __init__(self, *a):
            pass

        def section_for(self, *a):
            P.calls += 1
            a = answers[min(P.calls, len(answers)) - 1]
            if isinstance(a, Exception):
                raise a
            return {"id": "1"}

        def find(self, *a):
            return {"title": "Klute", "year": 1971}
    return P


def test_plex_restarting_is_asked_again_before_the_film_is_fetched(pipe, monkeypatch):
    P = _plex([OSError("connection refused"), {"id": "1"}])
    monkeypatch.setattr(jobs, "Plex", P)
    j = {"id": "k", "tmdb": 1, "title": "Klute", "status": "queued", "created": 0}
    jobs._JOBS["k"] = j
    jobs._pipeline(j)
    assert j["status"] == "in_plex" and P.calls == 2 and pipe == []


def test_plex_away_finds_the_film_in_a_differently_named_folder(pipe, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "Plex", _plex([OSError("down")]))
    d = tmp_path / "Klute (1971) [1080p]"
    d.mkdir()
    (d / "Klute.1971.mkv").write_bytes(b"video")
    (tmp_path / "Klute 2 (1985)").mkdir()        # not the same film
    j = {"id": "k", "tmdb": 1, "title": "Klute", "status": "queued", "created": 0}
    jobs._JOBS["k"] = j
    jobs._pipeline(j)
    assert j["status"] == "in_plex" and j["folder"] == str(d) and pipe == []


def test_plex_away_finds_the_folder_an_earlier_job_filled(pipe, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "Plex", _plex([OSError("down")]))
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "k.mkv").write_bytes(b"video")
    jobs._JOBS["old"] = {"id": "old", "tmdb": 1, "status": "done", "folder": str(other), "created": 0}
    j = {"id": "k", "tmdb": 1, "title": "Klute", "status": "queued", "created": 1}
    jobs._JOBS["k"] = j
    jobs._pipeline(j)
    assert j["status"] == "in_plex" and j["folder"] == str(other)


def test_plex_away_and_film_nowhere_still_downloads(pipe, monkeypatch, tmp_path):
    (tmp_path / "Klute 2 (1985)").mkdir()
    (tmp_path / "Klute 2 (1985)" / "a.mkv").write_bytes(b"v")
    monkeypatch.setattr(jobs, "Plex", _plex([OSError("down")]))
    j = {"id": "k", "tmdb": 1, "title": "Klute", "status": "queued", "created": 0}
    jobs._JOBS["k"] = j
    with pytest.raises(RuntimeError, match="no usable release"):
        jobs._pipeline(j)
    assert pipe == [1]


def test_film_without_a_year_only_matches_its_exact_folder(tmp_path):
    (tmp_path / "Alien 3").mkdir()
    (tmp_path / "Alien 3" / "a.mkv").write_bytes(b"v")
    assert jobs._on_disk(_S(tmp_path), "Alien", None) is None
    (tmp_path / "Alien").mkdir()
    (tmp_path / "Alien" / "a.mkv").write_bytes(b"v")
    assert jobs._on_disk(_S(tmp_path), "Alien", None).parent.name == "Alien"


# ---------------------------------------------------------------- F8: taste rules survive damage

@pytest.fixture
def rules(monkeypatch, tmp_path):
    from cinema import taste
    monkeypatch.setattr(taste, "STATE", tmp_path / "taste_overrides.json")
    return taste


def test_damaged_rules_fall_back_to_the_backup(rules, caplog):
    rules.add_rule("country:IR", 2)
    rules.add_rule("genre:Horror", -3)            # the first save is now the backup
    rules.STATE.write_text('{"rules": [', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        d = rules.load()
    assert [r["key"] for r in d["rules"]] == ["country:IR"]
    assert "damaged" in caplog.text


def test_damaged_rules_with_no_backup_are_kept_aside_and_logged(rules, caplog):
    rules.STATE.write_text('{"rules": [{"key": "genre:Hor', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert rules.load()["rules"] == []
    aside = rules.STATE.with_name(rules.STATE.name + ".corrupt")
    assert aside.read_text(encoding="utf-8").startswith('{"rules": [{"key"')
    assert "no usable backup" in caplog.text
    rules.add_rule("lang:ja", 1)                   # you can carry on; the damaged copy stays put
    assert aside.read_text(encoding="utf-8").startswith('{"rules": [{"key"')


def test_rules_that_cant_be_read_are_never_saved_over(rules, monkeypatch):
    rules.add_rule("country:IR", 2)
    real = rules._read

    def locked(p):
        raise PermissionError("in use by another program")
    monkeypatch.setattr(rules, "_read", locked)
    assert rules.load()["rules"] == []             # lists go on without them this once
    with pytest.raises(RuntimeError, match="not saving over them"):
        rules.add_rule("genre:Horror", -3)
    monkeypatch.setattr(rules, "_read", real)
    assert [r["key"] for r in rules.load()["rules"]] == ["country:IR"]


def test_a_briefly_locked_rules_file_is_read_again(rules, monkeypatch):
    rules.add_rule("country:IR", 2)
    monkeypatch.setattr(rules.time, "sleep", lambda s: None)
    calls = []
    orig = type(rules.STATE).read_text

    def flaky(self, *a, **k):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("locked")
        return orig(self, *a, **k)
    monkeypatch.setattr(type(rules.STATE), "read_text", flaky)
    assert [r["key"] for r in rules.load()["rules"]] == ["country:IR"]


# ---------------------------------------------------------------- F15: background failures are said, once

def test_plex_watch_failures_are_logged_once_per_problem(monkeypatch, caplog):
    from cinema.acquire import watching
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": True, "thread": None})
    err = [RuntimeError("Plex refused")]

    def check():
        raise err[0]
    monkeypatch.setattr(watching, "check", check)
    with caplog.at_level(logging.WARNING, logger="cinema.acquire.watching"):
        for _ in range(3):
            watching._check_logged()
        err[0] = RuntimeError("bad token")
        watching._check_logged()
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 2 and "Plex refused" in msgs[0] and "bad token" in msgs[1]


def test_opensubtitles_login_failure_is_logged(monkeypatch, caplog):
    from cinema.acquire import subtitles

    def boom(*a, **k):
        raise OSError("login refused")
    monkeypatch.setattr(subtitles, "request", boom)
    with caplog.at_level(logging.WARNING, logger="cinema.acquire.subtitles"):
        o = subtitles.OpenSubtitles("k", "user", "pw")
    assert "Authorization" not in o.h and "login refused" in caplog.text


# ---------------------------------------------------------------- F17: each background part starts on its own

def test_one_part_failing_to_start_doesnt_stop_the_rest(monkeypatch):
    import sys
    import types
    from cinema import server
    ran = []
    fake = types.ModuleType("fake_parts")
    fake.ok = lambda: ran.append("ok")

    def bad():
        raise RuntimeError("Plex token missing")
    fake.bad = bad
    monkeypatch.setitem(sys.modules, "fake_parts", fake)
    monkeypatch.setattr(server, "STARTUP_PROBLEMS", {})
    monkeypatch.setattr(server, "PARTS", (("watch", "fake_parts", "bad"), ("resume", "fake_parts", "ok"),
                                          ("missing", "no_such_module_here", "start"), ("autopilot", "fake_parts", "ok")))
    monkeypatch.setattr(server, "_log_to_file", lambda: None)
    srv = server.make_server("127.0.0.1", 0)
    srv.server_close()
    assert ran == ["ok", "ok"]
    assert set(server.STARTUP_PROBLEMS) == {"watch", "missing"}
    assert "Plex token missing" in server.STARTUP_PROBLEMS["watch"]


def test_startup_problems_show_in_the_plex_status(monkeypatch):
    import urllib.request
    from http.server import ThreadingHTTPServer
    from cinema import server
    monkeypatch.setattr(server, "STARTUP_PROBLEMS", {"Plex autopilot": "RuntimeError: x"})
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    from cinema.acquire import autopilot

    def offline(*a, **k):
        raise OSError("offline test")
    monkeypatch.setattr(autopilot, "library", offline)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/plex/status", timeout=10) as r:
            d = json.loads(r.read())
    finally:
        srv.shutdown()
        srv.server_close()
    assert d["startup_problems"] == {"Plex autopilot": "RuntimeError: x"}
