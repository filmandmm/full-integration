"""Add to Plex jobs: one per film, run in a background thread, saved to data/state/plex_jobs.json so they
survive a restart (a job that was waiting on TorBox or downloading picks up where it left off).

Steps and statuses shown in the app:
  queued -> looking (film details, Plex check, source search) -> adding (to TorBox) -> torbox (TorBox downloading)
  -> downloading (to your Plex folder) -> scanning (Plex) -> done            | in_plex | failed | cancelled
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
import uuid
import shutil
from pathlib import Path

from ..config import PATHS
from . import load as pc
from . import release, sources, watching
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
_LANES: list[str] = []                          # films copying to the PC, in order; the first pc.lanes() of them run
BIG_GB = 30                                     # with a film this size copying, two run side by side instead of three
SLOW, SLOW_FOR = 0.2, 5 * 60                    # MB/s over this many seconds: that copy is stuck, so reconnect or move on
TB_MAX = 3                                      # films downloading at TorBox at once (the plan allows 3)
_TURN = threading.Condition()                   # guards the two sets below
_HOLD: set[str] = set()                         # jobs holding one of those places
_WAIT: dict[str, tuple] = {}                    # jobs waiting for a place -> sort key (lowest goes first)
_SPACE: dict[str, float] = {}                   # bytes each running film still has to write to your drive
_COPYING: set[str] = set()                      # films being written right now: their space is spoken for
RETRY_S = 30
YIELD_AFTER = 20 * 60                           # a film stuck in TorBox's own queue this long lets another one go
ACTIVE = {"queued", "looking", "adding", "torbox", "downloading", "scanning"}
LOG = logging.getLogger(__name__)
_ACTIVE_RUN: dict[str, str] = {}               # job id -> token of the one _run() allowed to work on it
_RUN_DONE: dict[str, threading.Event] = {}     # run token -> set when that run has fully stopped
_TLS = threading.local()                       # the run token of the _run() on this thread


def _save() -> None:
    with _LOCK:
        tmp = FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(list(_JOBS.values()), indent=1, default=str))
            f.flush()
            os.fsync(f.fileno())                   # a PC crash once left this file full of blanks: be sure it's on the disk
        _backup()
        for wait in (0.05, 0.1, 0.2, 0.5, 1, 0):   # Windows refuses while anything else is reading the file
            try:
                os.replace(tmp, FILE)
                return
            except PermissionError:
                time.sleep(wait)                   # still locked after that: the next update saves it, so never fail a film


def _backup(every: float = 300) -> None:
    """Keep a copy of the last good list, at most 5 minutes old."""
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
    if _JOBS:
        return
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
        j.update(kw, updated=time.time())
        if "msg" in kw:
            j.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {kw['msg']}")
            del j["log"][:-40]
        _save()


def list_jobs() -> list[dict]:
    with _LOCK:
        _load()
        return sorted(({**{k: v for k, v in j.items() if k not in ("candidates", "small", "trace")}, "where": where(j)} for j in _JOBS.values()),
                      key=lambda j: j.get("created", 0), reverse=True)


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
    threading.Thread(target=_run, args=(job_id,), daemon=True).start()     # _run waits for any older run to stop
    return True


def submit(tmdb_id: int, title: str = "", year: int | None = None, pick_hash: str | None = None,
           max_gb: float | None = None, origin: str = "button", why: str = "", upgrade: list[str] | None = None,
           compact: bool = False) -> dict:
    """``compact``: aim for a sensible size instead of the biggest copy (release.compact). ``upgrade``: release names, best first, to fetch in place of the copy already in Plex. The old file is only
    replaced once the new one is complete on the drive."""
    with _LOCK:
        _load()
        for j in _JOBS.values():
            if j["tmdb"] == tmdb_id and j["status"] == "asking" and not pick_hash:
                return j
            if j["tmdb"] == tmdb_id and j["status"] == "asking":
                j.update(status="cancelled", msg="you picked a release yourself")
            if j["tmdb"] == tmdb_id and j["status"] in ACTIVE:
                return j
        j = {"id": uuid.uuid4().hex[:10], "tmdb": tmdb_id, "title": title, "year": year, "status": "queued",
             "progress": 0.0, "created": time.time(), "updated": time.time(), "pick": pick_hash, "log": [],
             "max_gb": max_gb, "origin": origin, "why": why}
        if upgrade:
            j.update(upgrade=list(upgrade))
        if compact:
            j.update(compact=True)
        _JOBS[j["id"]] = j
        _save()
    threading.Thread(target=_run, args=(j["id"],), daemon=True).start()
    return j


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
    threading.Thread(target=_run, args=(job_id,), daemon=True).start()
    return True


def _ask_first(j: dict, good: list[dict]) -> bool:
    """Over 50 GB: park the film and ask, instead of filling the drive or quietly settling for a lesser copy."""
    big = good[0]
    if j.get("big_ok") or j.get("pick") or j.get("upgrade") or release.best_dv(big) or (big.get("size") or 0) <= release.ASK_GB * 1e9:
        return False
    small = [c for c in good if 0 < (c.get("size") or 0) <= release.ASK_GB * 1e9]
    show = lambda c: {"title": c["title"], "gb": round(c["size"] / 1e9), "hdr": release.is_hdr(c), "res": c.get("res")}
    _upd(j, status="asking", candidates=good[:8], small=small[:8], ask={"big": show(big), "small": show(small[0]) if small else None},
         msg=f"the best copy is {big['size'] / 1e9:.0f} GB: do you want it?")
    return True


def resume_unfinished() -> int:
    """Called at server start: continue jobs that were running when the server stopped."""
    with _LOCK:
        _load()
        todo = [j["id"] for j in _JOBS.values() if j["status"] in ACTIVE]
    for jid in todo:
        threading.Thread(target=_run, args=(jid,), daemon=True).start()
    return len(todo)


# ------------------------------------------------------------------ the pipeline
_CAT: dict = {}
_CAT_LOCK = threading.Lock()


def _catalog() -> dict:
    with _CAT_LOCK:            # 20 films starting together each loaded it, which ran the app out of memory
        if not _CAT:
            from ..catalog import load_catalog
            _CAT.update(load_catalog())
    return _CAT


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


def find_candidates(s: AcquireSettings, film: dict, log=print, max_gb: float | None = None,
                    compact: bool = False) -> tuple[list[dict], dict]:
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
        ranked = [c for c in ranked if release.best_dv(c) or (c.get("size") or 0) <= max_gb * 1e9]
    if compact:
        return release.disc_first(release.compact(ranked, [film.get("title") or "", *(film.get("alt") or [])], film.get("year"), film.get("lang"))), report
    return release.disc_first(release.hdr_first(ranked)), report


# ------------------------------------------------------------------ room on the drive
def _room(s) -> float:
    """Bytes that can still be written before the drive reaches the space you want left free. A drive that can't be
    read (unplugged) has no room: copies wait for it instead of assuming endless space."""
    try:
        return shutil.disk_usage(Path(s.movies_dir).anchor or s.movies_dir).free - s.min_free_gb * 1e9
    except OSError:
        return 0.0


def _need(j: dict) -> float:
    if j["id"] in _SPACE:
        return _SPACE[j["id"]]
    if j.get("files"):
        return sum(f.get("size") or 0 for f in release.pick_files(j["files"]))
    c = j.get("chosen") if j.get("torbox_id") and j.get("chosen") else (j.get("candidates") or [{}])[0]
    return c.get("size") or 0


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
            spoken = sum(v for k, v in _SPACE.items() if k != j["id"] and
                         (k in _COPYING or (not j.get("rush") and (_JOBS.get(k) or {}).get("rush"))))
            room = _room(s)
            if need <= room - spoken - _promised(j):
                _COPYING.add(j["id"])
                return
            if not told:
                told = True
                _upd(j, msg=_no_room(s, need))
            _TURN.wait(20)


def _no_room(s, need: float) -> str:
    free = _room(s) / 1e9 + s.min_free_gb
    ahead = need <= _room(s)          # it would fit, but films ahead of it have claimed that space
    return (f"waiting for space: needs {need / 1e9:.0f} GB, the drive has {free:.0f} GB free and {s.min_free_gb:.0f} GB always stays free"
            + (", and films ahead of it need the rest" if ahead else "") + ". It starts by itself when there's room")


def _take_turn(j: dict, back: bool = False) -> None:
    """Wait for one of the TB_MAX places. Films you asked for now go first, then ones you clicked, then autopilot;
    inside each group, ones TorBox already has, then oldest first. ``back`` = go behind everyone (it was stuck)."""
    if j.get("rush"):                # asked for by name, right now: never waits behind the line
        with _TURN:
            _SPACE.setdefault(j["id"], _need(j))
        return
    s = load()
    c0 = (j.get("candidates") or [{}])[0]
    key = (bool(back), j.get("origin") == "autopilot", not c0.get("cached"), time.time() if back else j.get("created", 0), j["id"])
    with _TURN:
        if j["id"] in _HOLD:
            return
        _WAIT[j["id"]] = key
        told = None
        try:
            while True:
                room = _room(s)        # films that don't fit step aside, so smaller ones can fill the space that's left
                able = [i for i in _WAIT if i in _JOBS and _fits(_JOBS[i], room)]
                if len(_HOLD) < TB_MAX and able and min(able, key=_WAIT.get) == j["id"]:
                    break
                if _stopped(j):
                    raise InterruptedError
                why = "line" if j["id"] in able else "room"
                if why != told:
                    told = why
                    _upd(j, msg=f"queued here: {TB_MAX} downloads run at a time" if why == "line" else _no_room(s, _need(j)))
                _TURN.wait(5)
            _HOLD.add(j["id"])
            _SPACE[j["id"]] = _need(j)
        finally:
            _WAIT.pop(j["id"], None)
            _TURN.notify_all()


def _end_turn(j: dict) -> None:
    with _TURN:
        _HOLD.discard(j["id"])
        _TURN.notify_all()


def free_slots(tb) -> list[str]:
    """TorBox runs 3 torrents at a time and its queue only moves when one ends. Called when a film is waiting there:
    stop torrents that hold a place for nothing. Nothing is deleted. Only touches torrents this app added:
      * unfinished ones no running job wants any more (stalled and swapped out, cancelled, or the film is done)
      * finished ones seeding to nobody, whose film is already on the PC or was cancelled."""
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
    out = []
    for t in tb.mylist():
        h = {str(x).lower() for x in [t.get("hash"), *(t.get("alternative_hashes") or [])] if x}
        if not t.get("active") or t.get("id") in live_ids or h & live_h:
            continue
        if t.get("id") not in old_ids and not h & old_h:
            continue                                  # not ours: leave it alone
        if t.get("download_finished") and (t.get("peers") or t.get("upload_speed")):
            continue                                  # someone is downloading from it
        try:
            tb.control(t["id"], "stop_seeding")
            out.append(str(t.get("name")))
        except Exception as e:
            LOG.warning("free_slots: couldn't stop torrent %s on TorBox: %s", t.get("id"), e)
    return out


def _superseded(job_id: str, token: str | None = None) -> bool:
    """A newer run of this job has taken over (resume or answer_size started one): this run must stop."""
    token = token or getattr(_TLS, "token", None)
    return bool(token) and _ACTIVE_RUN.get(job_id) not in (None, token)


def _stopped(j: dict, token: str | None = None) -> bool:
    return j["id"] in _STOP or j["id"] in _PAUSE or _superseded(j["id"], token)


def remaining_bytes(j: dict) -> float | None:
    """Bytes a film still has to add to the drive, from what it's copying, the release it chose or its best
    candidate. None when no size is known yet."""
    c = j.get("chosen") if j.get("torbox_id") and j.get("chosen") else (j.get("candidates") or [None])[0]
    t = j.get("total_bytes") or (c or {}).get("size") or 0
    return max(0.0, float(t) - float(j.get("bytes") or 0)) if t else None


def active_size_remaining() -> dict[str, float | None]:
    """Job id -> bytes each active film still has to add to the drive. Reads the queue itself: list_jobs() leaves
    out candidates, so a queued film's size looked unknown (and was counted as a 32 GB guess)."""
    with _LOCK:
        _load()
        return {i: remaining_bytes(j) for i, j in _JOBS.items() if j.get("status") in ACTIVE}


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
                if current and j["id"] not in _PAUSE:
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
                    _upd(j, status="failed", error=str(e)[:300], msg=f"failed: {e}", trace=traceback.format_exc()[-1500:])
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
                time.sleep(1)
            if _superseded(job_id, token):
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
        _upd(j, status="looking", msg="looking up the film")
        film = film_info(j["tmdb"], j.get("title", ""), j.get("year"))
        _upd(j, title=film["title"], year=film["year"], imdb=film["imdb"])
        try:
            sec = plex.section_for(s.movies_dir, s.plex_section)
            if sec:
                j["section"] = sec["id"]
                hit = plex.find(sec["id"], film["tmdb"], film["imdb"], film["title"], film["year"])
                if hit and not j.get("upgrade"):
                    return _upd(j, status="in_plex", progress=1.0, msg=f"already in Plex: {hit['title']} ({hit.get('year')})")
        except Exception as e:
            _upd(j, msg=f"Plex check skipped: {e}")
            have = None if j.get("upgrade") else _on_disk(s, film["title"], film["year"])
            if have:                   # Plex is away, but the film is already in its folder: don't fetch it twice
                return _upd(j, status="in_plex", progress=1.0, folder=str(have.parent),
                            msg=f"already on your drive: {have.name}")
        _upd(j, msg="searching " + ", ".join(s.sources()))
        with _WORKERS:
            if _stopped(j):
                raise InterruptedError
            cands, report = find_candidates(s, film, log=lambda m: _upd(j, msg=m), max_gb=j.get("max_gb"),
                                            compact=bool(j.get("compact")))
        good = [c for c in cands if c["score"] != float("-inf")]
        _upd(j, sources=report, n_found=len(cands))
        if j.get("pick"):
            good = [c for c in good if c.get("hash") == j["pick"]] + [c for c in good if c.get("hash") != j["pick"]]
        if j.get("upgrade"):
            by = {release.norm(c["title"].removesuffix(".mkv")): c for c in reversed(good)}
            good = [by[k] for k in (release.norm(t) for t in j["upgrade"]) if k in by]
        if not good:
            raise RuntimeError(f"no usable release found ({len(cands)} seen)")
        if _ask_first(j, good):
            return
        if not (j.get("big_ok") or j.get("pick") or j.get("upgrade")):      # no big copy slips in as a fallback either
            good = [c for c in good if release.best_dv(c) or (c.get("size") or 0) <= release.ASK_GB * 1e9]
        j["candidates"] = good[:8]
        _upd(j, status="adding")
    if j["status"] in ("adding", "torbox"):
        _take_turn(j)   # at most TB_MAX films downloading at TorBox at once; the rest wait in the app
        try:
            _torbox(j, s, tb)
        finally:
            _end_turn(j)
    if j["status"] == "downloading":
        if not j.get("files"):
            j["files"] = tb.info(j["torbox_id"]).get("files") or []
        _claim_room(j, s, _to_write(j, s))
        _copy(j, s, tb)
    _finish(j, s, tb, plex)


