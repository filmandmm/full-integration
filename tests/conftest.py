"""Every test gets its own state folder: the jobs queue, autopilot, watching and Plex-incident state (and the
SQLite database beside them) point at a fresh temp folder unless the test points them somewhere itself. The real
data/state/cinema.db is never opened by the test suite."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path_factory, monkeypatch):
    state = tmp_path_factory.mktemp("state")          # its own folder: tests that list tmp_path see only their files
    from cinema import config, plexhealth
    from cinema.acquire import autopilot, hold, home, jobs, notify, store, tier, watching
    config.SHUTDOWN.clear()
    monkeypatch.setattr(jobs, "FILE", state / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    monkeypatch.setattr(jobs, "_RUNNERS", [0])
    monkeypatch.setattr(jobs, "_PENDING", [])
    monkeypatch.setattr(autopilot, "STATE", state / "autopilot.json")
    monkeypatch.setattr(watching, "FILE", state / "watching.json")
    monkeypatch.setattr(hold, "FILE", state / "hold.json")
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})
    monkeypatch.setattr(home, "_db", lambda: store.db_for(state / "home.json"))
    monkeypatch.setattr(home, "_S", home._fresh())
    monkeypatch.setattr(home, "_STOPPED_HERE", {})
    monkeypatch.setenv("QBIT_URL", "")                         # the owner's own qBittorrent is never touched
    monkeypatch.delenv("CINEMA_DB_PATH", raising=False)        # the real database is never moved by a test
    monkeypatch.setattr(plexhealth, "INCIDENTS_FILE", state / "plex_incidents.jsonl")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)            # a real topic in .env must never get test alerts
    monkeypatch.setattr(notify, "_SENT", set())
    monkeypatch.setattr(notify, "_LAST", {})
    monkeypatch.setattr(jobs, "_MISSED", {})
    monkeypatch.setattr(jobs, "_SLOTS", {})
    monkeypatch.setattr(jobs, "_SLOTS_TELEMETRY", {})
    jobs._CONTROL_WAKE.clear()
    monkeypatch.setenv("BACKUP_DIR", str(state / "backups"))   # never the real backup folder
    # the owner's real last watch (Letterboxd, Plex) would make every autopilot step rush its close matches; only
    # tests/test_follow_up.py turns it back on, with made-up films
    monkeypatch.setattr(autopilot, "follow_up", lambda st, lib, now=None: None)
    # nor do the owner's real catalogue, predictions and cinematographers pick a film's copy (tier.py); with no facts
    # every film gets the standard copy. tests/test_tier.py brings the real lookup back, with made-up films
    monkeypatch.setattr(tier, "facts", lambda tmdb: {})
    yield
    config.SHUTDOWN.clear()
    store.close_all()
