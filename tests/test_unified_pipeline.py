"""Comprehensive regression tests for the unified pipeline architecture:
  1. Single authoritative storage accounting (1 TB floor, NTFS/partial deduction, committed vs speculative, zero double-count).
  2. Dual-pool lane scheduling & non-starvation (TorBox vs qBittorrent, bounded cooldowns, highest-progress-first).
  3. Spike-proof bandwidth governor (poisoned line_peak reset, adaptive TorBox connections, dynamic qBit fair-share cap).
  4. Autonomous reconciliation & recovery (string-year follow-up fix, active TorBox slot takeover for seedpool, home_hash sync).
  5. Strict test isolation (outbound network guard + no live .env/service leakage).
"""
from __future__ import annotations

import json
import time
import urllib.request
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from cinema.acquire import autopilot, home, jobs, storage, store
from cinema.acquire import load as pc
from cinema.acquire.settings import AcquireSettings
from tests.test_queue import q  # noqa: F401


# ------------------------------------------------------------------ 1. Authoritative Storage

def test_storage_snapshot_distinguishes_committed_vs_speculative_and_deducts_partials(tmp_path, monkeypatch):
    movies = tmp_path / "Movies"
    movies.mkdir()
    # Create an actual partial file on disk (800 bytes of a 2,000-byte TorBox copy)
    film_dir = movies / "Ikiru (1952)"
    film_dir.mkdir()
    part = film_dir / "Ikiru.1952.mkv.part"
    part.write_bytes(b"x" * 800)

    s = AcquireSettings()
    s.movies_dir = str(movies)
    s.min_free_gb = 50.0
    s.download_subtitles = False

    # Autopilot saved 1,000 GB floor -> effective reserve must be 1,000 GB (not 50 GB)
    autopilot.update_settings({"min_free_gb": 1000.0})
    assert storage.effective_reserve_gb(s) == pytest.approx(1000.0)

    monkeypatch.setattr(
        storage, "drive_usage",
        lambda _p: {"readable": True, "drive": "D:\\", "total_bytes": 10_000_000_000_000,
                    "used_bytes": 7_000_000_000_000, "free_bytes": 3_000_000_000_000},
    )

    jobs_list = [
        # TorBox copy with 800 bytes already on disk -> only 1,200 bytes remaining committed
        {"id": "tb1", "title": "Ikiru", "year": 1952, "status": "downloading", "torbox_id": 10,
         "chosen": {"title": "Ikiru.1952"}, "files": [{"id": 1, "name": "Ikiru.1952.mkv", "size": 2000}]},
        # qBit download with live amount_left = 10 GB (30 GB total, 20 GB done) -> 10 GB committed
        {"id": "qb1", "title": "Outland", "year": 1981, "status": "downloading", "home_hash": "a" * 40,
         "total_bytes": 30_000_000_000, "bytes": 0},
        # Scanning -> 0 bytes remaining
        {"id": "sc1", "title": "DoneCopy", "status": "scanning", "total_bytes": 40_000_000_000},
        # Queued / waiting -> speculative only, NEVER blocks committed available_bytes
        {"id": "qu1", "title": "Queued1", "status": "queued"},
        {"id": "tq1", "title": "TbQueued", "status": "torbox", "torbox_id": None, "chosen": {"size": 25_000_000_000}},
        # Paused -> 0 committed
        {"id": "pa1", "title": "Paused1", "status": "paused", "chosen": {"size": 80_000_000_000}},
    ]
    qbit_live = {"a" * 40: {"amount_left": 10_000_000_000, "completed": 20_000_000_000}}

    snap = storage.snapshot(jobs_list, s, qbit_by_hash=qbit_live)
    assert snap["reserve_gb"] == pytest.approx(1000.0)
    assert snap["usable_gb"] == pytest.approx(2000.0)
    assert snap["committed_bytes"] == 1200 + 10_000_000_000
    assert snap["speculative_bytes"] == storage.TYPICAL_BYTES + 25_000_000_000
    assert snap["partial_on_disk_bytes"] == 800 + 20_000_000_000
    assert snap["available_bytes"] == snap["usable_bytes"] - snap["committed_bytes"]
    assert snap["counts"] == {"committed": 2, "speculative": 2}


def test_jobs_room_enforces_autopilots_1tb_floor(tmp_path, monkeypatch):
    s = AcquireSettings()
    s.movies_dir = str(tmp_path)
    s.min_free_gb = 50.0
    autopilot.update_settings({"min_free_gb": 1000.0})
    monkeypatch.setattr(jobs.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(free=1200 * 1e9, used=800 * 1e9, total=2000 * 1e9))
    assert jobs._room(s) == pytest.approx(200 * 1e9)


# ------------------------------------------------------------------ 2. Dual-Pool Lanes & Cooldowns

