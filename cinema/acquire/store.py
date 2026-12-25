"""One SQLite database (WAL mode) for the app's live state: ``data/state/cinema.db``.

Tables: ``jobs`` (Add to Plex queue), ``autopilot_settings`` + ``autopilot_history``, ``watching`` (what Plex was
last seen playing), ``plex_incidents`` (Plex health log), ``torrents`` (seeding obligations on TorBox) and ``shown``
(every film each list put in front of you, with the rating expected: see cinema/shown.py).

Why SQLite: the JSON files were rewritten whole on every progress tick, and a blue screen once left one full of
blanks. A WAL database commits each change atomically, survives a crash mid-write, and lets the server read while a
copy thread writes.

The database always sits beside the file it replaces (``db_for(path)``), so when a test points ``jobs.FILE`` or
``autopilot.STATE`` at ``tmp_path`` the database lands in ``tmp_path`` too and never touches the real one.

Migration (``ensure_imported``) is one-time and idempotent: the old ``plex_jobs.json``, ``autopilot.json``,
``watching.json`` and ``plex_incidents.jsonl`` are read, never written, and stay where they are as archived
backups. Each import records the file's size and modification time; if an old copy of the app writes the file again
later (it was still running when this version first started), the next start imports it again, so no live job
state is ever lost in the hand-over.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LOG = logging.getLogger(__name__)
DB_NAME = "cinema.db"
_LOCK = threading.RLock()            # one writer at a time inside this process; SQLite handles other processes

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, tmdb INTEGER, status TEXT, created REAL, updated REAL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS autopilot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS autopilot_history (seq INTEGER PRIMARY KEY, tmdb INTEGER, t REAL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watching (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plex_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, src_line INTEGER UNIQUE, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS torrents (
    key TEXT PRIMARY KEY, job_id TEXT, tmdb INTEGER, torbox_id TEXT, hash TEXT, name TEXT, tracker TEXT,
    private INTEGER NOT NULL DEFAULT 0, added_at REAL, finished_at REAL, required_seed_hours REAL NOT NULL DEFAULT 0,
    freed_at REAL, freed_why TEXT);
CREATE TABLE IF NOT EXISTS shown (
    day TEXT NOT NULL, tmdb INTEGER NOT NULL, list TEXT NOT NULL, pos INTEGER, mu REAL, avg REAL, t REAL,
    PRIMARY KEY (day, tmdb, list)) WITHOUT ROWID;
"""


def db_for(anchor: str | Path) -> Path:
    """The database that sits beside ``anchor`` (a state file path). For the app's own state folder, CINEMA_DB_PATH
    can put it elsewhere (a few MB on the SSD, away from the films copying onto the media drive); the first time,
    the existing database is copied there (migrate). Anything else, such as a test's temp folder, keeps its own."""
    here = Path(anchor).parent / DB_NAME
    target = _override(here)
    if target is None:
        return here
    with _LOCK:
        if not target.exists() and here.exists():
            migrate(here, target)
    return target


def _override(here: Path) -> Path | None:
    from .. import config
    from ..config import PATHS
    from .settings import db_path
    want = db_path()
    if not want:
        return None
    # A CINEMA_HOME elsewhere (the sample, a test's server) is never the live app, even though .env, read at import,
    # brings CINEMA_DB_PATH back: 2026-12-24, the shutdown test's server opened the live database and ran the real queue.
    try:
        if Path(config.HOME).resolve() != Path(config.ROOT).resolve():
            return None
    except OSError:
        return None
    try:
        if here.parent.resolve() != Path(PATHS.state).resolve():
            return None
    except OSError:
        return None
    return Path(want)


def migrate(src: Path, dst: Path) -> dict[str, int]:
    """Copy the database at ``src`` to ``dst`` once, safely: SQLite's online backup into a temp file beside ``dst``,
    every table's row count checked, then renamed into place. ``src`` is left exactly as it was (a fallback if
    CINEMA_DB_PATH is removed again). Returns the row counts. Raises, leaving ``dst`` absent, if anything differs."""
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".migrating")
    tmp.unlink(missing_ok=True)

    def counts(con: sqlite3.Connection) -> dict[str, int]:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
    a = sqlite3.connect(str(src), timeout=30)
    b = sqlite3.connect(str(tmp))
    try:
        a.backup(b)
        before, after = counts(a), counts(b)
    finally:
        b.close()
        a.close()
    if before != after:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"database copy to {dst} didn't match ({before} vs {after}); left where it was")
    tmp.replace(dst)
    LOG.info("moved the app's database to %s (%d tables, original kept at %s)", dst, len(after), src)
    return after


