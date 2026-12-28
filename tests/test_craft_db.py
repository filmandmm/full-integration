"""Craft Studio's own database: its rules, its isolation, and that the rating model can't see it."""
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest

from craft_world import craft_db  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def test_same_rules_as_the_queue_database(craft_db):
    with craft_db.connect() as con:
        got = {k: con.execute(f"PRAGMA {k}").fetchone()[0] for k in ("journal_mode", "synchronous", "busy_timeout", "foreign_keys")}
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert got == {"journal_mode": "wal", "synchronous": 1, "busy_timeout": 30000, "foreign_keys": 1}
    assert tables == {"meta", "media_files", "scans", "profiles", "debriefs", "programs", "program_items"}, "none of the queue's tables"


def test_a_failed_write_leaves_nothing_behind(craft_db):
    with pytest.raises(sqlite3.IntegrityError):
        craft_db.save_program("double_bill", "x", {}, [{"tmdb": 1}, {"tmdb": None}])
    assert craft_db.programs() == []


def test_the_moved_path_is_only_for_the_real_home(monkeypatch, tmp_path):
    from cinema import config
    from cinema.craft import db
    monkeypatch.setenv("CINEMA_CRAFT_DB_PATH", str(tmp_path / "elsewhere.sqlite"))
    monkeypatch.setattr(db, "FILE", db.PATHS.state / db.DB_NAME)
    monkeypatch.setattr(config, "HOME", config.ROOT)
    assert db.path() == tmp_path / "elsewhere.sqlite"
    monkeypatch.setattr(config, "HOME", tmp_path)
    assert db.path() == db.PATHS.state / db.DB_NAME, "a sample home never follows it to the live file"


def _files(db, size=5):
    db.upsert_files([{"path": "a.mkv", "tmdb": 1, "title": "A", "year": 2000, "size": size, "mtime_ns": 1}])
    return db.files()[0]["id"]


def test_a_scan_is_done_once_until_the_file_changes(craft_db):
    fid = _files(craft_db)
    assert craft_db.queue([fid], {"facts": 1}) == 1
    craft_db.save_scan(fid, "facts", "done", {"x": 1}, 1.0)
    assert craft_db.queue([fid], {"facts": 1}) == 0
    assert craft_db.queue([fid], {"facts": 2}) == 1, "a newer kind of scan runs again"
    craft_db.save_scan(fid, "facts", "done", {"x": 2}, 1.0)
    _files(craft_db, size=6)
    assert craft_db.queue([fid], {"facts": 2}) == 1
    assert craft_db.scans(fid)[0]["result"] is None, "what was read from the old file is gone"


def test_a_half_done_scan_carries_on_after_a_restart(craft_db):
    fid = _files(craft_db)
    craft_db.queue([fid], {"deep": 1})
    craft_db.save_scan(fid, "deep", "running", {"raw": {"next": 600}}, 0.4)
    craft_db.requeue_running()
    s = craft_db.next_scan(["facts", "deep"])
    assert (s["status"], s["result"], s["progress"]) == ("queued", {"raw": {"next": 600}}, 0.4)


def test_a_file_that_left_plex_is_not_listed_or_scanned(craft_db):
    fid = _files(craft_db)
    craft_db.queue([fid], {"facts": 1})
    craft_db.upsert_files([{"path": "b.mkv", "tmdb": 2, "size": 1, "mtime_ns": 1}])
    assert [f["path"] for f in craft_db.files()] == ["b.mkv"] and craft_db.next_scan(["facts"]) is None


@pytest.mark.parametrize("moved", [False, True])
def test_the_nightly_backup_copies_it_whole(craft_db, tmp_path, monkeypatch, moved):
    from dataclasses import replace
    from cinema import backup
    state = tmp_path / "home" / "data" / "state"
    state.mkdir(parents=True)
    (tmp_path / "ssd").mkdir()
    monkeypatch.setattr(craft_db, "FILE", state / "craft_lab.sqlite")
    if moved:
        monkeypatch.setattr(craft_db, "path", lambda: tmp_path / "ssd" / "mine.sqlite")
    craft_db.add_debrief({"tmdb": 7, "watched_on": "2026-01-02", "scores": {"sound_score": 4}, "tags": [], "note": ""})   # still in the WAL
    monkeypatch.setattr(backup, "PATHS", replace(backup.PATHS, state=state, export=tmp_path / "home" / "data" / "raw" / "export"))
    monkeypatch.setattr(backup, "HOME", tmp_path / "home")
    monkeypatch.setattr(backup, "MIN_FREE", 0)
    monkeypatch.setattr(backup, "_active_db", lambda: None)
    out = backup.run(tmp_path / "backups")
    with zipfile.ZipFile(out) as z:
        (name,) = z.namelist()
        assert name == "data/state/craft_lab.sqlite", "its usual place, wherever it was kept, and nobody's real files"
        z.extract(name, tmp_path / "x")
    con = sqlite3.connect(tmp_path / "x" / name)
    assert con.execute("SELECT tmdb FROM debriefs").fetchall() == [(7,)]
    con.close()


def test_the_rating_model_never_reads_craft_studio():
    """A debrief that reached training would leak a film's rating into its own prediction."""
    bad = re.compile(r"craft_lab|cinema\.craft|from \.+craft|import craft|\.craft\b")
    users = {p.relative_to(ROOT).as_posix() for p in (ROOT / "cinema").rglob("*.py") if "craft" not in p.parts and bad.search(p.read_text(encoding="utf-8"))}
    assert users <= {"cinema/server.py", "cinema/backup.py", "cinema/acquire/settings.py"}, users
