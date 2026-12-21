"""How many films may copy to the PC at once. Starts at MAX and steps down one at a time while the PC is struggling
(busy processor, little free memory, slow drive), then back up after a few calm minutes. The line is full either way;
more lanes only means more films on their way side by side.

Overnight (NIGHT, the PC's own clock: 12am to 8am unless changed in Autopilot's settings) the top is NIGHT["most"]
instead of MAX, so more films copy side by side while nobody is using the PC. The strain checks still apply."""
from __future__ import annotations

import logging
import threading
import time

MAX = 3
NIGHT = {"from": 0, "to": 8, "most": 4}    # hours on the PC's clock, [from, to); from == to turns it off
CPU, FREE_GB, DISK_MS = 85, 1.2, 250       # processor %, memory left, average wait for one read or write
EVERY, CALM = 15, 5 * 60
_S = {"lanes": MAX, "why": "", "ok_since": 0.0, "thread": None, "disk": None}
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def measure() -> dict:
    import psutil
    out = {"cpu": psutil.cpu_percent(interval=2), "free_gb": psutil.virtual_memory().available / 1e9, "disk_ms": 0.0}
    d = psutil.disk_io_counters(perdisk=True) or {}
    old, _S["disk"] = _S["disk"], d
    for k, v in d.items():
        if old and k in old:
            n = v.read_count + v.write_count - old[k].read_count - old[k].write_count
            ms = v.read_time + v.write_time - old[k].read_time - old[k].write_time
            if n > 20:
                out["disk_ms"] = max(out["disk_ms"], ms / n)
    return out


def set_night(start: int, end: int, most: int) -> None:
    NIGHT.update({"from": int(start) % 24, "to": int(end) % 24, "most": max(1, int(most))})


def _hour(now: float) -> int:
    return time.localtime(now).tm_hour


def is_night(now: float | None = None) -> bool:
    a, b = NIGHT["from"], NIGHT["to"]
    h = _hour(now or time.time())
    return a != b and (a <= h < b if a < b else h >= a or h < b)


def top(now: float | None = None) -> int:
    """The most films that may copy at once right now, before any easing off for strain."""
    return NIGHT["most"] if is_night(now) else MAX


def step(m: dict, now: float | None = None) -> int:
    now = now or time.time()
    most = top(now)
    why = ("the processor is busy" if m["cpu"] >= CPU else "memory is low" if m["free_gb"] <= FREE_GB
           else "the drive is busy" if m["disk_ms"] >= DISK_MS else "")
    if why:
        _S.update(lanes=max(1, _S["lanes"] - 1), why=why, ok_since=now)
    elif _S["lanes"] > most:                   # morning: back down to the daytime number straight away
        _S.update(lanes=most, ok_since=now)
    elif _S["lanes"] < most and now - _S["ok_since"] >= CALM:
        _S.update(lanes=_S["lanes"] + 1, ok_since=now)
    if _S["lanes"] >= most:
        _S["why"] = ""
    return _S["lanes"]


def _loop() -> None:
    while True:
        try:
            step(measure())
            _S["err"] = ""
        except Exception as e:             # said once per new problem, not every 15 s; copies keep their lanes
            if str(e) != _S.get("err"):
                _S["err"] = str(e)
                LOG.warning("PC load check failed (copy lanes stay at %s): %s", _S["lanes"], e)
        time.sleep(EVERY)


def start() -> None:
    with _LOCK:
        if not _S["thread"]:
            _S["thread"] = threading.Thread(target=_loop, name="pc-load", daemon=True)
            _S["thread"].start()


def lanes() -> int:
    return min(_S["lanes"], top())
