"""Failed films are picked up again by themselves, and the watchdog starts what has stopped."""
import importlib.util
import json
import time
from pathlib import Path

import pytest

from cinema.acquire import autopilot, jobs, selfheal

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0


@pytest.fixture
def heal(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(selfheal, "_start", started.append)
    monkeypatch.setattr(selfheal, "_plex_answers", lambda: True)
    monkeypatch.setattr(autopilot, "OLD", tmp_path / "none.json")

    def go(*js):
        started.clear()
        jobs._JOBS.clear()
        for n, j in enumerate(js):
            d = {"id": f"j{n}", "tmdb": n + 1, "title": f"F{n}", "status": "failed", "created": NOW - 9e5 + n, "updated": NOW - 2e5, **j}
            jobs._JOBS[d["id"]] = d
        selfheal.heal(NOW)
        return started[:]
    return go


def _film(tmp_path):
    (tmp_path / "a.mkv").write_bytes(b"x")
    return {"folder": str(tmp_path), "video": "a.mkv"}


def test_film_on_the_pc_only_needs_plex(heal, tmp_path):
    f = _film(tmp_path)
    assert heal({**f, "torbox_id": 5, "upgrade": ["x"]}) == ["j0"]
    j = jobs._JOBS["j0"]
    assert j["status"] == "scanning" and j["folder"] == f["folder"] and j["torbox_id"] == 5


def test_waits_while_plex_is_away(heal, tmp_path, monkeypatch):
    monkeypatch.setattr(selfheal, "_plex_answers", lambda: False)
    assert heal(_film(tmp_path)) == []
    assert jobs._JOBS["j0"]["status"] == "failed"


def test_broken_copy_carries_on_then_starts_over(heal):
    heal({"failed_from": "downloading", "torbox_id": 5})
    assert jobs._JOBS["j0"]["status"] == "downloading" and jobs._JOBS["j0"]["torbox_id"] == 5
    heal({"failed_from": "downloading", "torbox_id": 5, "heals": 1, "stalled": ["h"], "stalled_ids": [5]})
    j = jobs._JOBS["j0"]
    assert j["status"] == "queued" and "torbox_id" not in j and "stalled" not in j and j["stalled_ids"] == [5]


def test_waits_grow_with_each_failure(heal):
    assert heal({"updated": NOW - 700}) == ["j0"]
    assert heal({"updated": NOW - 700, "heals": 1}) == []
    assert heal({"updated": NOW - 3700, "heals": 1}) == ["j0"]
    assert heal({"updated": NOW - 80000, "heals": 9}) == []
    assert heal({"updated": NOW - 90000, "heals": 9}) == ["j0"]


def test_leaves_alone_what_is_not_its_business(heal, monkeypatch, tmp_path):
    assert heal({"status": "cancelled"}, {"status": "paused"}, {"status": "done"}, {"status": "asking"}) == []
    assert heal({"tmdb": 7}, {"tmdb": 7, "status": "done"}) == []
    assert heal({"tmdb": 7}, {"tmdb": 7, "status": "cancelled"}) == []          # you cancelled the later try
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"tmdb": {"7": "x"}}))
    monkeypatch.setattr(autopilot, "OLD", old)
    assert heal({"tmdb": 7}) == []


def test_failed_upgrade_is_retried_although_the_old_copy_is_done(heal):
    assert heal({"tmdb": 7, "status": "done"}, {"tmdb": 7, "upgrade": ["x"]}) == ["j1"]
    assert heal({"tmdb": 7, "upgrade": ["x"]}, {"tmdb": 7, "status": "done"}) == []      # a later job finished it


def test_at_most_three_searches_a_pass(heal):
    assert len(heal(*[{} for _ in range(6)])) == selfheal.MAX_PER_PASS


def test_job_nobody_works_on_is_restarted(heal, monkeypatch):
    assert heal({"status": "torbox", "updated": NOW - 3600}) == ["j0"]
    assert jobs._JOBS["j0"]["status"] == "torbox"
    monkeypatch.setitem(jobs._ACTIVE_RUN, "j0", "tok")
    assert heal({"status": "torbox", "updated": NOW - 3600}) == []


def test_a_failure_remembers_where_it_happened(monkeypatch):
    j = {"id": "x", "title": "F", "tmdb": 1, "status": "downloading"}
    jobs._JOBS["x"] = j

    def boom(_):
        raise RuntimeError("no")
    monkeypatch.setattr(jobs, "_pipeline", boom)
    jobs._run("x")
    assert j["status"] == "failed" and j["failed_from"] == "downloading"


