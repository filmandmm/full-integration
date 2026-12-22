"""From 12am to 8am on the PC's clock up to four films download at once; the usual limit the rest of the day."""
from cinema.acquire import autopilot as A
from cinema.acquire import jobs
from cinema.acquire import load as pc

CALM = {"cpu": 20, "free_gb": 5, "disk_ms": 10}


def _at(monkeypatch, hour):
    monkeypatch.setattr(pc, "_hour", lambda now: hour)


def test_night_window_default_and_wrapping(monkeypatch):
    monkeypatch.setattr(pc, "NIGHT", {"from": 0, "to": 8, "most": 4})
    monkeypatch.setattr(pc, "DAY", {"most": 3})
    for h, night in ((23, False), (0, True), (3, True), (7, True), (8, False), (14, False)):
        _at(monkeypatch, h)
        assert pc.is_night() is night, h
        assert pc.top() == (4 if night else 3)
    pc.set_night(22, 6, 5)                        # a window that crosses midnight
    for h, night in ((21, False), (22, True), (2, True), (6, False)):
        _at(monkeypatch, h)
        assert pc.is_night() is night, h
    pc.set_night(3, 3, 5)                         # equal hours: no overnight at all
    _at(monkeypatch, 3)
    assert not pc.is_night()


def test_copy_lanes_open_to_four_overnight_and_drop_back_in_the_morning(monkeypatch):
    monkeypatch.setattr(pc, "NIGHT", {"from": 0, "to": 8, "most": 4})
    monkeypatch.setattr(pc, "DAY", {"most": 3})
    monkeypatch.setattr(pc, "_S", {"lanes": 3, "why": "", "ok_since": 0.0, "thread": None, "disk": None,
                                   "busy": 9, "t": 985.0})           # every lane busy: more films are waiting
    _at(monkeypatch, 1)
    assert pc.step(CALM, 1000) == 4 and pc.lanes() == 4
    assert pc.step({**CALM, "cpu": 95}, 1010) == 3          # still eases off when the PC strains
    assert pc.step(CALM, 1400) == 4
    _at(monkeypatch, 8)
    assert pc.lanes() == 3                                   # morning: back to three at once, even before the next check
    assert pc.step(CALM, 1415) == 3


def test_side_by_side_allows_four_at_night(monkeypatch):
    monkeypatch.setattr(pc, "NIGHT", {"from": 0, "to": 8, "most": 4})
    monkeypatch.setattr(pc, "DAY", {"most": 3})
    monkeypatch.setattr(pc, "_S", {"lanes": 4, "why": "", "ok_since": 0.0, "thread": None, "disk": None})
    monkeypatch.setattr(jobs, "_LANES", ["a", "b", "c", "d", "e"])
    monkeypatch.setattr(jobs, "_JOBS", {i: {"id": i, "total_bytes": 20e9} for i in "abcde"})
    _at(monkeypatch, 2)
    assert jobs._side_by_side() == 4
    jobs._JOBS["d"]["total_bytes"] = (jobs.BIG_GB + 1) * 1e9
    assert jobs._side_by_side() == 3                         # one fewer when a big one is among them, as by day
    _at(monkeypatch, 12)
    assert jobs._side_by_side() == 3                         # by day the fourth film isn't copying, so it doesn't count
    jobs._JOBS["c"]["total_bytes"] = (jobs.BIG_GB + 1) * 1e9
    assert jobs._side_by_side() == 2


def test_autopilot_lets_more_on_their_way_overnight(monkeypatch, tmp_path):
    monkeypatch.setattr(A, "STATE", tmp_path / "ap.json")
    monkeypatch.setattr(pc, "NIGHT", dict(pc.NIGHT))
    monkeypatch.setattr(pc, "DAY", dict(pc.DAY))
    S = A.update_settings({"night_from": 1, "night_to": 7, "night_max_active": 4})["settings"]
    assert pc.NIGHT == {"from": 1, "to": 7, "most": 4}       # the copy lanes follow the saved setting
    assert pc.DAY == {"most": 4}
    _at(monkeypatch, 3)
    assert A.max_active(S) == 4
    _at(monkeypatch, 9)
    assert A.max_active(S) == S["max_active"] == 4            # four by day too (TorBox Pro has 10 slots)
    S = A.update_settings({"night_max_active": 99, "night_to": 24})["settings"]
    assert S["night_max_active"] == 10 and S["night_to"] == 0
