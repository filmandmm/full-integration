import threading
import time

import pytest

from cinema.acquire import jobs


@pytest.fixture
def q(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    for n, v in (("_JOBS", {}), ("_HOLD", set()), ("_WAIT", {}), ("_STOP", set()), ("_PAUSE", set())):
        monkeypatch.setattr(jobs, n, v)

    def mk(i, **kw):
        j = {"id": i, "tmdb": 1, "title": i, "status": "adding", "created": 0, "candidates": [{}], **kw}
        jobs._JOBS[i] = j
        return j
    return mk


def test_clicked_films_go_before_autopilot_and_rush_never_waits(q):
    a, b = q("a"), q("b")
    jobs._take_turn(a); jobs._take_turn(b)
    jobs._take_turn(q("now", rush=True))          # returns at once
    order = []

    def wait(j):
        jobs._take_turn(j); order.append(j["id"])
    ths = [threading.Thread(target=wait, args=(q(i, **k),), daemon=True) for i, k in
           (("auto", {"origin": "autopilot", "created": 1}), ("click", {"origin": "button", "created": 9}))]
    for t in ths:
        t.start()
    time.sleep(0.3)
    assert order == []
    jobs._end_turn(a); time.sleep(0.3)
    assert order == ["click"]
    jobs._end_turn(b); time.sleep(0.3)
    assert order == ["click", "auto"]


def test_cancel_while_waiting_leaves_the_line(q):
    jobs._take_turn(q("a")); jobs._take_turn(q("b"))
    c = q("c"); jobs._STOP.add("c")
    with pytest.raises(InterruptedError):
        jobs._take_turn(c)
    assert "c" not in jobs._WAIT


def test_free_slots_only_stops_our_idle_torrents(q):
    q("live", status="torbox", torbox_id=1)
    q("swapped", status="torbox", torbox_id=9, stalled=["dead"])
    q("done", status="done", torbox_id=3)
    q("done2", status="done", torbox_id=4)

    class TB:
        stopped = []

        def mylist(self):
            return [{"id": 1, "active": True, "hash": "x"}, {"id": 2, "active": True, "hash": "DEAD"},
                    {"id": 3, "active": True, "hash": "y", "download_finished": True, "peers": 0},
                    {"id": 4, "active": True, "hash": "z", "download_finished": True, "peers": 2},
                    {"id": 5, "active": True, "hash": "someone-elses"}]

        def control(self, i, op):
            assert op == "stop_seeding"
            self.stopped.append(i)
    tb = TB(); jobs.free_slots(tb)
    assert tb.stopped == [2, 3]