def _on_disk(s, title: str, year) -> Path | None:
    """A non-empty video already in the film's folder (not a partial or an upgrade in progress)."""
    try:
        folder = Path(s.movies_dir) / folder_name(title or "", year)
        if not folder.is_dir():
            return None
        for f in folder.iterdir():
            if (f.suffix.lower() in release.VIDEO_EXT and ".upgrade" not in f.name and f.is_file()
                    and f.stat().st_size > 0):
                return f
    except OSError:
        pass
    return None


def _stalled_hashes(j: dict) -> set[str]:
    return {str(x).lower() for x in j.get("stalled") or [] if x}


def _torbox(j: dict, s, tb) -> None:
    """Add the film to TorBox and wait for it there. A stalled or lost torrent goes round again with the next
    release (a loop, not recursion, so a long run of swaps can't exhaust the stack)."""
    while True:
        # 2. add to TorBox (falls back to the next release if one is refused) ---------------
        if j["status"] == "adding":
            last = None
            for c in j.get("candidates", []):
                if _stopped(j):
                    raise InterruptedError
                if (c.get("hash") or "").lower() in _stalled_hashes(j) or c.get("title") in j.get("stalled_titles", []):
                    continue
                try:
                    _upd(j, msg=f"adding to TorBox: {c['title']}  [{', '.join(c.get('why', [])[:4])}]")
                    if c.get("private") and c.get("torrent_url"):
                        blob = request("GET", c["torrent_url"], raw=True, timeout=60)
                        r = tb.add(torrent=blob, name=c["title"], seed=2)      # private: keep seeding for ratio
                    elif c.get("torrent_url") and not (c.get("magnet") or c.get("hash")):   # e.g. Internet Archive
                        blob = request("GET", c["torrent_url"], raw=True, timeout=60)
                        r = tb.add(torrent=blob, name=c["title"], seed=3)
                    else:
                        # public: no seeding, so a finished film frees its TorBox slot straight away
                        r = tb.add(magnet=c.get("magnet") or sources.magnet_for(c["hash"], c["title"]), name=c["title"], seed=3)
                    r = r or {}
                    if j["id"] in _STOP:   # cancelled while TorBox was accepting it: take it back off TorBox
                        try:
                            if r.get("torrent_id"):
                                tb.delete(r["torrent_id"])
                            elif r.get("queued_id"):
                                tb.delete_queued(r["queued_id"])
                        except Exception as e:
                            LOG.warning("cancel %s: couldn't take it back off TorBox: %s", j.get("id"), e)
                        raise InterruptedError
                    chosen = {k: c.get(k) for k in
                              ("title", "size", "seeders", "source", "res", "group", "cached", "why", "hash", "private", "tracker")}
                    chosen["format"] = release.fmt(c)         # source = where it was found, format = release type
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
            while True:
                if _stopped(j):
                    raise InterruptedError
                try:   # a rejected TorBox key must say so, then pick up a new key from .env without a restart
                    tb.mylist()
                except HTTPError as e:
                    if e.code in (401, 403):
                        _upd(j, msg="TorBox rejected the API key. Put a fresh key in .env (TORBOX_API_KEY); it resumes on its own")
                        time.sleep(60)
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
                        time.sleep(30)
                        continue
                    if t and not q:
                        _upd(j, torbox_id=t["id"], msg="TorBox started it")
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
                        if time.time() - t0 > YIELD_AFTER and _WAIT and not j.get("rush"):
                            _upd(j, msg="still waiting for a TorBox slot; letting the next film go first")
                            _end_turn(j)
                            _take_turn(j, back=True)
                            t0 = time.time()
                            continue
                        if q and t and t.get("id"):
                            try:   # nudge it: TorBox starts it if a slot is free, and refuses harmlessly if not
                                tb.start_queued(t["id"])
                            except Exception as e:
                                LOG.info("start_queued %s refused: %s", t.get("id"), e)
                        time.sleep(30)
                        continue
                try:
                    t = tb.info(j["torbox_id"])
                except HTTPError as e:
                    if e.code and 400 <= e.code < 500 and e.code not in (408, 429):
                        raise
                    time.sleep(30)            # network blip or TorBox hiccup: try again, don't fail the film
                    continue
                if TorBox.ready(t):
                    j["files"] = t["files"]
                    break
                p = float(t.get("progress") or 0)
                _upd(j, progress=round(p * 0.5, 3), torbox_state=t.get("download_state"), eta=t.get("eta"),
                     speed=t.get("download_speed"))
                # stall guard: if it gains under 2% in 3 hours (30 minutes when it has no seeds and nothing downloaded),
                # stop it on TorBox, which frees the slot without deleting anything, and move to the next-best release
                dead = p < 0.02 and not t.get("seeds") and not t.get("download_speed")
                limit = min(s.stall_hours, 0.5 if dead else 1) if p < 0.9 else s.stall_hours      # nearly done: give it longer
                if p >= j.get("_best_p", -1) + 0.02:
                    j["_best_p"], j["_best_t"], j["_nudged"] = p, time.time(), False
                elif not j.get("_nudged") and time.time() - j.setdefault("_best_t", time.time()) > 15 * 60:
                    j["_nudged"] = True                    # stuck: look for seeds again and start it back up first
                    for op in ("reannounce", "resume"):
                        try:
                            tb.control(j["torbox_id"], op)
                        except Exception as e:
                            LOG.warning("%s %s on TorBox failed: %s", op, j.get("torbox_id"), e)
                elif time.time() - j.setdefault("_best_t", time.time()) > limit * 3600:
                    h_ = (t.get("hash") or j.get("torbox_hash") or "").lower()
                    try:
                        tb.control(j["torbox_id"], "stop_seeding")
                    except Exception as e:
                        _upd(j, msg=f"couldn't stop the stalled torrent on TorBox: {e}")
                    j.setdefault("stalled_ids", []).append(j["torbox_id"])
                    if h_:                       # an empty hash would rule out every private release with no hash
                        j.setdefault("stalled", []).append(h_)
                    j.setdefault("stalled_titles", []).append((j.get("chosen") or {}).get("title"))
                    j.pop("_best_p", None); j.pop("_best_t", None); j.pop("_nudged", None)
                    bad = _stalled_hashes(j)
                    left = [c for c in j.get("candidates", []) if (c.get("hash") or "").lower() not in bad
                            and c.get("title") not in j["stalled_titles"]]
                    if not left:
                        raise RuntimeError(f"every release stalled on TorBox (no seeds); stopped there, nothing deleted")
                    _upd(j, status="adding", torbox_id=None, torbox_hash=None, torbox_state=None, progress=0.0,
                         msg=f"stalled for {limit:g} h with almost no seeds; stopped it on TorBox and trying the next-best release")
                    again = True
                    break
                if time.time() - t0 > s.wait_hours * 3600:
                    raise RuntimeError(f"TorBox hasn't finished after {s.wait_hours:g} h ({t.get('download_state')})")
                time.sleep(15 if p < 0.98 else 5)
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
    files = release.pick_files(j.get("files") or [], s.download_subtitles)
    if not files:
        return 0
    d = _dest(j, s, files[0])
    have = sum(x.stat().st_size for x in (d, d.with_name(d.name + ".part")) if x.exists())
    return max(0, sum(f.get("size") or 0 for f in files) - have)


