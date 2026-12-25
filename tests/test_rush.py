"""Rushing a film (2026-12-23): "Find a way to assign a priority/rush tag to certain films, that one first and foremost".
A rushed film takes the first runner and every other download makes way for it while it comes to the PC."""
import json
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from cinema.acquire import jobs


@pytest.fixture
def q(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    for n, v in (("_JOBS", {}), ("_HOLD", set()), ("_WAIT", {}), ("_STOP", set()), ("_PAUSE", set()),
                 ("_SPACE", {}), ("_COPYING", set()), ("_PENDING", []), ("_LANES", []), ("TB_MAX", 1),
                 ("_room", lambda s: 1e15), ("_side_by_side", lambda: 3)):
        monkeypatch.setattr(jobs, n, v)

    def mk(i, **kw):
        j = {"id": i, "tmdb": 1, "title": i, "status": "downloading", "created": 0, "candidates": [{}], "log": [], **kw}
        jobs._JOBS[i] = j
        jobs._LANES.append(i)
        return j
    return mk


def test_every_other_film_makes_way_while_a_rushed_film_downloads(q):
    other, cliff = q("other"), q("Cliff Booth", status="looking")
    assert jobs._my_lane(other)
    jobs.set_rush("Cliff Booth")
    assert jobs._my_lane(other)                   # still finding its release: nothing to make way for yet
    cliff["status"] = "downloading"
    assert jobs._my_lane(cliff) and not jobs._my_lane(other)
    assert jobs._rush_ahead(other) == "Cliff Booth"
    cliff["status"] = "done"                      # in Plex: the rest carry on by themselves
    assert jobs._my_lane(other)


def test_a_waiting_copy_says_which_rushed_film_it_waits_for(q, monkeypatch):
    other, cliff = q("other"), q("Cliff Booth", rush=True)
    monkeypatch.setattr(jobs.SHUTDOWN, "wait", lambda t: cliff.update(status="done"))
    jobs._wait_lane(other)
    assert any("waiting while Cliff Booth (rushed) downloads first" in m for m in other["log"])


def test_rushing_is_a_switch_and_unknown_films_are_refused(q):
    q("a")
    assert jobs.set_rush("nope") is None
    assert jobs.set_rush("a")["rush"] is True
    assert "rushed" in jobs._JOBS["a"]["msg"]
    assert "rush" not in jobs.set_rush("a", on=False)
    assert jobs._JOBS["a"]["msg"] == "no longer rushed"


def test_a_rushed_film_waiting_for_a_runner_starts_at_once(q, monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "start", lambda jid, now=False: started.append((jid, now)))
    q("a", status="queued")
    jobs._PENDING.append("a")
    jobs.set_rush("a")
    assert started == [("a", True)]


def test_a_film_rushed_while_it_queues_for_a_torbox_place_stops_queueing(q):
    first, later = q("first", status="adding"), q("later", status="adding", created=5)
    jobs._take_turn(first)                        # takes the only place
    done = []
    t = threading.Thread(target=lambda: (jobs._take_turn(later), done.append(1)), daemon=True)
    t.start()
    time.sleep(0.3)
    assert done == []
    jobs.set_rush("later")
    t.join(3)
    assert done == [1]


def test_add_can_rush_a_film_and_submit_marks_it(q, monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "start", lambda jid, now=False: started.append((jid, now)))
    monkeypatch.setattr(jobs, "_save", lambda: None)
    j = jobs.submit(9, "Club Kid", 2026, origin="autopilot", rush=True)
    assert j["rush"] is True and started == [(j["id"], True)]   # even autopilot's film starts at once when rushed


def _serve():
    from cinema.server import Handler
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _post(base, path, body, headers=None):
    req = urllib.request.Request(base + path, method="POST", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        r = urllib.request.urlopen(req, timeout=10)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_the_rush_endpoint_and_add_with_rush(q, monkeypatch):
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    got = {}
    monkeypatch.setattr(jobs, "submit", lambda tid, title="", year=None, pick_hash=None, **kw:
                        got.update(kw) or {"id": "x", "tmdb": tid, "status": "queued"})
    q("a", status="queued")
    srv, base = _serve()
    try:
        assert _post(base, "/api/plex/add", {"tmdb_id": 5, "seen_ok": True, "rush": True})[0] == 202
        assert got["rush"] is True
        assert _post(base, "/api/plex/add", {"tmdb_id": 5, "seen_ok": True})[0] == 202
        assert got["rush"] is False
        assert _post(base, "/api/plex/rush", {"id": "a"}) == (200, {"id": "a", "rush": True})
        assert _post(base, "/api/plex/rush", {"id": "a", "on": False}) == (200, {"id": "a", "rush": False})
        assert _post(base, "/api/plex/rush", {"id": "missing"})[0] == 404
        assert _post(base, "/api/plex/rush", {"id": "a"}, {"Origin": "http://evil.example"})[0] == 403
    finally:
        srv.shutdown()


def test_autopilots_rush_goes_first_but_stops_nothing(q):
    other, match = q("other"), q("Close Match", origin="autopilot")
    jobs.set_rush("Close Match")
    assert jobs._my_lane(match) and jobs._my_lane(other) and jobs._rush_ahead(other) == ""
    mine = q("Cliff Booth", origin="button")
    jobs.set_rush("Cliff Booth")                  # one you rushed still has the whole line
    assert not jobs._my_lane(other) and jobs._rush_ahead(other) == "Cliff Booth"
