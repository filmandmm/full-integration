"""The "Pause all downloads" switch (cinema/acquire/hold.py)."""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from cinema.acquire import autopilot, hold, jobs, notify, watching
from tests.test_queue import q  # noqa: F401

GB = 10 ** 9


def until(ok, secs=6):
    end = time.time() + secs
    while time.time() < end and not ok():
        time.sleep(0.02)
    assert ok()


def test_the_switch_survives_a_restart_and_pressing_twice_changes_nothing(monkeypatch):
    seq = notify.current_seq()
    at = hold.switch(True)
    assert at and hold.switch(True) == at and hold.on()
    assert [e["type"] for _, e in notify.since(seq, 0)] == ["hold"]
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})          # the app restarted
    assert hold.since() == at
    hold.switch(False)
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})
    assert not hold.on()


def test_a_copy_stops_and_carries_on_where_it_was(q, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(watching, "holding", lambda now=None: "")
    calls = []

    def fetch(link, dest, progress=None, should_stop=None, connections=0):
        calls.append(1)
        if len(calls) == 1:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.with_name(dest.name + ".part").write_bytes(b"half")
            while not should_stop():
                time.sleep(0.01)
            raise InterruptedError
        assert not should_stop()
        assert dest.with_name(dest.name + ".part").read_bytes() == b"half"
    monkeypatch.setattr(jobs, "fetch", fetch)
    S = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": False})()
    j = q("F", year=1990, status="downloading", torbox_id=1, files=[{"id": 1, "name": "F.1990.mkv", "size": 9 * GB}])
    t = threading.Thread(target=jobs._copy, args=(j, S, None), daemon=True); t.start()
    until(lambda: calls == [1])
    hold.switch(True)
    until(lambda: hold.MSG in j["msg"])
    time.sleep(0.3)
    assert calls == [1] and j["status"] == "downloading"
    hold.switch(False)
    t.join(8)
    assert calls == [1, 1] and j["status"] == "scanning"


def _pipeline(monkeypatch, tmp_path):
    """The real pipeline up to TorBox, recording what it asks for."""
    did = []
    S = type("S", (), {"movies_dir": str(tmp_path), "torbox_key": "k", "plex_url": "http://example-host", "plex_token": "x",
                       "missing": lambda self: [], "sources": lambda self: []})()
    monkeypatch.setattr(jobs, "load", lambda: S)
    monkeypatch.setattr(jobs, "film_info", lambda *a: did.append("search") or (_ for _ in ()).throw(RuntimeError("stop here")))
    monkeypatch.setattr(jobs, "_easiest_first", lambda j, tb: None)
    monkeypatch.setattr(jobs, "_add_to_torbox", lambda tb, c: did.append("add") or (_ for _ in ()).throw(RuntimeError("stop here")))
    return did


@pytest.mark.parametrize("status,step", [("queued", "search"), ("adding", "add")])
def test_no_film_starts_while_everything_is_paused(q, monkeypatch, tmp_path, status, step):  # noqa: F811
    did = _pipeline(monkeypatch, tmp_path)
    hold.switch(True)
    j = q("F", year=1990, status=status, candidates=[{"title": "F.1990", "hash": "a", "size": GB}])
    t = threading.Thread(target=jobs._run, args=("F",), daemon=True); t.start()
    until(lambda: j.get("msg") == hold.MSG)
    time.sleep(0.2)
    assert did == [] and j["status"] == status
    hold.switch(False)
    t.join(8)
    assert did == [step]


def test_a_held_film_can_still_be_stopped(q, monkeypatch, tmp_path):  # noqa: F811
    did = _pipeline(monkeypatch, tmp_path)
    hold.switch(True)
    j = q("F", status="queued")
    t = threading.Thread(target=jobs._run, args=("F",), daemon=True); t.start()
    until(lambda: j.get("msg") == hold.MSG)
    assert jobs.cancel("F")
    t.join(5)
    assert not t.is_alive() and j["status"] == "cancelled" and did == []


def test_resume_all_leaves_films_paused_one_by_one(q):  # noqa: F811
    j = q("F", status="paused", paused_from="downloading")
    hold.switch(True); hold.switch(False)
    assert j["status"] == "paused"


def test_ready_films_and_autopilot_wait_too(q, monkeypatch):  # noqa: F811
    monkeypatch.setattr(jobs, "TorBox", lambda *a: pytest.fail("asked TorBox while paused"))
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: pytest.fail("added a film while paused"))
    q("F", status="adding")
    hold.switch(True)
    assert jobs.start_ready() == []
    monkeypatch.setattr(autopilot, "state", lambda: {"settings": {**autopilot.DEFAULTS, "enabled": True}, "history": []})
    assert "all downloads are paused" in autopilot.step()
    assert "all downloads are paused" in autopilot.step(force=True)


def test_the_endpoints_switch_it_and_refuse_other_websites(monkeypatch):
    from cinema import server
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    monkeypatch.setattr(autopilot, "library", lambda *a, **k: (_ for _ in ()).throw(OSError("offline test")))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/api/plex/"

    def post(path, **headers):
        r = urllib.request.Request(base + path, data=b"{}", headers={"Content-Type": "application/json", **headers})
        with urllib.request.urlopen(r, timeout=10) as a:
            return json.loads(a.read())
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            post("pause-all", Origin="http://evil.example")
        assert e.value.code == 403 and not hold.on()
        assert post("pause-all")["paused_all"] and hold.on()
        with urllib.request.urlopen(base + "status", timeout=10) as r:
            assert json.loads(r.read())["paused_all"] == hold.since()
        assert post("resume-all")["paused_all"] == 0 and not hold.on()
    finally:
        srv.shutdown()
        srv.server_close()
