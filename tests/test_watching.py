import threading
import time

from cinema.acquire import jobs, watching
from tests.test_queue import q  # noqa: F401

GB = 10 ** 9


def _until(cond, secs=10.0):
    """Wait for a thread to get there: the first save of a job can take a second on a busy drive."""
    end = time.time() + secs
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


def film(state="playing", size=80 * GB, title="Desperado", kbps=0):
    return {"title": title, "Player": {"state": state}, "Media": [{"bitrate": kbps, "Part": [{"size": size}]}]}


def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(watching, "FILE", tmp_path / "w.json")
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})


def test_anything_active_in_plex_holds_until_5_minutes_after_it_stops(monkeypatch, tmp_path):
    fresh(monkeypatch, tmp_path)
    watching.check([], now=1000)
    assert not watching.holding(1000)
    watching.check([film(size=3 * GB, kbps=5000)], now=1000)     # any size counts
    assert watching.holding(1000) == "Desperado"
    watching.check([film("paused")], now=1200)              # paused is still active playback, not stopped
    assert watching.holding(1499) == "Desperado"
    watching.check([], now=1250)                            # fully stopped (no longer in active Plex sessions)
    assert watching.holding(1499) == "Desperado"            # still within 5 min of last active poll (t=1200)
    assert not watching.holding(1501)                       # released 5 min after last active session
    watching.check([film("buffering")], now=1600)
    assert watching.holding(1899) == "Desperado"
    assert not watching.holding(1901)
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})
    watching.check([], now=1800)                            # the app restarted mid-cooldown
    assert watching.holding(1800) == "Desperado"
    assert not watching.holding(1901)


def test_copy_stops_for_a_film_then_carries_on(q, monkeypatch, tmp_path):  # noqa: F811
    on, calls = [False], []
    monkeypatch.setattr(watching, "holding", lambda now=None: "Desperado" if on[0] else "")

    def fetch(link, dest, progress=None, should_stop=None, connections=0):
        calls.append(1)
        if len(calls) == 1:
            on[0] = True
            while not should_stop():
                time.sleep(0.01)
            raise InterruptedError
        assert not should_stop()
    monkeypatch.setattr(jobs, "fetch", fetch)
    S = type("S", (), {"movies_dir": str(tmp_path), "download_subtitles": False})()
    j = q("F", year=1990, status="downloading", torbox_id=1, files=[{"id": 1, "name": "F.1990.mkv", "size": 9 * GB}])
    t = threading.Thread(target=jobs._copy, args=(j, S, None), daemon=True); t.start()
    assert _until(lambda: calls == [1] and "on hold while Desperado" in (j.get("msg") or ""))
    assert calls == [1] and "on hold while Desperado" in j["msg"] and j["status"] == "downloading"
    on[0] = False
    t.join(5)
    assert calls == [1, 1] and j["status"] == "scanning"
