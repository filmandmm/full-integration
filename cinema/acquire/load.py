"""How many films may copy to the PC at once. Starts at the top number and steps down one at a time while the PC is
struggling (busy processor, little free memory, slow drive), then back up after a few calm minutes.

By day the top is DAY["most"], overnight (NIGHT, the PC's own clock: 12am to 8am unless changed) NIGHT["most"]. Both
follow Autopilot's "downloads at once" settings. The strain checks always apply.

Your internet line is shared by every copy. Once it's full, one more film side by side only slows each of the others,
so each finishes later. So a step up is a trial: when every lane was busy before it, the total speed is measured for
TRY_FOR with the extra film. Unless the total rose by GAIN, the lanes go back down and stay there for HOLD before
trying again. A step up only happens when every lane is busy (no film needs a new lane otherwise), so every step up
is such a trial. After a restart the lanes start at START and climb by trials. Copies report their bytes through
copied() and their start and end through copying().

A trial's first RAMP seconds don't count: a qBittorrent download that was stopped needs that long to find its peers
again, so judging from its first second called the line full when it wasn't (2026-12-24: 4 lanes at 16 MB/s, every
hourly trial failing by a few percent). Nor is the line full while it carries well under what it has carried before
(``peak``, kept across restarts): then the films are slow because few people share them, a film more costs the
others nothing, and the lane stays."""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager

from ..config import SHUTDOWN, register_thread

DAY = {"most": 4}                          # films copying side by side by day, at most
NIGHT = {"from": 0, "to": 8, "most": 4}    # hours on the PC's clock, [from, to); from == to turns it off
CPU, FREE_GB, DISK_MS = 85, 1.2, 250       # processor %, memory left, average wait for one read or write
EVERY, CALM = 15, 5 * 60
GAIN, TRY_FOR, HOLD = 0.15, 2 * 60, 60 * 60   # a film more must add 15% to the total, judged over 2 minutes; else 1 h
RAMP = 60                 # a trial's first minute isn't judged: the extra film is still starting
PEAK_SHARE = 0.6          # under this share of the best total seen, the line isn't what holds the films back
LINE_FULL = "your internet line is full: another film at once would only slow the others"
START = 2
_S = {"lanes": START, "why": "", "ok_since": 0.0, "thread": None, "disk": None,
      "bytes": 0, "busy": 0, "t": 0.0, "base": None, "trial": None, "enough": None, "ema": None, "peak": 0.0}
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def copied(n: int) -> None:
    """A copy wrote ``n`` more bytes to the PC."""
    if n > 0:
        with _LOCK:
            _S["bytes"] = _S.get("bytes", 0) + n


@contextmanager
def copying():
    """Around one copy's transfer, so the speed is only judged while every lane is really in use."""
    with _LOCK:
        _S["busy"] = _S.get("busy", 0) + 1
    try:
        yield
    finally:
        with _LOCK:
            _S["busy"] -= 1


def _speed(now: float) -> tuple[float, float] | None:
    """(bytes, seconds) copied since the last check, or None when some lane stood empty (that says nothing about the
    line) or there is no last check to measure from."""
    with _LOCK:
        n, _S["bytes"] = _S.get("bytes", 0), 0
        busy = _S.get("busy", 0)
    last, _S["t"] = _S.get("t") or 0.0, now
    if last and now > last:                  # any stretch says the line carries at least this much
        r, e = n / (now - last), _S.get("ema")
        _S["ema"] = e = r if e is None else 0.7 * e + 0.3 * r
        _S["peak"] = max(float(_S.get("peak") or 0.0), e)
    if not last or now <= last or busy < _S["lanes"]:
        return None
    return float(n), now - last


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


def set_day(most: int) -> None:
    DAY["most"] = max(1, int(most))


def _hour(now: float) -> int:
    return time.localtime(now).tm_hour


def is_night(now: float | None = None) -> bool:
    a, b = NIGHT["from"], NIGHT["to"]
    h = _hour(now or time.time())
    return a != b and (a <= h < b if a < b else h >= a or h < b)


def top(now: float | None = None) -> int:
    """The most films that may copy at once right now, before any easing off for strain."""
    return NIGHT["most"] if is_night(now) else DAY["most"]