def _swap_in(j: dict, new: Path, size: int | None) -> None:
    """The better copy is complete: put it in the old one's place."""
    if size and new.stat().st_size != size:
        raise RuntimeError("the better copy arrived incomplete; the old one was kept")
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


def _right_film(j: dict, plex, sec: str, video: Path, s, looks: int = 24) -> None:
    """Plex recognises a film by its name and year. Make sure it's the one you asked for, and correct it if it isn't."""
    want = f"tmdb://{j['tmdb']}"
    path = plex_path(str(video.parent), s.movies_dir, s.plex_path_as_seen_by_plex) + ("/" + video.name)
    for _ in range(looks):
        m = plex.by_file(sec, path)
        if m and m["ids"]:
            if want not in m["ids"]:
                name = plex.fix_match(m["key"], j["tmdb"])
                _upd(j, msg=f"Plex took it for {m['title']} ({m['year']}): " + (f"corrected to {name}" if name else "couldn't correct it"))
            return
        time.sleep(5)


def _wait_for_film(j: dict) -> None:
    """Hold this copy while a big film plays in Plex, and for 15 minutes after. What's already copied is kept."""
    told = ""
    while t := watching.holding():
        if _stopped(j):
            raise InterruptedError
        if t != told:
            told = t
            _upd(j, msg=f"on hold while {t} plays in Plex: carries on {watching.IDLE // 60} minutes after it stops")
        time.sleep(2)