def test_torbox_copy_cooldown_is_bounded_and_never_sorts_behind_private_downloads(q, monkeypatch):
    monkeypatch.setattr(jobs, "_LANES", [])
    tb_almost = q("tb_almost", status="downloading", torbox_id=1, progress=0.98)
    tb_new = q("tb_new", status="downloading", torbox_id=2, progress=0.51)
    priv = [q(f"h{i}", status="downloading", home_hash=f"{i:040x}", progress=0.1) for i in range(6)]
    for j in [priv[0], priv[1], tb_new, tb_almost, *priv[2:]]:
        jobs._enter_lane(j["id"])

    # Highest progress TorBox copy leads before newer TorBox copy and before all private downloads
    assert jobs._LANES[:2] == ["tb_almost", "tb_new"]

    # Transient disconnect puts tb_almost in short cooldown; after _refresh_lanes, tb_new goes ahead of tb_almost,
    # but BOTH TorBox copies stay ahead of private downloads (private downloads run in HOME_LANES).
    jobs._step_aside(tb_almost)
    jobs._refresh_lanes()
    assert jobs._LANES[:2] == ["tb_new", "tb_almost"]
    assert all(jid.startswith("h") for jid in jobs._LANES[2:])

    # Once cooldown expires, tb_almost (98%) reclaims slot 0 automatically
    jobs._COOLDOWN["tb_almost"] = time.time() - 1.0
    jobs._refresh_lanes()
    assert jobs._LANES[:2] == ["tb_almost", "tb_new"]


def test_list_jobs_for_api_never_hides_active_jobs_behind_60_newer_paused_or_cancelled(q):
    # Create 5 older active jobs and 70 newer paused/cancelled jobs
    for i in range(5):
        q(f"act{i}", status="downloading", created=100 + i)
    for i in range(70):
        q(f"old{i}", status="cancelled", created=1000 + i, updated=1000 + i)
    got = jobs.list_jobs_for_api(terminal_limit=20)
    ids = {j["id"] for j in got}
    assert {f"act{i}" for i in range(5)} <= ids
    assert len(got) == 25


# ------------------------------------------------------------------ 3. Bandwidth Governor & Fair Sharing

def test_load_rejects_poisoned_legacy_peak_and_ignores_impossible_byte_spikes(monkeypatch, tmp_path):
    db = tmp_path / "cinema.db"
    monkeypatch.setattr(pc, "_peak_db", lambda: db)
    # Seed poisoned legacy 70 MB/s peak without version marker
    store.set_kv(db, "meta", "line_peak", 70_000_000)
    pc._load_peak()
    assert pc._S["peak"] == 0.0

    # Inject a 2 GB single-tick resume jump (> 1 Gbps) -> ignored, does not poison peak
    pc._S["t"] = 1000.0
    pc._S["busy"] = 2
    pc.copied(2_000_000_000, source="home")
    assert pc._speed(1015.0) is None
    assert pc._S["peak"] == 0.0

    # Adaptive TorBox connections peak cleanly at 8 (solo) / 6 (shared) / 4 (2 copies)
    assert pc.torbox_connections(1, qbit_active=False) == 8
    assert pc.torbox_connections(1, qbit_active=True) == 6
    assert pc.torbox_connections(2, qbit_active=True) == 4


def test_dynamic_qbit_download_cap_shares_line_when_torbox_active_and_uncaps_when_idle():
    pc._S["ema"] = 18_000_000.0
    pc._S["peak"] = 18_000_000.0
    pc._S["tb_ema"] = 8_000_000.0
    # TorBox idle -> qBit unlimited (0)
    assert pc.qbit_download_cap_bytes(torbox_active=False, home_active=True) == 0
    # Both active, TorBox healthy -> qBit gets ~45% (~8.1 MB/s)
    cap_both = pc.qbit_download_cap_bytes(torbox_active=True, home_active=True)
    assert 7_000_000 <= cap_both <= 9_500_000
    # TorBox slow (<25% of line) -> qBit relaxes up to ~70% (~12.6 MB/s) so line isn't left idle
    pc._S["tb_ema"] = 1_500_000.0
    cap_relaxed = pc.qbit_download_cap_bytes(torbox_active=True, home_active=True)
    assert cap_relaxed > cap_both


# ------------------------------------------------------------------ 4. Autopilot 502 Fix & Active Slot Takeover

