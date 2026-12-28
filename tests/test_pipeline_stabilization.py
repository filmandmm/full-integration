"""Deterministic tests for the pipeline-stabilization workstreams:
  1. Infohash Control Plane: orphan private reclamation, safety law, deduplication, public orphan reclamation,
     oldest-first queue nudge, and live torbox_slots telemetry.
  2. Lane-Aware Autopilot: does not freeze on local copies/scans/seeding; media-drive disk guard.
  3. Dynamic queue concurrency messages at API time.
  4. Localhost-only graceful shutdown (POST /api/shutdown + `cinema stop`) exiting cleanly with code 0 within 5 s.
  5. Legacy unrecoverable seeding audit triage, CSV/Text export, and acknowledgement without hiding active issues.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from cinema import cli, config, nextup, server, taste
from cinema.acquire import autopilot, hold, home, jobs, store
from cinema.acquire.settings import AcquireSettings
from tests.test_home import Client, on_disk, pc, torrent  # noqa: F401
from tests.test_queue import q  # noqa: F401


# ------------------------------------------------------------------ 1. Control Plane & Infohash Reclamation

class _FakeTB:
    def __init__(self, active_rows, queued_rows=None, refuse_after=None):
        self.active_rows = [dict(r) for r in active_rows]
        self.queued_rows = [dict(r) for r in (queued_rows or [])]
        self.refuse_after = refuse_after
        self.ops = []
        self.started = []

    def mylist(self):
        return [dict(r) for r in self.active_rows]

    def queued(self):
        return [dict(r) for r in self.queued_rows]

    def control(self, tid, op):
        self.ops.append((tid, op))
        for r in self.active_rows:
            if r["id"] == tid and op == "stop_seeding":
                r["active"] = False

    def start_queued(self, qid):
        if self.refuse_after is not None and len(self.started) >= self.refuse_after:
            raise RuntimeError("TorBox: ACTIVE_LIMIT no free slots")
        self.started.append(qid)


class _FakeQbit:
    def __init__(self, rows, trackers_by_hash):
        self._rows = rows
        self._tr = trackers_by_hash

    def all_torrents(self):
        return [dict(r) for r in self._rows]

    def mine(self):
        return self.all_torrents()

    def trackers(self, h):
        return list(self._tr.get(h.lower(), []))


def test_control_plane_reclaims_orphan_private_dedups_and_enforces_safety_law(monkeypatch, tmp_path):
    """Orphan private seed verified 100% + working in qBit IS freed even with zero local job rows and all runners busy.
    Unverified private seeds (tracker failing or progress < 1.0) are NEVER freed. Duplicates are deduplicated."""
    s = AcquireSettings()
    s.torbox_key = "test-tb-key"
    s.torbox_slots = 10
    s.qbit_url = "http://127.0.0.1:8080"
    s.movies_dir = str(tmp_path / "Movies")
    Path(s.movies_dir).mkdir()
    pub_file = Path(s.movies_dir) / "Public Film (2000)" / "Public.Film.2000.mkv"
    pub_file.parent.mkdir()
    pub_file.write_bytes(b"v" * 4096)

    # Simulate all copy workers busy (runners saturated) — Control Plane must still run independently
    monkeypatch.setattr(jobs, "_RUNNERS", [jobs.MAX_RUNNERS])
    monkeypatch.setattr(jobs, "load", lambda: s)
    monkeypatch.setattr(home, "load", lambda: s)

    h_ok = "a" * 40          # orphan private torrent verified 100% + working in qBit -> MUST FREE
    h_bad_tr = "b" * 40      # orphan private torrent in qBit 100% but tracker failing -> NEVER FREE
    h_inc = "c" * 40         # orphan private torrent in qBit at 95% -> NEVER FREE
    h_dup = "d" * 40         # duplicate active private torrent (not in qBit) -> FREE DUPLICATE ONLY, KEEP SURVIVOR
    h_pub = "e" * 40         # orphan finished public torrent whose file is verified on disk -> FREE (0s hold)

    tb = _FakeTB(
        active_rows=[
            {"id": 101, "hash": h_ok.upper(), "name": "Cross of Iron (1977)", "active": True, "private": True,
             "download_finished": True, "progress": 1.0, "ratio": 0.1},
            {"id": 102, "hash": h_bad_tr, "name": "Protected Failing Tracker", "active": True, "private": True,
             "download_finished": True, "progress": 1.0, "ratio": 0.1},
            {"id": 103, "hash": h_inc, "name": "Protected Incomplete", "active": True, "private": True,
             "download_finished": True, "progress": 1.0, "ratio": 0.1},
            {"id": 104, "hash": h_dup, "name": "The Night Comes for Us", "active": True, "private": True,
             "download_finished": True, "progress": 1.0, "ratio": 0.1},
            {"id": 105, "hash": h_dup, "name": "The Night Comes for Us", "active": True, "private": True,
             "download_finished": True, "progress": 1.0, "ratio": 0.1},
            {"id": 106, "hash": h_pub, "name": "Public Film 2000", "active": True, "private": False,
             "download_finished": True, "progress": 1.0, "files": [{"name": "Public.Film.2000.mkv", "size": 4096}]},
            {"id": 107, "hash": "f" * 40, "name": "Active Download", "active": True, "private": False,
             "download_finished": False, "progress": 0.42},
        ],
        queued_rows=[
            {"id": 502, "hash": "2" * 40, "name": "Newer Queued", "created_at": "2026-12-22T12:00:00Z"},
            {"id": 501, "hash": "1" * 40, "name": "Oldest Queued", "created_at": "2026-12-22T11:00:00Z"},
        ],
    )
    qb = _FakeQbit(
        rows=[
            {"hash": h_ok, "name": "Cross of Iron", "progress": 1.0, "state": "stalledUP"},
            {"hash": h_bad_tr, "name": "Protected Failing Tracker", "progress": 1.0, "state": "stalledUP"},
            {"hash": h_inc, "name": "Protected Incomplete", "progress": 0.95, "state": "downloading"},
        ],
        trackers_by_hash={
            h_ok: [{"url": "** [DHT] **", "status": 0}, {"url": "https://trk.example/a", "status": 2, "msg": "working"}],
            h_bad_tr: [{"url": "https://trk.example/b", "status": 4, "msg": "unregistered"}],
            h_inc: [{"url": "https://trk.example/c", "status": 2, "msg": ""}],
        },
    )

    res = jobs.control_plane_tick(tb=tb, q=qb, s=s)
    stopped_ids = {tid for tid, op in tb.ops if op == "stop_seeding"}
    assert 101 in stopped_ids                 # orphan private verified in qBit -> freed
    assert 105 in stopped_ids                 # duplicate entry -> freed
    assert 104 not in stopped_ids             # surviving private entry -> protected
    assert 102 not in stopped_ids             # tracker not working -> NEVER freed
    assert 103 not in stopped_ids             # qBit progress < 0.9999 -> NEVER freed
    assert 106 in stopped_ids                 # finished public orphan on disk -> freed
    assert 107 not in stopped_ids             # active download -> untouched

    # Oldest queued TorBox item nudged first, then newer queued item
    assert tb.started == [501, 502]

    # Live torbox_slots telemetry is populated and accurately classified
    tel = res["telemetry"]
    assert tel["limit"] == 10
    assert tel["active_count"] == 4           # 102, 103, 104, 107 remain active
    assert tel["freed_last"] == 3             # 101, 105, 106 freed
    by_id = {sl["id"]: sl for sl in tel["slots"]}
    assert by_id[101]["classification"] == "verified_reclaimable" and by_id[101]["matched_in_qbit"] is True
    assert by_id[102]["classification"] == "legacy_private_seed" and by_id[102]["qbit_working"] is False
    assert by_id[105]["classification"] == "duplicate"
    assert by_id[107]["classification"] == "downloading"
    assert by_id[501]["classification"] == "queued"


def test_control_plane_nudge_stops_cleanly_on_first_refusal(monkeypatch):
    s = AcquireSettings()
    s.torbox_key = "k"
    s.torbox_slots = 10
    monkeypatch.setattr(jobs, "load", lambda: s)
    tb = _FakeTB(
        active_rows=[],
        queued_rows=[
            {"id": 1, "hash": "1" * 40, "name": "One", "created_at": "2026-12-22T01:00:00Z"},
            {"id": 2, "hash": "2" * 40, "name": "Two", "created_at": "2026-12-22T02:00:00Z"},
            {"id": 3, "hash": "3" * 40, "name": "Three", "created_at": "2026-12-22T03:00:00Z"},
        ],
        refuse_after=1,
    )
    res = jobs.control_plane_tick(tb=tb, s=s)
    assert tb.started == [1]
    assert res["nudged"] == ["One"]


# ------------------------------------------------------------------ 2. Lane-Aware Autopilot & Disk Guard

def _ap_env(monkeypatch, tmp_path):
    lib = {"n": 20, "tmdb": set(), "watched": set(), "watched_keys": {}, "keys": set(),
           "countries": Counter(US=20), "decades": Counter(), "genres": Counter()}
    monkeypatch.setattr(autopilot, "STATE", tmp_path / "ap.json")
    monkeypatch.setattr(autopilot, "library", lambda force=False: lib)
    monkeypatch.setattr(autopilot, "_pages", lambda: [])
    monkeypatch.setattr(autopilot, "_pool", lambda: [
        {"id": 701, "t": "Fresh Film", "y": 1998, "mu": 4.5, "lo": 4.0, "hi": 5.0,
         "c": ["FR"], "g": ["Drama"], "l": "fr", "dir": ["Dir A"]}
    ])
    monkeypatch.setattr(autopilot, "_excluded_ids", lambda: set())
    monkeypatch.setattr(autopilot, "OLD", tmp_path / "old.json")
    monkeypatch.setattr(autopilot, "FILL", tmp_path / "fill.json")
    monkeypatch.setattr(autopilot, "_kind", lambda i: "Action")
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    monkeypatch.setattr(taste, "load", lambda: {"rules": [], "bad": [], "updated": None})
    monkeypatch.setattr(taste, "features", lambda i: set())
    from cinema import guide
    monkeypatch.setattr(guide, "load", lambda: {"recs": {}, "avoid": {}})
    return lib


def test_autopilot_does_not_freeze_on_copying_scanning_or_seeding_films(monkeypatch, tmp_path):
    """10 finished-at-TorBox local copies/scans/completed seeding items + 1 active TorBox download must NOT freeze
    Autopilot at 'waiting: 10 autopilot download(s) on the way'."""
    _ap_env(monkeypatch, tmp_path)
    s = AcquireSettings()
    s.torbox_key = s.plex_token = "x"
    s.movies_dir = str(tmp_path / "Movies")
    s.torbox_slots = 10
    s.max_private_downloads = 4
    Path(s.movies_dir).mkdir()
    monkeypatch.setattr(autopilot, "load", lambda: s)
    monkeypatch.setattr(autopilot, "_free_gb", lambda: 5000.0)
    monkeypatch.setattr(autopilot, "_used_tb", lambda: 1.0)
    monkeypatch.setattr(autopilot, "_coming_tb", lambda: 0.05)

    # 10 autopilot jobs already finished on TorBox (copying to PC / scanning / done & seeding) + 1 active on TorBox
    fake_jobs = [
        *[{"id": f"cp{i}", "tmdb": 100 + i, "status": "downloading"} for i in range(6)],   # TorBox finished, copying to PC
        *[{"id": f"sc{i}", "tmdb": 200 + i, "status": "scanning"} for i in range(2)],      # Plex scanning
        *[{"id": f"dn{i}", "tmdb": 300 + i, "status": "done", "home_hash": f"{i:040x}"} for i in range(2)],  # seeding
        {"id": "tb0", "tmdb": 400, "status": "torbox"},                                    # 1 genuinely active download
    ]
    monkeypatch.setattr(jobs, "list_jobs", lambda: fake_jobs)
    submitted = []
    monkeypatch.setattr(jobs, "submit", lambda tid, *a, **k: submitted.append(tid) or {"id": "new1"})

    st = autopilot.update_settings({"enabled": True, "shelf": 50, "max_active": 4, "min_free_gb": 1000})
    st["history"] = [{"tmdb": j["tmdb"], "job": j["id"], "t": time.time()} for j in fake_jobs]
    autopilot._write(st)

    lanes = autopilot.in_flight_lanes(st, fake_jobs, s)
    assert lanes["torbox_downloading"] == 1
    assert lanes["finishing_local"] == 8      # 6 copying + 2 scanning (done isn't ACTIVE)
    assert lanes["has_capacity"] is True

    msg = autopilot.step()
    assert "adding Fresh Film" in msg and submitted == [701]


def test_autopilot_lane_capacity_allows_work_when_either_lane_is_open(monkeypatch, tmp_path):
    _ap_env(monkeypatch, tmp_path)
    s = AcquireSettings()
    s.torbox_key = s.plex_token = "x"
    s.qbit_url = "http://127.0.0.1:8080"
    s.movies_dir = str(tmp_path / "Movies")
    s.torbox_slots = 10
    s.max_private_downloads = 4
    Path(s.movies_dir).mkdir()
    monkeypatch.setattr(autopilot, "load", lambda: s)
    monkeypatch.setattr(autopilot, "_free_gb", lambda: 5000.0)
    monkeypatch.setattr(autopilot, "_used_tb", lambda: 1.0)
    monkeypatch.setattr(autopilot, "_coming_tb", lambda: 0.05)

    # TorBox lane full (4/4), private qBittorrent download lane open (0/4) -> schedules
    tb_full = [{"id": f"t{i}", "tmdb": 10 + i, "status": "torbox"} for i in range(4)]
    monkeypatch.setattr(jobs, "list_jobs", lambda: tb_full)
    submitted = []
    monkeypatch.setattr(jobs, "submit", lambda tid, *a, **k: submitted.append(tid) or {"id": "new1"})
    st = autopilot.update_settings({"enabled": True, "shelf": 50, "max_active": 4, "min_free_gb": 1000})
    st["history"] = [{"tmdb": j["tmdb"], "job": j["id"], "t": time.time()} for j in tb_full]
    autopilot._write(st)
    assert "adding Fresh Film" in autopilot.step() and submitted == [701]

    # Now BOTH lanes full (4 torbox + 4 qBittorrent active downloads) -> waits
    both_full = tb_full + [{"id": f"p{i}", "tmdb": 20 + i, "status": "downloading", "home_hash": f"{i:040x}"} for i in range(4)]
    monkeypatch.setattr(jobs, "list_jobs", lambda: both_full)
    st["history"] = [{"tmdb": j["tmdb"], "job": j["id"], "t": time.time()} for j in both_full]
    autopilot._write(st)
    submitted.clear()
    msg = autopilot.step()
    assert msg.startswith("waiting: 8 autopilot download(s) on the way") and submitted == []


def test_disk_free_checks_always_target_media_drive_not_db_drive(monkeypatch, tmp_path):
    inspected = []
    media = tmp_path / "MediaVolume" / "Movies"
    media.mkdir(parents=True)
    db_ssd = tmp_path / "C_SSD" / "cinema.db"
    monkeypatch.setenv("CINEMA_DB_PATH", str(db_ssd))
    s = AcquireSettings()
    s.movies_dir = str(media)
    s.min_free_gb = 1000.0
    monkeypatch.setattr(autopilot, "load", lambda: s)
    monkeypatch.setattr(jobs, "load", lambda: s)

    def fake_usage(path):
        inspected.append(str(path))
        return SimpleNamespace(free=2500 * 1e9, used=500 * 1e9, total=3000 * 1e9)

    monkeypatch.setattr(autopilot.shutil, "disk_usage", fake_usage)
    monkeypatch.setattr(jobs.shutil, "disk_usage", fake_usage)
    assert autopilot._free_gb() == pytest.approx(2500.0)
    assert jobs._room(s) == pytest.approx(1500 * 1e9)
    assert len(inspected) == 2
    for p in inspected:
        assert "C_SSD" not in p


# ------------------------------------------------------------------ 3. Dynamic Queue Messages

def test_dynamic_queue_messages_replace_stale_frozen_strings(q, monkeypatch):  # noqa: F811
    monkeypatch.setattr(jobs, "TB_MAX", None)
    monkeypatch.setenv("TORBOX_SLOTS", "10")
    q("old_wait", status="adding", msg="queued here: 3 downloads run at a time",
      log=["12:00:00 queued here: 3 downloads run at a time"])
    q("old_copy", status="downloading", msg="queued here: 3 downloads run at a time",
      log=["12:00:00 queued here: 3 downloads run at a time"])
    by = {j["id"]: j for j in jobs.list_jobs()}
    assert by["old_wait"]["live_msg"] == "queued here: 10 TorBox downloads run at a time"
    assert by["old_wait"]["msg"] == "queued here: 10 TorBox downloads run at a time"
    assert by["old_copy"]["live_msg"] == "copying to your PC"


# ------------------------------------------------------------------ 4. Localhost Graceful Shutdown

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_graceful_shutdown_via_cinema_stop_exits_zero_within_5_seconds(tmp_path):
    """Spins up a real `python -m cinema serve` subprocess in an isolated temp CINEMA_HOME with CINEMA_NO_DOTENV=1,
    sends `cinema stop` (POST /api/shutdown), and verifies clean exit code 0 in under 5 seconds — no live services."""
    port = _free_port()
    scrub = {
        "CINEMA_TOKEN", "CINEMA_DB_PATH", "TORBOX_API_KEY", "PLEX_TOKEN", "PLEX_URL",
        "PLEX_MOVIES_DIR", "PROWLARR_URL", "PROWLARR_API_KEY", "SEEDPOOL_API_KEY",
        "TMDB_API_KEY", "OPENSUBTITLES_API_KEY", "QBIT_URL", "NTFY_TOPIC", "LETTERBOXD_USER",
    }
    env = {k: v for k, v in os.environ.items() if k not in scrub}
    env.update({"CINEMA_HOME": str(tmp_path), "CINEMA_NO_DOTENV": "1", "PYTHONUNBUFFERED": "1",
                "QBIT_URL": "", "NTFY_TOPIC": ""})
    proc = subprocess.Popen(
        [sys.executable, "-m", "cinema", "serve", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(config.ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        # Wait for server to answer /api/status
        deadline = time.time() + 15.0
        up = False
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                pytest.fail(f"server exited early ({proc.returncode}): {out}\n{err}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1) as r:
                    if r.status == 200:
                        up = True
                        break
            except Exception:
                time.sleep(0.15)
        assert up, "test server did not start in time"

        t0 = time.time()
        rc = cli.main(["stop", "--host", "127.0.0.1", "--port", str(port), "--timeout", "5"])
        assert rc == 0
        code = proc.wait(timeout=5.0)
        elapsed = time.time() - t0
        assert code == 0
        assert elapsed < 5.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_shutdown_endpoint_refuses_non_localhost_client(monkeypatch):
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    monkeypatch.setattr(server, "request_shutdown", lambda srv=None: pytest.fail("must not shut down"))
    sent = []

    class DummyHandler(server.Handler):
        def __init__(self):
            self.path = "/api/shutdown"
            self.client_address = ("100.64.0.99", 54321)      # remote Tailscale IP
            self.headers = {"Content-Type": "application/json", "Content-Length": "2", "Host": "127.0.0.1:8765"}
            self.rfile = __import__("io").BytesIO(b"{}")

        def _json(self, code, obj):
            sent.append((code, obj))

    DummyHandler().do_POST()
    assert sent == [(403, {"error": "shutdown is localhost-only"})]


# ------------------------------------------------------------------ 5. Legacy Audit Triage & Endpoints

def test_legacy_audit_splits_missing_vs_recoverable_and_acks_without_hiding_active(pc, monkeypatch):  # noqa: F811
    rows = [
        {"hash": "1" * 40, "name": "Missing Old Film 1985", "size": 1000, "private": True, "ratio": 0.1,
         "download_finished": True, "active": False, "files": [{"name": "Missing.mkv", "size": 1000}]},
        {"hash": "2" * 40, "name": "Pruned Film 1990", "size": 2000, "private": True, "ratio": 0.1,
         "download_finished": True, "active": False, "files": [{"name": "Pruned.mkv", "size": 2000}]},
        {"hash": "3" * 40, "name": "Recoverable Film 2001", "size": 3000, "private": True, "ratio": 0.1,
         "download_finished": True, "active": False, "files": [{"name": "Rec.mkv", "size": 3000}]},
    ]
    home._note("1" * 40, "the film isn't on this PC any more", "Missing Old Film 1985")
    home._note("2" * 40, "the tracker doesn't list this release any more", "Pruned Film 1990")
    home._note("3" * 40, "checking the file took too long", "Recoverable Film 2001")
    tb = SimpleNamespace(mylist=lambda: rows)
    monkeypatch.setattr("cinema.acquire.plex.Plex.sections", lambda self: [])
    home.repay(pc.s, tb, pc.c)

    audit = home.legacy_audit()
    assert [x["hash"] for x in audit["legacy_audit"]] == ["1" * 40, "2" * 40]
    assert [x["hash"] for x in audit["active_recoverable"]] == ["3" * 40]
    assert "tracker,title,infohash,reason,acknowledged" in audit["checklist_csv"]
    assert "Missing Old Film 1985" in audit["checklist_csv"] and ("1" * 40) in audit["checklist_text"]

    # Serve HTTP endpoints and verify GET + CSV export + POST ack
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/api/seeding/legacy-audit", timeout=5) as r:
            d = json.loads(r.read())
        assert d["unacknowledged_count"] == 2 and len(d["active_recoverable"]) == 1

        with urllib.request.urlopen(f"{base}/api/seeding/legacy-audit?format=csv", timeout=5) as r:
            csv_body = r.read().decode("utf-8")
        assert "Missing Old Film 1985" in csv_body and "Pruned Film 1990" in csv_body

        req = urllib.request.Request(
            f"{base}/api/seeding/legacy-audit/ack",
            data=json.dumps({"all": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": base},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            after = json.loads(r.read())
        assert after["unacknowledged_count"] == 0 and after["acknowledged_count"] == 2
        assert len(after["active_recoverable"]) == 1

        # Active recoverable issue MUST STILL surface in live status["unpaid"] & status["active_recoverable"]
        st = home.status()
        assert st["legacy_audit_count"] == 0 and st["legacy_ack_count"] == 2
        assert [u["name"] for u in st["unpaid"]] == ["Recoverable Film 2001"]
        assert [u["name"] for u in st["active_recoverable"]] == ["Recoverable Film 2001"]
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------ 6. Max-Throughput Fixes

def test_control_plane_syncs_runnerless_torbox_jobs_and_promotes_ready_ones(q, monkeypatch):  # noqa: F811
    """Even when runners are saturated, control_plane_tick attaches torbox_id/progress to status='torbox' jobs and
    immediately promotes finished TorBox items to status='downloading' + starts them."""
    s = AcquireSettings()
    s.torbox_key = "k"
    s.torbox_slots = 10
    monkeypatch.setattr(jobs, "load", lambda: s)
    started = []
    monkeypatch.setattr(jobs, "start", lambda jid, now=False: started.append((jid, now)) or True)

    j_dl = q("mars", title="Mars Express", status="torbox", torbox_id=None, torbox_hash="a" * 40, progress=0.0)
    j_done = q("done1", title="Finished Film", status="torbox", torbox_id=None, torbox_hash="b" * 40, progress=0.0)
    tb = _FakeTB(active_rows=[
        {"id": 901, "hash": "a" * 40, "name": "Mars.Express", "active": True, "private": False,
         "download_finished": False, "progress": 0.80, "download_state": "downloading"},
        {"id": 902, "hash": "b" * 40, "name": "Finished.Film", "active": True, "private": False,
         "download_finished": True, "progress": 1.0, "files": [{"id": 1, "name": "f.mkv", "size": 5000}]},
    ])
    res = jobs.control_plane_tick(tb=tb, s=s)
    assert j_dl["torbox_id"] == 901 and j_dl["progress"] == pytest.approx(0.4)
    assert j_done["status"] == "downloading" and j_done["torbox_id"] == 902 and j_done["files"]
    assert res["promoted"] == ["Finished Film"]
    assert started == [("done1", True)]


def test_lane_priority_puts_torbox_copies_and_nearly_done_films_first(q, monkeypatch):  # noqa: F811
    monkeypatch.setattr(jobs, "_LANES", [])
    q("priv_zero", status="downloading", home_hash="1" * 40, progress=0.0)
    q("priv_high", status="downloading", home_hash="2" * 40, progress=0.75)
    q("tb_copy", status="downloading", torbox_id=55, progress=0.5)
    q("priv_mid", status="downloading", home_hash="3" * 40, progress=0.31)
    for jid in ("priv_zero", "priv_mid", "priv_high", "tb_copy"):
        jobs._enter_lane(jid)
    assert jobs._LANES == ["tb_copy", "priv_high", "priv_mid", "priv_zero"]
    jobs._step_aside(jobs._JOBS["tb_copy"])
    assert jobs._LANES[0] == "priv_high" and jobs._LANES[-1] == "tb_copy"


def test_tend_restarts_almost_complete_stopped_takeover_seed(pc):  # noqa: F811
    """Regression: a repay() takeover missing < 5% extras left in stoppedDL (e.g. 99.99% with 1.4 MB left) must be
    started by home.tend() so it finishes its extra, starts seeding, and frees its TorBox slot."""
    h = "9" * 40
    pc.c.t[h] = {"hash": h, "name": "The Night Comes for Us 2018", "state": "stoppedDL",
                 "progress": 0.99992, "amount_left": 1_426_166, "ratio": 0.0, "seeding_time": 0, "completion_on": 0}
    home.tend(pc.c, pc.s)
    assert ("start", h) in pc.c.log


# ------------------------------------------------------------------ 7. Whole-System Efficiency Upgrades

def test_autopilot_applies_backpressure_when_private_backlog_reaches_2x_limit(monkeypatch, tmp_path):
    """When private downloads pile up to >= 2x max_private_downloads (e.g. 8/4), Autopilot pauses admission even if
    TorBox has open slots, preventing unbounded overnight private backlog growth."""
    _ap_env(monkeypatch, tmp_path)
    s = AcquireSettings()
    s.torbox_key = s.plex_token = "x"
    s.qbit_url = "http://127.0.0.1:8080"
    s.movies_dir = str(tmp_path / "Movies")
    s.torbox_slots = 10
    s.max_private_downloads = 4
    Path(s.movies_dir).mkdir()
    monkeypatch.setattr(autopilot, "load", lambda: s)

    st = autopilot.update_settings({"enabled": True, "shelf": 100, "max_active": 10})
    seven_priv = [{"id": f"p{i}", "tmdb": 10 + i, "status": "downloading", "home_hash": f"{i:040x}"} for i in range(7)]
    st["history"] = [{"tmdb": j["tmdb"], "job": j["id"], "t": time.time()} for j in seven_priv]
    lanes7 = autopilot.in_flight_lanes(st, seven_priv, s)
    assert lanes7["private_backpressure"] is False and lanes7["torbox_open"] is True and lanes7["has_capacity"] is True

    eight_priv = seven_priv + [{"id": "p7", "tmdb": 17, "status": "downloading", "home_hash": "7" * 40}]
    st["history"] = [{"tmdb": j["tmdb"], "job": j["id"], "t": time.time()} for j in eight_priv]
    lanes8 = autopilot.in_flight_lanes(st, eight_priv, s)
    assert lanes8["private_backpressure"] is True and lanes8["has_capacity"] is False


def test_store_prune_incidents_bounds_table_size(tmp_path):
    db = tmp_path / "cinema.db"
    now = time.time()
    for i in range(30):
        store.add_incident(db, {"t": now - i * 60, "findings": [{"key": "down"}]})
    store.add_incident(db, {"t": now - 60 * 86400, "findings": [{"key": "ancient"}]})
    dropped = store.prune_incidents(db, keep=10, max_age_days=30)
    assert dropped == 21
    remaining = store.incidents(db, limit=100)
    assert len(remaining) == 10 and all(r["findings"][0]["key"] != "ancient" for r in remaining)
    store.checkpoint(db)


def test_backup_archives_live_db_when_cinema_db_path_is_set(tmp_path, monkeypatch):
    import zipfile
    from cinema import backup
    home_dir = tmp_path / "app"
    state_dir = home_dir / "data" / "state"
    export_dir = home_dir / "data" / "raw" / "export"
    ssd_db = tmp_path / "ssd" / "cinema.db"
    state_dir.mkdir(parents=True)
    export_dir.mkdir(parents=True)
    # Seed stale DB on D: (1 job) and live DB on SSD (2 jobs)
    stale_db = state_dir / "cinema.db"
    store.save_job(stale_db, {"id": "old", "tmdb": 1, "status": "done", "created": 1, "updated": 1})
    store.save_job(ssd_db, {"id": "old", "tmdb": 1, "status": "done", "created": 1, "updated": 1})
    store.save_job(ssd_db, {"id": "fresh", "tmdb": 2, "status": "done", "created": 2, "updated": 2})
    store.close_all()

    monkeypatch.setattr(config, "PATHS", SimpleNamespace(state=state_dir, export=export_dir))
    monkeypatch.setattr(backup, "PATHS", config.PATHS)
    monkeypatch.setattr(backup, "HOME", home_dir)
    monkeypatch.setenv("CINEMA_DB_PATH", str(ssd_db))

    out_dir = tmp_path / "backups"
    zpath = backup.run(d=out_dir)
    with zipfile.ZipFile(zpath) as z:
        extracted = tmp_path / "restored.db"
        extracted.write_bytes(z.read("data/state/cinema.db"))
    import sqlite3
    con = sqlite3.connect(str(extracted))
    try:
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    finally:
        con.close()


def test_plexhealth_distinguishes_system_drive_from_movies_drive(monkeypatch):
    from cinema import plexhealth
    s = AcquireSettings()
    s.movies_dir = r"D:\Movies"
    monkeypatch.setattr("cinema.acquire.settings.load", lambda: s)
    snap = {"plex_up": True, "sessions": [], "server": {}, "tailscale": [], "downloads": [],
            "pc": {"drives": [{"drive": "C:\\", "free_gb": 25.0}, {"drive": "D:\\", "free_gb": 40.0}]}}
    findings = {f["key"]: f for f in plexhealth.diagnose(snap)}
    assert "isn't your Add to Plex download drive" in findings["disk:C:\\"]["why"]
    assert "Add to Plex and autopilot stop downloading" in findings["disk:D:\\"]["why"]


def test_torbox_stall_guard_persists_stall_since_and_swaps_dead_zero_percent_at_20_min(q, monkeypatch):  # noqa: F811
    """A zero-progress TorBox torrent whose stall_since predates a restart (>20 min) swaps immediately even if it
    reports a ghost seeder with 0 B/s."""
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))
    c1 = {"title": "Dead.Release", "hash": "1" * 40, "magnet": "magnet:?xt=urn:btih:" + "1" * 40}
    c2 = {"title": "Good.Release", "hash": "2" * 40, "magnet": "magnet:?xt=urn:btih:" + "2" * 40}
    j = q("st1", status="torbox", torbox_id=501, torbox_hash="1" * 40, chosen=c1, candidates=[c1, c2],
          stall_since=time.time() - 25 * 60, _nudged=True)
    stopped = []

    class TB:
        def mylist(self):
            return []

        def info(self, tid):
            if tid == 501:
                return {"id": 501, "hash": "1" * 40, "progress": 0.0, "seeds": 2, "download_speed": 0,
                        "download_state": "metaDL", "download_finished": False}
            return {"id": 502, "hash": "2" * 40, "progress": 1.0, "download_finished": True,
                    "download_present": True, "files": [{"id": 1, "name": "f.mkv", "size": 5000}]}

        def control(self, tid, op):
            stopped.append((tid, op))

        def add(self, **kw):
            return {"torrent_id": 502, "hash": "2" * 40}

    s = AcquireSettings()
    s.stall_hours = 3.0
    s.wait_hours = 24.0
    jobs._torbox(j, s, TB())
    assert (501, "stop_seeding") in stopped
    assert j["torbox_id"] == 502 and j["status"] == "downloading"


def _lost_files_tb(calls, then=None):
    """TorBox reporting torrent 601 finished but with no files in storage ("stalled (no seeds)"); 602 is ready."""
    class TB:
        def mylist(self):
            return []

        def info(self, tid):
            if tid == 601:
                calls.append("info601")
                if then and len(calls) > 1:
                    raise then
                return {"id": 601, "hash": "6" * 40, "progress": 1, "download_speed": 0,
                        "download_state": "stalled (no seeds)", "download_finished": True,
                        "download_present": False, "files": []}
            return {"id": 602, "hash": "7" * 40, "progress": 1.0, "download_finished": True,
                    "download_present": True, "files": [{"id": 1, "name": "f.mkv", "size": 5000}]}

        def control(self, tid, op):
            calls.append((tid, op))

        def add(self, **kw):
            return {"torrent_id": 602, "hash": "7" * 40}
    return TB()


def test_torbox_finished_without_files_swaps_after_grace_without_nudging(q, monkeypatch):  # noqa: F811
    """TorBox said finished but never stored the files: after LOST_FILES_MIN it is swapped to the next release
    instead of waiting stall_hours, and the pointless reannounce/resume is skipped."""
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))
    c1 = {"title": "Lost.Release", "hash": "6" * 40, "magnet": "magnet:?xt=urn:btih:" + "6" * 40}
    c2 = {"title": "Good.Release", "hash": "7" * 40, "magnet": "magnet:?xt=urn:btih:" + "7" * 40}
    j = q("lf1", status="torbox", torbox_id=601, torbox_hash="6" * 40, chosen=c1, candidates=[c1, c2],
          stall_since=time.time() - (jobs.LOST_FILES_MIN + 5) * 60)
    calls = []
    s = AcquireSettings()
    s.stall_hours = 6.0
    s.wait_hours = 24.0
    jobs._torbox(j, s, _lost_files_tb(calls))
    assert (601, "stop_seeding") in calls
    assert not any(isinstance(c, tuple) and c[1] in ("reannounce", "resume") for c in calls)
    assert "6" * 40 in j["stalled"]
    assert j["torbox_id"] == 602 and j["status"] == "downloading"


def test_torbox_finished_without_files_waits_out_grace_and_says_why(q, monkeypatch):  # noqa: F811
    """Inside the grace period it is neither nudged nor swapped, and the queue says what TorBox is doing."""
    monkeypatch.setattr(jobs, "_upd", lambda job, **k: job.update(k))
    monkeypatch.setattr(jobs, "SHUTDOWN", SimpleNamespace(wait=lambda *_: False, is_set=lambda: False))
    c1 = {"title": "Lost.Release", "hash": "6" * 40, "magnet": "magnet:?xt=urn:btih:" + "6" * 40}
    j = q("lf2", status="torbox", torbox_id=601, torbox_hash="6" * 40, chosen=c1, candidates=[c1],
          stall_since=time.time() - 12 * 60)

    class Done(Exception):
        pass
    calls = []
    s = AcquireSettings()
    s.stall_hours = 6.0
    s.wait_hours = 24.0
    with pytest.raises(Done):
        jobs._torbox(j, s, _lost_files_tb(calls, then=Done()))
    assert calls == ["info601", "info601"]          # polled again, nothing stopped or nudged
    assert j["msg"] == jobs.LOST_FILES_MSG and j["status"] == "torbox"
