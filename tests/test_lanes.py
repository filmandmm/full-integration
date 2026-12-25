import threading
import time

from cinema.acquire import jobs
from cinema.acquire import load as pc
from tests.test_queue import q  # noqa: F401

CALM = {"cpu": 20, "free_gb": 5, "disk_ms": 10}


def _until(cond, secs=10.0):
    """Wait for the copy threads to get there: the first save of a job can take a second on a busy drive."""
    end = time.time() + secs
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


def test_steps_down_under_strain_and_back_up_after_calm(monkeypatch):
    monkeypatch.setattr(pc, "_S", {"lanes": 3, "why": "", "ok_since": 0.0, "thread": None, "disk": None, "busy": 9})
    monkeypatch.setattr(pc, "DAY", {"most": 3})
    monkeypatch.setattr(pc, "_hour", lambda now: 12)          # daytime: overnight has its own test
    assert pc.step(CALM, 1000) == 3
    assert pc.step({**CALM, "cpu": 95}, 1000) == 2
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
    assert _until(lambda: len(running) == 2)
    time.sleep(0.3)                                         # the third would have started by now if it could
    assert len(running) == 2 and max(peak) == 2
    lanes[0] = 1
    assert _until(lambda: len(running) == 1)
    go.set()
    for t in ts:
        t.join(5)
    assert all(j["status"] == "scanning" for j in js) and jobs._LANES == []


def test_two_side_by_side_when_one_is_big(q, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pc, "lanes", lambda: 3)
    monkeypatch.setattr(pc, "DAY", {"most": 3})
    monkeypatch.setattr(pc, "_hour", lambda now: 12)          # daytime: overnight has its own test
    a, b, c = (q(t, year=1990, status="downloading", total_bytes=g * 1e9) for t, g in (("A", 20), ("B", 25), ("C", 22)))
    monkeypatch.setattr(jobs, "_LANES", [a["id"], b["id"], c["id"]])
    assert jobs._side_by_side() == 3
    b["total_bytes"] = 45e9
    assert jobs._side_by_side() == 2


def test_a_broken_copy_lets_the_next_go_then_finishes(q, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(pc, "lanes", lambda: 1)
    monkeypatch.setattr(pc, "start", lambda: None)
    monkeypatch.setattr(jobs.watching, "holding", lambda now=None: "")
    monkeypatch.setattr(jobs, "_LANES", [])
    monkeypatch.setattr(jobs, "RETRY_S", 0)
    calls = []

    def fetch(link, dest, progress=None, should_stop=None, connections=0):
        calls.append(dest.name[0])
        time.sleep(0.2)
        if calls == ["A"]:
            raise jobs.HTTPError(0, "download failed")
    monkeypatch.setattr(jobs, "fetch", fetch)
    S = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": False})()
    js = [q(t, year=1990, status="downloading", torbox_id=1, files=[{"id": 1, "name": f"{t}.mkv", "size": 9 * 10 ** 9}]) for t in "AB"]
    ts = [threading.Thread(target=jobs._copy, args=(j, S, None), daemon=True) for j in js]
    ts[0].start()
    assert _until(lambda: calls)                            # A takes the lane first
    ts[1].start()
    for t in ts:
        t.join(10)
    assert calls == ["A", "B", "A"] and all(j["status"] == "scanning" for j in js)


def test_private_downloads_run_besides_a_line_full_of_torbox_copies(monkeypatch):
    """2026-12-24: TorBox copies go ahead in the shared lanes, and with a dozen waiting no private download ever ran
    (39 stopped in qBittorrent while TorBox alone gave 16 MB/s). The first HOME_LANES private ones now always run."""
    tb = [{"id": f"t{i}", "status": "downloading"} for i in range(6)]
    home = [{"id": f"h{i}", "status": "downloading", "home_hash": f"x{i}"} for i in range(5)]
    monkeypatch.setattr(jobs, "_JOBS", {j["id"]: j for j in tb + home})
    monkeypatch.setattr(jobs, "_LANES", [j["id"] for j in tb + home])
    monkeypatch.setattr(jobs, "_side_by_side", lambda: 4)
    running = [j["id"] for j in tb + home if jobs._my_lane(j)]
    assert running == ["t0", "t1", "t2", "t3"] + [f"h{i}" for i in range(min(5, jobs.HOME_LANES))]
    monkeypatch.setattr(jobs, "_side_by_side", lambda: 1)          # the PC is struggling: one private one at most
    assert [j["id"] for j in tb + home if jobs._my_lane(j)] == ["t0", "h0"]


def test_a_private_download_already_in_the_shared_lanes_doesnt_take_a_second_place(monkeypatch):
    jobs_ = [{"id": "h0", "status": "downloading", "home_hash": "a"}, {"id": "t0", "status": "downloading"},
             *({"id": f"h{i}", "status": "downloading", "home_hash": f"x{i}"} for i in range(1, 6))]
    monkeypatch.setattr(jobs, "_JOBS", {j["id"]: j for j in jobs_})
    monkeypatch.setattr(jobs, "_LANES", [j["id"] for j in jobs_])
    monkeypatch.setattr(jobs, "HOME_LANES", 2)
    monkeypatch.setattr(jobs, "_side_by_side", lambda: 2)
    assert [j["id"] for j in jobs_ if jobs._my_lane(j)] == ["h0", "t0", "h1"]     # h0 counts as one of the private ones


def test_a_torbox_copy_that_broke_off_still_goes_ahead_of_private_downloads(monkeypatch):
    """2026-12-25: a TorBox copy stepped aside once sat behind every private download all night, ten copies waiting."""
    tb = [{"id": f"t{i}", "status": "downloading", "_stepped": 1} for i in range(3)]
    home = [{"id": f"h{i}", "status": "downloading", "home_hash": f"x{i}"} for i in range(8)]
    tb.append({"id": "t3", "status": "downloading", "_stepped": 2, "progress": 0.9})
    tb.append({"id": "t4", "status": "downloading"})
    monkeypatch.setattr(jobs, "_JOBS", {j["id"]: j for j in home + tb})
    monkeypatch.setattr(jobs, "_LANES", [])
    for j in home + tb:
        jobs._enter_lane(j["id"])
    assert jobs._LANES[:5] == ["t4", "t0", "t1", "t2", "t3"]       # every copy first; among them, unbroken ones lead
    assert all(i.startswith("h") for i in jobs._LANES[5:])
    monkeypatch.setattr(jobs, "_side_by_side", lambda: 4)
    running = [j["id"] for j in home + tb if jobs._my_lane(j)]
    assert {"t4", "t0", "t1", "t2"} <= set(running) and "t3" not in running
    assert sum(i.startswith("h") for i in running) == min(8, jobs.HOME_LANES)