_CONNS: dict[str, sqlite3.Connection] = {}


def _open(db: Path) -> sqlite3.Connection:
    key = str(db.resolve())
    con = _CONNS.get(key)
    if con is None:
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db), timeout=30, isolation_level=None, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")    # WAL + NORMAL never corrupts; durable=True commits are forced to disk
        con.execute("PRAGMA busy_timeout=30000")    # wait out another process's write rather than fail
        con.execute("PRAGMA temp_store=MEMORY")     # sorts and temp tables never touch the (busy) drive
        con.execute("PRAGMA foreign_keys=ON")
        con.executescript(SCHEMA)
        _CONNS[key] = con
    return con


@contextmanager
def connect(db: str | Path, write: bool = False, durable: bool = False):
    """The database's one shared connection, used by one thread at a time (the server's threads take turns; another
    process, such as the plex-audit command, gets its own and WAL lets them work side by side). Keeping it open
    avoids a WAL checkpoint after every progress tick. ``write`` wraps the work in one transaction; ``durable``
    forces that commit onto the disk before returning (status changes, settings: this PC has blue-screened
    mid-write). Progress ticks skip that wait, so a copy on a busy drive never stalls on it; after a crash they can
    be a few seconds old, never damaged."""
    with _LOCK:
        con = _open(Path(db))
        if not write:
            yield con
            return
        if durable:
            con.execute("PRAGMA synchronous=FULL")
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        finally:
            if durable:
                con.execute("PRAGMA synchronous=NORMAL")


def info(db: str | Path) -> dict:
    """For cinema doctor: where the database is and how it's set up."""
    with _LOCK:
        con = _open(Path(db))
        return {"path": str(Path(db)), "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
                "busy_timeout_ms": con.execute("PRAGMA busy_timeout").fetchone()[0]}


def close_all() -> None:
    """Close every open database (tests call this so Windows can delete their temp folders)."""
    with _LOCK:
        for con in _CONNS.values():
            try:
                con.close()
            except sqlite3.Error:
                pass
        _CONNS.clear()


def journal_mode(db: str | Path) -> str:
    with connect(db) as con:
        return con.execute("PRAGMA journal_mode").fetchone()[0]


# ------------------------------------------------------------------------------------------ migration bookkeeping
def _sig(p: Path) -> dict | None:
    try:
        st = p.stat()
        return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    except OSError:
        return None


def _meta_get(con, key: str):
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r else None


def _meta_set(con, key: str, value) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def _same(rec, sig: dict) -> bool:
    return isinstance(rec, dict) and all(rec.get(k) == v for k, v in sig.items())


def ensure_imported(db: str | Path, kind: str, src: str | Path, importer) -> bool:
    """Import ``src`` once, or again if it changed since the last import. ``importer(con, src)`` returns True when
    it imported something usable; False (a damaged file) leaves no mark, so a repaired file is tried again.
    Returns True when an import ran in this call."""
    src = Path(src)
    sig = _sig(src)
    if sig is None:
        return False
    key = f"import:{kind}"
    with connect(db) as con:                         # cheap check without the write lock first
        if _same(_meta_get(con, key), sig):
            return False
    with connect(db, write=True, durable=True) as con:
        if _same(_meta_get(con, key), sig):          # another thread imported it meanwhile
            return False
        ok = importer(con, src)
        if ok:
            _meta_set(con, key, {**sig, "at": time.time(), "file": src.name})
            LOG.info("imported %s into %s (the file is kept as an archived backup)", src.name, Path(db).name)
        return bool(ok)


def imported(db: str | Path, kind: str) -> dict | None:
    with connect(db) as con:
        return _meta_get(con, f"import:{kind}")


