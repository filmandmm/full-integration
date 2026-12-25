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
    monkeypatch.setattr(pc, "RAMP", 0)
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
    monkeypatch.setattr(pc, "RAMP", 0)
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
    # a pc-load thread left running by an earlier test would drain _S["bytes"] on its 15 s tick mid-assertion
    monkeypatch.setattr(pc, "measure", lambda: {})
    monkeypatch.setattr(pc, "step", lambda m, now=None: pc._S["lanes"])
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


def test_qbittorrent_downloads_report_busy_and_bytes_so_lanes_climb_back_up(q, monkeypatch, tmp_path):  # noqa: F811
    """Regression: _copy_home previously never called pc.copying()/pc.copied(), so after a single disk spike dropped
    lanes to 1, qBittorrent downloads stayed pinned at 1 lane forever."""
    from cinema.acquire import home
    _fresh(monkeypatch, lanes=1, busy=0, t=1000 - pc.EVERY)
    monkeypatch.setattr(pc, "start", lambda: None)
    monkeypatch.setattr(jobs.watching, "holding", lambda now=None: "")
    monkeypatch.setattr(jobs, "_LANES", [])
    monkeypatch.setattr(jobs, "_claim_room", lambda *a: None)
    monkeypatch.setattr(jobs, "_saved", lambda j, *a: jobs._upd(j, status="scanning"))
    monkeypatch.setattr(jobs.SHUTDOWN, "wait", lambda s: False)

    h = "a" * 40
    film = tmp_path / "seed" / "Film.mkv"
    film.parent.mkdir()
    film.write_bytes(b"x" * 6000)
    steps = [
        {"hash": h, "state": "pausedDL", "progress": 0.0, "completed": 0, "amount_left": 6000, "dlspeed": 0, "eta": 10},
        {"hash": h, "state": "downloading", "progress": 0.5, "completed": 3000, "amount_left": 3000, "dlspeed": 3000, "eta": 1},
        {"hash": h, "state": "stalledUP", "progress": 1.0, "completed": 6000, "amount_left": 0, "dlspeed": 0, "eta": 0},
    ]
    busy_seen = []

    class FakeQ:
        def __init__(self):
            self.i = 0

        def one(self, _h):
            r = steps[min(self.i, len(steps) - 1)]
            if self.i > 0:
                busy_seen.append(pc._S["busy"])
            self.i += 1
            return dict(r)

        def start(self, _h):
            pass

        def stop(self, _h):
            pass

    fq = FakeQ()
    monkeypatch.setattr(home, "client", lambda s=None: fq)
    monkeypatch.setattr(home, "paths", lambda _q, _h: [film])
    S = type("S", (), {"movies_dir": str(tmp_path / "Movies"), "download_subtitles": False, "stall_hours": 3})()
    j = q("H", title="Film", year=1990, status="downloading", home_hash=h,
          files=[{"name": "Film.mkv", "size": 6000}], chosen={"title": "Film.1990"})
    jobs._copy_home(j, S)
    assert busy_seen and all(b == 1 for b in busy_seen)       # busy lane reported while downloading
    assert pc._S["busy"] == 0                                 # released cleanly on finish
    assert pc._S["bytes"] == 6000                             # bytes credited so load.step() can climb 1 -> 2+
    # Confirm load.step() climbs back from 1 -> 2 when calm with a busy home download
    pc._S["busy"] = 1
    assert _run(1000, 1000 + pc.CALM + 1, 10) == 2


def test_a_trials_first_minute_isnt_judged(monkeypatch):
    """2026-12-24: a stopped qBittorrent download needs a minute to find its peers. Counted from its first second,
    every hourly trial fell a few percent short and the lanes stayed at four."""
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    _run(1000, 1000 + pc.CALM + 1, 16)
    assert pc._S["lanes"] == 3 and pc._S["trial"]
    t = 1000 + pc.CALM + pc.EVERY
    _run(t, t + pc.RAMP, 16)                                  # starting up: nothing added yet
    assert _run(t + pc.RAMP, t + pc.RAMP + pc.TRY_FOR, 19) >= 3     # 19 >= 16 * 1.15 once it runs: kept
    assert pc._S["why"] == "" and not pc._S["enough"]


def test_far_under_the_best_speed_seen_the_line_isnt_full(monkeypatch):
    """Slow swarms, not a full line: a film more that adds little still costs the others nothing, so it stays."""
    monkeypatch.setattr(pc, "RAMP", 0)
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    pc._S["peak"] = 75 * MB                                   # what the line carried yesterday
    _run(1000, 1000 + pc.CALM + 1, 16)
    t = 1000 + pc.CALM + pc.EVERY
    assert _run(t, t + pc.TRY_FOR, 17) == 3                   # 17 < 16 * 1.15, but far under 75: keep the lane
    assert pc._S["why"] == "" and not pc._S["enough"]
    assert _run(t + pc.TRY_FOR, t + pc.TRY_FOR + pc.EVERY, 17) == 4   # and try the next one straight away


def test_the_best_speed_is_learned_and_kept_across_restarts(monkeypatch, tmp_path):
    from cinema.acquire import store
    db = tmp_path / "s.db"
    monkeypatch.setattr(pc, "_peak_db", lambda: db)
    store.set_kv(db, "meta", "line_peak", 0)
    _fresh(monkeypatch, t=1000 - pc.EVERY)
    _run(1000, 1000 + 20 * pc.EVERY, 60)
    assert 55 * MB < pc._S["peak"] <= 60 * MB
    pc._save_peak()
    pc._S["peak"], pc._S["peak_saved"] = 0.0, 0.0
    pc._load_peak()
    assert pc._S["peak"] > 55 * MB
