"""Complete test isolation: every test runs against isolated temp state, zero live .env credentials,
and zero access to live services (TorBox, Plex, qBittorrent, Prowlarr, or the running server on :8765)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import urllib.parse
import urllib.request
from pathlib import Path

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


# ---------------------------------------------------------------------------------------------- the sample viewer
# The recommender's paths are fixed when cinema.config is imported, so its pages run in a child process with CINEMA_HOME
# on a temp copy of the made-up viewer in tests/sample: never on the owner's own bundle, Letterboxd export or data/state.
SAMPLE = Path(__file__).resolve().parent / "sample"
REPO = SAMPLE.parent.parent


def run_in_sample(home: Path, code: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in LIVE_ENV_KEYS}
    env.update(CINEMA_HOME=str(home), CINEMA_NO_DOTENV="1")
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=REPO, env=env, capture_output=True,
                       text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="session")
def sample_pages(tmp_path_factory):
    """Every recommender page on the sample, worked out once for the whole run: straight from the modules, then
    through the server, plus what the directive invariants check. Most of each child run was the same cold start."""
    h = tmp_path_factory.mktemp("pages") / "sample"
    shutil.copytree(SAMPLE, h)
    return run_in_sample(h, """
        import json, threading, urllib.request
        import numpy as np
        from cinema import appetite, explore, genres, nextup, taste, territories
        emb = nextup._embeddings()
        nx = nextup.report()
        ds = explore.lanes("")
        gs = genres.summary()
        g1 = genres.one(gs["genres"][0]["g"])
        ids = [int(i) for i in emb["pool"]["ids"]]
        P = taste.pool_adjustments(ids)
        prof = {**taste.load(), **P}
        direct = {"last": nx["last"]["t"], "next": len(nx["items"]),
                  "flip_reasons": [i["why"] for i in nx["items"] if i.get("lane") == "flip"],
                  "next_ids": [i["id"] for i in nx["items"]], "lanes": len(ds["lanes"]),
                  "genres": len(gs["genres"]), "genre_items": len(g1.get("recs") or []),
                  "profile_keys": sorted(prof)}

        rows = lambda seed: [{"k": L.get("k"), "seen": bool(L.get("seen")), "ids": [x["id"] for x in L["items"]]}
                             for L in explore.lanes(seed)["lanes"]]
        pool = emb["pool"]
        _, rel = appetite.relative(pool["ids"], pool["E"], np.asarray(pool["mu"]))
        top300 = [int(pool["ids"][i]) for i in np.argsort(-rel)[:300]]
        lanes3 = rows("invariant3")
        top_row = next((L["ids"] for L in lanes3 if L["k"] == "top"), [])
        inv = {"seen": sorted(nextup._seen()), "rated": sorted(emb["rated"]), "vec": sorted(int(i) for i in emb["vec"]),
               "lanes": rows("invariant"), "lanes2": rows("invariant2"), "lanes4": rows("invariant4"),
               "top_coverage": territories.coverage(top_row), "watchlist": sorted(explore._watchlist()),
               "engaged": sorted(appetite.judgment().get("engaged", [])), "loved": sorted(appetite.model()["loved"]),
               "art_share": sum((nextup.register(i) or 0) < 0.4 for i in top300) / max(1, len(top300)),
               "next_last": (nx.get("last") or {}).get("id"),
               "next_items": [{"id": x["id"], "lane": x.get("lane")} for x in nx["items"]]}

        from cinema.server import Handler, _Server
        srv = _Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        served = {}
        for path in ("/data/bundle.json", "/api/next", "/api/discover", "/api/genres", "/api/taste"):
            with urllib.request.urlopen(base + path, timeout=300) as r:
                served[path] = [r.status, len(json.loads(r.read()))]
        srv.shutdown()
        print(json.dumps({"direct": direct, "served": served, "inv": inv}, default=int))
    """)