# ------------------------------------------------------------------------------------------ jobs
def _job_row(j: dict) -> tuple:
    return (j["id"], j.get("tmdb"), j.get("status"), j.get("created"), j.get("updated"),
            json.dumps(j, default=str))


_UPSERT_JOB = ("INSERT INTO jobs(id, tmdb, status, created, updated, data) VALUES(?, ?, ?, ?, ?, ?) "
               "ON CONFLICT(id) DO UPDATE SET tmdb=excluded.tmdb, status=excluded.status, created=excluded.created, "
               "updated=excluded.updated, data=excluded.data")


def save_jobs(db: str | Path, jobs: list[dict], durable: bool = True) -> None:
    with connect(db, write=True, durable=durable) as con:
        con.executemany(_UPSERT_JOB, [_job_row(j) for j in jobs if j.get("id")])


def save_job(db: str | Path, j: dict, durable: bool = True) -> None:
    save_jobs(db, [j], durable)


def load_jobs(db: str | Path) -> list[dict]:
    with connect(db) as con:
        out = []
        for r in con.execute("SELECT data FROM jobs ORDER BY created"):
            try:
                out.append(json.loads(r[0]))
            except ValueError:
                continue
        return out


def import_jobs_json(con, src: Path) -> bool:
    """plex_jobs.json, or its .backup when a crash damaged it."""
    for p in (src, src.with_suffix(".backup")):
        try:
            rows = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError("not a list")
        except (OSError, ValueError):
            continue
        con.executemany(_UPSERT_JOB, [_job_row(j) for j in rows if isinstance(j, dict) and j.get("id")])
        return True
    return False


# ------------------------------------------------------------------------------------------ autopilot
def save_autopilot(db: str | Path, st: dict) -> None:
    """Settings (and any other top-level keys) as key/value rows; history as one row per film, in order."""
    with connect(db, write=True, durable=True) as con:
        _write_autopilot(con, st)


def _write_autopilot(con, st: dict) -> None:
    con.execute("DELETE FROM autopilot_settings")
    con.executemany("INSERT INTO autopilot_settings(key, value) VALUES(?, ?)",
                    [(k, json.dumps(v, default=str)) for k, v in st.items() if k not in ("history", "_corrupt")])
    con.execute("DELETE FROM autopilot_history")
    con.executemany("INSERT INTO autopilot_history(seq, tmdb, t, data) VALUES(?, ?, ?, ?)",
                    [(n, h.get("tmdb"), h.get("t"), json.dumps(h, default=str))
                     for n, h in enumerate(st.get("history") or []) if isinstance(h, dict)])
    _meta_set(con, "autopilot:written", time.time())


def load_autopilot(db: str | Path) -> dict | None:
    """The saved autopilot state, or None when the database holds none yet."""
    with connect(db) as con:
        if _meta_get(con, "autopilot:written") is None:
            return None
        st = {r["key"]: json.loads(r["value"]) for r in con.execute("SELECT key, value FROM autopilot_settings")}
        st["history"] = [json.loads(r[0]) for r in con.execute("SELECT data FROM autopilot_history ORDER BY seq")]
        return st


def import_autopilot_json(con, src: Path, read=None) -> bool:
    """autopilot.json (or its backup when damaged). ``read`` is autopilot's own reader, which knows the backup rules."""
    d = read() if read else json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(d, dict) or d.get("_corrupt"):
        return False
    _write_autopilot(con, d)
    return True


