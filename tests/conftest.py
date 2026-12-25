"""Complete test isolation: every test runs against isolated temp state, zero live .env credentials,
and zero access to live services (TorBox, Plex, qBittorrent, Prowlarr, or the running server on :8765)."""
from __future__ import annotations

import os
import urllib.parse
import urllib.request

import pytest

# Live .env / production keys scrubbed from every test run so tests never touch live queues, accounts, or history.
LIVE_ENV_KEYS = (
    "TORBOX_API_KEY",
    "PLEX_TOKEN",
    "PLEX_URL",
    "PLEX_MOVIES_DIR",
    "PLEX_MOVIES_DIR_ON_PLEX",
    "PLEX_SECTION_ID",
    "PROWLARR_URL",
    "PROWLARR_API_KEY",
    "PROWLARR_INDEXER_IDS",
    "SEEDPOOL_API_KEY",
    "TMDB_API_KEY",
    "OPENSUBTITLES_API_KEY",
    "OPENSUBTITLES_USERNAME",
    "OPENSUBTITLES_PASSWORD",
    "QBIT_URL",
    "QBIT_USERNAME",
    "QBIT_PASSWORD",
    "HOME_SEED_DIR",
    "CINEMA_DB_PATH",
    "NTFY_TOPIC",
    "CINEMA_TOKEN",
    "LETTERBOXD_USER",
    "MIN_FREE_GB",
)

# Live local service ports that automated tests must NEVER connect to.
BLOCKED_LOCAL_PORTS = {8765, 8080, 32400, 9696}

_REAL_URLOPEN = urllib.request.urlopen


def _guarded_urlopen(url, *args, **kwargs):
    target = url.full_url if hasattr(url, "full_url") else str(url)
    parsed = urllib.parse.urlsplit(target)
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"Offline test isolation blocked outbound request to {target!r}")
    if port in BLOCKED_LOCAL_PORTS:
        raise RuntimeError(f"Offline test isolation blocked request to live local service port {port}: {target!r}")
    return _REAL_URLOPEN(url, *args, **kwargs)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path_factory, monkeypatch):
    state = tmp_path_factory.mktemp("state")          # its own folder: tests that list tmp_path see only their files
    monkeypatch.setenv("CINEMA_NO_DOTENV", "1")
    for k in LIVE_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("QBIT_URL", "")
    monkeypatch.setenv("BACKUP_DIR", str(state / "backups"))
    monkeypatch.setattr(urllib.request, "urlopen", _guarded_urlopen)

    from cinema import config, plexhealth
    from cinema.acquire import autopilot, hold, home, jobs, notify, store, tier, watching
    from cinema.acquire import load as pc

    config.SHUTDOWN.clear()
    monkeypatch.setattr(jobs, "FILE", state / "plex_jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    monkeypatch.setattr(jobs, "_RUNNERS", [0])
    monkeypatch.setattr(jobs, "_PENDING", [])
    monkeypatch.setattr(jobs, "_LANES", [])
    monkeypatch.setattr(jobs, "_COOLDOWN", {})
    monkeypatch.setattr(jobs, "_COOLDOWN_N", {})
    monkeypatch.setattr(jobs, "_SPACE", {})
    monkeypatch.setattr(jobs, "_COPYING", set())
    monkeypatch.setattr(jobs, "_HOLD", set())
    monkeypatch.setattr(jobs, "_WAIT", {})
    monkeypatch.setattr(jobs, "_READY", set())
    monkeypatch.setattr(jobs, "_STOP", set())
    monkeypatch.setattr(jobs, "_PAUSE", set())
    monkeypatch.setattr(jobs, "_ACTIVE_RUN", {})
    monkeypatch.setattr(jobs, "_RUN_DONE", {})
    monkeypatch.setattr(jobs, "_MISSED", {})
    monkeypatch.setattr(jobs, "_SLOTS", {})
    monkeypatch.setattr(jobs, "_SLOTS_TELEMETRY", {})
    jobs._CONTROL_WAKE.clear()

    monkeypatch.setattr(pc, "_S", pc._fresh_state())
    monkeypatch.setattr(autopilot, "STATE", state / "autopilot.json")
    monkeypatch.setattr(autopilot, "FILL", state / "fill_list.json")
    monkeypatch.setattr(autopilot, "OLD", state / "old_drive.json")
    monkeypatch.setattr(watching, "FILE", state / "watching.json")
    monkeypatch.setattr(watching, "_S", {"t": 0.0, "title": "", "read": False, "thread": None})
    monkeypatch.setattr(hold, "FILE", state / "hold.json")
    monkeypatch.setattr(hold, "_S", {"at": 0.0, "read": False})
    monkeypatch.setattr(home, "_db", lambda: store.db_for(state / "home.json"))
    monkeypatch.setattr(home, "_S", home._fresh())
    monkeypatch.setattr(home, "_STOPPED_HERE", {})
    monkeypatch.setattr(plexhealth, "INCIDENTS_FILE", state / "plex_incidents.jsonl")
    monkeypatch.setattr(notify, "_SENT", set())
    monkeypatch.setattr(notify, "_LAST", {})
    # Keep the owner's real last watch and catalogue-derived tiering out of unrelated tests;
    # tests/test_follow_up.py and tests/test_tier.py restore them explicitly against synthetic fixtures.
    monkeypatch.setattr(autopilot, "follow_up", lambda st, lib, now=None: None)
    monkeypatch.setattr(tier, "facts", lambda tmdb: {})
    yield
    config.SHUTDOWN.clear()
    store.close_all()