def test_autopilot_plan_handles_string_years_in_follow_up_history(monkeypatch, tmp_path):
    """Regression: follow_up history entries saved 'y' as string ('2024'), crashing plan() with TypeError."""
    from cinema import guide, nextup, taste
    lib = {"n": 10, "tmdb": set(), "watched": set(), "watched_keys": {}, "keys": set(),
           "countries": Counter(US=10), "decades": Counter(), "genres": Counter()}
    monkeypatch.setattr(autopilot, "library", lambda force=False: lib)
    monkeypatch.setattr(autopilot, "_pages", lambda: [])
    monkeypatch.setattr(autopilot, "_pool", lambda: [
        {"id": 501, "t": "Test Film", "y": 1995, "mu": 4.2, "lo": 3.5, "hi": 4.8,
         "c": ["FR"], "g": ["Drama"], "l": "fr", "dir": ["Dir X"]}
    ])
    monkeypatch.setattr(autopilot, "_excluded_ids", lambda: set())
    monkeypatch.setattr(autopilot, "_kind", lambda i: "Drama")
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    monkeypatch.setattr(taste, "load", lambda: {"rules": [], "bad": [], "updated": None})
    monkeypatch.setattr(taste, "features", lambda i: set())
    monkeypatch.setattr(guide, "load", lambda: {"recs": {}, "avoid": {}})

    st = autopilot.update_settings({"enabled": True})
    st["history"] = [{"tmdb": 999, "title": "Old Follow", "y": "2024", "year": "2024",
                      "source": "follow", "t": time.time(), "c": ["US"], "g": ["Action"], "l": "en", "dir": ["D"]}]
    autopilot._write(st)

    picks = autopilot.plan(3)
    assert [p["id"] for p in picks] == [501]


def test_home_owed_includes_active_slot_holding_private_torrents_from_other_trackers(monkeypatch):
    s = AcquireSettings()
    s.home_trackers = "torrentleech"
    s.private_min_ratio = 1.0
    h_active = "1" * 40
    h_inactive = "2" * 40
    store.track_torrent(jobs._db(), job_id="j1", tmdb=1, torbox_id=101, hash_=h_active,
                        name="Seedpool Active", tracker="seedpool (API)", private=True, required_seed_hours=240)
    store.track_torrent(jobs._db(), job_id="j2", tmdb=2, torbox_id=102, hash_=h_inactive,
                        name="Seedpool Inactive", tracker="seedpool (API)", private=True, required_seed_hours=240)
    tb = SimpleNamespace(mylist=lambda: [
        {"hash": h_active, "name": "Seedpool Active", "size": 5000, "private": True, "ratio": 0.1,
         "download_finished": True, "active": True, "files": [{"name": "a.mkv", "size": 5000}]},
        {"hash": h_inactive, "name": "Seedpool Inactive", "size": 5000, "private": True, "ratio": 0.1,
         "download_finished": True, "active": False, "files": [{"name": "b.mkv", "size": 5000}]},
    ])
    got = home.owed(s, tb)
    # Active TorBox slot-holder IS eligible for takeover so the slot can be freed; inactive seedpool is skipped
    assert [x["hash"] for x in got] == [h_active]


def test_control_plane_syncs_and_promotes_finished_home_hash_jobs(q, monkeypatch):
    s = AcquireSettings()
    s.torbox_key = "k"
    s.qbit_url = "http://127.0.0.1:1"
    monkeypatch.setattr(jobs, "load", lambda: s)
    started = []
    monkeypatch.setattr(jobs, "start", lambda jid, now=False: started.append((jid, now)) or True)
    h_done = "a" * 40
    h_prog = "b" * 40
    j_done = q("hd", status="downloading", home_hash=h_done, progress=0.5, total_bytes=1000)
    j_prog = q("hp", status="downloading", home_hash=h_prog, progress=0.0, total_bytes=1000)
    tb = SimpleNamespace(mylist=lambda: [], queued=lambda: [])
    qb = SimpleNamespace(
        all_torrents=lambda: [
            {"hash": h_done, "name": "Done", "progress": 1.0, "state": "stalledUP", "size": 1000, "completed": 1000, "amount_left": 0},
            {"hash": h_prog, "name": "Prog", "progress": 0.5, "state": "downloading", "size": 1000, "completed": 500, "amount_left": 500, "dlspeed": 100},
        ],
        trackers=lambda h: [{"url": "https://trk.example/a", "status": 2, "msg": "working"}],
    )
    res = jobs.control_plane_tick(tb=tb, q=qb, s=s)
    assert started == [("hd", True)]
    assert j_prog["bytes"] == 500 and j_prog["progress"] == pytest.approx(0.49)
    assert res["promoted"] == ["hd"]


# ------------------------------------------------------------------ 5. Strict Test Isolation

def test_isolation_blocks_outbound_network_and_live_local_ports():
    with pytest.raises(RuntimeError, match="Offline test isolation"):
        urllib.request.urlopen("https://api.torbox.app/v1/api/user/me", timeout=1)
    for port in (8765, 8080, 32400, 9696):
        with pytest.raises(RuntimeError, match="live local service port"):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1)