# ------------------------------------------------------------------------------------------ watching
def get_kv(db: str | Path, table: str, key: str, default=None):
    with connect(db) as con:
        r = con.execute(f"SELECT value FROM {table} WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default


def set_kv(db: str | Path, table: str, key: str, value) -> None:
    with connect(db, write=True) as con:
        con.execute(f"INSERT INTO {table}(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value)))


def import_watching_json(con, src: Path) -> bool:
    try:
        d = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict):
        return False
    cur = con.execute("SELECT value FROM watching WHERE key='last'").fetchone()
    if cur and float(json.loads(cur[0]).get("t") or 0) >= float(d.get("t") or 0):
        return True                                  # the database already knows a later playback
    con.execute("INSERT INTO watching(key, value) VALUES('last', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"t": d.get("t") or 0, "title": d.get("title") or ""}),))
    return True


# ------------------------------------------------------------------------------------------ Plex incidents
def add_incident(db: str | Path, rec: dict) -> None:
    with connect(db, write=True) as con:
        con.execute("INSERT INTO plex_incidents(t, data) VALUES(?, ?)", (rec.get("t"), json.dumps(rec, default=str)))


def incidents(db: str | Path, limit: int = 50) -> list[dict]:
    with connect(db) as con:
        rows = con.execute("SELECT data FROM plex_incidents ORDER BY t DESC, id DESC LIMIT ?", (int(limit),)).fetchall()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r[0]))
        except ValueError:
            continue
    return out


def prune_incidents(db: str | Path, keep: int = 500, max_age_days: float = 30.0) -> int:
    """Keep at most ``keep`` recent Plex incidents (and drop any older than ``max_age_days``) so the database stays
    compact instead of accumulating thousands of historical rows."""
    cutoff = time.time() - max(1.0, float(max_age_days)) * 86400
    with connect(db, write=True) as con:
        cur = con.execute(
            "DELETE FROM plex_incidents WHERE (t IS NOT NULL AND t < ?) OR id NOT IN "
            "(SELECT id FROM plex_incidents ORDER BY t DESC, id DESC LIMIT ?)",
            (cutoff, max(1, int(keep))),
        )
        return int(cur.rowcount or 0)


def checkpoint(db: str | Path) -> None:
    """Ask SQLite to fold the WAL back into the main database file without blocking writers."""
    with connect(db) as con:
        con.execute("PRAGMA wal_checkpoint(PASSIVE)")


def import_incidents_jsonl(con, src: Path) -> bool:
    """Line numbers are kept, so importing a file that has grown since only adds its new lines."""
    try:
        lines = src.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for n, ln in enumerate(lines):
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        con.execute("INSERT OR IGNORE INTO plex_incidents(t, src_line, data) VALUES(?, ?, ?)",
                    (r.get("t"), n, json.dumps(r, default=str)))
    return True


# ------------------------------------------------------------------------------------------ seeding obligations
def track_torrent(db: str | Path, *, job_id: str, tmdb=None, torbox_id=None, hash_: str | None = None, name: str = "",
                  tracker: str = "", private: bool = False, required_seed_hours: float = 0.0,
                  added_at: float | None = None) -> str:
    """Remember a torrent this app put on TorBox, with what it owes its tracker. Re-tracking keeps added_at."""
    key = f"{job_id}:{(hash_ or name or torbox_id or '').lower()}"
    with connect(db, write=True, durable=True) as con:
        con.execute(
            "INSERT INTO torrents(key, job_id, tmdb, torbox_id, hash, name, tracker, private, added_at, required_seed_hours) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "torbox_id=COALESCE(excluded.torbox_id, torrents.torbox_id), tracker=excluded.tracker, "
            "private=excluded.private, required_seed_hours=excluded.required_seed_hours",
            (key, job_id, tmdb, None if torbox_id is None else str(torbox_id), (hash_ or "").lower() or None, name,
             tracker, int(bool(private)), added_at or time.time(), float(required_seed_hours or 0)))
    return key


def update_torrent(db: str | Path, key: str, **kw) -> None:
    allowed = {"torbox_id", "finished_at", "freed_at", "freed_why", "private", "required_seed_hours"}
    kw = {k: (str(v) if k == "torbox_id" and v is not None else v) for k, v in kw.items() if k in allowed}
    if not kw:
        return
    with connect(db, write=True, durable=True) as con:
        con.execute(f"UPDATE torrents SET {', '.join(k + '=?' for k in kw)} WHERE key=?", (*kw.values(), key))


def torrents(db: str | Path, job_id: str | None = None) -> list[dict]:
    with connect(db) as con:
        q, a = ("SELECT * FROM torrents WHERE job_id=?", (job_id,)) if job_id else ("SELECT * FROM torrents", ())
        return [dict(r) for r in con.execute(q, a)]
