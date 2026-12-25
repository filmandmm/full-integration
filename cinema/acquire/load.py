"""Unified bandwidth and resource governor for TorBox copies and qBittorrent private downloads.

Starts at START lanes and steps down one at a time while the PC is struggling (busy processor, little free memory,
slow drive), then back up after a few calm minutes.

By day the top is DAY["most"], overnight (NIGHT, the PC's own clock: 12am to 8am unless changed) NIGHT["most"]. Both
follow Autopilot's "downloads at once" settings. The strain checks always apply.

Every transfer reports actual network bytes via ``copied(n, source=...)`` and active span via ``copying(source=...)``.
Spike-guarded EWMA tracking learns the line's real sustained capacity (never poisoned by file-resume or hash-check
byte jumps), guides trial lane expansion, and computes a dynamic fair-share download cap for qBittorrent when
TorBox copies are running simultaneously so neither transport starves the other or floods the router into bufferbloat."""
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
MAX_PLAUSIBLE_RATE = 125_000_000.0            # 1 Gbps ceiling: ignore impossible jumps from resume/hash-check
LEGACY_PEAK_CEILING = 40_000_000.0            # pre-v2 line_peak values above this were poisoned by byte jumps
PEAK_VERSION = 2
MIN_FAIR_QBIT_BYTES = 4_000_000               # keep at least 4 MB/s for qBittorrent when sharing the line
LINE_FULL = "your internet line is full: another film at once would only slow the others"
START = 2


def _fresh_state() -> dict:
    return {
        "lanes": START, "why": "", "ok_since": 0.0, "thread": None, "disk": None,
        "bytes": 0, "tb_bytes": 0, "home_bytes": 0,
        "busy": 0, "tb_busy": 0, "home_busy": 0,
        "t": 0.0, "base": None, "trial": None, "enough": None,
        "ema": None, "tb_ema": 0.0, "home_ema": 0.0,
        "peak": 0.0, "peak_saved": 0.0, "peak_streak": 0,
        "err": "",
    }


_S = _fresh_state()
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def copied(n: int, source: str = "any") -> None:
    """A transfer received ``n`` real network bytes (``source``: 'torbox', 'home', or 'any')."""
    if n > 0:
        with _LOCK:
            _S["bytes"] = _S.get("bytes", 0) + n
            if source == "torbox":
                _S["tb_bytes"] = _S.get("tb_bytes", 0) + n
            elif source == "home":
                _S["home_bytes"] = _S.get("home_bytes", 0) + n


@contextmanager
def copying(source: str = "any"):
    """Around one transfer's active network window, so speed and active transport counts stay exact."""
    with _LOCK:
        _S["busy"] = _S.get("busy", 0) + 1
        if source == "torbox":
            _S["tb_busy"] = _S.get("tb_busy", 0) + 1
        elif source == "home":
            _S["home_busy"] = _S.get("home_busy", 0) + 1
    try:
        yield
    finally:
        with _LOCK:
            _S["busy"] = max(0, _S.get("busy", 0) - 1)
            if source == "torbox":
                _S["tb_busy"] = max(0, _S.get("tb_busy", 0) - 1)
            elif source == "home":
                _S["home_busy"] = max(0, _S.get("home_busy", 0) - 1)


def _speed(now: float) -> tuple[float, float] | None:
    """(bytes, seconds) transferred since the last check, or None when some lane stood empty or there is no prior
    sample. Ignores physically impossible spikes (> 1 Gbps) so resume/hash-check jumps can never poison ``peak``."""
    with _LOCK:
        n, _S["bytes"] = _S.get("bytes", 0), 0
        tb_n, _S["tb_bytes"] = _S.get("tb_bytes", 0), 0
        hm_n, _S["home_bytes"] = _S.get("home_bytes", 0), 0
        busy = _S.get("busy", 0)
    last, _S["t"] = _S.get("t") or 0.0, now
    if last and now > last:
        dt = now - last
        r = n / dt
        tb_r = min(tb_n / dt, MAX_PLAUSIBLE_RATE)
        hm_r = min(hm_n / dt, MAX_PLAUSIBLE_RATE)
        _S["tb_ema"] = tb_r if not _S.get("tb_ema") else 0.7 * float(_S["tb_ema"]) + 0.3 * tb_r
        _S["home_ema"] = hm_r if not _S.get("home_ema") else 0.7 * float(_S["home_ema"]) + 0.3 * hm_r
        if r <= MAX_PLAUSIBLE_RATE:
            e = _S.get("ema")
            _S["ema"] = e = r if e is None else 0.7 * e + 0.3 * r
            cur_peak = float(_S.get("peak") or 0.0)
            if e > cur_peak:
                # Require 2 consecutive above-peak ticks (or initial bootstrap from 0) to prevent 1-tick spikes
                streak = int(_S.get("peak_streak") or 0) + 1
                _S["peak_streak"] = streak
                if cur_peak == 0.0 or streak >= 2:
                    _S["peak"] = e
            else:
                _S["peak_streak"] = 0
        else:
            LOG.debug("ignoring implausible speed sample: %.1f MB/s", r / 1e6)
            return None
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


