"""A nightly copy of what only this PC knows, kept on another drive than the app.

The app, its database and the films share one drive, so losing that drive used to lose the record of what was on it
too. Once a day the server writes one zip with a consistent copy of ``data/state/`` (the download queue, seeding
records, autopilot, your taste settings, ratings feed and prediction log) and your Letterboxd export.

  * Where: BACKUP_DIR in .env, or ``CinemaBackups`` in your user folder (on the system drive).
  * How many: the newest KEEP. Only files this module named are ever removed, and only after a new one was checked.
  * Not inside: ``.env`` (your keys), the films, and anything that can be downloaded or computed again.

By hand: ``python -m cinema backup``. To restore, stop the app and unzip the file over the app's folder.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from .config import HOME, PATHS, SHUTDOWN, register_thread

LOG = logging.getLogger(__name__)
KEEP = 14
HOUR = 4                                          # not before 4 AM, unless the last copy is over a day old
CHECK_EVERY = 30 * 60
MAX_FILE = 200e6                                  # nothing personal is this big; a stray large file is left out
MIN_FREE = 2e9                                    # never fill the system drive
_NAME = re.compile(r"cinema-\d{4}-\d\d-\d\d\.zip")
_T: dict = {"thread": None, "error": None}


def folder() -> Path:
    d = (os.environ.get("BACKUP_DIR") or "").strip()
    return Path(d).expanduser() if d else Path.home() / "CinemaBackups"


def existing(d: Path | None = None) -> list[Path]:
    """Our own backups, oldest first."""
    try:
        return sorted(p for p in (d or folder()).iterdir() if _NAME.fullmatch(p.name))
    except OSError:
        return []


def _copy_db(src: Path, dst: Path) -> None:
    """A consistent copy of a live SQLite database (copying the file itself can miss what's still in its WAL)."""
    a = sqlite3.connect(src, timeout=30)
    b = sqlite3.connect(dst)
    try:
        a.backup(b)
        ok = b.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"{src.name} is damaged: {ok}"[:200])
    finally:
        b.close()
        a.close()


def _active_db() -> Path | None:
    """The live state database (honors CINEMA_DB_PATH when moved to an SSD outside data/state/)."""
    try:
        from .acquire import store
        p = store.db_for(PATHS.state / "plex_jobs.json")
        return p if p.is_file() else None
    except Exception:
        return None


CRAFT_DB = "craft_lab.sqlite"


def _moved_craft_db() -> Path | None:
    """Craft Studio's records, only when CINEMA_CRAFT_DB_PATH keeps them somewhere else."""
    from .craft import db
    p = db.path()
    return p if p != Path(db.FILE) and p.is_file() else None


def _files() -> list[Path]:
    out = [p for p in sorted(PATHS.state.iterdir()) if p.is_file()] if PATHS.state.is_dir() else []
    out += [p for p in sorted(PATHS.export.rglob("*")) if p.is_file()] if PATHS.export.is_dir() else []
    if moved := _moved_craft_db():
        out = [p for p in out if p.name != CRAFT_DB] + [moved]
    skip = (".lock", ".part", ".tmp", "-wal", "-shm", "-journal")
    return [p for p in out if not p.name.endswith(skip) and p.stat().st_size <= MAX_FILE]


def run(d: Path | None = None, now: float | None = None) -> Path:
    """Write today's backup, check it, then drop the oldest beyond KEEP. Raises when it can't be trusted."""
    d = d or folder()
    d.mkdir(parents=True, exist_ok=True)
    files, moved = _files(), _moved_craft_db()
    live_db = _active_db()
    if live_db:
        try:
            from .acquire import store
            store.prune_incidents(live_db, keep=500, max_age_days=30)
            store.checkpoint(live_db)
        except Exception:
            pass
    if not files and not live_db:
        raise RuntimeError("nothing to back up yet")
    est_bytes = sum(p.stat().st_size for p in files) + (live_db.stat().st_size if live_db and live_db not in files else 0)
    if shutil.disk_usage(d).free - est_bytes < MIN_FREE:
        raise RuntimeError(f"not enough free space in {d}")
    out = d / time.strftime("cinema-%Y-%m-%d.zip", time.localtime(now))
    part = out.with_suffix(".zip.part")
    state_db_arc = (PATHS.state / "cinema.db").relative_to(HOME).as_posix()
    with tempfile.TemporaryDirectory(dir=d, prefix="cinema-tmp-") as tmp:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
            wrote_live_db = False
            for p in files:
                arc = (PATHS.state / CRAFT_DB if p == moved else p).relative_to(HOME).as_posix()
                src = p
                if p.suffix in (".db", ".sqlite", ".sqlite3"):
                    if live_db and p.name == "cinema.db":
                        src = Path(tmp) / "cinema.db"
                        _copy_db(live_db, src)    # always archive the LIVE DB, even when CINEMA_DB_PATH moved it
                        wrote_live_db = True
                    else:
                        src = Path(tmp) / p.name
                        _copy_db(p, src)
                try:
                    z.write(src, arc)
                except FileNotFoundError:         # the app replaced it this second
                    continue
            if live_db and not wrote_live_db:
                src = Path(tmp) / "cinema.db"
                _copy_db(live_db, src)
                z.write(src, state_db_arc)
    with zipfile.ZipFile(part) as z:
        bad = z.testzip()
    if bad:
        part.unlink()
        raise RuntimeError(f"the copy of {bad} didn't read back")
    os.replace(part, out)
    for p in existing(d)[:-KEEP]:
        p.unlink()
    return out


def due(now: float | None = None, d: Path | None = None) -> bool:
    now = now or time.time()
    have = existing(d)
    if not have:
        return True
    t = time.localtime(now)
    if have[-1].name == time.strftime("cinema-%Y-%m-%d.zip", t):
        return False
    return t.tm_hour >= HOUR or now - have[-1].stat().st_mtime > 24 * 3600


def problem() -> str | None:
    """Why the last try failed, for the app's "not running" notice. None when all is well."""
    return _T["error"]


def _pass() -> None:
    try:
        if due():
            out = run()
            LOG.info("backup written: %s (%.1f MB)", out, out.stat().st_size / 1e6)
        _T["error"] = None
    except Exception as e:
        _T["error"] = f"{type(e).__name__}: {e}"[:300]
        LOG.warning("backup failed: %s", e)


def _loop() -> None:
    if SHUTDOWN.wait(120):                        # let the app start first
        return
    while not SHUTDOWN.is_set():
        _pass()
        if SHUTDOWN.wait(CHECK_EVERY):
            break


def start() -> None:
    if os.environ.get("CINEMA_HOME") and not os.environ.get("BACKUP_DIR"):
        return                                    # the made-up sample viewer has nothing worth keeping
    t = _T.get("thread")
    if t is None or not t.is_alive():
        _T["thread"] = register_thread(threading.Thread(target=_loop, name="nightly-backup", daemon=True))
        _T["thread"].start()
