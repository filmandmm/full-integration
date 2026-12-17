import threading
import time

from cinema.acquire import jobs
from cinema.acquire import load as pc
from tests.test_queue import q  # noqa: F401

CALM = {"cpu": 20, "free_gb": 5, "disk_ms": 10}


def test_steps_down_under_strain_and_back_up_after_calm(monkeypatch):
    monkeypatch.setattr(pc, "_S", {"lanes": 4, "why": "", "ok_since": 0.0, "thread": None, "disk": None})
    assert pc.step(CALM, 1000) == 4
    assert pc.step({**CALM, "cpu": 95}, 1000) == 3
    assert pc.step({**CALM, "free_gb": 0.5}, 1015) == 2
    for t in (1030, 1045, 1060):
        pc.step({**CALM, "disk_ms": 900}, t)
    assert pc.lanes() == 1                      # one film always keeps going
    assert pc.step(CALM, 1100) == 1 and pc.step(CALM, 1361) == 2


def test_a_copy_gives_up_its_lane_when_the_pc_strains(q, monkeypatch, tmp_path):  # noqa: F811
    lanes, running, peak = [2], set(), []
    monkeypatch.setattr(pc, "lanes", lambda: lanes[0])
    monkeypatch.setattr(pc, "start", lambda: None)
    monkeypatch.setattr(jobs.watching, "holding", lambda now=None: "")
    monkeypatch.setattr(jobs, "_LANES", [])
    go = threading.Event()

    def fetch(link, dest, progress=None, should_stop=None, connections=0):
        running.add(str(dest))
        peak.append(len(running))
        try:
            while not go.is_set():
                if should_stop():
                    raise InterruptedError
                time.sleep(0.01)
        finally:
            running.discard(str(dest))
    monkeypatch.setattr(jobs, "fetch", fetch)
    S = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": False})()
    js = [q(t, year=1990, status="downloading", torbox_id=1, files=[{"id": 1, "name": f"{t}.mkv", "size": 9 * 10 ** 9}]) for t in "ABC"]
    ts = [threading.Thread(target=jobs._copy, args=(j, S, None), daemon=True) for j in js]
    for t in ts:
        t.start()
    time.sleep(0.5)
    assert len(running) == 2 and max(peak) == 2
    lanes[0] = 1
    time.sleep(0.5)
    assert len(running) == 1
    go.set()
    for t in ts:
        t.join(5)
    assert all(j["status"] == "scanning" for j in js) and jobs._LANES == []