def step(m: dict, now: float | None = None) -> int:
    now = now or time.time()
    most = top(now)
    got = _speed(now)
    why = ("the processor is busy" if m["cpu"] >= CPU else "memory is low" if m["free_gb"] <= FREE_GB
           else "the drive is busy" if m["disk_ms"] >= DISK_MS else "")
    enough = _S.get("enough")
    if enough and now >= enough["until"]:
        enough = _S["enough"] = None
        if _S["why"] == LINE_FULL:
            _S["why"] = ""
    if why:
        _set(max(1, _S["lanes"] - 1), now, why=why)
    elif _S["lanes"] > most:                   # morning: back down to the daytime number straight away
        _set(most, now)
    elif _S.get("trial"):
        _judge(got, now)
    elif got is not None:                      # every lane busy: what the line gives with this many films
        rate, b = got[0] / got[1], _S.get("base")
        _S["base"] = (_S["lanes"], rate if not b or b[0] != _S["lanes"] else 0.7 * b[1] + 0.3 * rate)
        held = enough and _S["lanes"] >= enough["lanes"]
        if _S["lanes"] < most and now - _S["ok_since"] >= CALM and not held:
            _set(_S["lanes"] + 1, now, trial={"base": _S["base"][1], "bytes": 0.0, "secs": 0.0, "since": now})
    if _S["lanes"] >= most:
        _S["why"] = ""
    elif not why and _S.get("enough") and _S["lanes"] >= _S["enough"]["lanes"]:
        _S["why"] = LINE_FULL
    return _S["lanes"]


def _set(lanes: int, now: float, why: str = "", trial: dict | None = None) -> None:
    """A new number of lanes. What was measured with the old number no longer applies."""
    if lanes != _S["lanes"]:
        _S["base"] = None
    _S.update(lanes=lanes, ok_since=now, trial=trial)
    if why:
        _S["why"] = why


def _judge(got: tuple[float, float] | None, now: float) -> None:
    """During a trial: add up what the line gave with the extra film, then keep it or go back."""
    t = _S["trial"]
    if got is None:                            # a lane stood empty: this stretch says nothing
        if now - t["since"] > 3 * TRY_FOR + RAMP:   # never enough films to fill the lanes: no verdict, keep the number
            _S["trial"] = None
        return
    if now - t["since"] < RAMP:                # the extra film is still finding its peers
        return
    t["bytes"] += got[0]
    t["secs"] += got[1]
    if t["secs"] < TRY_FOR:
        return
    rate = t["bytes"] / t["secs"]
    if rate < t["base"] * (1 + GAIN) and rate < PEAK_SHARE * float(_S.get("peak") or 0.0):
        _S.update(trial=None, base=(_S["lanes"], rate), ok_since=now - CALM)
        LOG.info("copy lanes: %d films at once give %.1f MB/s, far under the %.1f MB/s the line has carried: the films "
                 "are slow because few share them, so the lane stays", _S["lanes"], rate / 1e6, _S["peak"] / 1e6)
    elif rate < t["base"] * (1 + GAIN):
        _set(_S["lanes"] - 1, now)
        _S["base"] = (_S["lanes"], t["base"])
        _S["enough"] = {"lanes": _S["lanes"], "until": now + HOLD}
        _S["why"] = LINE_FULL
        LOG.info("copy lanes: %d films at once gave %.1f MB/s against %.1f MB/s with one fewer; back to %d for an hour",
                 _S["lanes"] + 1, rate / 1e6, t["base"] / 1e6, _S["lanes"])
    else:                                      # worth it; the trial was calm too, so the next one may follow at once
        _S.update(trial=None, base=(_S["lanes"], rate), ok_since=now - CALM)


def _peak_db():
    from .jobs import _db
    return _db()


def _load_peak() -> None:
    try:
        from . import store
        _S["peak"] = max(float(_S.get("peak") or 0.0), float(store.get_kv(_peak_db(), "meta", "line_peak", 0.0) or 0.0))
        _S["peak_saved"] = _S["peak"]
    except Exception as e:
        LOG.info("couldn't read the best line speed seen: %s", e)


def _save_peak() -> None:
    """Keep the best total speed across restarts, written only when it has grown by a tenth."""
    if float(_S.get("peak") or 0.0) > 1.1 * float(_S.get("peak_saved") or 0.0):
        try:
            from . import store
            store.set_kv(_peak_db(), "meta", "line_peak", round(_S["peak"]))
            _S["peak_saved"] = _S["peak"]
        except Exception as e:
            LOG.info("couldn't save the best line speed seen: %s", e)


def _loop() -> None:
    _load_peak()
    while not SHUTDOWN.is_set():
        try:
            step(measure())
            _save_peak()
            _S["err"] = ""
        except Exception as e:             # said once per new problem, not every 15 s; copies keep their lanes
            if str(e) != _S.get("err"):
                _S["err"] = str(e)
                LOG.warning("PC load check failed (copy lanes stay at %s): %s", _S["lanes"], e)
        if SHUTDOWN.wait(EVERY):
            break


def start() -> None:
    with _LOCK:
        t = _S.get("thread")
        if t is None or not t.is_alive():
            _S["thread"] = register_thread(threading.Thread(target=_loop, name="pc-load", daemon=True))
            _S["thread"].start()


def lanes() -> int:
    return min(_S["lanes"], top())
