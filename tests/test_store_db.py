"""The state database: connection settings, CINEMA_DB_PATH and its one-time move."""
import sqlite3
from types import SimpleNamespace

from cinema import config
from cinema.acquire import store


def test_every_connection_uses_wal_and_waits_out_a_busy_drive(tmp_path):
    db = tmp_path / "cinema.db"
    with store.connect(db) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] >= 15000
        assert con.execute("PRAGMA temp_store").fetchone()[0] == 2          # MEMORY
        assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1         # NORMAL between durable commits
    assert store.info(db)["journal_mode"].lower() == "wal"


def _filled(path):
    store.save_job(path, {"id": "a", "tmdb": 1, "status": "done", "created": 1, "updated": 1})
    store.save_job(path, {"id": "b", "tmdb": 2, "status": "queued", "created": 2, "updated": 2})
    store.set_kv(path, "meta", "k", {"x": 1})
    store.close_all()


def test_migration_copies_every_row_and_leaves_the_original(tmp_path):
    src, dst = tmp_path / "old" / "cinema.db", tmp_path / "ssd" / "state.db"
    _filled(src)
    before = src.read_bytes()
    counts = store.migrate(src, dst)
    assert counts["jobs"] == 2 and counts["meta"] >= 1
    assert src.read_bytes() == before                                       # untouched
    con = sqlite3.connect(str(dst))
    try:
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    finally:
        con.close()
    assert not dst.with_name(dst.name + ".migrating").exists()


def test_cinema_db_path_moves_only_the_apps_own_database(tmp_path, monkeypatch):
    state, ssd = tmp_path / "state", tmp_path / "ssd" / "state.db"
    _filled(state / "cinema.db")
    monkeypatch.setattr(config, "PATHS", SimpleNamespace(state=state))
    monkeypatch.setenv("CINEMA_DB_PATH", str(ssd))
    assert store.db_for(state / "jobs.json") == ssd and ssd.exists()        # moved once, on first use
    assert (state / "cinema.db").exists()                                   # the original stays
    with store.connect(ssd) as con:
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    other = tmp_path / "elsewhere" / "jobs.json"
    assert store.db_for(other) == other.parent / "cinema.db"                # a test's own folder keeps its own
    store.close_all()


def test_without_cinema_db_path_nothing_moves(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PATHS", SimpleNamespace(state=tmp_path))
    monkeypatch.delenv("CINEMA_DB_PATH", raising=False)
    assert store.db_for(tmp_path / "jobs.json") == tmp_path / "cinema.db"


def test_a_sample_or_test_home_never_opens_the_live_database(tmp_path, monkeypatch):
    """2026-12-24: the shutdown test starts a server with CINEMA_HOME in a temp folder and drops CINEMA_DB_PATH, but
    .env is read again at import and put it back. That server opened the live database and ran the real queue."""
    state, live = tmp_path / "home" / "data" / "state", tmp_path / "ssd" / "state.db"
    monkeypatch.setattr(config, "PATHS", SimpleNamespace(state=state))
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    monkeypatch.setenv("CINEMA_DB_PATH", str(live))
    assert store.db_for(state / "jobs.json") == state / "cinema.db"
    assert not live.exists()
