"""Craft Studio's own SQLite database, ``data/state/craft_lab.sqlite``: same rules as acquire/store.py.

WAL, NORMAL (FULL for durable commits), a 30 s busy timeout, foreign keys on, one shared connection per process behind a
lock. Never do slow work (ffprobe, ffmpeg, Plex, reading a film) inside ``connect(write=True)``.
It isn't opened through store.connect because that creates the download queue's tables in whatever file it opens.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .. import config
from ..config import PATHS

DB_NAME = "craft_lab.sqlite"
FILE = PATHS.state / DB_NAME            # tests point this at their own folder
VERSION = 1
_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS media_files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, tmdb INTEGER, title TEXT, year INTEGER,
    size INTEGER NOT NULL DEFAULT 0, mtime_ns INTEGER NOT NULL DEFAULT 0, added REAL NOT NULL, gone INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS media_tmdb ON media_files(tmdb);
CREATE TABLE IF NOT EXISTS scans (
    file_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE, kind TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, result TEXT, note TEXT NOT NULL DEFAULT '',
    size INTEGER, mtime_ns INTEGER, asked REAL NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY (file_id, kind));
CREATE INDEX IF NOT EXISTS scans_status ON scans(status, asked);
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'ready', screen_in REAL,
    flags TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS debriefs (
    id INTEGER PRIMARY KEY, tmdb INTEGER NOT NULL, watched_on TEXT NOT NULL, scores TEXT NOT NULL, tags TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '', file_name TEXT, file_grade TEXT, profile TEXT, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS debriefs_tmdb ON debriefs(tmdb, watched_on);
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, params TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS program_items (
    program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE, pos INTEGER NOT NULL, tmdb INTEGER NOT NULL,
    starts_at REAL, gap_min INTEGER NOT NULL DEFAULT 0, link TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'planned',
    PRIMARY KEY (program_id, pos));
"""


def path() -> Path:
    """CINEMA_CRAFT_DB_PATH moves it (say, to an SSD), but only for the app's own state folder: the sample and tests
    never follow it to the live file (see store._override for the day that went wrong)."""
    from ..acquire.settings import craft_db_path
    want = craft_db_path()
    if want and Path(FILE) == PATHS.state / DB_NAME and Path(config.HOME).resolve() == Path(config.ROOT).resolve():
        return Path(want)
    return Path(FILE)


def _open(p: Path) -> sqlite3.Connection:
    key = str(p.resolve())
    con = _CONNS.get(key)
    if con is None:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(p), timeout=30, isolation_level=None, check_same_thread=False)
        con.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=30000", "temp_store=MEMORY", "foreign_keys=ON"):
            con.execute("PRAGMA " + pragma)
        con.executescript(SCHEMA)
        con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)", (json.dumps(VERSION),))
        _CONNS[key] = con
    return con


@contextmanager
def connect(write: bool = False, durable: bool = False):
    with _LOCK:
        con = _open(path())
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


def close_all() -> None:
    with _LOCK:
        for con in _CONNS.values():
            try:
                con.close()
            except sqlite3.Error:
                pass
        _CONNS.clear()


def exists() -> bool:
    return path().is_file()


# ------------------------------------------------------------------------------------------ files and scans
def upsert_files(rows: list[dict]) -> int:
    """Remember the film files that exist now; ones no longer listed are marked gone (their history stays)."""
    now = time.time()
    with connect(write=True) as con:
        con.execute("UPDATE media_files SET gone=1")
        for r in rows:
            con.execute("INSERT INTO media_files(path, tmdb, title, year, size, mtime_ns, added, gone) VALUES(?,?,?,?,?,?,?,0) "
                        "ON CONFLICT(path) DO UPDATE SET tmdb=excluded.tmdb, title=excluded.title, year=excluded.year, "
                        "size=excluded.size, mtime_ns=excluded.mtime_ns, gone=0",
                        (r["path"], r.get("tmdb"), r.get("title"), r.get("year"), r.get("size") or 0, r.get("mtime_ns") or 0, now))
    return len(rows)


