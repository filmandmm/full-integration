"""More films copying at once must never make each one slower: a step up is a trial, kept only if the total speed
rises by load.GAIN. Otherwise the lanes go back down for an hour. Autopilot's daytime number is 4 and the copy lanes
follow it."""
import threading
import time

from cinema.acquire import autopilot as A
from cinema.acquire import jobs
from cinema.acquire import load as pc
from tests.test_queue import q  # noqa: F401

CALM = {"cpu": 20, "free_gb": 5, "disk_ms": 10}
MB = 1e6


def _fresh(monkeypatch, lanes=2, busy=9, t=0.0):
    monkeypatch.setattr(pc, "DAY", {"most": 4})
    monkeypatch.setattr(pc, "_hour", lambda now: 12)
    monkeypatch.setattr(pc, "_S", {"lanes": lanes, "why": "", "ok_since": t + pc.EVERY, "thread": None, "disk": None,
                                   "bytes": 0, "busy": busy, "t": t, "base": None, "trial": None, "enough": None})


def _run(t0, t1, mb_s):
    """Copies give mb_s in total; one check every 15 s, as on the PC. Returns the lanes after the last check."""
    for t in range(t0, t1, pc.EVERY):
        pc.copied(int(mb_s * MB * pc.EVERY))
        pc.step(CALM, t)
    return pc._S["lanes"]


def test_a_film_more_that_adds_no_speed_goes_back_and_waits_an_hour(monkeypatch):
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    assert _run(1000, 1000 + pc.CALM, 40) == 2               # measuring two films: 40 MB/s
    assert _run(1000 + pc.CALM, 1000 + pc.CALM + 1, 40) == 3  # calm and every lane busy: try a third
    assert pc._S["trial"]
    end = 1000 + pc.CALM + pc.EVERY + pc.TRY_FOR
    assert _run(1000 + pc.CALM + pc.EVERY, end, 42) == 2     # 42 < 40 * 1.15: the line is full, back to two
    assert pc._S["why"] == pc.LINE_FULL and pc.lanes() == 2
    assert _run(end, end + pc.HOLD - 60, 40) == 2            # no new trial for an hour, however calm
    assert _run(end + pc.HOLD, end + pc.HOLD + pc.EVERY, 40) == 3   # then it tries again


def test_a_film_more_that_speeds_things_up_stays_and_the_next_try_follows(monkeypatch):
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    _run(1000, 1000 + pc.CALM + 1, 20)
    assert pc._S["lanes"] == 3 and pc._S["trial"]
    t = 1000 + pc.CALM + pc.EVERY
    assert _run(t, t + pc.TRY_FOR, 30) == 3                  # 30 >= 20 * 1.15: worth it
    assert not pc._S["trial"] and pc._S["why"] == ""
    assert _run(t + pc.TRY_FOR, t + pc.TRY_FOR + pc.EVERY, 30) == 4   # straight on to a fourth trial
    assert _run(t + pc.TRY_FOR + pc.EVERY, t + 2 * pc.TRY_FOR + pc.EVERY, 31) == 3
    assert _run(t + 3 * pc.TRY_FOR, t + 3 * pc.TRY_FOR + pc.CALM, 30) == 3


def test_no_film_more_while_a_lane_stands_empty(monkeypatch):
    _fresh(monkeypatch, lanes=2, busy=1, t=1000 - pc.EVERY)
    assert _run(1000, 1000 + 3 * pc.CALM, 40) == 2           # nothing waits for a lane, so nothing to try
    assert not pc._S["trial"] and pc._S["base"] is None


def test_a_trial_with_too_few_films_ends_without_a_verdict(monkeypatch):
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    _run(1000, 1000 + pc.CALM + 1, 40)
    assert pc._S["lanes"] == 3 and pc._S["trial"]
    pc._S["busy"] = 2                                         # a film finished; none waiting to take its place
    t = 1000 + pc.CALM + pc.EVERY
    assert _run(t, t + 4 * pc.TRY_FOR, 10) == 3
    assert not pc._S["trial"] and not pc._S["enough"]


def test_strain_during_a_trial_ends_it(monkeypatch):
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    _run(1000, 1000 + pc.CALM + 1, 40)
    assert pc.step({**CALM, "cpu": 95}, 1000 + pc.CALM + pc.EVERY) == 2
    assert not pc._S["trial"] and pc._S["why"] == "the processor is busy"


def test_starts_at_two_after_a_restart():
    assert pc.START == 2


def test_copies_report_their_bytes_and_free_their_lane(q, monkeypatch, tmp_path):  # noqa: F811
    _fresh(monkeypatch, lanes=4, busy=0)
    monkeypatch.setattr(pc, "start", lambda: None)
    monkeypatch.setattr(jobs.watching, "holding", lambda now=None: "")
    monkeypatch.setattr(jobs, "_LANES", [])
    inside = []

    def fetch(link, dest, progress=None, should_stop=None, connections=0):
        inside.append(pc._S["busy"])
        for done in (1 * MB, 3 * MB, 6 * MB):
            progress(int(done), int(6 * MB))
            time.sleep(0.01)
    monkeypatch.setattr(jobs, "fetch", fetch)
    S = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": False})()
    j = q("A", year=1990, status="downloading", torbox_id=1, files=[{"id": 1, "name": "A.mkv", "size": 6 * 10 ** 6}])
    t = threading.Thread(target=jobs._copy, args=(j, S, None), daemon=True)
    t.start()
    t.join(5)
    assert inside == [1] and pc._S["busy"] == 0
    assert pc._S["bytes"] == 5 * MB                           # after the first report: 3 - 1, then 6 - 3


def test_autopilot_daytime_number_reaches_the_copy_lanes_and_caps_at_ten(monkeypatch, tmp_path):
    monkeypatch.setattr(A, "STATE", tmp_path / "ap.json")
    monkeypatch.setattr(pc, "NIGHT", dict(pc.NIGHT))
    monkeypatch.setattr(pc, "DAY", dict(pc.DAY))
    assert A.state()["settings"]["max_active"] == 4
    S = A.update_settings({"max_active": 6})["settings"]
    assert S["max_active"] == 6 and pc.DAY == {"most": 6}
    S = A.update_settings({"max_active": 50, "night_max_active": 0})["settings"]
    assert S["max_active"] == 10 and S["night_max_active"] == 1