def _my_lane(j: dict) -> bool:
    if j.get("rush"):
        return True
    n = _side_by_side()
    with _LOCK:
        return j["id"] in _LANES[:n]


def _side_by_side() -> int:
    """Three copies at once, or two when one of them is big. Fewer still while the PC is struggling."""
    def gb(i):
        j = _JOBS.get(i) or {}
        return (j.get("total_bytes") or (j.get("chosen") or {}).get("size") or 0) / 1e9
    most = pc.lanes()
    with _LOCK:
        return min(most, 2 if any(gb(i) >= BIG_GB for i in _LANES[:3]) else 3)


def _step_aside(j: dict) -> None:
    """A stuck copy goes to the back, so the next film gets its place. It keeps what it has and comes round again."""
    with _LOCK:
        if j["id"] in _LANES and len(_LANES) > 1:
            _LANES.remove(j["id"])
            _LANES.append(j["id"])


def _wait_lane(j: dict) -> None:
    told = False
    while not _my_lane(j):
        if _stopped(j):
            raise InterruptedError
        if not told:
            told = True
            _upd(j, msg="waiting its turn to copy to your PC" + (f" (going easier while {pc._S['why']})" if pc._S["why"] else ""))
        time.sleep(1)


def _copy(j: dict, s, tb) -> None:
    pc.start()
    with _LOCK:
        _LANES.append(j["id"])
    try:
        _copy_files(j, s, tb)
    finally:
        with _LOCK:
            if j["id"] in _LANES:
                _LANES.remove(j["id"])