def files(tmdb: int | None = None) -> list[dict]:
    with connect() as con:
        q, a = "SELECT * FROM media_files WHERE gone=0", ()
        if tmdb is not None:
            q, a = q + " AND tmdb=?", (tmdb,)
        return [dict(r) for r in con.execute(q + " ORDER BY title, year", a)]


def file(file_id: int) -> dict | None:
    with connect() as con:
        r = con.execute("SELECT * FROM media_files WHERE id=?", (file_id,)).fetchone()
        return dict(r) if r else None


def _scan(r) -> dict:
    d = dict(r)
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def scans(file_id: int | None = None) -> list[dict]:
    with connect() as con:
        q, a = ("SELECT * FROM scans WHERE file_id=?", (file_id,)) if file_id is not None else ("SELECT * FROM scans", ())
        return [_scan(r) for r in con.execute(q, a)]


def queue(file_ids: list[int], kinds: dict[str, int], force: bool = False) -> int:
    """Ask for scans. One that's done stays done while the file and the scan's version are unchanged."""
    now, n = time.time(), 0
    with connect(write=True) as con:
        for fid in file_ids:
            f = con.execute("SELECT size, mtime_ns FROM media_files WHERE id=?", (fid,)).fetchone()
            if not f:
                continue
            for kind, version in kinds.items():
                old = con.execute("SELECT * FROM scans WHERE file_id=? AND kind=?", (fid, kind)).fetchone()
                same = old and old["version"] == version and old["size"] == f["size"] and old["mtime_ns"] == f["mtime_ns"]
                if same and not force and old["status"] in ("done", "queued", "running"):
                    continue
                con.execute("INSERT INTO scans(file_id, kind, version, status, progress, result, note, size, mtime_ns, asked, updated) "
                            "VALUES(?,?,?,'queued',?,?,'',?,?,?,?) ON CONFLICT(file_id, kind) DO UPDATE SET version=excluded.version, "
                            "status='queued', progress=excluded.progress, result=excluded.result, note='', size=excluded.size, "
                            "mtime_ns=excluded.mtime_ns, asked=excluded.asked, updated=excluded.updated",
                            (fid, kind, version, old["progress"] if same and not force else 0,
                             old["result"] if same and not force else None, f["size"], f["mtime_ns"], now, now))
                n += 1
    return n


def next_scan(order: list[str]) -> dict | None:
    """The next one to run: quick kinds first, then in the order they were asked for."""
    rank = " ".join(f"WHEN '{k}' THEN {i}" for i, k in enumerate(order))
    with connect() as con:
        r = con.execute(f"SELECT s.* FROM scans s JOIN media_files m ON m.id=s.file_id WHERE s.status='queued' AND m.gone=0 "
                        f"ORDER BY CASE s.kind {rank} ELSE 99 END, s.asked, s.file_id LIMIT 1").fetchone()
        return _scan(r) if r else None


def save_scan(file_id: int, kind: str, status: str, result: dict | None = None, progress: float = 0.0, note: str = "") -> None:
    with connect(write=True) as con:
        con.execute("UPDATE scans SET status=?, result=COALESCE(?, result), progress=?, note=?, updated=? WHERE file_id=? AND kind=?",
                    (status, json.dumps(result) if result is not None else None, progress, note, time.time(), file_id, kind))


def stop_queued(kind: str | None = None) -> int:
    with connect(write=True) as con:
        q, a = "UPDATE scans SET status='stopped', updated=? WHERE status IN ('queued','running')", [time.time()]
        if kind:
            q, a = q + " AND kind=?", a + [kind]
        return con.execute(q, a).rowcount


def requeue_running() -> None:
    """After a restart nothing is running: carry on where those scans had got to."""
    with connect(write=True) as con:
        con.execute("UPDATE scans SET status='queued' WHERE status='running'")


