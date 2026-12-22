"""Every test gets its own state folder: the jobs queue, autopilot, watching and Plex-incident state (and the
SQLite database beside them) point at a fresh temp folder unless the test points them somewhere itself. The real
data/state/cinema.db is never opened by the test suite."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path_factory, monkeypatch):
    state = tmp_path_factory.mktemp("state")          # its own folder: tests that list tmp_path see only their files
    from cinema import plexhealth
    from cinema.acquire import autopilot, hold, jobs, notify, watching
    monkeypatch.setattr(jobs, "FILE", state / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    monkeypatch.setattr(jobs, "_RUNNERS", [0])
    monkeypatch.setattr(jobs, "_PENDING", [])
    monkeypatch.setattr(autopilot, "STATE", state / "autopilot.json")
    monkeypatch.setattr(watching, "FILE", state / "watching.json")
    monkeypatch.setattr(hold, "FILE", state / "hold.json")
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})
    monkeypatch.setattr(plexhealth, "INCIDENTS_FILE", state / "plex_incidents.jsonl")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)            # a real topic in .env must never get test alerts
    monkeypatch.setattr(notify, "_SENT", set())
    monkeypatch.setattr(notify, "_LAST", {})
    monkeypatch.setattr(jobs, "_MISSED", {})
    monkeypatch.setenv("BACKUP_DIR", str(state / "backups"))   # never the real backup folder
    yield
    from cinema.acquire import store
    store.close_all()