def _copy_files(j: dict, s, tb) -> None:
    if True:
        files = release.pick_files(j.get("files") or tb.info(j["torbox_id"]).get("files") or [], s.download_subtitles)
        if not files:
            raise RuntimeError("the torrent has no video file")
        name = _name(j, files[0])
        folder = _dest(j, s, files[0]).parent
        if j.get("upgrade") and "replaces" not in j and folder.is_dir():
            j["replaces"] = [x.name for x in folder.iterdir() if x.suffix.lower() in release.VIDEO_EXT and ".upgrade" not in x.name]
        total = sum(f.get("size") or 0 for f in files) or 1
        done_before = 0
        main_ext = os.path.splitext(files[0]["name"])[1].lower()
        for i, f in enumerate(files):
            ext = os.path.splitext(f["name"])[1].lower()
            if i == 0:
                dest = _dest(j, s, f)
            else:   # keep subtitle language hints: 'Movie.2014.1080p-GROUP.en.srt'
                stem = os.path.splitext(os.path.basename(f.get("short_name") or f["name"]))[0]
                lang = stem.rsplit(".", 1)[-1] if "." in stem and len(stem.rsplit(".", 1)[-1]) <= 12 else safe_name(stem)[:30]
                dest = folder / f"{name}.{lang}{ext}"
            if dest.exists() and dest.stat().st_size == (f.get("size") or -1):
                done_before += f.get("size") or 0
                continue
            base = done_before
            last_save = [0.0]
            mark = [time.time(), 0, 0]                # since when, bytes then, bytes now
            tries = 0

            def stuck(mark=mark):
                if time.time() - mark[0] < SLOW_FOR:
                    return False
                if mark[2] - mark[1] < SLOW * 1e6 * SLOW_FOR:
                    return True
                mark[0], mark[1] = time.time(), mark[2]
                return False

            def prog(done, tot, base=base, mark=mark):
                if not mark[1]:
                    mark[1] = done
                mark[2] = done
                if time.time() - last_save[0] > 2:
                    last_save[0] = time.time()
                    if j["id"] in _SPACE:          # what's written is already off the drive's free space
                        _SPACE[j["id"]] = max(0, total - base - done)
                    _upd(j, progress=round(0.5 + 0.48 * (base + done) / total, 3), bytes=base + done, total_bytes=total)
            while True:
                _wait_for_film(j)
                _wait_lane(j)
                _upd(j, msg="copying to your PC", total_bytes=total)
                mark[:] = [time.time(), 0, 0]
                tok = getattr(_TLS, "token", None)     # fetch asks from its own threads: carry this run's token
                try:
                    fetch(lambda f=f: tb.link(j["torbox_id"], f["id"]), dest, progress=prog,
                          should_stop=lambda: _stopped(j, tok) or bool(watching.holding()) or not _my_lane(j) or stuck(),
                          connections=8)
                    break
                except InterruptedError:
                    if _stopped(j):
                        raise                      # you paused or stopped it; otherwise a film started or the PC is busy: wait, then carry on
                    if not watching.holding() and stuck():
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
        with _TURN:
            _SPACE.pop(j["id"], None)
        if j.get("upgrade"):
            _swap_in(j, _dest(j, s, files[0]), files[0].get("size"))
        _upd(j, status="scanning", folder=str(folder), main_ext=main_ext, video=name + main_ext, msg=f"saved to {folder}")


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
            time.sleep(15)
    raise RuntimeError("the film is on your PC, but Plex isn't running; start Plex and press retry")


def _finish(j: dict, s, tb, plex) -> None:
    # the film is safely on the PC: stop seeding public torrents so a finished film stops holding one of TorBox's
    # 3 active slots (they sat "uploading (no peers)" and blocked every new download). Private ones keep seeding.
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
                    film = {"tmdb": j["tmdb"], "imdb": j.get("imdb"), "title": j["title"], "year": j.get("year")}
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
