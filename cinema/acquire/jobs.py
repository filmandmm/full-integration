"""Add to Plex jobs: one per film, run in a background thread, saved to the state database (data/state/cinema.db,
see store.py; the old plex_jobs.json is imported once and kept as an archive) so they survive a restart (a job that was waiting on TorBox or downloading picks up where it left off).

Steps and statuses shown in the app:
  queued -> looking (film details, Plex check, source search) -> adding (to TorBox) -> torbox (TorBox downloading)
  -> downloading (to your Plex folder) -> scanning (Plex) -> done            | in_plex | failed | cancelled
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import traceback
import uuid
import shutil
import sqlite3
from pathlib import Path

from ..config import PATHS, SHUTDOWN, register_thread
from . import load as pc
from . import hold, home, release, sources, storage, store, tier, watching
from .http import HTTPError, fetch, request
from .plex import Plex, folder_name, plex_path, release_name, safe_name
from .settings import AcquireSettings, load
from .torbox import TorBox

FILE = PATHS.state / "plex_jobs.json"
_LOCK = threading.RLock()
_JOBS: dict[str, dict] = {}
_STOP: set[str] = set()
_PAUSE: set[str] = set()
_WORKERS = threading.BoundedSemaphore(4)        # films being searched for at once
_LANES: list[str] = []                          # films copying to the PC, in order; the first _side_by_side() TorBox + HOME_LANES private run
_COOLDOWN: dict[str, float] = {}                # job id -> monotonic/epoch timestamp until transient backoff expires (in-memory only)
_COOLDOWN_N: dict[str, int] = {}                # job id -> consecutive transient step-asides (reset on progress/finish/restart)
COOLDOWN_BASE_S, COOLDOWN_MAX_S = 30.0, 300.0
_LANE_EV = threading.Event()                    # pulsed when a lane frees so waiting copies/downloads wake immediately
BIG_GB = 30                                     # with a film this size copying, one fewer runs side by side
HOME_LANES = 4      # private downloads (qBittorrent) that run besides TorBox copy lanes (balanced dynamically by home.balance_download_limit)
SLOW, SLOW_FOR = 0.2, 5 * 60                    # MB/s over this many seconds: that copy is stuck, so reconnect or move on
TB_MAX: int | None = None                       # films downloading at TorBox at once; None = TORBOX_SLOTS (the plan's slots)
_TURN = threading.Condition()                   # guards the two sets below
_HOLD: set[str] = set()                         # jobs holding one of those places
_WAIT: dict[str, tuple] = {}                    # jobs waiting for a place -> sort key (lowest goes first)
_READY: set[str] = set()                        # waiting films TorBox already has a copy for: they needn't wait
_SPACE: dict[str, float] = {}                   # bytes each running film still has to write to your drive
_COPYING: set[str] = set()                      # films being written right now: their space is spoken for
RETRY_S = 30
PLEX_TRIES, PLEX_RETRY_S = 3, 20                # "already in Plex?" is asked this often before Plex counts as away
YIELD_AFTER = 20 * 60                           # a film stuck in TorBox's own queue this long lets another one go
LOOK_EVERY = 10 * 60                             # a film stuck in TorBox's queue looks this often for a ready copy
SEARCH_EVERY = 12 * 3600                         # and searches the sources again this often
ACTIVE = {"queued", "looking", "adding", "torbox", "downloading", "scanning"}
LOG = logging.getLogger(__name__)
_ACTIVE_RUN: dict[str, str] = {}               # job id -> token of the one _run() allowed to work on it
_RUN_DONE: dict[str, threading.Event] = {}     # run token -> set when that run has fully stopped
_TLS = threading.local()                       # the run token of the _run() on this thread


def _db() -> Path:
    """The state database beside FILE (a test that moves FILE to tmp_path moves the database with it)."""
    return store.db_for(FILE)


def _save() -> None:
    """Every job, in one transaction. A database error is logged and the next update saves it: never fail a film."""
    with _LOCK:
        try:
            store.save_jobs(_db(), list(_JOBS.values()))
        except sqlite3.Error as e:
            LOG.warning("couldn't save the job list: %s", e)


def _save_one(j: dict, durable: bool = True) -> None:
    """Just this job: progress ticks every 2 s no longer rewrite the whole queue (and don't wait for the disk)."""
    with _LOCK:
        try:
            store.save_job(_db(), j, durable)
        except sqlite3.Error as e:
            LOG.warning("couldn't save job %s: %s", j.get("id"), e)


def _backup(every: float = 300) -> None:
    """Keep a copy of the last good plex_jobs.json, at most 5 minutes old (only used by the pre-database format)."""
    bak = FILE.with_suffix(".backup")
    try:
        if FILE.exists() and (not bak.exists() or time.time() - bak.stat().st_mtime > every):
            json.loads(FILE.read_text(encoding="utf-8"))
            part = bak.with_suffix(".backup-new")
            with open(part, "wb") as f:
                f.write(FILE.read_bytes()); f.flush(); os.fsync(f.fileno())
            os.replace(part, bak)
    except (OSError, ValueError):
        pass


def _load() -> None:
    """Fill the in-memory queue from the database, importing plex_jobs.json first if it is new or has changed."""
    if _JOBS:
        return
    try:
        store.ensure_imported(_db(), "jobs", FILE, store.import_jobs_json)
        for j in store.load_jobs(_db()):
            _JOBS[j["id"]] = j
        return
    except sqlite3.Error as e:
        LOG.warning("state database unreadable (%s); reading %s instead", e, FILE.name)
    for p in (FILE, FILE.with_suffix(".backup")):
        try:
            for j in json.loads(p.read_text(encoding="utf-8")):
                _JOBS[j["id"]] = j
            return
        except (OSError, ValueError):
            continue                               # missing, or damaged by a crash: use the backup


def _upd(j: dict, **kw) -> None:
    with _LOCK:
        if j.get("status") in ("cancelled", "paused") and kw.get("status") not in (None, "cancelled", "paused"):
            kw.pop("status")          # a cancel always wins over a step that was already in flight
        before = j.get("status")
        j.update(kw, updated=time.time())
        if "msg" in kw:
            j.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {kw['msg']}")
            del j["log"][:-40]
        if j.get("id"):               # a status change or log line is forced to disk; a bare progress tick isn't
            _save_one(j, durable=j.get("status") != before or "msg" in kw)
    if j.get("status") != before:
        wake_control_plane()
    try:                              # live updates to open browsers, and a phone alert on asking / done / failed
        from . import notify
        notify.job_event(j, before)
    except Exception as e:
        LOG.debug("job event for %s not sent: %s", j.get("id"), e)


_STALE_QUEUE_RE = re.compile(r"^queued here: \d+ downloads run at a time$", re.I)


def _live_msg(j: dict, s=None) -> str:
    """Compute a fresh status message at API/render time instead of displaying stale frozen concurrency strings."""
    last = (j.get("log") or [""])[-1]
    raw = last[9:] if len(last) > 9 and last[2:3] == ":" and last[5:6] == ":" and last[8:9] == " " else (j.get("msg") or "")
    if _STALE_QUEUE_RE.match(raw.strip()):
        st = j.get("status")
        if st in ("queued", "adding"):
            return f"queued here: {_slots(s or load())} TorBox downloads run at a time"
        if st == "torbox":
            return "waiting in TorBox's queue for a free download slot" if not j.get("torbox_id") else "TorBox is downloading"
        if st == "downloading":
            return "downloading to your PC" if j.get("home_hash") else "copying to your PC"
        if st == "scanning":
            return "Plex is scanning the folder"
        if st == "done":
            return "done: it's in Plex"
    return raw


def all_jobs_raw() -> list[dict]:
    """Full in-memory job dicts (including candidates/files), for internal storage accounting."""
    with _LOCK:
        _load()
        return [dict(j) for j in _JOBS.values()]


def _format_job_for_api(j: dict, s) -> dict:
    d = {k: v for k, v in j.items() if k not in ("candidates", "small", "trace")}
    d["where"] = where(j)
    d["lane"] = "private" if (j.get("home_hash") or home.owns(j.get("chosen") or {}, s)) else "public"
    live = _live_msg(j, s)
    d["live_msg"] = live
    if _STALE_QUEUE_RE.match(str(d.get("msg") or "").strip()):
        d["msg"] = live
    return d


def list_jobs() -> list[dict]:
    s = load()
    with _LOCK:
        _load()
        return sorted((_format_job_for_api(j, s) for j in _JOBS.values()),
                      key=lambda j: j.get("created", 0), reverse=True)


def list_jobs_for_api(terminal_limit: int = 60) -> list[dict]:
    """All live jobs (active, asking, paused) plus the newest ``terminal_limit`` finished/failed/cancelled jobs.
    Never silently truncates active jobs behind newer paused or cancelled entries."""
    s = load()
    with _LOCK:
        _load()
        live_st = ACTIVE | {"asking", "paused"}
        live = []
        rest = []
        for j in _JOBS.values():
            d = _format_job_for_api(j, s)
            (live if j.get("status") in live_st else rest).append(d)
    live.sort(key=lambda j: (not j.get("rush"), j.get("status") == "paused", -(j.get("created") or 0)))
    rest.sort(key=lambda j: -(j.get("updated") or j.get("created") or 0))
    return live + rest[:max(0, int(terminal_limit))]


def get(job_id: str) -> dict | None:
    with _LOCK:
        _load()
        return _JOBS.get(job_id)


def cancel(job_id: str) -> bool:
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or (j["status"] not in ACTIVE and j["status"] not in ("paused", "asking")):
            return False
        _STOP.add(job_id)
        _upd(j, status="cancelled", msg="cancelled from the app")
        queued = j.get("torbox_queued") if not j.get("torbox_id") else None
    if queued:
        # still in TorBox's own waiting line: take it out, or it starts later and holds one of TorBox's slots for a
        # film nobody wants (the old Pocahontas and Great Silence copies, 2026-12-21). Never started, so nothing is lost.
        try:
            TorBox(load().torbox_key).delete_queued(queued)
        except Exception as e:
            LOG.warning("cancel %s: couldn't take it out of TorBox's queue: %s", job_id, e)
    return True


def where(j: dict) -> str:
    """The folder a film lands in (known before it arrives), so the app can always say where it's going."""
    if j.get("folder"):
        return j["folder"]
    try:
        return str(Path(load().movies_dir) / folder_name(j.get("title") or "", j.get("year")))
    except Exception:
        return ""


def reveal(job_id: str) -> dict:
    """Open the film's folder in Explorer on this PC (with the video selected when it's there)."""
    import subprocess
    j = get(job_id)
    if not j:
        return {"ok": False, "error": "no such job"}
    folder = Path(where(j))
    if not folder.exists():
        return {"ok": False, "error": f"not on disk yet; it will be saved to {folder}"}
    vids = sorted((f for f in folder.iterdir() if f.suffix.lower() in (".mkv", ".mp4", ".avi", ".m4v", ".ts")), key=lambda f: -f.stat().st_size)
    args = ["explorer", f"/select,{vids[0]}"] if vids else ["explorer", str(folder)]
    subprocess.Popen(args)
    return {"ok": True, "path": str(vids[0] if vids else folder)}


def pause(job_id: str) -> bool:
    """Pause a film where it is: TorBox pauses its download too, and a copy to your PC keeps its partial file."""
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or j["status"] not in ACTIVE:
            return False
        _PAUSE.add(job_id)
        frm = j["status"]
        _upd(j, status="paused", paused_from=frm, msg="paused")
    if frm == "torbox" and j.get("torbox_id"):
        try:
            TorBox(load().torbox_key).control(j["torbox_id"], "stop_seeding")   # TorBox has no "pause" for torrents
        except Exception as e:
            LOG.warning("pause %s: couldn't stop torrent %s on TorBox: %s", job_id, j.get("torbox_id"), e)
    return True


def resume(job_id: str) -> bool:
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or j["status"] != "paused":
            return False
        _PAUSE.discard(job_id); _STOP.discard(job_id)
        j["status"] = j.pop("paused_from", None) or "queued"
        _upd(j, msg="resumed")
    if j["status"] == "torbox" and j.get("torbox_id"):
        try:
            TorBox(load().torbox_key).control(j["torbox_id"], "resume")
        except Exception as e:
            LOG.warning("resume %s: couldn't restart torrent %s on TorBox: %s", job_id, j.get("torbox_id"), e)
    start(job_id, now=True)          # you pressed it: never waits behind the cap. _run waits for any older run to stop
    return True


def submit(tmdb_id: int, title: str = "", year: int | None = None, pick_hash: str | None = None,
           max_gb: float | None = None, origin: str = "button", why: str = "", upgrade: list[str] | None = None,
           compact: bool = False, rush: bool = False, quality: str | None = None) -> dict:
    """``rush``: this film goes first and every other download waits for it (see set_rush).
    ``quality``: showcase, standard or light (tier.py); left out, tier.decide weighs the film. ``compact``: at most
    a standard copy (release.compact). ``upgrade``: release names, best first, to fetch in place of the copy already in Plex. The old file is only
    replaced once the new one is complete on the drive."""
    t = _tier_for(tmdb_id, quality, compact, rush, origin, pick_hash or upgrade)     # reads the catalogue: outside the lock
    with _LOCK:
        _load()
        for j in _JOBS.values():
            if j["tmdb"] == tmdb_id and j["status"] == "asking" and not pick_hash:
                return j
            if j["tmdb"] == tmdb_id and j["status"] == "asking":
                j.update(status="cancelled", msg="you picked a release yourself")
            if j["tmdb"] == tmdb_id and j["status"] in ACTIVE:
                return j
        # a paused film is still on its way: another plain Add makes no second copy (a click carries it on). Picking
        # a release yourself or asking for an upgrade is a new request, as before.
        paused = None if pick_hash or upgrade else next(
            (x for x in _JOBS.values() if x["tmdb"] == tmdb_id and x["status"] == "paused"), None)
        if paused is None:
            j = {"id": uuid.uuid4().hex[:10], "tmdb": tmdb_id, "title": title, "year": year, "status": "queued",
                 "progress": 0.0, "created": time.time(), "updated": time.time(), "pick": pick_hash, "log": [],
                 "max_gb": max_gb, "origin": origin, "why": why}
            if upgrade:
                j.update(upgrade=list(upgrade))
            if t:
                j.update(tier=t[0], tier_why=t[1], compact=t[0] != tier.SHOWCASE)
            elif compact:
                j.update(compact=True)
            _JOBS[j["id"]] = j
            _save()
    if paused is not None:
        if rush:
            set_rush(paused["id"])
        if origin != "autopilot" or rush:
            resume(paused["id"])
        return paused
    if rush:
        set_rush(j["id"])
    start(j["id"], now=origin != "autopilot" or rush)     # a click starts at once; autopilot's films take a runner when one is free
    return j


def set_rush(job_id: str, on: bool = True) -> dict | None:
    """Rush a film: it takes the first runner, never queues for a TorBox place or drive space behind other films, and
    while it downloads to the PC every other film's download or copy stops where it is (keeping what it has) so it
    gets the whole line. The rest carry on by themselves once it's in Plex. Plex playback still holds it like any film.
    ``on=False`` makes it an ordinary film again."""
    with _LOCK:
        _load()
        j = _JOBS.get(job_id)
        if not j:
            return None
        if bool(j.get("rush")) == on:
            return j
        if on:
            j["rush"] = True
        else:
            j.pop("rush", None)
        _upd(j, msg="rushed: it goes first and every other download waits for it" if on else "no longer rushed")
        waiting = on and job_id in _PENDING   # start() takes it out of the line
    with _TURN:
        _TURN.notify_all()             # films waiting for a TorBox place or drive space look again
    if waiting:
        start(job_id, now=True)
    return j


def _rush_ahead(j: dict) -> str:
    """The title of a film you rushed, downloading to the PC right now, that this film must make way for, or ''.
    Autopilot's rushes (close matches to a film you loved) go first in line but stop nothing: one of them held every
    other download for hours on 2026-12-24, while 39 private films sat stopped."""
    if j.get("rush"):
        return ""
    with _LOCK:
        for x in _JOBS.values():
            if (x.get("rush") and x.get("origin") != "autopilot" and x["id"] != j.get("id")
                    and x.get("status") == "downloading"):
                return x.get("title") or "a rushed film"
    return ""


def retry(job_id: str) -> dict | None:
    """You pressed retry. A failed film carries on as the same job from where it stopped, as self-heal would do it: a
    film already on the PC only goes to Plex again, a broken copy resumes its partial file, and anything else searches
    again with the release, size cap and reasons you gave. A new job used to start from scratch, which could fetch a
    film that was already on the drive a second time. Anything else (cancelled, done) is asked for again as before."""
    from . import selfheal
    with _LOCK:
        _load()
        j = _JOBS.get(job_id)
        if not j:
            return None
        if j["status"] == "failed" and job_id not in _ACTIVE_RUN:
            other = next((x for x in _JOBS.values() if x["id"] != job_id and x["tmdb"] == j["tmdb"]
                          and x["status"] in ACTIVE | {"asking", "paused"}), None)
            if other:
                return other               # that film is already on its way in another job
            status, msg = selfheal._restart_from(j)
            j.pop("error", None); j.pop("trace", None)
            j["status"] = status
            _upd(j, retries=0, regrabs=0, msg=msg.replace("trying again by itself", "trying again"))
            run_now = True
        else:
            run_now = False
            old = dict(j)
    if run_now:
        start(job_id, now=True)
        return j
    new = submit(old["tmdb"], old.get("title", ""), old.get("year"), pick_hash=old.get("pick"),
                  max_gb=old.get("max_gb"), origin=old.get("origin") or "button", why=old.get("why") or "",
                  upgrade=old.get("upgrade"), compact=bool(old.get("compact")), quality=old.get("tier"))
    if old.get("tier_why") and new.get("tier") == old.get("tier") and new.get("tier_why") != old["tier_why"]:
        _upd(new, tier_why=old["tier_why"])      # a retry keeps the copy it had, and the reason for it
    return new


def seen_already(tmdb_id: int, title: str = "", year: int | None = None) -> bool:
    """Has Cedric seen this film (Letterboxd, the app, or a play in Plex's history)? Raises if that can't be told,
    so a caller fetching films can refuse rather than guess "no"."""
    from .. import nextup
    if tmdb_id in nextup.seen_strict():
        return True
    from . import autopilot
    lib = autopilot.library()
    if tmdb_id in (lib.get("watched") or ()):
        return True
    return autopilot.played(lib, title, year)


def answer_size(job_id: str, big: bool) -> bool:
    """Your answer to "this one is over 50 GB, do you want it?": the big copy, or the best smaller one."""
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or j["status"] != "asking" or not (big or j.get("small")):
            return False
        if big:
            j["big_ok"] = True
        else:
            j["candidates"] = j["small"]
        j.pop("small", None); j.pop("ask", None)
        _upd(j, status="adding", hdr_checked=True, msg="you chose the " + ("big" if big else "smaller") + " copy")
    start(job_id, now=True)
    return True


def _ask_first(j: dict, good: list[dict]) -> bool:
    """Over 50 GB: park the film and ask, instead of filling the drive or quietly settling for a lesser copy."""
    big = good[0]
    if j.get("big_ok") or j.get("pick") or j.get("upgrade") or release.always(big) or (big.get("size") or 0) <= release.ASK_GB * 1e9:
        return False
    small = [c for c in good if 0 < (c.get("size") or 0) <= release.ASK_GB * 1e9]
    show = lambda c: {"title": c["title"], "gb": round(c["size"] / 1e9), "hdr": release.is_hdr(c), "res": c.get("res")}
    _upd(j, status="asking", candidates=good[:8], small=small[:8], ask={"big": show(big), "small": show(small[0]) if small else None},
         msg=f"the best copy is {big['size'] / 1e9:.0f} GB: do you want it?")
    return True


def resume_unfinished() -> int:
    """Called at server start: continue jobs that were running when the server stopped.
    Clears any legacy persisted `_stepped` counters so previously interrupted TorBox copies resume cleanly."""
    with _LOCK:
        _load()
        _COOLDOWN.clear()
        _COOLDOWN_N.clear()
        for j in _JOBS.values():
            if "_stepped" in j:
                j.pop("_stepped", None)
        todo = sorted((j["id"] for j in _JOBS.values() if j["status"] in ACTIVE), key=_pending_key)
    for jid in todo:
        start(jid)
    return len(todo)


# A torrent TorBox reports finished but whose files never reached its storage gets this long before it is swapped.
LOST_FILES_MIN = 20
LOST_FILES_MSG = "TorBox finished it but hasn't made the files available yet"

# ------------------------------------------------------------------ runner threads
# Each running film has its own thread. At most MAX_RUNNERS run; active I/O concurrency is tightly governed
# by _WORKERS (4 searches), _side_by_side() (2-3 TorBox copies), and HOME_LANES (4 qBittorrent downloads), so
# raising MAX_RUNNERS to 96 ensures large queues never strand active downloading/queued jobs in _PENDING.
MAX_RUNNERS = 96
_RUNNERS = [0]                                  # threads running _run() now (guarded by _LOCK)
_PENDING: list[str] = []                        # job ids waiting for a runner


def _pending_key(job_id: str) -> tuple:
    """Films you rushed, then the ones closest to done. By age alone, films that only wait for a TorBox place took
    every runner after a restart, and films TorBox had already finished stopped copying."""
    j = _JOBS.get(job_id) or {}
    stage = (0 if j.get("status") in ("scanning", "downloading") else
             1 if j.get("status") == "torbox" and j.get("torbox_id") else 2)
    return (not j.get("rush"), stage, j.get("origin") == "autopilot",
            bool(j.get("home_hash")), -round(float(j.get("progress") or 0), 2), j.get("created", 0), job_id)


def start(job_id: str, now: bool = False) -> bool:
    """Run this job in its own thread, or line it up for the next free runner. ``now``: start even past the cap
    (something you pressed). True when a thread was started."""
    with _LOCK:
        if not now and _RUNNERS[0] >= MAX_RUNNERS:
            if job_id not in _PENDING:
                _PENDING.append(job_id)
            return False
        if job_id in _PENDING:
            _PENDING.remove(job_id)
        _RUNNERS[0] += 1
    try:
        threading.Thread(target=_runner, args=(job_id,), name=f"job-{job_id}", daemon=True).start()
    except BaseException:
        with _LOCK:
            _RUNNERS[0] -= 1
        raise
    return True


def _runner(job_id: str) -> None:
    try:
        _run(job_id)
    except Exception:
        LOG.exception("job %s: runner stopped unexpectedly", job_id)
    finally:
        nxt = None
        with _LOCK:
            _RUNNERS[0] -= 1
            for jid in sorted(_PENDING, key=_pending_key):
                if (_JOBS.get(jid) or {}).get("status") in ACTIVE:
                    nxt = jid
                    break
            for jid in [i for i in _PENDING if (_JOBS.get(i) or {}).get("status") not in ACTIVE]:
                _PENDING.remove(jid)              # cancelled or paused while it waited: nothing to run
        if nxt:
            start(nxt)


# ------------------------------------------------------------------ the pipeline
def _catalog() -> dict:
    """The recommender's copy, so the app holds the catalogue in memory once."""
    from ..nextup import _cat
    return _cat()


def film_info(tmdb_id: int, title: str = "", year: int | None = None) -> dict:
    """Title, year, IMDb id and alternative titles from TMDB (the recommender's own cached client)."""
    film = {"tmdb": tmdb_id, "title": title, "year": year, "imdb": None, "alt": []}
    try:   # the recommender's committed catalog already holds ~18k films with IMDb ids: no API call needed
        c = _catalog().get(f"m{tmdb_id}")
        if c and c.get("imdb_id"):
            film.update(title=c.get("title") or title, year=c.get("year") or year, imdb=c["imdb_id"], lang=c.get("lang"),
                        alt=[c["original_title"]] if c.get("original_title") and c["original_title"] != c.get("title") else [])
            return film
    except Exception:
        pass
    try:
        from ..tmdb import TMDB
        api = TMDB()
        d = api.get(f"/movie/{tmdb_id}", append_to_response="external_ids,alternative_titles") or {}
        film["title"] = d.get("title") or title
        film["lang"] = d.get("original_language")
        film["year"] = int((d.get("release_date") or "0")[:4]) or year
        film["imdb"] = d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id")
        alt = [d.get("original_title")] + [a.get("title") for a in (d.get("alternative_titles") or {}).get("titles", [])
                                          if a.get("iso_3166_1") in ("US", "GB")]
        film["alt"] = [a for a in alt if a and a != film["title"]]
    except Exception as e:
        film["tmdb_error"] = str(e)[:200]
    return film


def remux_first(ranked: list[dict], film: dict) -> list[dict]:
    """The owner (2027-01-01): no more compressed copies. Every untouched disc copy (a remux, 1080p or more) that can
    really be had goes ahead of every encode, even a 4K one from a top group; the order is otherwise kept. A dubbed,
    foreign-only, upscaled or avoided remux, or one of another film, doesn't jump the line. With no such remux the order
    is unchanged, so a film that only exists as an encode still downloads."""
    titles = [film.get("title") or "", *(film.get("alt") or [])]

    def disc(c):
        n = c.get("title") or ""
        return (release.fmt(c) == "remux" and c.get("score") != -math.inf and (c.get("res") or 0) >= 1080
                and (c.get("seeders") is None or c["seeders"] > 0 or bool(c.get("cached")))
                and release._tier(c) >= 0 and not release._POOR.search(n) and not release._DUB_PACK.search(n)
                and (not release._FOREIGN.search(n) or bool(release._HAS_ENGLISH.search(n)))
                and any(release.named(n, t, film.get("year")) for t in titles if t))
    return sorted(ranked, key=lambda c: not disc(c))


def find_candidates(s: AcquireSettings, film: dict, log=print, max_gb: float | None = None,
                    compact: bool = False, cap_gb: float | None = None, by_hand: bool = False) -> tuple[list[dict], dict]:
    """``by_hand``: you added this film yourself, so a named group's disc copy goes first whatever its size
    (release.named_remux); autopilot's picks keep to sensible sizes."""
    cands, report = sources.search_all(s, film, log=log)
    cands = [c for c in cands if c.get("hash") or c.get("magnet") or c.get("torrent_url")]
    if s.torbox_key:
        try:
            hs = [c["hash"] for c in cands if c.get("hash") and not c.get("cached")]
            got = TorBox(s.torbox_key).cached(hs) if hs else set()
            for c in cands:
                if c.get("hash") in got:
                    c["cached"] = True
        except Exception as e:
            log(f"  TorBox cache check failed: {e}")
    if s.min_seeders:
        cands = [c for c in cands if c.get("cached") or c.get("seeders") is None or c["seeders"] >= s.min_seeders]
    ranked = release.rank(cands, max_res=s.max_resolution, max_gb=s.max_size_gb)
    if max_gb:                       # the per-film limit for automatic picks doesn't hold back the copy you always want
        ranked = [c for c in ranked if release.best_dv(c) or 0 < (c.get("size") or 0) <= max_gb * 1e9]     # no size given = can't tell
    if compact:
        out = release.disc_first(release.compact(ranked, [film.get("title") or "", *(film.get("alt") or [])], film.get("year"), film.get("lang"), cap_gb,
                                                 any_size=by_hand and not cap_gb))
    else:
        out = release.disc_first(release.hdr_first(ranked))
    if not cap_gb:                   # a light copy is only made when you ask for one
        out = remux_first(out, film)
    out = release.prefer_instant(release.cut_first(out))    # a director's cut still beats a disc copy of a shorter one
    return release.main_first(out, film.get("year")), report        # your release types 1-7 first; never AI-enhanced


# ------------------------------------------------------------------ which copy (tier.py)
def _tier_for(tmdb_id: int, quality: str | None, compact: bool, rush: bool, origin: str, chosen) -> tuple[str, str] | None:
    """The copy a new film gets. None for a release you picked or an upgrade: those are fetched as asked."""
    if chosen:
        return None
    if quality in tier.TIERS:
        return quality, "as you asked" if origin != "autopilot" else "as set"
    t = tier.safe_decide(tmdb_id, rush, origin)
    return (tier.STANDARD, t[1] + "; capped at a standard copy") if compact and t[0] == tier.SHOWCASE else t


def _settle_tier(j: dict) -> None:
    """A film queued before the rationale existed gets weighed when it starts looking. Nothing on its way changes."""
    if j.get("tier") or j.get("pick") or j.get("upgrade") or j.get("big_ok"):
        return
    t, why = tier.safe_decide(j["tmdb"], bool(j.get("rush")), j.get("origin") or "button")
    _upd(j, tier=t, tier_why=why, compact=t != tier.SHOWCASE, msg=f"{t} copy: {why}")


def _cap(j: dict) -> float | None:
    return tier.LIGHT_GB if j.get("tier") == tier.LIGHT else None


# ------------------------------------------------------------------ room on the drive
def _room(s, rush: bool = False) -> float:
    """Bytes that can still be written before the drive reaches the authoritative free-space floor
    (max of MIN_FREE_GB and Autopilot's saved min_free_gb, e.g. 1,000 GB). Rushed films bypass the
    1 TB reserve (keeping only a 10 GB OS safety buffer). A drive that can't be read (unplugged)
    has no room: copies wait for it instead of assuming endless space."""
    try:
        reserve_gb = 10.0 if rush else storage.effective_reserve_gb(s)
        return max(0.0, shutil.disk_usage(Path(s.movies_dir).anchor or s.movies_dir).free - reserve_gb * 1e9)
    except OSError:
        return 0.0


def _need(j: dict) -> float:
    if j["id"] in _SPACE:
        return _SPACE[j["id"]]
    rem, _part, known = storage.job_remaining_bytes(j, load() if j.get("files") else None)
    return float(rem) if known else 0.0


def _fits(j: dict, room: float) -> bool:
    """Is there room for this film on top of every film already on its way?"""
    return _need(j) <= room - sum(v for k, v in _SPACE.items() if k != j["id"]) - _promised(j)


def _promised(j: dict) -> float:
    """Space owed to films asked for by name that haven't claimed it yet, such as just after a restart."""
    if j.get("rush"):
        return 0
    return sum(_need(x) for x in list(_JOBS.values()) if x.get("rush") and x.get("status") in ACTIVE and x["id"] not in _SPACE)


def _claim_room(j: dict, s, need: float) -> None:
    """Wait until the film fits, then claim the space. Two films copying at once used to check the drive separately,
    so both passed and together they went under the limit."""
    told = False
    with _TURN:
        _SPACE[j["id"]] = need
        while True:
            if _stopped(j):
                raise InterruptedError
            is_rush = bool(j.get("rush"))
            spoken = 0 if is_rush else sum(v for k, v in _SPACE.items() if k != j["id"] and
                         (k in _COPYING or (_JOBS.get(k) or {}).get("rush")))
            room = _room(s, rush=is_rush)
            if need <= room - spoken - _promised(j):
                _COPYING.add(j["id"])
                return
            if not told:
                told = True
                _upd(j, msg=_no_room(s, need))
            _TURN.wait(20)


def _no_room(s, need: float) -> str:
    floor_gb = storage.effective_reserve_gb(s)
    free = _room(s) / 1e9 + floor_gb
    ahead = need <= _room(s)          # it would fit, but films ahead of it have claimed that space
    return (f"waiting for space: needs {need / 1e9:.0f} GB, the drive has {free:.0f} GB free and {floor_gb:.0f} GB always stays free"
            + (", and films ahead of it need the rest" if ahead else "") + ". It starts by itself when there's room")


def _slots(s) -> int:
    return TB_MAX or s.torbox_slots


def _take_turn(j: dict, back: bool = False) -> None:
    """Wait for one of the TorBox places (``_slots``). Films you asked for now go first, then ones you clicked, then autopilot;
    inside each group, ones TorBox already has, then oldest first. ``back`` = go behind everyone (it was stuck)."""
    if j.get("rush"):                # asked for by name, right now: never waits behind the line
        with _TURN:
            _SPACE.setdefault(j["id"], _need(j))
        return
    s = load()
    cap = _slots(s)
    c0 = (j.get("candidates") or [{}])[0]
    # TorBox already has the copy it will take: it downloads nothing there, so it never waits behind films that do
    ready = j.get("status") == "adding" and bool(c0.get("cached")) and not back
    key = (bool(back), j.get("origin") == "autopilot", not c0.get("cached"), time.time() if back else j.get("created", 0), j["id"])
    with _TURN:
        if j["id"] in _HOLD:
            return
        _WAIT[j["id"]] = key
        told = None
        try:
            while True:
                if j.get("rush"):      # rushed while it waited
                    break
                room = _room(s)        # films that don't fit step aside, so smaller ones can fill the space that's left
                able = [i for i in _WAIT if i in _JOBS and _fits(_JOBS[i], room)]
                if j["id"] in able and (ready or j["id"] in _READY or (len(_HOLD) < cap and min(able, key=_WAIT.get) == j["id"])):
                    break
                if _stopped(j):
                    raise InterruptedError
                why = "line" if j["id"] in able else "room"
                if why != told:
                    told = why
                    _upd(j, msg=f"queued here: {cap} downloads run at a time" if why == "line" else _no_room(s, _need(j)))
                _TURN.wait(5)
            _HOLD.add(j["id"])
            _SPACE[j["id"]] = _need(j)
        finally:
            _WAIT.pop(j["id"], None)
            _READY.discard(j["id"])
            _TURN.notify_all()


def _end_turn(j: dict) -> None:
    with _TURN:
        _HOLD.discard(j["id"])
        _TURN.notify_all()


_SLOTS: dict = {}            # what TorBox's active torrents were at the last look (free_slots), shared by every waiting film
_SLOTS_TELEMETRY: dict = {}  # live per-slot breakdown populated by free_slots / control_plane_tick
SLOTS_LOOK = 60              # waiting films share one look at TorBox's list this often, not one each every 30 seconds
CONTROL_EVERY = 30           # dedicated 30-second control plane loop (never starved by copy workers)
_CONTROL_WAKE = threading.Event()
_CONTROL_T: dict = {"thread": None, "last": None}


def wake_control_plane() -> None:
    """Wake the 30-second control plane immediately on job state or seed verification changes."""
    _CONTROL_WAKE.set()


def slots_why(now: float | None = None) -> str:
    """When every TorBox slot is taken and none could be freed: what holds them, in one line. Empty otherwise."""
    m = _SLOTS
    if not m or (now or time.time()) - m["t"] > 10 * 60 or m["freed"] or m["active"] < m["slots"]:
        return ""
    parts = [f"{n} {what}" for n, what in ((m["owed"], "finished private films still owed seeding"),
                                           (m["downloading"], "downloading"), (m["copying"], "copying to this PC"),
                                           (m["busy"], "seeding to someone right now"),
                                           (m["foreign"], "not added by this app")) if n]
    why = f"all {m['slots']} TorBox slots are taken: " + ", ".join(parts)
    if m["owed"]:
        why += ("; this PC is taking those over through qBittorrent, which frees each slot once its tracker confirms it"
                if home.on() else "; set QBIT_URL so this PC can seed them and free their slots")
    return why


def slots_telemetry(now: float | None = None) -> dict:
    """Live TorBox slot telemetry for /api/plex/status and the UI (never returns an empty string)."""
    s = load()
    limit = _slots(s)
    snap = dict(_SLOTS_TELEMETRY)
    return {
        "active_count": int(snap.get("active_count", 0)),
        "limit": int(snap.get("limit") or limit),
        "queued_count": int(snap.get("queued_count", 0)),
        "freed_last": int(snap.get("freed_last", 0)),
        "updated": snap.get("updated"),
        "why": slots_why(now),
        "slots": list(snap.get("slots") or []),
    }


def _public_on_disk(t: dict, s, sizes_cache: dict[str, set[int]]) -> bool:
    """True when a finished public torrent's main video file already exists on the configured movies drive."""
    root = getattr(s, "movies_dir", "") or ""
    if not root or not os.path.isdir(root):
        return False
    files = t.get("files") or []
    vids = [f for f in files if str(f.get("name") or "").lower().endswith(release.VIDEO_EXT) and (f.get("size") or 0) > 0]
    if not vids:
        return False
    want_size = int(max(vids, key=lambda f: f.get("size") or 0)["size"])
    if root not in sizes_cache:
        found: set[int] = set()
        try:
            for folder, _, names in os.walk(root):
                for fn in names:
                    if fn.lower().endswith(release.VIDEO_EXT) and ".upgrade" not in fn:
                        try:
                            found.add(os.path.getsize(os.path.join(folder, fn)))
                        except OSError:
                            pass
        except OSError:
            pass
        sizes_cache[root] = found
    return want_size in sizes_cache[root]


def free_slots(tb, *, qbit_state: dict[str, dict] | None = None, force: bool = False) -> list[str]:
    """Reconcile TorBox's active slots against local qBittorrent by normalized lowercase infohash (including orphans
    and duplicate active entries) and stop torrents that no longer need a slot.

    Private Tracker Safety Law (non-negotiable): NEVER stop a private torrent unless:
      (a) local qBittorrent confirms that exact lowercase infohash at progress >= 0.9999, seeding state
          (uploading/stalledUP/forcedUP), AND tracker status "working", OR
      (b) its PRIVATE_SEED_HOURS / PRIVATE_MIN_RATIO obligation is already satisfied."""
    s = load()
    with _LOCK:
        js = [dict(j) for j in _JOBS.values()]
    live_ids, live_h, old_ids, old_h = set(), set(), set(), set()
    short = sum(j["status"] == "downloading" for j in js) <= 3      # nothing spare to copy next: TorBox's slots matter more
    for j in js:
        h = {str(x).lower() for x in (j.get("torbox_hash"), (j.get("chosen") or {}).get("hash")) if x}
        ids = {j["torbox_id"]} if j.get("torbox_id") else set()
        on = j["status"] in ACTIVE and not (short and j["status"] == "downloading")     # (those are finished at TorBox)
        (live_ids if on else old_ids).update(ids)
        (live_h if on else old_h).update(h)
        old_ids.update(j.get("stalled_ids") or [])
        old_h.update(str(x).lower() for x in j.get("stalled") or [] if x)
    now = time.time()
    if not force and _SLOTS and now - _SLOTS["t"] < SLOTS_LOOK and not _SLOTS["freed"]:
        return []                                     # another waiting film just looked, and nothing could go
    mylist = tb.mylist() or []
    queued_list: list[dict] = []
    if hasattr(tb, "queued"):
        try:
            queued_list = tb.queued() or []
        except Exception:
            queued_list = []
    active_list = [t for t in mylist if t.get("active")]

    # Identify exact duplicate active TorBox infohashes (keep 1 survivor, stop duplicates immediately)
    by_hash: dict[str, list[dict]] = {}
    for t in active_list:
        h0 = str(t.get("hash") or "").strip().lower()
        if h0:
            by_hash.setdefault(h0, []).append(t)
    dup_ids: set = set()
    for h0, grp in by_hash.items():
        if len(grp) > 1:
            ranked = sorted(grp, key=lambda x: (
                x.get("id") not in live_ids,
                not bool(x.get("download_finished")),
                -float(x.get("progress") or 0.0),
                str(x.get("id") or ""),
            ))
            for extra in ranked[1:]:
                dup_ids.add(extra.get("id"))

    out: list[str] = []
    slot_rows: list[dict] = []
    n = dict.fromkeys(("active", "downloading", "copying", "busy", "owed", "foreign"), 0)
    owed, seen = _owed_seeding(js), _torbox_seen()
    sizes_cache: dict[str, set[int]] = {}
    min_ratio = float(getattr(s, "private_min_ratio", 1.0))

    def qbit_check(hs: set[str]) -> tuple[bool, bool]:
        if qbit_state is not None:
            for hx in hs:
                ent = qbit_state.get(hx)
                if ent is not None:
                    ok = (float(ent.get("progress") or 0.0) >= 0.9999
                          and str(ent.get("state") or "") in home.SEEDING_STATES
                          and bool(ent.get("working")))
                    return True, ok
            return False, False
        ok = any(home.verified(hx) for hx in hs)
        return ok, ok

    def _stop(t: dict, reason: str) -> bool:
        try:
            tb.control(t["id"], "stop_seeding")
            out.append(str(t.get("name")))
            LOG.info("freed TorBox slot %s (%s)", (str(t.get("hash") or "")[:12] or t.get("id")), reason)
            return True
        except Exception as e:
            LOG.warning("free_slots: couldn't stop torrent %s on TorBox: %s", t.get("id"), e)
            return False

    for t in active_list:
        tid = t.get("id")
        h0 = str(t.get("hash") or "").strip().lower()
        hs = {str(x).strip().lower() for x in [t.get("hash"), *(t.get("alternative_hashes") or [])] if x}
        n["active"] += 1
        owed_row = owed.get("id:" + str(tid)) or next((owed["h:" + hx] for hx in hs if "h:" + hx in owed), None)
        is_private = bool(t.get("private")) or bool(owed_row)
        matched_qbit, qbit_working = qbit_check(hs)
        prog = round(float(t.get("progress") if t.get("progress") is not None else (1.0 if t.get("download_finished") else 0.0)), 4)
        rec = {"id": tid, "infohash": h0, "title": str(t.get("name") or ""), "is_private": is_private,
               "classification": "downloading", "progress": prog, "matched_in_qbit": matched_qbit,
               "qbit_working": qbit_working, "active": True}

        # 1. Duplicate active TorBox entry for the exact same infohash (survivor keeps its safety rule)
        if tid in dup_ids:
            rec["classification"] = "duplicate"
            if _stop(t, f"duplicate active torrent: {t.get('name')}"):
                rec["active"] = False
            slot_rows.append(rec)
            continue

        # 2. Still downloading on TorBox
        if not t.get("download_finished"):
            n["downloading"] += 1
            if tid in old_ids or hs & old_h:
                rec["classification"] = "verified_reclaimable"
                if _stop(t, "unfinished torrent no longer wanted"):
                    rec["active"] = False
            else:
                rec["classification"] = "downloading"
            slot_rows.append(rec)
            continue

        # 3. Finished on TorBox: actively copying to this PC
        if tid in live_ids or hs & live_h:
            n["copying"] += 1
            rec["classification"] = "legacy_private_seed" if is_private else "public_finishing"
            slot_rows.append(rec)
            continue

        # 4. Finished private torrent (matched OR orphan with no local job row)
        if is_private:
            if qbit_working:
                rec["classification"] = "verified_reclaimable"
                if _stop(t, "verified seeding in qBittorrent"):
                    rec["active"] = False
            elif owed_row and not (t.get("peers") or t.get("upload_speed")) and not seed_protected(
                    owed_row, t, now, min_ratio, float(seen.get(owed_row.get("key"), 0.0))):
                rec["classification"] = "verified_reclaimable"
                if _stop(t, "private seeding obligation satisfied"):
                    rec["active"] = False
            elif not owed_row and float(t.get("ratio") or 0.0) >= min_ratio and not (t.get("peers") or t.get("upload_speed")):
                rec["classification"] = "verified_reclaimable"
                if _stop(t, f"ratio {float(t.get('ratio') or 0.0):.2f} met"):
                    rec["active"] = False
            else:
                n["owed"] += 1
                rec["classification"] = "legacy_private_seed"
            slot_rows.append(rec)
            continue

        # 5. Finished public torrent (matched OR orphan verified on disk)
        if tid in old_ids or hs & old_h:
            if t.get("peers") or t.get("upload_speed"):
                n["busy"] += 1
                rec["classification"] = "public_finishing"
            else:
                rec["classification"] = "verified_reclaimable"
                if _stop(t, "finished public torrent"):
                    rec["active"] = False
        elif _public_on_disk(t, s, sizes_cache):
            rec["classification"] = "verified_reclaimable"
            if _stop(t, "finished public torrent verified on disk"):
                rec["active"] = False
        else:
            n["foreign"] += 1
            rec["classification"] = "public_finishing"
        slot_rows.append(rec)

    for qt in queued_list:
        qh = str(qt.get("hash") or "").strip().lower()
        slot_rows.append({
            "id": qt.get("id"), "infohash": qh, "title": str(qt.get("name") or ""),
            "is_private": bool(qt.get("private")), "classification": "queued", "progress": 0.0,
            "matched_in_qbit": bool(qbit_state and qh in qbit_state), "qbit_working": False, "active": False,
        })

    limit = _slots(s)
    _SLOTS.clear()
    _SLOTS.update(n, t=now, freed=len(out), slots=limit)
    _SLOTS_TELEMETRY.clear()
    _SLOTS_TELEMETRY.update(
        active_count=sum(1 for r in slot_rows if r["active"]),
        limit=limit,
        queued_count=len(queued_list),
        freed_last=len(out),
        updated=now,
        slots=slot_rows,
    )
    return out


def _sync_torbox_jobs(tb) -> list[str]:
    """Attach live torbox_id / progress to local status='torbox' jobs and promote finished ones to downloading
    immediately, even when no runner thread is polling them."""
    try:
        mylist = tb.mylist() or []
    except Exception:
        return []
    by_id = {str(t.get("id")): t for t in mylist if t.get("id") is not None}
    by_h = {str(hx).strip().lower(): t for t in mylist
            for hx in [t.get("hash"), *(t.get("alternative_hashes") or [])] if hx}
    promoted: list[str] = []
    to_start: list[str] = []
    with _LOCK:
        tb_jobs = [j for j in _JOBS.values() if j.get("status") == "torbox"]
    for j in tb_jobs:
        if _stopped(j):
            continue
        t = (by_id.get(str(j["torbox_id"])) if j.get("torbox_id") is not None else None)
        if not t:
            h_ = str(j.get("torbox_hash") or (j.get("chosen") or {}).get("hash") or "").strip().lower()
            t = by_h.get(h_) if h_ else None
        if not t:
            continue
        tid = t.get("id")
        if tid and not j.get("torbox_id"):
            _upd(j, torbox_id=tid, msg="TorBox started it")
            _seed_update(j, torbox_id=tid)
        if TorBox.ready(t):
            j["files"] = t["files"]
            _seed_update(j, finished_at=time.time())
            _upd(j, status="downloading", torbox_id=tid, progress=max(float(j.get("progress") or 0), 0.5),
                 msg="TorBox finished; downloading to your Plex folder")
            promoted.append(str(j.get("title") or j["id"]))
            with _LOCK:
                if j["id"] not in _ACTIVE_RUN:
                    to_start.append(j["id"])
        else:
            p = round(float(t.get("progress") or 0) * 0.5, 3)
            st_tb = t.get("download_state")
            if p != j.get("progress") or st_tb != j.get("torbox_state"):
                _upd(j, progress=p, torbox_state=st_tb, eta=t.get("eta"), speed=t.get("download_speed"))
    for jid in to_start:
        start(jid, now=True)
    return promoted


def _sync_home_jobs(qbit_state: dict[str, dict] | None) -> list[str]:
    """Reconcile active qBittorrent (home_hash) jobs with live qBittorrent telemetry even when a job has no
    active runner thread yet: sync bytes/progress/speed and immediately start any torrent that reached 100%."""
    if not qbit_state:
        return []
    promoted: list[str] = []
    to_start: list[str] = []
    with _LOCK:
        home_jobs = [j for j in _JOBS.values() if j.get("status") == "downloading" and j.get("home_hash")]
    for j in home_jobs:
        if _stopped(j):
            continue
        h = str(j.get("home_hash") or "").strip().lower()
        qt = qbit_state.get(h)
        if not qt:
            continue
        prog = float(qt.get("progress") or 0.0)
        size = int(qt.get("size") or j.get("total_bytes") or 0)
        comp = int(qt.get("completed") or 0)
        if qt.get("seeding") or (prog >= 1.0 and int(qt.get("amount_left") or 0) == 0):
            with _LOCK:
                if j["id"] not in _ACTIVE_RUN:
                    to_start.append(j["id"])
                    promoted.append(str(j.get("title") or j["id"]))
        elif size > 0 and j["id"] not in _ACTIVE_RUN:
            p = round(0.98 * prog, 3)
            if p != j.get("progress") or comp != j.get("bytes"):
                _upd(j, progress=p, bytes=comp, total_bytes=size, speed=qt.get("dlspeed"), eta=qt.get("eta"))
    for jid in to_start:
        start(jid, now=True)
    return promoted


def control_plane_tick(tb=None, q=None, s=None) -> dict:
    """One pass of the dedicated 30-second Control Plane (independent of runner/copy lanes):
      A. Reconcile TorBox active slots vs live qBittorrent infohashes + trackers.
      B. Reclaim verified private seeds (including orphans), duplicate active infohashes, and verified public torrents.
      C. Nudge oldest queued TorBox items into any free slots until active == limit or first refusal.
      D. Sync local 'torbox' and 'home_hash' jobs with live progress, promote finished ones, and refresh lane order."""
    s = s or load()
    _refresh_lanes()
    if tb is None and not getattr(s, "torbox_key", ""):
        return {"freed": [], "nudged": [], "promoted": [], "telemetry": slots_telemetry()}
    tb = tb or TorBox(s.torbox_key)
    qbit_state = home.live_qbit_state(s, q) if (q is not None or home.on(s)) else None
    freed = free_slots(tb, qbit_state=qbit_state, force=True)
    promoted = _sync_torbox_jobs(tb) + _sync_home_jobs(qbit_state)
    if q is not None or home.on(s):
        try:
            home.balance_download_limit(q or home.client(s), s)
        except Exception as e:
            LOG.debug("control_plane: balance_download_limit skipped: %s", e)
    nudged: list[str] = []
    if not hold.on():
        limit = _slots(s)
        active_now = int(_SLOTS_TELEMETRY.get("active_count", 0))
        room = max(0, limit - active_now)
        if room > 0:
            with _LOCK:
                queued_jobs = sorted((j for j in _JOBS.values() if j.get("status") == "torbox" and not j.get("torbox_id")),
                                     key=lambda j: _pending_key(j["id"]))
            if freed and queued_jobs:
                for j in queued_jobs:
                    _upd(j, msg="freed a TorBox slot held by: " + ", ".join(x[:60] for x in freed))
            # Build ordered list of queued TorBox entries: oldest queued on TorBox first, matched with local jobs
            tb_queued: list[dict] = []
            if hasattr(tb, "queued"):
                try:
                    tb_queued = sorted(tb.queued() or [], key=lambda x: (str(x.get("created_at") or ""), int(x.get("id") or 0)))
                except Exception:
                    tb_queued = []
            started_qids: set = set()
            by_hash = {str(j.get("torbox_hash") or (j.get("chosen") or {}).get("hash") or "").lower(): j for j in queued_jobs}
            by_qid = {j.get("torbox_queued"): j for j in queued_jobs if j.get("torbox_queued")}
            refused = False
            for qt in tb_queued:
                if room <= 0:
                    break
                qid = qt.get("id")
                if not qid or qid in started_qids:
                    continue
                try:
                    tb.start_queued(qid)
                except Exception as e:
                    LOG.debug("control_plane: start_queued %s refused: %s", qid, e)
                    refused = True
                    break
                started_qids.add(qid)
                room -= 1
                name = str(qt.get("name") or qid)
                nudged.append(name)
                j = by_qid.get(qid) or by_hash.get(str(qt.get("hash") or "").lower())
                if j:
                    _upd(j, msg="a TorBox slot was free: started it there")
            if not refused and room > 0 and not tb_queued:
                for j in queued_jobs:
                    if room <= 0:
                        break
                    try:
                        t, waiting = tb.find(j.get("torbox_hash") or (j.get("chosen") or {}).get("hash"))
                        if not (t and waiting and t.get("id")) or t["id"] in started_qids:
                            continue
                        tb.start_queued(t["id"])
                    except Exception as e:
                        LOG.debug("control_plane: start_queued for %s refused: %s", j.get("title"), e)
                        break
                    started_qids.add(t["id"])
                    room -= 1
                    nudged.append(str(j.get("title") or t["id"]))
                    _upd(j, msg="a TorBox slot was free: started it there")
    _CONTROL_T["last"] = {"t": time.time(), "freed": freed, "nudged": nudged, "promoted": promoted}
    return {"freed": freed, "nudged": nudged, "promoted": promoted, "telemetry": slots_telemetry()}


def _control_loop() -> None:
    while not SHUTDOWN.is_set():
        _CONTROL_WAKE.clear()
        try:
            control_plane_tick()
        except Exception as e:
            LOG.warning("control plane tick failed: %s", e)
        # Wait up to CONTROL_EVERY seconds, waking immediately on job change or graceful shutdown
        deadline = time.time() + CONTROL_EVERY
        while not SHUTDOWN.is_set() and not _CONTROL_WAKE.is_set():
            left = deadline - time.time()
            if left <= 0:
                break
            if SHUTDOWN.wait(min(left, 0.5)):
                return


def start_control_plane() -> None:
    """Start the dedicated 30-second TorBox/qBittorrent Control Plane thread."""
    with _LOCK:
        t = _CONTROL_T.get("thread")
        if t is not None and t.is_alive():
            return
        t = register_thread(threading.Thread(target=_control_loop, name="control-plane", daemon=True))
        _CONTROL_T["thread"] = t
        t.start()


def _superseded(job_id: str, token: str | None = None) -> bool:
    """A newer run of this job has taken over (resume or answer_size started one): this run must stop."""
    token = token or getattr(_TLS, "token", None)
    return bool(token) and _ACTIVE_RUN.get(job_id) not in (None, token)


def _stopped(j: dict, token: str | None = None) -> bool:
    return j["id"] in _STOP or j["id"] in _PAUSE or _superseded(j["id"], token) or SHUTDOWN.is_set()


def remaining_bytes(j: dict) -> float | None:
    """Bytes a film still has to add to the drive (delegates to the single authoritative storage module).
    Returns None when no size is known yet."""
    s = load() if j.get("files") else None
    rem, _part, known = storage.job_remaining_bytes(j, s)
    return float(rem) if known else None


def active_size_remaining() -> dict[str, float | None]:
    """Job id -> bytes each active film still has to add to the drive."""
    s = load()
    with _LOCK:
        _load()
        out = {}
        for i, j in _JOBS.items():
            if j.get("status") in ACTIVE:
                rem, _part, known = storage.job_remaining_bytes(j, s)
                out[i] = float(rem) if known else None
        return out


def _claim_run(job_id: str) -> str | None:
    """Become the one run of this job: wait for an older run to stop first. None if a newer run took over meanwhile."""
    token = uuid.uuid4().hex
    with _LOCK:
        prev = _ACTIVE_RUN.get(job_id)
        _ACTIVE_RUN[job_id] = token
        _RUN_DONE[token] = threading.Event()
        prev_done = _RUN_DONE.get(prev) if prev else None
    while prev_done is not None and not prev_done.wait(1):
        if _ACTIVE_RUN.get(job_id) != token:
            break
    if _ACTIVE_RUN.get(job_id) != token:
        _release_run(job_id, token)
        return None
    return token


def _release_run(job_id: str, token: str) -> None:
    with _LOCK:
        if _ACTIVE_RUN.get(job_id) == token:
            del _ACTIVE_RUN[job_id]
        ev = _RUN_DONE.pop(token, None)
    if ev:
        ev.set()


def _run(job_id: str) -> None:
    j = get(job_id)
    if not j:
        return
    token = _claim_run(job_id)
    if token is None:
        return                               # a newer resume already runs it
    _TLS.token = token
    try:
        while True:
            again, wait = False, 0
            current = True
            try:
                _pipeline(j)
            except InterruptedError:
                current = not _superseded(job_id, token)
                if current and j["id"] not in _PAUSE and not SHUTDOWN.is_set():
                    _upd(j, status="cancelled")
            except Exception as e:
                if "ITEM_NOT_FOUND" in str(e) and j.get("torbox_id") and j.get("regrabs", 0) < 2:
                    again = True            # TorBox drops idle torrents after a while: fetch the film again from scratch
                    for k in ("torbox_id", "torbox_hash", "torbox_state", "torbox_queued", "files", "chosen", "candidates"):
                        j.pop(k, None)
                    _upd(j, status="queued", progress=0.0, regrabs=j.get("regrabs", 0) + 1, msg="TorBox had dropped it; fetching it again")
                elif isinstance(e, HTTPError) and (e.code in (0, 429) or (e.code or 0) >= 500) and j["status"] in ACTIVE and j.get("retries", 0) < 24:
                    again, wait = True, 300  # the internet, TorBox or Plex was away: what's done is kept
                    _upd(j, retries=j.get("retries", 0) + 1, msg="lost the connection; trying again in 5 minutes")
                else:
                    _upd(j, status="failed", failed_from=j["status"], error=str(e)[:300], msg=f"failed: {e}", trace=traceback.format_exc()[-1500:])
            finally:
                if not _superseded(job_id, token):      # a newer run owns these places now: leave them to it
                    with _TURN:
                        _SPACE.pop(j["id"], None)
                        _COPYING.discard(j["id"])
                    _end_turn(j)
            if not again:
                return
            end = time.time() + wait
            while time.time() < end and not _stopped(j, token):
                SHUTDOWN.wait(min(1.0, max(0.0, end - time.time())))
            if _superseded(job_id, token) or SHUTDOWN.is_set():
                return
    finally:
        _TLS.token = None
        _release_run(job_id, token)


def _repick(j: dict, s) -> None:
    """A film that was waiting when the HDR rule arrived: if it's set to a copy without HDR/DV and one with it was on
    offer, search again (once) so it gets the HDR copy. Skipped once part of it is on the drive."""
    if j.get("hdr_checked") or j.get("compact") or j.get("upgrade") or j.get("pick") or j["status"] not in ("adding", "torbox", "downloading"):
        return
    j["hdr_checked"] = True
    cands = j.get("candidates") or []
    cur = (j.get("chosen") if j.get("torbox_id") or j["status"] != "adding" else None) or (cands or [{}])[0]
    best = (release.hdr_first([c for c in cands if (c.get("size") or 0) <= release.ASK_GB * 1e9]) or [{}])[0]
    if not best or release.is_hdr(cur) or not release.is_hdr(best):
        return
    if j.get("files"):
        d = _dest(j, s, release.pick_files(j["files"])[0])
        if d.exists() or d.with_name(d.name + ".part").exists():
            return
    if j.get("torbox_id"):
        j.setdefault("stalled_ids", []).append(j["torbox_id"])      # lets free_slots stop it; nothing is deleted
        if getattr(s, "torbox_key", ""):
            try:                       # free its TorBox slot now rather than when free_slots next runs
                TorBox(s.torbox_key).control(j["torbox_id"], "stop_seeding")
            except Exception as e:
                LOG.warning("repick %s: couldn't stop torrent %s on TorBox: %s", j.get("id"), j.get("torbox_id"), e)
    for k in ("torbox_id", "torbox_hash", "torbox_state", "torbox_queued", "files", "chosen", "_best_p", "_best_t"):
        j.pop(k, None)
    _upd(j, status="queued", progress=0.0, msg="looking again: an HDR or Dolby Vision copy exists")


def _pipeline(j: dict) -> None:
    if _stopped(j):
        raise InterruptedError
    s = load()
    _repick(j, s)
    if s.missing():
        raise RuntimeError("Add to Plex isn't set up yet: add " + ", ".join(s.missing()) + " to .env (see docs/ADD_TO_PLEX.md)")
    tb = TorBox(s.torbox_key)
    plex = Plex(s.plex_url, s.plex_token)
    # 1. film + Plex check -------------------------------------------------------------
    if j["status"] in ("queued", "looking"):
        _wait_for_resume(j)
        _upd(j, status="looking", msg="looking up the film")
        film = film_info(j["tmdb"], j.get("title", ""), j.get("year"))
        _upd(j, title=film["title"], year=film["year"], imdb=film["imdb"])
        for n in range(PLEX_TRIES):       # Plex may be restarting: ask again before deciding it's away
            try:
                sec = plex.section_for(s.movies_dir, s.plex_section)
                hit = None
                if sec:
                    j["section"] = sec["id"]
                    hit = plex.find(sec["id"], film["tmdb"], film["imdb"], film["title"], film["year"])
                if hit and not j.get("upgrade"):
                    return _upd(j, status="in_plex", progress=1.0, msg=f"already in Plex: {hit['title']} ({hit.get('year')})")
                break
            except Exception as e:
                if n + 1 < PLEX_TRIES:
                    if n == 0:
                        _upd(j, msg=f"Plex didn't answer ({e}); asking again")
                    _sleep_unless_stopped(j, PLEX_RETRY_S)
                    continue
                _upd(j, msg=f"Plex check skipped: {e}; looking on your drive instead")
                have = None if j.get("upgrade") else _on_disk(s, film["title"], film["year"], j["tmdb"])
                if have:               # Plex is away, but the film is already on the drive: don't fetch it twice
                    return _upd(j, status="in_plex", progress=1.0, folder=str(have.parent),
                                msg=f"already on your drive: {have.name}")
        _settle_tier(j)
        _upd(j, msg="searching " + ", ".join(s.sources()))
        with _WORKERS:
            if _stopped(j):
                raise InterruptedError
            cands, report = find_candidates(s, film, log=lambda m: _upd(j, msg=m), max_gb=j.get("max_gb"),
                                            compact=bool(j.get("compact")), cap_gb=_cap(j), by_hand=j.get("origin") != "autopilot")
        good = [c for c in cands if c["score"] != float("-inf")]
        _upd(j, sources=report, n_found=len(cands))
        if j.get("pick"):
            good = [c for c in good if c.get("hash") == j["pick"]] + [c for c in good if c.get("hash") != j["pick"]]
        if j.get("upgrade"):
            good = _asked_for(good, j["upgrade"])
        if not good:
            raise RuntimeError(f"no usable release found ({len(cands)} seen)")
        if _ask_first(j, good):
            return
        if not (j.get("big_ok") or j.get("pick") or j.get("upgrade")):      # no big copy slips in as a fallback either
            good = [c for c in good if release.always(c) or (c.get("size") or 0) <= release.ASK_GB * 1e9]
        j["candidates"] = good[:8]
        _upd(j, status="adding")
    if j["status"] == "adding":
        _wait_for_resume(j)
        _easiest_first(j, tb)
    if j["status"] == "torbox":
        _bring_home(j, s, tb)
    while j["status"] in ("adding", "torbox"):
        c = _next_home(j, s)
        if c:
            _start_home(j, s, c)
        else:
            _take_turn(j)   # at most TORBOX_SLOTS films downloading at TorBox at once; the rest wait in the app
            try:
                _torbox(j, s, tb)
            finally:
                _end_turn(j)
        if j["status"] == "downloading" and j.get("home_hash"):
            _copy_home(j, s)              # back to "adding" when nobody shares it
    if j["status"] == "downloading" and j.get("home_hash"):
        _copy_home(j, s)
        if j["status"] == "adding":
            return _pipeline(j)
    if j["status"] == "downloading":
        if not j.get("files"):
            j["files"] = tb.info(j["torbox_id"]).get("files") or []
        _claim_room(j, s, _to_write(j, s))
        _copy(j, s, tb)
    _finish(j, s, tb, plex)


def _asked_for(good: list[dict], names: list[str]) -> list[dict]:
    """The releases an upgrade named, in its order. Either side may carry the file's ending."""
    by = {release.norm(c["title"].removesuffix(".mkv")): c for c in reversed(good)}
    return [by[k] for k in dict.fromkeys(release.norm(t.removesuffix(".mkv")) for t in names) if k in by]


def _sleep_unless_stopped(j: dict, secs: float) -> None:
    end = time.time() + secs
    while time.time() < end:
        if _stopped(j):
            raise InterruptedError
        SHUTDOWN.wait(min(1.0, max(0.0, end - time.time())))


def _video_in(folder: Path) -> Path | None:
    """A non-empty video in this folder (not a partial or an upgrade in progress)."""
    try:
        if not folder.is_dir():
            return None
        for f in folder.iterdir():
            if (f.suffix.lower() in release.VIDEO_EXT and ".upgrade" not in f.name and f.is_file()
                    and f.stat().st_size > 0):
                return f
    except OSError:
        pass
    return None


def _on_disk(s, title: str, year, tmdb_id=None) -> Path | None:
    """The film already on the drive, found without Plex: its own folder, a folder an earlier job of the same film
    filled, or any folder in the movies folder named for the same title and year ("Klute (1971) [1080p]")."""
    root = Path(s.movies_dir)
    hit = _video_in(root / folder_name(title or "", year))
    if hit:
        return hit
    if tmdb_id is not None:
        with _LOCK:
            folders = [o.get("folder") for o in _JOBS.values()
                       if o.get("tmdb") == tmdb_id and o.get("status") in ("done", "in_plex") and o.get("folder")]
        for f in folders:
            hit = _video_in(Path(f))
            if hit:
                return hit
    want, yr = release.norm(title or ""), str(year or "")
    if not want:
        return None
    try:
        for d in root.iterdir():
            n = release.norm(d.name)
            same = n == want if not yr else (n.startswith(want + " ") and yr in n[len(want):].split())
            if same and d.is_dir():
                hit = _video_in(d)
                if hit:
                    return hit
    except OSError:
        pass
    return None


def _stalled_hashes(j: dict) -> set[str]:
    return {str(x).lower() for x in j.get("stalled") or [] if x}


def _add_to_torbox(tb, c: dict) -> dict:
    """Add one release to TorBox, once. When the answer is lost (a timeout, a 5xx), TorBox may still have taken it, so
    look it up by its hash before trying anything else: asking again, or moving to the next release, would take a
    second of the plan's slots for the same film."""
    try:
        if home.owns(c, load()) and c.get("cached") and c.get("hash"):     # TorBox has it: the tracker isn't involved
            return tb.add(magnet=sources.magnet_for(c["hash"], c["title"]), name=c["title"], seed=3)
        if c.get("private") and c.get("torrent_url"):
            blob = request("GET", c["torrent_url"], raw=True, timeout=60)
            return tb.add(torrent=blob, name=c["title"], seed=2)      # private: keep seeding for ratio
        if c.get("torrent_url") and not (c.get("magnet") or c.get("hash")):   # e.g. Internet Archive
            blob = request("GET", c["torrent_url"], raw=True, timeout=60)
            return tb.add(torrent=blob, name=c["title"], seed=3)
        # public: no seeding, so a finished film frees its TorBox slot straight away
        return tb.add(magnet=c.get("magnet") or sources.magnet_for(c["hash"], c["title"]), name=c["title"], seed=3)
    except Exception:
        h = (c.get("hash") or "").lower()
        if h:
            try:
                t, queued = tb.find(h)
            except Exception:
                t, queued = None, False
            if t and (t.get("hash") or "").lower() == h:
                return {"queued_id": t.get("id"), "hash": h} if queued else {"torrent_id": t.get("id"), "hash": h}
        raise


def _mark_ready(tb, cands: list[dict]) -> bool:
    """Ask TorBox again which of these it already has: the answer from the search may be days old."""
    hs = [c["hash"] for c in cands if c.get("hash")]
    if not hs:
        return False
    try:
        got = {str(h).lower() for h in tb.cached(hs)}
    except Exception as e:
        LOG.info("couldn't ask TorBox which copies it has: %s", e)
        return False
    for c in cands:
        if c.get("hash"):
            c["cached"] = c["hash"].lower() in got
    return True


def _same_release(a: dict, b: dict) -> bool:
    ha, hb = (str(x.get("hash") or "").lower() for x in (a, b))
    if ha or hb:                  # the same name under another hash is another place to get it, which is the point
        return ha == hb
    return release.norm(a.get("title") or "") == release.norm(b.get("title") or "")


def _easiest_first(j: dict, tb) -> None:
    """Just before a film goes to TorBox: if a copy as good as the one picked is easier to get, take that one. Never
    for a release you picked yourself or an upgrade."""
    if j.get("pick") or j.get("upgrade"):
        return
    ok, _ = _still_good(j)
    if ok and _mark_ready(tb, ok):
        _put_easiest_first(j)


def _still_good(j: dict) -> tuple[list[dict], list[dict]]:
    """(releases still worth trying, ones that already stalled for this film)."""
    bad, seen = _stalled_hashes(j), j.get("stalled_titles", [])
    out = [c for c in j.get("candidates") or [] if (c.get("hash") or "").lower() in bad or c.get("title") in seen]
    return [c for c in j.get("candidates") or [] if not any(c is x for x in out)], out


def _put_easiest_first(j: dict) -> None:
    if not (j.get("pick") or j.get("upgrade")):
        ok, out = _still_good(j)
        j["candidates"] = release.prefer_instant(ok) + out


def _waiting(j: dict) -> bool:
    """Found, but not downloading anywhere yet: waiting for one of the TorBox places, or in TorBox's own queue."""
    return bool(j.get("candidates")) and j["id"] not in _HOLD and (
        j.get("status") == "adding" or (j.get("status") == "torbox" and not j.get("torbox_id") and bool(j.get("chosen"))))


def _ready_now(j: dict, finished: set[str], s) -> bool:
    """Would this waiting film go straight to the PC? TorBox has its copy, or one just as good, ready (_mark_ready), or
    has finished it without anyone here noticing (``finished``: hashes of its finished torrents)."""
    ok, _ = _still_good(j)
    if j["status"] == "adding":
        return bool(ok and (ok[0].get("cached") or home.wanted(ok[0], s)))
    if home.owns(j["chosen"], s):
        return True                                   # _bring_home takes it out of TorBox's queue
    if str(j.get("torbox_hash") or j["chosen"].get("hash") or "").lower() in finished:
        return True
    if j.get("pick") or j.get("upgrade"):             # exactly this release: never swapped for another
        return False
    cur = {**next((c for c in ok if _same_release(c, j["chosen"])), j["chosen"]), "cached": False}
    tried = [cur, *j.get("switched", [])]
    best = release.easier([c for c in ok if not any(_same_release(c, x) for x in tried)], cur)
    return bool(best and best.get("cached"))


def free_slots_now() -> list[str]:
    """free_slots and the nudge that starts a film in TorBox's queue both run from that film's wait loop, but only a
    film holding one of the MAX_RUNNERS runners gets there. Films waiting their turn to download to the PC can fill
    every runner, so after a restart no queued film looked: finished private films held TorBox's slots even once this
    PC seeded them, and freed slots stayed empty. Self-heal calls this every pass while a film waits in TorBox's
    queue: free what can be freed (free_slots keeps every rule: only our torrents, never one still owed seeding unless
    this PC seeds it, confirmed), then nudge the oldest waiting films into the free slots. Returns what was freed."""
    if hold.on():
        return []
    s = load()
    with _LOCK:
        queued = sorted((j for j in _JOBS.values() if j.get("status") == "torbox" and not j.get("torbox_id")),
                        key=lambda j: _pending_key(j["id"]))
    if not queued or not s.torbox_key:
        return []
    tb = TorBox(s.torbox_key)
    freed = free_slots(tb)
    if freed:
        LOG.info("freed a TorBox slot held by: %s", ", ".join(x[:60] for x in freed))
        for j in queued:
            _upd(j, msg="freed a TorBox slot held by: " + ", ".join(x[:60] for x in freed))
    m = dict(_SLOTS)
    room = int(m.get("slots") or _slots(s)) - int(m.get("active") or 0) + len(freed) if m else 1
    for j in queued:
        if room <= 0:
            break
        try:
            t, waiting = tb.find(j.get("torbox_hash") or (j.get("chosen") or {}).get("hash"))
            if not (t and waiting and t.get("id")):
                continue
            tb.start_queued(t["id"])
        except Exception as e:                    # no slot after all: the rest would be refused too
            LOG.info("start_queued for %s refused: %s", j.get("title"), e)
            break
        room -= 1
        _upd(j, msg="a TorBox slot was free: started it there")
    return freed


def start_ready() -> list[str]:
    """Films that only wait for a TorBox place fill the MAX_RUNNERS runners for days, so films behind them never got to
    find out that TorBox has their copy ready. This asks for every waiting film at once and lets those through: they
    download nothing at TorBox, so nobody loses a place to them. Returns the titles started past the cap."""
    if hold.on():
        return []
    s = load()
    with _LOCK:
        js = [j for j in _JOBS.values() if _waiting(j)]
    if not js or not s.torbox_key:
        return []
    tb = TorBox(s.torbox_key)
    if not _mark_ready(tb, [c for j in js for c in j["candidates"]]):
        return []
    finished = {str(t.get("hash") or "").lower() for t in tb.mylist() if TorBox.ready(t)} - {""}
    ready = []
    for j in sorted(js, key=lambda j: _pending_key(j["id"])):
        if _waiting(j):                                # it may have moved on while TorBox answered
            if j["status"] == "adding":
                _put_easiest_first(j)
            if _ready_now(j, finished, s):
                ready.append(j)
    with _TURN:
        _READY.clear()
        _READY.update(j["id"] for j in ready)
        _TURN.notify_all()
    room, out = _room(s), []
    for j in ready:
        with _LOCK:
            go = j["id"] in _PENDING and _RUNNERS[0] < 2 * MAX_RUNNERS and _fits(j, room)
        if go and start(j["id"], now=True):
            out.append(str(j.get("title")))
    if out:
        LOG.info("ready at TorBox, started ahead of the line: %s", "; ".join(out))
    return out


def _switch(j: dict, s, tb, queued: dict | None, search: bool = False) -> bool:
    """A film is stuck in TorBox's own queue. When a copy that is just as good (release.as_good) can be had sooner, take
    it: the queued torrent, which never started, is taken out of the line and owes nobody anything. ``search``: look at
    the sources again too, as a better placed copy may have turned up since."""
    if j.get("pick") or j.get("upgrade") or not queued or not j.get("chosen"):
        return False
    want = str(j.get("torbox_hash") or j["chosen"].get("hash") or "").lower()
    if not (want and str(queued.get("hash") or "").lower() == want) and queued.get("id") != j.get("torbox_queued"):
        return False                                  # found by its name only: it could be another film's torrent
    cands = list(j.get("candidates") or [])
    cur = {**next((c for c in cands if _same_release(c, j["chosen"])), j["chosen"]), "cached": False}
    tried = [cur, *({"hash": h} for h in _stalled_hashes(j)), *j.get("switched", [])]

    def better(cs: list[dict]) -> dict | None:
        cs = [c for c in cs if c.get("title") not in j.get("stalled_titles", []) and not any(_same_release(c, x) for x in tried)]
        return release.easier(cs, cur) if cs and _mark_ready(tb, cs) else None
    best = better(cands)
    if best is None and search and time.time() - j.get("searched_again", 0) > SEARCH_EVERY:
        j["searched_again"] = time.time()
        film = film_info(j["tmdb"], j.get("title", ""), j.get("year"))
        with _WORKERS:
            if _stopped(j):
                raise InterruptedError
            found, _ = find_candidates(s, film, log=lambda m: None, max_gb=j.get("max_gb"), compact=bool(j.get("compact")),
                                       cap_gb=_cap(j), by_hand=j.get("origin") != "autopilot")
        best = better([c for c in found if c["score"] != float("-inf") and
                       (j.get("big_ok") or release.always(c) or (c.get("size") or 0) <= release.ASK_GB * 1e9)])
    if best is None or _stopped(j):
        return False
    try:
        tb.delete_queued(queued["id"])
    except Exception as e:                            # it may have started this minute: leave it alone
        LOG.info("switch %s: TorBox kept the queued copy: %s", j.get("id"), e)
        return False
    _seed_update(j, freed_at=time.time(), freed_why="never started: a copy that's just as good was ready sooner")
    j.setdefault("switched", []).append({k: cur.get(k) for k in ("hash", "title")})
    j["candidates"] = [best] + [c for c in cands if c is not best]
    for k in ("chosen", "seed_key"):
        j.pop(k, None)
    _upd(j, status="adding", torbox_id=None, torbox_hash=None, torbox_queued=None, torbox_state=None, progress=0.0,
         msg=("TorBox already has a copy that's just as good: " if best.get("cached") else
              "taking a copy that's just as good and easier to get: ") + str(best.get("title")))
    with _TURN:
        _SPACE.pop(j["id"], None)
        _SPACE[j["id"]] = _need(j)
    return True


def _chosen(c: dict) -> dict:
    keep = ("title", "size", "seeders", "source", "res", "group", "cached", "why", "hash", "private", "tracker")
    return {**{k: c.get(k) for k in keep}, "format": release.fmt(c)}      # source = where it was found, format = release type


def _next_home(j: dict, s) -> dict | None:
    """The release to take next, when it's one that has to come straight to the PC (home.py)."""
    ok = _still_good(j)[0] if j["status"] == "adding" else []
    return ok[0] if ok and home.wanted(ok[0], s) else None


def _bring_home(j: dict, s, tb) -> None:
    """A film waiting in TorBox's own queue with a release its tracker doesn't want there: take it out of that queue, so
    it comes to the PC instead. One that TorBox already started is left alone."""
    if j.get("torbox_id") or not home.owns(j.get("chosen") or {}, s) or not any(home.owns(c, s) for c in j.get("candidates") or []):
        return
    h = j.get("torbox_hash") or j["chosen"].get("hash")
    try:
        t, queued = tb.find(h) if h else (None, False)
        if t and not queued:
            return                                     # it started a moment ago
        qid = t["id"] if t else j.get("torbox_queued")
        if not qid:
            return
        tb.delete_queued(qid)
    except Exception as e:
        LOG.info("%s: TorBox kept the queued copy: %s", j.get("id"), e)
        return
    _seed_update(j, freed_at=time.time(), freed_why="never started: it downloads on the PC instead")
    for k in ("chosen", "seed_key"):
        j.pop(k, None)
    _upd(j, status="adding", torbox_hash=None, torbox_queued=None, torbox_state=None, progress=0.0,
         msg="taken out of TorBox's queue: this one downloads straight to your PC")


def _start_home(j: dict, s, c: dict) -> None:
    """Hand a release to qBittorrent on this PC. It starts when it's this film's turn (_copy_home)."""
    _upd(j, msg=f"getting it straight from {c.get('tracker') or 'the tracker'}: {c['title']}")
    q = home.client(s)                         # not running: _run tries again in a few minutes
    try:
        blob = request("GET", c["torrent_url"], raw=True, timeout=60)
        t = home.parse_torrent(blob)
    except (ValueError, HTTPError) as e:       # refused, or not a torrent (a login page, say): the next release
        if isinstance(e, HTTPError) and (not 400 <= (e.code or 0) < 500 or e.code in (408, 429)):
            raise
        j.setdefault("stalled_titles", []).append(c.get("title"))
        _upd(j, msg=f"{c['title']}: {e}; trying the next release")
        return
    q.add(blob, home.seed_folder(Path(s.movies_dir), s))
    _upd(j, status="downloading", home_hash=t["hash"], files=t["files"], chosen={**_chosen(c), "hash": t["hash"]}, torbox_id=None,
         torbox_hash=None, torbox_queued=None, torbox_state=None, progress=0.0, msg="ready to download to your PC")
    _track_seed(j, c, {"torrent_id": home_id, "hash": t["hash"]}, s)


def _copy_home(j: dict, s) -> None:
    """Download with qBittorrent, in the same lanes and under the same pauses as every other copy to the PC, then give
    the film its place in the Plex folder. qBittorrent keeps seeding it (home.tend)."""
    pc.start()
    q, h = home.client(s), j["home_hash"]
    t = q.one(h)
    if not t:
        raise RuntimeError("its torrent isn't in qBittorrent any more; press retry")
    total = sum(f.get("size") or 0 for f in j["files"]) or 1
    if not home.complete(t):
        if _held(j) and not home.stopped(t):
            q.stop(h)
        _claim_room(j, s, float(t.get("amount_left") or total))
    _enter_lane(j["id"])
    best, since, told = -1.0, time.time(), None
    busy_cm, last_done = None, None
    hl = h.lower()
    try:
        while not home.complete(t):
            if _stopped(j):
                q.stop(h)
                home._S.get("downloading_hashes", set()).discard(hl)
                if float(t.get("progress") or 0) < home.EARLY and j["id"] in _STOP:
                    q.delete(h, files=True)            # its own partial file; too little of it to owe anything
                raise InterruptedError
            go = not _held(j) and _my_lane(j)
            p = float(t.get("progress") or 0)
            done_b = int(t["completed"]) if t.get("completed") is not None else int(p * total)
            if go:
                home._S.setdefault("downloading_hashes", set()).add(hl)
                if busy_cm is None:
                    busy_cm = pc.copying("home")
                    busy_cm.__enter__()
                    last_done = done_b
                elif last_done is not None and not home.checking(t) and done_b > last_done:
                    delta = done_b - last_done
                    if delta < 250_000_000:            # guard against hash-check jumps poisoning line_peak
                        pc.copied(delta, source="home")
                    last_done = done_b
                elif home.checking(t):
                    last_done = done_b
                if home.stopped(t):
                    q.start(h)
                    since = time.time()
            else:
                home._S.get("downloading_hashes", set()).discard(hl)
                if busy_cm is not None:
                    busy_cm.__exit__(None, None, None)
                    busy_cm, last_done = None, None
                since = time.time()
                if not home.stopped(t):
                    q.stop(h)
            if p >= best + 0.005:
                best, since = p, time.time()
                _clear_cooldown(j["id"])
            ahead = "" if go or _held(j) else _rush_ahead(j)
            why = ("downloading to your PC" if go else hold.MSG if hold.on() else
                   "on hold while a film plays in Plex" if _held(j) else
                   f"waiting while {ahead} (rushed) downloads first" if ahead else "waiting its turn to download to your PC")
            if go and time.time() - since > SLOW_FOR:
                _step_aside(j)
                why = "hardly anyone is sharing it right now; it keeps trying"
            if go and p < home.EARLY and time.time() - since > s.stall_hours * 3600 and not (j.get("pick") or j.get("reopened")):
                q.delete(h, files=True)
                j.setdefault("stalled_titles", []).append((j.get("chosen") or {}).get("title"))
                for k in ("home_hash", "files", "chosen", "seed_key"):
                    j.pop(k, None)
                _upd(j, status="adding", progress=0.0, msg="nobody shares it; trying the next-best release")
                return
            _upd(j, progress=round(0.98 * p, 3), bytes=done_b, total_bytes=total, speed=t.get("dlspeed"), eta=t.get("eta"),
                 **({"msg": why} if why != told else {}))
            told = why
            with _TURN:
                if j["id"] in _SPACE:
                    _SPACE[j["id"]] = float(t.get("amount_left") or 0)
            if go:
                SHUTDOWN.wait(2)
            else:
                # Stopped waiting for a lane: avoid hammering qBittorrent every 2s from dozens of idle threads
                # (a shutdown is caught by _stopped at the top: leaving the loop here would count the film as finished)
                _LANE_EV.wait(timeout=8)
            t = q.one(h) or t
        if busy_cm is not None and last_done is not None:
            final_b = int(t["completed"]) if t.get("completed") is not None else total
            if final_b > last_done and (final_b - last_done) < 250_000_000:
                pc.copied(final_b - last_done, source="home")
    finally:
        home._S.get("downloading_hashes", set()).discard(hl)
        if busy_cm is not None:
            busy_cm.__exit__(None, None, None)
        _leave_lane(j["id"])
    if not home.complete(t):                           # its size proves nothing: the full size is set aside at the start
        raise RuntimeError("the download isn't finished, so it wasn't put in Plex")
    q.start(h)                                         # seed straight away
    _seed_update(j, finished_at=time.time())
    files = release.pick_files(j["files"], s.download_subtitles)
    if not files:
        raise RuntimeError("the torrent has no video file")
    at = dict(zip([f["name"] for f in j["files"]], home.paths(q, h)))
    folder = _replaces(j, s, files[0])
    for i, f in enumerate(files):
        home.link(at[f["name"]], _file_dest(j, s, files, i))
    _saved(j, s, files, folder)


def reopen_unfinished(q=None, s=None) -> list[str]:
    """Films marked done whose file in Plex is still a part-finished download go back in the line and carry on from what
    they have. (Until 2026-12-28 a restart marked films that were waiting their turn as saved.) Nothing is deleted: the
    file in Plex is the same file qBittorrent downloads into, so it fills in where it is."""
    s = s or load()
    if q is None:
        if not home.on(s):
            return []
        q = home.client(s)
    unfinished = {str(t.get("hash")).lower(): t for t in q.mine()
                  if not (home.complete(t) or home.checking(t) or home.broken_state(t))}
    with _LOCK:
        _load()
        js = list(_JOBS.values())
    out = []
    for j in js:
        t = unfinished.get(str(j.get("home_hash") or "").lower())
        if not t or j.get("status") != "done" or j["id"] in _ACTIVE_RUN:
            continue
        if any(x["id"] != j["id"] and x.get("tmdb") == j.get("tmdb") and x.get("status") in ACTIVE | {"asking", "paused"} for x in js):
            continue                                   # another job is already seeing to this film
        try:
            if not _is_unfinished_copy(j, q, t):
                continue
        except (OSError, KeyError, TypeError, ValueError) as e:
            LOG.warning("couldn't check whether %s is finished: %s", j.get("title"), e)
            continue
        with _LOCK:
            if j.get("status") != "done":              # you pressed something meanwhile
                continue
            for k in ("folder", "video", "main_ext", "media"):
                j.pop(k, None)                         # self-heal takes "video" to mean the whole film is on the PC
            _upd(j, status="downloading", reopened=True, progress=round(0.98 * float(t.get("progress") or 0), 3),
                 msg="this download never finished: carrying on with it")
        if j.get("seed_key"):
            try:
                store.update_torrent(_db(), j["seed_key"], finished_at=None)
            except sqlite3.Error as e:
                LOG.warning("couldn't update the torrent record for %s: %s", j.get("id"), e)
        start(j["id"])
        out.append(str(j.get("title") or j["id"]))
    if out:
        LOG.info("not finished after all, carrying on with: %s", "; ".join(out))
    return out


def _is_unfinished_copy(j: dict, q, t: dict) -> bool:
    """The film's own file in Plex is one this torrent hasn't finished. A torrent that only lacks extras (nfo, samples)
    or that seeds some other copy says nothing about the film."""
    video = Path(j["folder"]) / j["video"]
    h = t["hash"]
    fs = sorted(q.files(h), key=lambda f: f.get("index", 0))
    return video.is_file() and any(
        float(f.get("progress", t.get("progress")) or 0) < 1 and p.is_file() and os.path.samefile(p, video)
        for f, p in zip(fs, home.paths(q, h)))


def _torbox(j: dict, s, tb) -> None:
    """Add the film to TorBox and wait for it there. A stalled or lost torrent goes round again with the next
    release (a loop, not recursion, so a long run of swaps can't exhaust the stack)."""
    while True:
        # 2. add to TorBox (falls back to the next release if one is refused) ---------------
        if j["status"] == "adding":
            last = None
            for c in j.get("candidates", []):
                _wait_for_resume(j)
                if _stopped(j):
                    raise InterruptedError
                if (c.get("hash") or "").lower() in _stalled_hashes(j) or c.get("title") in j.get("stalled_titles", []):
                    continue
                if home.wanted(c, s):      # its tracker forbids TorBox: this one comes straight to the PC
                    j["candidates"] = [c] + [x for x in j["candidates"] if x is not c]
                    return
                if home.owns(c, s) and not c.get("cached"):
                    continue
                try:
                    _upd(j, msg=f"adding to TorBox: {c['title']}  [{', '.join(c.get('why', [])[:4])}]")
                    r = _add_to_torbox(tb, c) or {}
                    if j["id"] in _STOP:   # cancelled while TorBox was accepting it: take it back off TorBox
                        try:
                            if r.get("torrent_id"):
                                tb.delete(r["torrent_id"])
                            elif r.get("queued_id"):
                                tb.delete_queued(r["queued_id"])
                        except Exception as e:
                            LOG.warning("cancel %s: couldn't take it back off TorBox: %s", j.get("id"), e)
                        raise InterruptedError
                    chosen = _chosen(c)
                    if home.owns(c, s):
                        chosen["private"] = False              # taken from TorBox's own copy: nothing is owed
                        c = {**c, "private": False}
                    _track_seed(j, c, r, s)
                    _upd(j, status="torbox", torbox_id=r.get("torrent_id"), torbox_hash=r.get("hash") or c.get("hash"),
                         torbox_queued=r.get("queued_id"), chosen=chosen,
                         msg=("instant: TorBox already has it" if c.get("cached") else "TorBox is downloading"))
                    break
                except InterruptedError:
                    raise
                except Exception as e:
                    last = e
                    _upd(j, msg=f"TorBox refused it ({e}); trying the next release")
            else:
                raise RuntimeError(f"TorBox refused every release: {last}")
        # 3. wait for TorBox --------------------------------------------------------------------
        again = False
        if j["status"] == "torbox":
            t0 = time.time()
            looked = 0.0
            while True:
                if _stopped(j):
                    raise InterruptedError
                try:   # a rejected TorBox key must say so, then pick up a new key from .env without a restart
                    tb.mylist()
                except HTTPError as e:
                    if e.code in (401, 403):
                        _upd(j, msg="TorBox rejected the API key. Put a fresh key in .env (TORBOX_API_KEY); it resumes on its own")
                        SHUTDOWN.wait(60)
                        if _stopped(j):
                            raise InterruptedError
                        try:
                            for line in (PATHS.root / ".env").read_text(encoding="utf-8").splitlines():
                                if line.strip().startswith("TORBOX_API_KEY="):
                                    os.environ["TORBOX_API_KEY"] = line.split("=", 1)[1].strip().strip('"')
                        except OSError:
                            pass
                        tb = TorBox(load().torbox_key)
                        continue
                if not j.get("torbox_id"):
                    # TorBox queues a torrent when every download slot on the plan is busy; it has no torrent id until it starts
                    h_ = j.get("torbox_hash") or (j.get("chosen") or {}).get("hash")
                    try:
                        t, q = tb.find(h_, (j.get("chosen") or {}).get("title"))
                        if not t and not h_:   # old jobs and private torrents with no known hash: match the film's title
                            t, q = tb.find(None, j.get("title"))
                    except HTTPError:
                        SHUTDOWN.wait(30)
                        continue
                    if t and not q:
                        _upd(j, torbox_id=t["id"], msg="TorBox started it")
                        _seed_update(j, torbox_id=t["id"])
                    else:
                        if j.get("torbox_state") != "queued":
                            _upd(j, torbox_state="queued", msg="waiting in TorBox's queue for a free download slot")
                        try:
                            freed = free_slots(tb)
                            if freed:
                                _upd(j, msg="freed a TorBox slot held by: " + ", ".join(x[:60] for x in freed))
                        except Exception as e:
                            LOG.warning("free_slots failed for %s: %s", j.get("id"), e)
                        if not t and time.time() - t0 > 300:     # in neither list: TorBox dropped it, so add it again
                            _upd(j, status="adding", torbox_state=None, torbox_queued=None, msg="TorBox lost it; adding it again")
                            again = True
                            break
                        if t and q and time.time() - looked > LOOK_EVERY and not hold.on():   # paused: keep its place in line
                            first, looked = not looked, time.time()
                            try:
                                again = _switch(j, s, tb, t, search=not first)
                            except InterruptedError:
                                raise
                            except Exception as e:
                                LOG.warning("couldn't look for a ready copy of %s: %s", j.get("id"), e)
                            if again:
                                break
                        if time.time() - t0 > YIELD_AFTER and _WAIT and not j.get("rush"):
                            _upd(j, msg="still waiting for a TorBox slot; letting the next film go first")
                            _end_turn(j)
                            _take_turn(j, back=True)
                            t0 = time.time()
                            continue
                        full = slots_why()
                        if full:      # nudging would only be refused again: say what really holds the slots
                            if j.get("msg") != "waiting in TorBox's queue: " + full:
                                _upd(j, msg="waiting in TorBox's queue: " + full)
                        elif q and t and t.get("id"):
                            try:   # nudge it: TorBox starts it if a slot is free, and refuses harmlessly if not
                                tb.start_queued(t["id"])
                            except Exception as e:
                                LOG.info("start_queued %s refused: %s", t.get("id"), e)
                        SHUTDOWN.wait(30)
                        continue
                try:
                    t = tb.info(j["torbox_id"])
                except HTTPError as e:
                    if e.code and 400 <= e.code < 500 and e.code not in (408, 429):
                        raise
                    SHUTDOWN.wait(30)            # network blip or TorBox hiccup: try again, don't fail the film
                    continue
                if TorBox.ready(t):
                    j["files"] = t["files"]
                    _seed_update(j, finished_at=time.time())    # a private tracker's seeding window starts now
                    break
                p = float(t.get("progress") or 0)
                # TorBox finished the torrent but never put its files in storage (download_finished, no files,
                # shown as "stalled (no seeds)"): reannouncing is refused and waiting brings nothing, so it gets
                # LOST_FILES_MIN and is then swapped like a stall instead of holding a runner for stall_hours.
                lost = bool(t.get("download_finished")) and not t.get("files")
                extra = {"msg": LOST_FILES_MSG} if lost and j.get("msg") != LOST_FILES_MSG else {}
                _upd(j, progress=round(p * 0.5, 3), torbox_state=t.get("download_state"), eta=t.get("eta"),
                     speed=t.get("download_speed"), **extra)
                # stall guard: if it gains under 2% in stall_hours (20 min when stuck at <1% with 0 B/s — even with
                # ghost seeders — or 1 h below 90%), stop it on TorBox (frees the slot without deleting anything) and
                # swap to the next-best release. Persisted on the job so restarts never reset the stall clock.
                now_t = time.time()
                dead = p < 0.01 and not t.get("download_speed")
                limit = min(s.stall_hours, (20 / 60) if dead else 1) if p < 0.9 else s.stall_hours
                if lost:
                    limit = min(limit, LOST_FILES_MIN / 60)
                best_p = j.get("_best_p")
                if best_p is None:
                    j["_best_p"] = p
                    since = float(j.get("stall_since") or now_t)
                    j["_best_t"] = j["stall_since"] = since
                elif p >= float(best_p) + 0.02:
                    j["_best_p"], j["_best_t"], j["_nudged"] = p, now_t, False
                    j["stall_since"] = since = now_t
                else:
                    since = float(j.get("stall_since") or j.get("_best_t") or now_t)
                    j["_best_t"] = j["stall_since"] = since
                if not lost and not j.get("_nudged") and now_t - since > 10 * 60:
                    j["_nudged"] = True                    # stuck: look for seeds again and start it back up first
                    for op in ("reannounce", "resume"):
                        try:
                            tb.control(j["torbox_id"], op)
                        except Exception as e:
                            LOG.warning("%s %s on TorBox failed: %s", op, j.get("torbox_id"), e)
                elif now_t - since > limit * 3600:
                    h_ = (t.get("hash") or j.get("torbox_hash") or "").lower()
                    try:
                        tb.control(j["torbox_id"], "stop_seeding")
                    except Exception as e:
                        _upd(j, msg=f"couldn't stop the stalled torrent on TorBox: {e}")
                    j.setdefault("stalled_ids", []).append(j["torbox_id"])
                    if h_:                       # an empty hash would rule out every private release with no hash
                        j.setdefault("stalled", []).append(h_)
                    j.setdefault("stalled_titles", []).append((j.get("chosen") or {}).get("title"))
                    for k in ("_best_p", "_best_t", "_nudged", "stall_since"):
                        j.pop(k, None)
                    bad = _stalled_hashes(j)
                    left = [c for c in j.get("candidates", []) if (c.get("hash") or "").lower() not in bad
                            and c.get("title") not in j["stalled_titles"]]
                    if not left:
                        raise RuntimeError("every release stalled on TorBox (no seeds); stopped there, nothing deleted")
                    _upd(j, status="adding", torbox_id=None, torbox_hash=None, torbox_state=None, progress=0.0,
                         msg=("TorBox finished it but never made the files available; trying the next-best release"
                              if lost else f"stalled for {limit * 60:.0f} min with no progress; stopped it on TorBox "
                                           "and trying the next-best release"))
                    again = True
                    break
                if time.time() - t0 > s.wait_hours * 3600:
                    raise RuntimeError(f"TorBox hasn't finished after {s.wait_hours:g} h ({t.get('download_state')})")
                SHUTDOWN.wait(15 if p < 0.98 else 5)
            if again:
                continue
            _upd(j, status="downloading", msg="TorBox finished; downloading to your Plex folder")
        return
        # 4. download into <movies>/<Title (Year)>/ ---------------------------------------


def _dest(j: dict, s, f: dict) -> Path:
    """Where the film's video goes. An upgrade lands beside the copy it replaces until it's complete."""
    return Path(s.movies_dir) / folder_name(j["title"], j.get("year")) / (
        _name(j, f) + (".upgrade" if j.get("upgrade") else "") + os.path.splitext(f["name"])[1].lower())


def _name(j: dict, f: dict) -> str:
    """The file keeps its release name, so you can see which copy you got."""
    return release_name((j.get("chosen") or {}).get("title") or "", f.get("short_name") or f["name"], f["name"].split("/")[0])


def _to_write(j: dict, s) -> float:
    rem, _part, _known = storage.job_remaining_bytes(j, s)
    return float(rem)


def _runtime_minutes(tmdb_id) -> float | None:
    """The film's runtime from the catalog, else TMDB. None when unknown."""
    if not tmdb_id:
        return None
    try:
        rt = (_catalog().get(f"m{tmdb_id}") or {}).get("runtime")
        if rt and float(rt) > 0:
            return float(rt)
    except Exception:
        pass
    try:
        from ..tmdb import TMDB
        rt = (TMDB().get(f"/movie/{tmdb_id}") or {}).get("runtime")
        return float(rt) if rt else None
    except Exception:
        return None


def _inspect(j: dict, video: Path) -> dict | None:
    """Look inside the copied file with ffprobe (when installed): embedded English subtitles, Dolby Vision profile,
    real duration. A Profile 5 file is flagged in the job log and on the Plex page."""
    from . import probe
    info = probe.inspect(video)
    if not info:
        return None
    media = {k: info.get(k) for k in ("duration_s", "duration_min", "english_subs", "sub_langs", "dv_profile", "hdr", "video_codec",
                                      "height", "dv_warning", "audio_langs")}
    media["file"] = video.name.replace(".upgrade", "")
    if info.get("dv_warning"):
        _upd(j, media=media, media_warn=info["dv_warning"], msg="warning: " + info["dv_warning"])
    else:
        _upd(j, media=media)
    kind, why = probe.dubbed(media.get("audio_langs"), _film_facts(j.get("tmdb")))
    if kind:
        _upd(j, sound_warn=why, msg="warning: " + why)
    else:
        j.pop("sound_warn", None)
    return media


def _film_facts(tmdb_id) -> dict | None:
    """The catalogue's original language and countries, for probe.dubbed. None when the film isn't in it."""
    try:
        return _catalog().get(f"m{tmdb_id}")
    except Exception:
        return None


def _runtime_guard(j: dict, new: Path) -> None:
    """An upgrade replaces your copy only if the new file really is the film: its length must be within 20% of the
    film's runtime (a sample, an extra or a different cut fails). Skipped when either length is unknown."""
    from . import probe
    media = j.get("media") if (j.get("media") or {}).get("file") == new.name.replace(".upgrade", "") else None
    info = media or probe.inspect(new)
    ok, why = probe.runtime_ok(info, _runtime_minutes(j.get("tmdb")))
    if not ok:
        raise RuntimeError(f"{why}; the old copy was kept and the new file left as {new.name}")
    kind, why = probe.dubbed((info or {}).get("audio_langs"), _film_facts(j.get("tmdb")))
    if kind:
        raise RuntimeError(f"{why}; the old copy was kept and the new file left as {new.name}")


def _swap_in(j: dict, new: Path, size: int | None) -> None:
    """The better copy is complete: put it in the old one's place."""
    if size and new.stat().st_size != size:
        raise RuntimeError("the better copy arrived incomplete; the old one was kept")
    _runtime_guard(j, new)
    final = new.with_name(new.name.replace(".upgrade", ""))
    for attempt in range(30):
        try:
            os.replace(new, final)
            break
        except PermissionError:             # being watched right now: try again for half an hour
            if attempt == 29:
                raise RuntimeError("the old copy is in use, so it wasn't replaced; press retry after watching")
            time.sleep(60)
    for old in final.parent.iterdir():      # the copy it replaces, which has another name
        if old != final and (old.stem == final.stem or old.name in j.get("replaces", [])) and old.suffix.lower() in release.VIDEO_EXT:
            old.unlink()
    _drop_elsewhere(j, final)


def _elsewhere(j: dict, s) -> list[str]:
    """This film's files outside its folder, as Plex lists them: a film can sit on another drive, or loose in a folder."""
    from . import audit
    if not j.get("tmdb"):
        return []
    here = os.path.normcase(str(Path(s.movies_dir) / folder_name(j["title"], j.get("year"))))
    try:
        items = audit.plex_items(Plex(s.plex_url, s.plex_token))
    except Exception as e:
        LOG.warning("couldn't ask Plex where %s is: %s", j.get("title"), e)
        return []
    return sorted({str(i["file"]) for i in items if i.get("tmdb") == j["tmdb"] and i.get("file")
                   and os.path.normcase(os.path.dirname(str(i["file"]))) != here})


def _drop_elsewhere(j: dict, final: Path) -> None:
    """Remove the old copies kept in other places, only once the new file has been read and is as long as the film."""
    from . import probe
    media = j.get("media") if (j.get("media") or {}).get("file") == final.name else None
    ok, why = probe.runtime_ok(media, _runtime_minutes(j.get("tmdb"))) if j.get("replaces_at") else (False, "")
    if not ok or why == "length not checked":
        return
    for p in map(Path, j["replaces_at"]):
        if p.suffix.lower() not in release.VIDEO_EXT or not p.is_file() or os.path.samefile(p, final):
            continue
        if p.stat().st_size >= final.stat().st_size:       # a bigger copy may well be the better one: yours to decide
            _upd(j, msg=f"kept the other copy at {p.parent}: it's bigger than the new one")
            continue
        try:
            p.unlink()
        except OSError as e:
            _upd(j, msg=f"couldn't remove the old copy at {p.parent}: {e}")


def _right_film(j: dict, plex, sec: str, video: Path, s, looks: int = 24) -> None:
    """Plex recognises a film by its name and year. Make sure it's the one you asked for, and correct it if it isn't."""
    want = f"tmdb://{j['tmdb']}"
    path = plex_path(str(video.parent), s.movies_dir, s.plex_path_as_seen_by_plex) + ("/" + video.name)
    for _ in range(looks):
        m = plex.by_file(sec, path)
        if m and m["ids"]:
            if want not in m["ids"]:
                name = plex.fix_match(m["key"], j["tmdb"])
                _upd(j, plex_match=bool(name),
                     msg=f"Plex took it for {m['title']} ({m['year']}): " + (f"corrected to {name}" if name else "couldn't correct it"))
            else:
                _upd(j, plex_match=True)
            return
        time.sleep(5)
    _upd(j, plex_match=False, msg="Plex hasn't listed the file yet; it shows up when Plex finishes scanning the folder")


def _wait_for_resume(j: dict) -> None:
    """Hold this film while "Pause all downloads" is on."""
    told = False
    while hold.on():
        if _stopped(j):
            raise InterruptedError
        if not told:
            told = True
            _upd(j, msg=hold.MSG)
        SHUTDOWN.wait(1)


def _held(j: dict | None = None) -> bool:
    """Nothing may copy to the PC right now: you paused everything, or a film is playing in Plex (rushed films bypass Plex hold)."""
    return hold.on() or (not (j and j.get("rush")) and bool(watching.holding()))


def _wait_for_film(j: dict) -> None:
    """Hold this copy while a film is active in Plex, and for 5 minutes after it stops. Rushed films bypass this hold."""
    if j.get("rush"):
        return
    told = ""
    while t := watching.holding():
        if _stopped(j):
            raise InterruptedError
        if t != told:
            told = t
            _upd(j, msg=f"on hold while {t} plays in Plex: carries on {watching.IDLE // 60} minutes after it stops")
        SHUTDOWN.wait(2)


def _my_lane(j: dict) -> bool:
    if j.get("rush"):
        return True
    if _rush_ahead(j):                 # a rushed film gets the whole line; this one stops where it is and waits
        return False
    n = _side_by_side()
    with _LOCK:
        if j["id"] in _LANES[:n]:
            return True
        # TorBox copies go ahead in the shared lanes (to free its slots), and with a dozen of them waiting no private
        # download ever got a turn: 39 sat stopped while TorBox alone gave 16 MB/s, however many lanes were open.
        # So the first few private ones always run too; only one while the PC is struggling (n down to 1).
        if j.get("home_hash"):
            homes = [i for i in _LANES if (_JOBS.get(i) or {}).get("home_hash")]
            return j["id"] in homes[:HOME_LANES if n > 1 else 1]
        return False


def _side_by_side() -> int:
    """Simultaneous TorBox copy lanes: bounded by pc.lanes(), settings.max_local_copies (so 10 autopilot slots
    never open 10 competing CDN copies at once), and stepped down by 1 when a big (>=30 GB) film is copying."""
    def gb(i):
        j = _JOBS.get(i) or {}
        return (j.get("total_bytes") or (j.get("chosen") or {}).get("size") or 0) / 1e9
    top, most = pc.top(), pc.lanes()
    cap = min(top, max(1, int(getattr(load(), "max_local_copies", 3) or 3)))
    with _LOCK:
        tb_lanes = [i for i in _LANES if not (_JOBS.get(i) or {}).get("home_hash")][:cap]
        eff = cap - 1 if cap > 1 and any(gb(i) >= BIG_GB for i in tb_lanes) else cap
        return min(most, eff)


def _cooling_down(job_id: str, now: float | None = None) -> bool:
    until = _COOLDOWN.get(job_id, 0.0)
    return until > (now if now is not None else time.time())


def _clear_cooldown(job_id: str) -> None:
    _COOLDOWN.pop(job_id, None)
    _COOLDOWN_N.pop(job_id, None)


def _lane_key(job_id: str, order: dict[str, int], now: float | None = None) -> tuple:
    """Priority inside _LANES:
      1. Rushed films first.
      2. TorBox CDN copies ahead of private qBittorrent downloads (even after a transient connection drop:
         private downloads have their own dedicated HOME_LANES and never get starved).
      3. Non-cooling-down jobs ahead of jobs in bounded transient cooldown.
      4. Highest progress first so nearly-finished films (e.g. 96-99.9%) finish immediately and release disk/slots."""
    j = _JOBS.get(job_id) or {}
    return (not j.get("rush"), bool(j.get("home_hash")), int(_cooling_down(job_id, now)),
            -round(float(j.get("progress") or 0), 3), order.get(job_id, 0))


def _refresh_lanes() -> None:
    """Re-sort _LANES (e.g. as transient cooldowns expire) and wake waiters."""
    now = time.time()
    with _LOCK:
        for jid in list(_COOLDOWN):
            if _COOLDOWN[jid] <= now:
                _COOLDOWN.pop(jid, None)
        if _LANES:
            order = {jid: idx for idx, jid in enumerate(_LANES)}
            _LANES.sort(key=lambda jid: _lane_key(jid, order, now))
    _LANE_EV.set()
    _LANE_EV.clear()


def _enter_lane(job_id: str) -> None:
    now = time.time()
    with _LOCK:
        if job_id not in _LANES:
            _LANES.append(job_id)
        order = {jid: idx for idx, jid in enumerate(_LANES)}
        _LANES.sort(key=lambda jid: _lane_key(jid, order, now))


def _leave_lane(job_id: str) -> None:
    with _LOCK:
        if job_id in _LANES:
            _LANES.remove(job_id)
        _clear_cooldown(job_id)
    _LANE_EV.set()
    _LANE_EV.clear()


def _step_aside(j: dict) -> None:
    """A stuck or transiently disconnected copy yields with a bounded in-memory cooldown (30s..300s) instead of a
    permanent persisted counter, so another film goes immediately and this one resumes cleanly once cooled down."""
    jid = j["id"]
    with _LOCK:
        if jid in _LANES and len(_LANES) > 1:
            n = _COOLDOWN_N.get(jid, 0) + 1
            _COOLDOWN_N[jid] = n
            _COOLDOWN[jid] = time.time() + min(COOLDOWN_MAX_S, COOLDOWN_BASE_S * (2 ** min(n - 1, 4)))
            _LANES.remove(jid)
            _LANES.append(jid)
    _LANE_EV.set()
    _LANE_EV.clear()


def _wait_lane(j: dict) -> None:
    told = None
    while not _my_lane(j):
        if _stopped(j):
            raise InterruptedError
        if j["id"] in _COOLDOWN and not _cooling_down(j["id"]):
            _refresh_lanes()
            if _my_lane(j):
                return
        ahead = _rush_ahead(j)
        msg = (f"waiting while {ahead} (rushed) downloads first" if ahead else
               "waiting its turn to copy to your PC" + (f" (going easier while {pc._S['why']})" if pc._S["why"] else ""))
        if msg != told:
            told = msg
            _upd(j, msg=msg)
        SHUTDOWN.wait(1)


def _copy(j: dict, s, tb) -> None:
    pc.start()
    _enter_lane(j["id"])
    try:
        _copy_files(j, s, tb)
    finally:
        _leave_lane(j["id"])


def _copy_files(j: dict, s, tb) -> None:
    if True:
        files = release.pick_files(j.get("files") or tb.info(j["torbox_id"]).get("files") or [], s.download_subtitles)
        if not files:
            raise RuntimeError("the torrent has no video file")
        folder = _replaces(j, s, files[0])
        total = sum(f.get("size") or 0 for f in files) or 1
        done_before = 0
        for i, f in enumerate(files):
            dest = _file_dest(j, s, files, i)
            if dest.exists() and dest.stat().st_size == (f.get("size") or -1):
                done_before += f.get("size") or 0
                continue
            if dest.exists() and not j.get("upgrade"):     # a finished copy only gets its name once it's whole: this is a film
                if i:                                      # (or subtitles) you already have, never written over
                    continue
                raise RuntimeError(f"another copy with this name is already in {folder.name}; it was kept and nothing was copied")
            base = done_before
            last_save = [0.0]
            mark = [time.time(), 0, 0]                # since when, bytes then, bytes now
            prog_lock = threading.Lock()
            tries = 0

            def stuck(mark=mark):
                with prog_lock:
                    if time.time() - mark[0] < SLOW_FOR:
                        return False
                    if mark[2] - mark[1] < SLOW * 1e6 * SLOW_FOR:
                        return True
                    mark[0], mark[1] = time.time(), mark[2]
                    return False

            def prog(done, tot, base=base, mark=mark):
                save_now = False
                with prog_lock:
                    if not mark[1]:
                        mark[1] = done
                    elif done > mark[2]:
                        delta = done - mark[2]
                        if delta < 64_000_000:        # spike guard: never credit multi-GB resume jumps
                            pc.copied(delta, source="torbox")
                    mark[2] = done
                    if time.time() - last_save[0] > 2:
                        last_save[0] = time.time()
                        save_now = True
                if save_now:
                    if j["id"] in _SPACE:          # what's written is already off the drive's free space
                        _SPACE[j["id"]] = max(0, total - base - done)
                    _upd(j, progress=round(0.5 + 0.48 * (base + done) / total, 3), bytes=base + done, total_bytes=total)
            while True:
                _wait_for_resume(j)
                _wait_for_film(j)
                _wait_lane(j)
                if _held(j):                            # it started again while this one waited for its lane
                    continue
                _upd(j, msg="copying to your PC", total_bytes=total)
                with prog_lock:
                    mark[:] = [time.time(), 0, 0]
                tok = getattr(_TLS, "token", None)     # fetch asks from its own threads: carry this run's token
                active_tb = max(1, _side_by_side())
                qbit_on = int(pc._S.get("home_busy") or 0) > 0
                conns = pc.torbox_connections(active_tb, qbit_active=qbit_on)
                try:
                    with pc.copying("torbox"):
                        fetch(lambda f=f: tb.link(j["torbox_id"], f["id"]), dest, progress=prog,
                              should_stop=lambda: _stopped(j, tok) or _held(j) or not _my_lane(j) or stuck(),
                              connections=conns)
                    _clear_cooldown(j["id"])
                    break
                except InterruptedError:
                    if _stopped(j):
                        raise                      # you paused or stopped it; otherwise a film started or the PC is busy: wait, then carry on
                    if not _held(j) and stuck():
                        _step_aside(j)
                except HTTPError as e:             # the connection broke: let the next film go, then pick up where this one was
                    tries = 1 if mark[2] - mark[1] > 5e7 else tries + 1
                    if "ITEM_NOT_FOUND" in str(e) or tries > 5:
                        raise
                    _step_aside(j)
                    _upd(j, msg="the download broke off; picking it up again shortly")
                    for _ in range(RETRY_S):
                        if _stopped(j):
                            raise InterruptedError
                        time.sleep(1)
            done_before += f.get("size") or 0
        _saved(j, s, files, folder)


def _replaces(j: dict, s, f: dict) -> Path:
    """The film's folder. For an upgrade, first note which copies the new one will replace."""
    folder = _dest(j, s, f).parent
    if j.get("upgrade") and "replaces" not in j and folder.is_dir():
        j["replaces"] = [x.name for x in folder.iterdir() if x.suffix.lower() in release.VIDEO_EXT and ".upgrade" not in x.name]
    if j.get("upgrade") and "replaces_at" not in j:
        j["replaces_at"] = _elsewhere(j, s)
    return folder


def _file_dest(j: dict, s, files: list[dict], i: int) -> Path:
    """Where file ``i`` goes: the film itself first, then its subtitles, keeping their language hints
    ('Movie.2014.1080p-GROUP.en.srt')."""
    f = files[i]
    if i == 0:
        return _dest(j, s, f)
    stem, ext = os.path.splitext(os.path.basename(f.get("short_name") or f["name"]))
    lang = stem.rsplit(".", 1)[-1] if "." in stem and len(stem.rsplit(".", 1)[-1]) <= 12 else safe_name(stem)[:30]
    return _dest(j, s, files[0]).parent / f"{_name(j, files[0])}.{lang}{ext.lower()}"


def _saved(j: dict, s, files: list[dict], folder: Path) -> None:
    """The film is complete on the drive: look inside it, swap an upgrade in, and hand it to Plex."""
    with _TURN:
        _SPACE.pop(j["id"], None)
    try:
        _inspect(j, _dest(j, s, files[0]))
    except Exception as e:                         # an inspection problem never fails a film
        LOG.warning("ffprobe of %s failed: %s", j.get("id"), e)
    if j.get("upgrade"):
        _swap_in(j, _dest(j, s, files[0]), files[0].get("size"))
    main_ext = os.path.splitext(files[0]["name"])[1].lower()
    _upd(j, status="scanning", folder=str(folder), main_ext=main_ext, video=_name(j, files[0]) + main_ext, msg=f"saved to {folder}")


def _plex_up(j: dict, plex, tries: int = 240) -> None:
    """Wait for Plex to answer (it may be restarting): a film that's already copied shouldn't fail over that."""
    for n in range(tries):
        try:
            plex.sections()
            return
        except Exception:
            if n == 0:
                _upd(j, msg="copied to your PC; waiting for Plex to start")
            if _stopped(j):
                raise InterruptedError
            SHUTDOWN.wait(15)
    raise RuntimeError("the film is on your PC, but Plex isn't running; start Plex and press retry")


def _finish(j: dict, s, tb, plex) -> None:
    # the film is safely on the PC: stop seeding public torrents so a finished film stops holding one of TorBox's
    # active slots (they sat "uploading (no peers)" and blocked every new download). Private ones keep seeding.
    if j.get("torbox_id") and not (j.get("chosen") or {}).get("private"):
        try:
            tb.control(j["torbox_id"], "stop_seeding")
        except Exception as e:
            LOG.warning("finish %s: couldn't stop seeding %s on TorBox: %s", j.get("id"), j.get("torbox_id"), e)
    # 5. tell Plex -------------------------------------------------------------------------
    _plex_up(j, plex)
    if j["status"] == "scanning":
        sec = j.get("section") or (plex.section_for(s.movies_dir, s.plex_section) or {}).get("id")
        if sec:
            plex.scan(sec, plex_path(j["folder"], s.movies_dir, s.plex_path_as_seen_by_plex))
            _upd(j, msg="Plex is scanning the folder")
            try:
                if j.get("video"):
                    _right_film(j, plex, sec, Path(j["folder"]) / j["video"], s)
            except Exception as e:
                _upd(j, msg=f"couldn't check Plex's match: {e}")
        else:
            _upd(j, msg="couldn't tell which Plex library holds that folder; set PLEX_SECTION_ID")
        if s.english_subs:
            from . import subtitles
            try:
                video = Path(j["folder"]) / (j.get("video") or "")
                video = video if video.is_file() else subtitles.main_video(Path(j["folder"]))
                if video:
                    film = {"tmdb": j["tmdb"], "imdb": j.get("imdb"), "title": j["title"], "year": j.get("year"),
                            "embedded_english": (j.get("media") or {}).get("english_subs")}
                    note = subtitles.ensure_english(s, plex, sec, film, video, (j.get("chosen") or {}).get("title", ""),
                                                    log=lambda m: _upd(j, msg=m))
                    _upd(j, subtitles=note, msg=note)
                    if note.startswith("English subtitles added") and sec:
                        plex.scan(sec, plex_path(j["folder"], s.movies_dir, s.plex_path_as_seen_by_plex))
            except Exception as e:
                _upd(j, subtitles=f"subtitle step failed: {e}", msg=f"subtitle step failed: {e}")
        if s.torbox_delete_after and not (j.get("chosen") or {}).get("private"):
            try:
                tb.delete(j["torbox_id"])
            except Exception as e:
                LOG.warning("finish %s: couldn't delete %s from TorBox: %s", j.get("id"), j.get("torbox_id"), e)
        _upd(j, status="done", progress=1.0, msg="done: it's in Plex")
        try:                           # the library changed: autopilot must not count on a 30-minute-old copy
            from . import autopilot
            autopilot.invalidate_library()
        except Exception as e:
            LOG.warning("couldn't refresh autopilot's library view: %s", e)


# ------------------------------------------------------------------ private trackers: no hit-and-runs
# Public torrents stop seeding as soon as the film is on the PC (see _finish). A private tracker (TorrentLeech,
# seedpool) counts a torrent you stop early as a hit-and-run, so those keep seeding until the window in
# PRIVATE_SEED_HOURS has passed since TorBox finished it (240 h by default) or the ratio reaches PRIVATE_MIN_RATIO,
# then release_seeds() stops them by itself. Nothing is ever deleted from TorBox here.
home_id = "home"                                # a seeding record's TorBox id when qBittorrent on this PC has it instead
_SEED_T: dict = {"thread": None, "last": None}
SEED_EVERY = 30 * 60
GONE_AFTER = 4                                  # missing from this many checks in a row (2 hours): it's really gone
_MISSED: dict[str, int] = {}                    # torrent record -> checks in a row it was missing from TorBox's list


def _track_seed(j: dict, c: dict, r: dict, s) -> None:
    private = bool(c.get("private"))
    try:
        j["seed_key"] = store.track_torrent(
            _db(), job_id=j["id"], tmdb=j.get("tmdb"), torbox_id=r.get("torrent_id"), hash_=r.get("hash") or c.get("hash"),
            name=c.get("title") or "", tracker=str(c.get("tracker") or c.get("source") or ""), private=private,
            required_seed_hours=float(getattr(s, "private_seed_hours", 240.0)) if private else 0.0)
    except sqlite3.Error as e:
        LOG.warning("couldn't record the torrent for %s: %s", j.get("id"), e)


def _seed_update(j: dict, **kw) -> None:
    if not j.get("seed_key"):
        return
    try:
        if "finished_at" in kw:      # first finish only: a re-check after a restart mustn't restart the clock
            row = next((r for r in store.torrents(_db(), j["id"]) if r["key"] == j["seed_key"]), None)
            if row and row.get("finished_at"):
                kw.pop("finished_at")
        store.update_torrent(_db(), j["seed_key"], **kw)
    except sqlite3.Error as e:
        LOG.warning("couldn't update the torrent record for %s: %s", j.get("id"), e)


def seed_protected(row: dict, t: dict | None = None, now: float | None = None, min_ratio: float | None = None,
                   seen: float | None = None) -> bool:
    """Does this torrent still owe its private tracker on TorBox? Public ones never do; a private one does until its
    ratio reaches the minimum, or it has seeded for its window: ``seen`` seconds TorBox was actually seen seeding it.
    Without ``seen`` (only when qBittorrent on this PC takes over what's left) the window is counted from when TorBox
    finished it, since the obligation itself then carries on from the PC."""
    if not row or not row.get("private") or row.get("freed_at"):
        return False
    if min_ratio is None:
        min_ratio = float(getattr(load(), "private_min_ratio", 1.0))
    try:
        if float((t or {}).get("ratio") or 0) >= min_ratio:
            return False
    except (TypeError, ValueError):
        pass
    need = float(row.get("required_seed_hours") or 0) * 3600
    if seen is not None:
        return seen < need
    start = row.get("finished_at") or row.get("added_at") or 0
    return (now or time.time()) - float(start) < need


def _torbox_seen() -> dict:
    """record key -> seconds TorBox was seen seeding that torrent (active after finishing), at each seed-guard pass."""
    try:
        return dict(store.get_kv(_db(), "meta", "torbox_seen") or {})
    except sqlite3.Error:
        return {}


def _on_pc(row: dict, t: dict | None) -> bool:
    """The same torrent is seeding from this PC, checked (every piece, running, tracker answering): home.verified."""
    hs = {row.get("hash"), *((t or {}).get("hash"), *((t or {}).get("alternative_hashes") or []))}
    return any(home.verified(h) for h in hs if h)


def _protected(row: dict, t: dict | None, s, seen: dict, now: float | None = None) -> bool:
    """Must TorBox keep seeding this one? Until its ratio is met, it was seen seeding there for its window, or this
    PC is seeding the same torrent with the tracker confirming it (which then serves the whole window again)."""
    if not row or _on_pc(row, t):
        return False
    return seed_protected(row, t, now, float(getattr(s, "private_min_ratio", 1.0)), float(seen.get(row.get("key"), 0.0)))


def _owed_seeding(js: list[dict] | None = None) -> dict:
    """torbox id / hash -> the torrent's record, for every private torrent of ours (records filled in from older
    jobs that predate them, which count as owing until proven otherwise)."""
    out: dict = {}
    try:
        rows = store.torrents(_db())
    except sqlite3.Error:
        rows = []
    known = {r["job_id"] for r in rows}
    hours = float(getattr(load(), "private_seed_hours", 240.0))
    for j in js if js is not None else list(_JOBS.values()):
        ch = j.get("chosen") or {}
        if ch.get("private") and j.get("id") not in known and j.get("torbox_id"):
            rows.append({"private": 1, "added_at": j.get("created") or time.time(), "finished_at": None,
                         "required_seed_hours": hours, "torbox_id": str(j["torbox_id"]),
                         "hash": (j.get("torbox_hash") or ch.get("hash") or "").lower() or None, "freed_at": None})
    for r in rows:
        if not r.get("private"):
            continue
        if r.get("torbox_id"):
            out["id:" + str(r["torbox_id"])] = r
        if r.get("hash"):
            out["h:" + str(r["hash"]).lower()] = r
    return out


def _still_owed(t: dict, hashes: set[str], owed: dict, seen: dict | None = None) -> bool:
    row = owed.get("id:" + str(t.get("id"))) or next((owed["h:" + h] for h in hashes if "h:" + h in owed), None)
    return _protected(row, t, load(), _torbox_seen() if seen is None else seen)


def _backfill_seeds(s) -> None:
    """Private torrents added before records existed get one now, so release_seeds can free them on time."""
    try:
        rows = store.torrents(_db())
        for r in rows:
            # repair (2026-12-21): before the fix in release_seeds, a private torrent still waiting in TorBox's own
            # queue was recorded as gone, which dropped its protection. One that never finished, or finished after it
            # was "gone", was never gone.
            if r.get("private") and r.get("freed_why") == "no longer on TorBox" and (
                    not r.get("finished_at") or float(r["finished_at"]) > float(r.get("freed_at") or 0)):
                store.update_torrent(_db(), r["key"], freed_at=None, freed_why=None)
            # repair (2026-12-21): Pirate Bay copies found through Prowlarr were recorded as private
            if r.get("private") and sources.public_tracker(r.get("tracker")):
                store.update_torrent(_db(), r["key"], private=0, required_seed_hours=0)
        known = {r["job_id"] for r in rows}
        with _LOCK:
            js = [dict(j) for j in _JOBS.values()]
        for j in js:
            ch = j.get("chosen") or {}
            if ch.get("private") and j.get("torbox_id") and j["id"] not in known:
                key = store.track_torrent(_db(), job_id=j["id"], tmdb=j.get("tmdb"), torbox_id=j["torbox_id"],
                                          hash_=j.get("torbox_hash") or ch.get("hash"), name=ch.get("title") or "",
                                          tracker=str(ch.get("tracker") or ch.get("source") or ""), private=True,
                                          required_seed_hours=float(getattr(s, "private_seed_hours", 240.0)),
                                          added_at=j.get("created"))
                if j.get("status") not in ACTIVE:      # already finished: count the window from its last update
                    store.update_torrent(_db(), key, finished_at=j.get("updated") or j.get("created"))
    except sqlite3.Error as e:
        LOG.warning("couldn't fill in torrent records: %s", e)


def release_seeds(tb=None, now: float | None = None) -> list[str]:
    """Stop seeding each private torrent whose obligation is met (window passed or ratio reached) and whose film is
    already on the PC. Returns the names stopped. Only stop_seeding: nothing is deleted from TorBox."""
    s = load()
    _load()
    _backfill_seeds(s)
    now = now or time.time()
    try:
        rows = [r for r in store.torrents(_db()) if r.get("private") and not r.get("freed_at")]
    except sqlite3.Error:
        return []
    if not rows:
        return []
    tb = tb or TorBox(s.torbox_key)
    mine = tb.mylist()
    if not mine:                  # an empty answer is TorBox having a bad moment, not every torrent gone at once
        LOG.info("TorBox listed no torrents at all; leaving the seeding records as they are")
        return []
    by_id = {str(t.get("id")): t for t in mine}
    by_h = {str(h).lower(): t for t in mine for h in [t.get("hash"), *(t.get("alternative_hashes") or [])] if h}
    seen = _torbox_seen()
    last = seen.pop("_t", None)
    gap = min(max(0.0, now - float(last)), 2 * SEED_EVERY) if last else 0.0     # time while the app was off isn't counted
    for r in rows:
        t = by_id.get(str(r.get("torbox_id"))) or by_h.get(str(r.get("hash") or "").lower())
        if t and t.get("download_finished") and t.get("active") and gap:
            seen[r["key"]] = seen.get(r["key"], 0.0) + gap          # seen seeding on TorBox since the last pass
    try:
        store.set_kv(_db(), "meta", "torbox_seen", {**seen, "_t": now})
    except sqlite3.Error as e:
        LOG.warning("couldn't record TorBox seeding time: %s", e)
    out = []
    for r in rows:
        if r.get("torbox_id") == home_id:
            continue              # seeded from this PC: home.tend looks after it
        t = by_id.get(str(r.get("torbox_id"))) or by_h.get(str(r.get("hash") or "").lower())
        if not t:
            if not r.get("finished_at"):
                continue          # TorBox lists torrents waiting in its own queue elsewhere: it hasn't started yet
            _MISSED[r["key"]] = _MISSED.get(r["key"], 0) + 1
            if _MISSED[r["key"]] >= GONE_AFTER:       # one short answer must not end its protection for good
                store.update_torrent(_db(), r["key"], freed_at=now, freed_why="no longer on TorBox")
                _MISSED.pop(r["key"], None)
            continue
        _MISSED.pop(r["key"], None)
        if not t.get("download_finished"):
            continue
        if not r.get("finished_at"):
            store.update_torrent(_db(), r["key"], finished_at=now)
            r["finished_at"] = now
        job = _JOBS.get(r.get("job_id") or "")
        if job and job.get("status") in ACTIVE:
            continue                                   # still copying to the PC
        if _protected(r, t, s, seen, now):
            continue
        try:
            tb.control(t["id"], "stop_seeding")
        except Exception as e:
            LOG.warning("couldn't stop seeding %s on TorBox: %s", t.get("id"), e)
            continue
        ratio = float(t.get("ratio") or 0)
        if ratio >= float(getattr(s, "private_min_ratio", 1.0)):
            why = f"ratio {ratio:.2f}"
        elif _on_pc(r, t):              # not done: this PC carries the whole obligation from here
            why = f"seeding from this PC instead (tracker confirmed), at ratio {ratio:.2f} on TorBox"
        else:
            why = f"seen seeding {seen.get(r['key'], 0.0) / 3600:.0f} h on TorBox"
        store.update_torrent(_db(), r["key"], freed_at=now, freed_why=why)
        out.append(str(t.get("name") or r.get("name")))
    return out


def _seed_loop() -> None:
    while not SHUTDOWN.is_set():
        try:
            freed = release_seeds()
            _SEED_T["last"] = {"t": time.time(), "freed": freed}
            if freed:
                LOG.info("private torrents done seeding, stopped on TorBox: %s", ", ".join(freed))
        except Exception as e:
            _SEED_T["last"] = {"t": time.time(), "error": str(e)[:200]}
        if SHUTDOWN.wait(SEED_EVERY):
            break


def start_seed_guard() -> None:
    """Checks every 30 minutes which private torrents have done their duty."""
    with _LOCK:
        t = _SEED_T.get("thread")
        if t is not None and t.is_alive():
            return
        _SEED_T["thread"] = register_thread(threading.Thread(target=_seed_loop, name="seed-guard", daemon=True))
        _SEED_T["thread"].start()