def counts() -> dict:
    with connect() as con:
        out: dict = {}
        for r in con.execute("SELECT kind, status, COUNT(*) n FROM scans JOIN media_files m ON m.id=file_id WHERE m.gone=0 GROUP BY 1, 2"):
            out.setdefault(r["kind"], {})[r["status"]] = r["n"]
        return out


# ------------------------------------------------------------------------------------------ viewing rooms
def profiles() -> list[dict]:
    with connect() as con:
        rows = con.execute("SELECT * FROM profiles ORDER BY CASE state WHEN 'ready' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END, id")
        return [{**dict(r), "flags": json.loads(r["flags"])} for r in rows]


def save_profile(p: dict) -> int:
    """Add a room, or change the one with this ``id``."""
    vals = (p["name"], p["state"], p["screen_in"], json.dumps(p["flags"]), p["notes"], time.time())
    with connect(write=True, durable=True) as con:
        if p.get("id"):
            if not con.execute("UPDATE profiles SET name=?, state=?, screen_in=?, flags=?, notes=?, updated=? WHERE id=?",
                               (*vals, p["id"])).rowcount:
                raise LookupError("no such room")
            return p["id"]
        return con.execute("INSERT INTO profiles(name, state, screen_in, flags, notes, updated) VALUES(?,?,?,?,?,?)", vals).lastrowid


def delete_profile(pid: int) -> bool:
    with connect(write=True, durable=True) as con:
        return con.execute("DELETE FROM profiles WHERE id=?", (pid,)).rowcount > 0


# ------------------------------------------------------------------------------------------ debriefs
def add_debrief(d: dict) -> int:
    with connect(write=True, durable=True) as con:
        return con.execute("INSERT INTO debriefs(tmdb, watched_on, scores, tags, note, file_name, file_grade, profile, created) "
                           "VALUES(?,?,?,?,?,?,?,?,?)", (d["tmdb"], d["watched_on"], json.dumps(d["scores"]), json.dumps(d["tags"]),
                                                         d["note"], d.get("file_name"), d.get("file_grade"), d.get("profile"), time.time())).lastrowid


def debriefs(tmdb: int | None = None) -> list[dict]:
    q, a = ("SELECT * FROM debriefs WHERE tmdb=?", (tmdb,)) if tmdb is not None else ("SELECT * FROM debriefs", ())
    with connect() as con:
        return [{**dict(r), "scores": json.loads(r["scores"]), "tags": json.loads(r["tags"])}
                for r in con.execute(q + " ORDER BY watched_on DESC, id DESC", a)]


def delete_debrief(did: int) -> bool:
    with connect(write=True, durable=True) as con:
        return con.execute("DELETE FROM debriefs WHERE id=?", (did,)).rowcount > 0


# ------------------------------------------------------------------------------------------ saved programmes
def save_program(kind: str, title: str, params: dict, items: list[dict]) -> int:
    now = time.time()
    with connect(write=True, durable=True) as con:
        pid = con.execute("INSERT INTO programs(kind, title, params, created, updated) VALUES(?,?,?,?,?)",
                          (kind, title, json.dumps(params), now, now)).lastrowid
        con.executemany("INSERT INTO program_items(program_id, pos, tmdb, gap_min, link) VALUES(?,?,?,?,?)",
                        [(pid, n, i["tmdb"], i.get("gap_min") or 0, json.dumps(i.get("link") or {})) for n, i in enumerate(items)])
    return pid


def programs() -> list[dict]:
    with connect() as con:
        out = [{**dict(r), "params": json.loads(r["params"]), "items": []} for r in con.execute("SELECT * FROM programs ORDER BY id DESC")]
        by = {p["id"]: p for p in out}
        for r in con.execute("SELECT * FROM program_items ORDER BY program_id, pos"):
            by[r["program_id"]]["items"].append({**dict(r), "link": json.loads(r["link"])})
        return out


def delete_program(pid: int) -> bool:
    with connect(write=True, durable=True) as con:
        return con.execute("DELETE FROM programs WHERE id=?", (pid,)).rowcount > 0