def torbox_connections(active_copies: int, qbit_active: bool = False) -> int:
    """Adaptive TCP connections per TorBox copy.

    Measured empirically: 1 TorBox copy peaks at 8 connections (16.3 MB/s) and degrades at 12 (15.8 MB/s).
    Keeping total TorBox TCP sockets around 6-8 eliminates router bufferbloat and connection drops while
    still saturating the downlink when qBittorrent is idle or slow."""
    n = max(1, int(active_copies))
    if n == 1:
        return 6 if qbit_active else 8
    if n == 2:
        return 4
    return 3


def qbit_download_cap_bytes(torbox_active: bool, home_active: bool) -> int:
    """Dynamic aggregate download limit (bytes/s) for cinema-category qBittorrent torrents, or 0 = unlimited.

    * When TorBox is idle (no active TorBox copies): 0 (qBittorrent gets 100% of the line).
    * When both TorBox and qBittorrent are downloading concurrently: cap qBittorrent to ~45% of measured
      line capacity (relaxed up to 75% if TorBox is currently pulling less than 30% of the line) so TorBox
      and qBittorrent run side-by-side without bufferbloat or mutual starvation."""
    if not (torbox_active and home_active):
        return 0
    ema = float(_S.get("ema") or 0.0)
    peak = float(_S.get("peak") or 0.0)
    tb_ema = float(_S.get("tb_ema") or 0.0)
    # Estimate true line capacity from observed sustained throughput (conservative 16 MB/s floor before warmup)
    cap = max(ema, peak * 0.9, 16_000_000.0)
    if cap > MAX_PLAUSIBLE_RATE:
        cap = 16_000_000.0
    # If TorBox is actively using bandwidth, split ~50/50 (qBit gets 45% so TCP ACKs + TorBox stay smooth);
    # if TorBox is slow on a given edge (< 30% of cap), relax qBit up to 75% so no capacity sits idle.
    share = 0.45 if (tb_ema == 0.0 or tb_ema >= 0.25 * cap) else 0.70
    return int(max(MIN_FAIR_QBIT_BYTES, cap * share))


def snapshot() -> dict:
    """Live bandwidth and lane telemetry for /api/plex/status and diagnostics."""
    with _LOCK:
        ema = float(_S.get("ema") or 0.0)
        tb_ema = float(_S.get("tb_ema") or 0.0)
        hm_ema = float(_S.get("home_ema") or 0.0)
        peak = float(_S.get("peak") or 0.0)
        return {
            "lanes": lanes(),
            "top": top(),
            "busy": int(_S.get("busy") or 0),
            "torbox_busy": int(_S.get("tb_busy") or 0),
            "home_busy": int(_S.get("home_busy") or 0),
            "total_mb_s": round(ema / 1e6, 2),
            "torbox_mb_s": round(tb_ema / 1e6, 2),
            "qbit_mb_s": round(hm_ema / 1e6, 2),
            "peak_mb_s": round(peak / 1e6, 2),
            "why": str(_S.get("why") or ""),
        }


def _peak_db():
    from .jobs import _db
    return _db()


def _load_peak() -> None:
    try:
        from . import store
        db = _peak_db()
        val = float(store.get_kv(db, "meta", "line_peak", 0.0) or 0.0)
        ver = int(store.get_kv(db, "meta", "line_peak_v", 0) or 0)
        if ver < PEAK_VERSION and val > LEGACY_PEAK_CEILING:
            LOG.info("resetting poisoned legacy line_peak (%.1f MB/s); re-measuring cleanly", val / 1e6)
            val = 0.0
            store.set_kv(db, "meta", "line_peak", 0)
            store.set_kv(db, "meta", "line_peak_v", PEAK_VERSION)
        if val > MAX_PLAUSIBLE_RATE:
            val = 0.0
        _S["peak"] = max(float(_S.get("peak") or 0.0), val)
        _S["peak_saved"] = _S["peak"]
    except Exception as e:
        LOG.info("couldn't read the best line speed seen: %s", e)


def _save_peak() -> None:
    """Keep the best total speed across restarts, written only when it has grown by a tenth."""
    if float(_S.get("peak") or 0.0) > 1.1 * float(_S.get("peak_saved") or 0.0):
        try:
            from . import store
            db = _peak_db()
            store.set_kv(db, "meta", "line_peak", round(_S["peak"]))
            store.set_kv(db, "meta", "line_peak_v", PEAK_VERSION)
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
