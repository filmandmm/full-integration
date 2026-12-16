import threading
import time

from cinema.acquire import jobs, watching
from tests.test_queue import q  # noqa: F401

GB = 10 ** 9


def film(state="playing", size=80 * GB, title="Desperado", kbps=0):
    return {"title": title, "Player": {"state": state}, "Media": [{"bitrate": kbps, "Part": [{"size": size}]}]}


def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(watching, "FILE", tmp_path / "w.json")
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})


def test_big_film_holds_until_15_minutes_after_it_stops(monkeypatch, tmp_path):
    fresh(monkeypatch, tmp_path)
    watching.check([film(size=3 * GB, kbps=5000)], now=1000)
    assert not watching.holding(1000)                       # a small web copy doesn't hold anything
    watching.check([film()], now=1000)
    assert watching.holding(1000) == "Desperado"
    watching.check([film("paused")], now=1300)              # paused counts as stopped
    assert watching.holding(1899) and not watching.holding(1901)
    watching.check([film("buffering")], now=1890)
    assert watching.holding(2700)
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})
    watching.check([], now=2000)                            # the app restarted mid-film
    assert watching.holding(2000) == "Desperado"


def test_copy_stops_for_a_film_then_carries_on(q, monkeypatch, tmp_path):  # noqa: F811
    on, calls = [False], []
    monkeypatch.setattr(watching, "holding", lambda now=None: "Desperado" if on[0] else "")

    def fetch(link, dest, progress=None, should_stop=None):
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
    time.sleep(0.5)
    assert calls == [1] and "on hold while Desperado" in j["msg"] and j["status"] == "downloading"
    on[0] = False
    t.join(5)
    assert calls == [1, 1] and j["status"] == "scanning"
