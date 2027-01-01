"""Keeps the Add to Plex queue moving with nobody watching: failed films are picked up again by themselves.

Runs inside the server, every PASS_EVERY seconds. (A stopped server or a stopped Plex is scripts/watchdog.py's job.)

  * failed, and the film is already in its folder -> only the last step runs again (Plex scan). Nothing is downloaded.
  * failed while copying to the PC                -> the copy carries on from its partial file.
  * failed any other way                          -> searched for again from scratch, with longer and longer waits.
  * marked as running, but no thread works on it  -> started again.
  * waiting its turn, but TorBox has its copy     -> started now (jobs.start_ready).
  * marked done, but its download isn't finished  -> carries on where it was (jobs.reopen_unfinished).

Never touched: films you cancelled or paused, films another job has already dealt with, and films on the old-drive
list (autopilot.OLD), which are not to be fetched again.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from ..config import SHUTDOWN, register_thread
from . import jobs

LOG = logging.getLogger(__name__)
PASS_EVERY = 5 * 60
WAITS = (10 * 60, 3600, 6 * 3600, 24 * 3600)      # after the 1st, 2nd, 3rd failure; then once a day
SCAN_WAIT = 10 * 60                               # only Plex was missing: cheap to try, so no growing wait
ORPHAN_AFTER = 10 * 60
MAX_PER_PASS = 3                                  # searches started per pass, so a bad day doesn't flood the sources
_T: dict = {"thread": None, "last": None}


def _on_pc(j: dict) -> bool:
    """The finished video is in the film's folder (``video`` is only set once the copy is complete)."""
    try:
        f = Path(j["folder"]) / j["video"]
        return f.is_file() and f.stat().st_size > 0
    except (KeyError, TypeError, OSError):
        return False


def _plex_answers() -> bool:
    try:
        s = jobs.load()
        jobs.Plex(s.plex_url, s.plex_token).sections()
        return True
    except Exception:
        return False


def _dealt_with(j: dict, js: list[dict]) -> bool:
    """Another job for the same film finished, is running, or came later (that one decides). An upgrade replaces a copy
    that an earlier job finished, so that earlier job doesn't count."""
    settled = jobs.ACTIVE | {"asking", "paused"} | (set() if j.get("upgrade") else {"done", "in_plex"})
    return any(x["id"] != j["id"] and x.get("tmdb") == j.get("tmdb")
               and (x.get("status") in settled
                    or x.get("created", 0) > j.get("created", 0)) for x in js)


def _restart_from(j: dict) -> tuple[str, str]:
    """(status to continue from, message). Clears what a fresh search must not inherit."""
    if _on_pc(j):
        return "scanning", "trying again by itself: the film is on your PC, so only Plex needs to pick it up"
    if j.get("failed_from") == "downloading" and (j.get("torbox_id") or j.get("home_hash")) and not j.get("heals"):
        return "downloading", "trying again by itself: carrying on with the copy to your PC"
    for k in ("torbox_id", "torbox_hash", "torbox_state", "torbox_queued", "files", "chosen", "candidates", "folder", "home_hash",
              "video", "stalled", "stalled_titles", "_best_p", "_best_t", "_nudged", "bytes", "total_bytes"):
        j.pop(k, None)                 # stalled_ids stays: free_slots needs it to know those torrents are ours
    j["progress"] = 0.0
    return "queued", "trying again by itself: searching for the film again"


def heal(now: float | None = None) -> list[str]:
    """One pass. Returns what it did, one line per film."""
    from . import autopilot
    now = now or time.time()
    old = autopilot._old_drive()
    with jobs._LOCK:
        jobs._load()
        js = list(jobs._JOBS.values())
    due, orphans = [], []
    for j in js:
        idle = now - (j.get("updated") or 0)
        if j.get("status") in jobs.ACTIVE:
            if j["id"] not in jobs._ACTIVE_RUN and j["id"] not in jobs._PENDING and idle > ORPHAN_AFTER:
                orphans.append(j)
        elif j.get("status") == "failed" and not _dealt_with(j, js):
            pc = _on_pc(j)
            if not pc and j.get("tmdb") in old:
                continue
            if idle >= (SCAN_WAIT if pc else WAITS[min(j.get("heals", 0), len(WAITS) - 1)]):
                due.append((not pc, j.get("updated") or 0, j["id"], pc, j))
    due.sort(key=lambda d: d[:3])
    if any(d[3] for d in due) and not _plex_answers():
        due = [d for d in due if not d[3]]        # wait for Plex rather than fail these again
    out, searches = [], 0
    for *_, pc, j in due:
        if not pc:
            if searches >= MAX_PER_PASS:
                continue
            searches += 1
        with jobs._LOCK:
            if j.get("status") != "failed":       # you pressed something meanwhile
                continue
            status, msg = _restart_from(j)
            j.pop("error", None); j.pop("trace", None)
            j["status"] = status
            jobs._upd(j, heals=j.get("heals", 0) + 1, retries=0, regrabs=0, msg=msg)
        _start(j["id"])
        out.append(f"{j.get('title')}: {status}")
    for j in orphans:
        _start(j["id"])
        out.append(f"{j.get('title')}: restarted ({j.get('status')})")
    if out:
        LOG.info("self-heal: %s", "; ".join(out))
    _T["last"] = now
    return out


def _start(job_id: str) -> None:
    jobs.start(job_id)                            # takes a runner when one is free (jobs.MAX_RUNNERS)


def _loop() -> None:
    if SHUTDOWN.wait(90):                         # let Plex and the resumed films settle first
        return
    while not SHUTDOWN.is_set():
        try:
            heal()
        except Exception as e:
            LOG.warning("self-heal pass failed: %s", e)
        try:
            jobs.start_ready()
        except Exception as e:
            LOG.warning("couldn't look for films TorBox has ready: %s", e)
        try:
            jobs.reopen_unfinished()
        except Exception as e:
            LOG.warning("couldn't look for films that never finished: %s", e)
        try:
            jobs.wake_control_plane()             # 30s control plane handles reclamation + nudging; nudge wake too
        except Exception as e:
            LOG.warning("couldn't wake control plane: %s", e)
        try:
            from . import home
            if home.on():
                home.start()                      # a seeding worker that stopped is started again
        except Exception as e:
            LOG.warning("couldn't check the seeding workers: %s", e)
        if SHUTDOWN.wait(PASS_EVERY):
            break


def start() -> None:
    t = _T.get("thread")
    if t is None or not t.is_alive():
        _T["thread"] = register_thread(threading.Thread(target=_loop, name="plex-selfheal", daemon=True))
        _T["thread"].start()