def test_second_server_cannot_share_the_port():
    from cinema.server import Handler, _Server
    a = _Server(("127.0.0.1", 0), Handler)
    try:
        with pytest.raises(OSError):
            _Server(("127.0.0.1", a.server_address[1]), Handler)
    finally:
        a.server_close()


# ------------------------------------------------------------------------------------------ watchdog
@pytest.fixture
def wd(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("watchdog", ROOT / "scripts" / "watchdog.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.did = []
    for k, f in {"STATE": tmp_path / "s.json", "OFF": tmp_path / "off", "LOG": tmp_path / "w.log"}.items():
        monkeypatch.setattr(m, k, f)
    m.up = {"app": True, "plex": True}
    monkeypatch.setattr(m, "APP", "http://127.0.0.1:1")        # never touch a live server on 8765 during tests
    monkeypatch.setattr(m, "answers", lambda url, *a, **k: m.up["plex" if url == m.PLEX else "app"])
    monkeypatch.setattr(m, "server_pid", lambda: None)
    m.running = {"qbittorrent.exe"}
    monkeypatch.setattr(m, "pids", lambda image: [7] if image in m.running else [])
    monkeypatch.setattr(m, "plex_updating", lambda: False)
    monkeypatch.setattr(m, "plex_exe", lambda: Path("plex.exe"))
    monkeypatch.setattr(m, "autopilot_stale", lambda now: False)
    monkeypatch.setattr(m, "wait_up", lambda *a: True)
    monkeypatch.setattr(m, "start_app", lambda: m.did.append("app"))
    monkeypatch.setattr(m, "start_plex", lambda: m.did.append("plex"))
    monkeypatch.setattr(m, "qbit_exe", lambda: Path("qbittorrent.exe"))
    monkeypatch.setattr(m, "start_qbit", lambda: m.did.append("qbit"))
    monkeypatch.setattr(m, "kill", lambda p: m.did.append(f"kill {p}"))
    return m


def test_watchdog_leaves_running_programs_alone(wd):
    assert wd.main([]) == 0 and wd.did == []


def test_watchdog_starts_what_stopped(wd):
    wd.up.update(app=False, plex=False)
    wd.main([])
    assert wd.did == ["plex", "app"]


def test_watchdog_starts_qbittorrent_when_it_isnt_running(wd):
    wd.running.clear()
    wd.main([])
    assert wd.did == ["qbit"]
    wd.main(["--check"])
    assert wd.did == ["qbit"]                      # --check only looks


def test_watchdog_check_and_off_change_nothing(wd):
    wd.up.update(app=False, plex=False)
    wd.main(["--check"])
    wd.OFF.write_text("")
    wd.main([])
    assert wd.did == []


def test_watchdog_restarts_a_silent_app_only_after_three_passes(wd, monkeypatch):
    wd.up["app"] = False
    monkeypatch.setattr(wd, "server_pid", lambda: 42)
    wd.main([]); wd.main([])
    assert wd.did == []
    wd.main([])
    assert wd.did == ["kill 42", "app"]


def test_watchdog_waits_for_a_plex_update(wd, monkeypatch):
    wd.up["plex"] = False
    monkeypatch.setattr(wd, "plex_updating", lambda: True)
    for _ in range(8):
        wd.main([])
    assert wd.did == []


def test_restart_gives_runners_to_the_films_closest_to_done(monkeypatch):
    """More waiting films than MAX_RUNNERS: the ones already copying or active on TorBox must still start first."""
    ran = []

    class Idle:
        def __init__(self, target, args=(), **k):
            self.args = args

        def start(self):
            ran.append(self.args[0])
    monkeypatch.setattr(jobs.threading, "Thread", Idle)
    monkeypatch.setattr(jobs, "_RUNNERS", [0])
    monkeypatch.setattr(jobs, "_PENDING", [])
    n_wait = jobs.MAX_RUNNERS + 4
    jobs._JOBS.update({f"w{n}": {"id": f"w{n}", "status": "torbox", "created": n} for n in range(n_wait)})
    jobs._JOBS["t"] = {"id": "t", "status": "torbox", "torbox_id": 9, "created": n_wait + 1}
    jobs._JOBS["c"] = {"id": "c", "status": "downloading", "origin": "autopilot", "created": n_wait + 2}
    assert jobs.resume_unfinished() == n_wait + 2
    assert ran[:2] == ["c", "t"] and len(ran) == jobs.MAX_RUNNERS and len(jobs._PENDING) == 6


def test_a_film_waiting_for_a_runner_is_not_an_orphan(heal, monkeypatch):
    monkeypatch.setattr(jobs, "_PENDING", ["j0"])
    assert heal({"status": "torbox", "updated": NOW - 3600}) == []
