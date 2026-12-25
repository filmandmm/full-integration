# Pipeline Stabilization Handoff

Branch: `claude/pipeline-stabilization` (branched from `claude/free-slots-without-runner` at `1868953`, preserving `c760f3c` and `1868953`).

## Completed Workstreams

### 1. SQLite WAL & Optional SSD State Isolation
- `cinema/acquire/store.py`:
  - Enforces deterministic SQLite pragmas on every connection: `journal_mode=WAL`, `synchronous=NORMAL` (`FULL` on durable commits), `busy_timeout=30000` (>= 15000 ms), `temp_store=MEMORY`, `foreign_keys=ON`.
  - Audited all `connect(..., write=True)` transactions: zero network calls, HTTP requests, Prowlarr lookups, `ffprobe`, qBittorrent API calls, or file copies occur inside a write transaction.
  - Added `CINEMA_DB_PATH` support via `db_for()`, `_override()`, and `migrate(src, dst)` using SQLite's online `.backup()` API into a `.migrating` temp file, verifying per-table row-count parity, atomically renaming into place, and leaving the legacy DB untouched as fallback. Applies only to the app's real state folder (`PATHS.state`); test temp folders remain isolated.
  - Added `store.info(db)` for diagnostics.
- `cinema/acquire/settings.py` & `.env.example`: added `db_path()`, `CINEMA_DB_PATH`, `MAX_CONCURRENT_PRIVATE_DOWNLOADS` (default 4), `MAX_CONCURRENT_LOCAL_COPIES` (default 3).
- `cinema/doctor.py`: added `media_type()` (detects `NVMe`/`SSD`/`HDD`/`SCM`) and `database_lines()` reporting DB path, journal mode, busy timeout, and physical drive media types.
- `tests/conftest.py` & `tests/test_store_db.py`: test isolation (`CINEMA_DB_PATH` unset) + 4 unit tests covering WAL/pragmas, `.backup()` row parity, and path override isolation.

### 2. 30-Second Infohash Control Plane & Live `torbox_slots` Telemetry
- `cinema/acquire/home.py`:
  - Added `Qbit.all_torrents()` and `live_qbit_state()` querying live qBittorrent torrents across all categories and checking per-torrent trackers strictly by normalized lowercase infohash (`progress >= 0.9999`, `state in {"uploading", "stalledUP", "forcedUP"}`, tracker status `"working"`).
  - Enforced explicit `os.stat(src).st_dev == os.stat(dst.parent).st_dev` check before `os.link()` in `home.link()`.
- `cinema/acquire/jobs.py` & `cinema/server.py` & `cinema/acquire/selfheal.py`:
  - Upgraded `free_slots()` to reconcile ALL active TorBox torrents by normalized lowercase infohash (whether or not a local job row exists):
    - **Private Tracker Safety Law**: never stops a private torrent unless (a) live qBittorrent confirms that exact infohash at `progress >= 0.9999`, seeding state, and tracker `"working"`, OR (b) its `PRIVATE_SEED_HOURS` / `PRIVATE_MIN_RATIO` obligation is satisfied.
    - Deduplicates exact duplicate active TorBox infohashes while keeping one survivor under its full safety rule.
    - Frees finished public orphan torrents verified on disk (`0s` hold).
  - Added dedicated 30-second cooperative Control Plane thread (`control_plane_tick()`, `start_control_plane()`, `wake_control_plane()`), registered in `server.PARTS` and woken on job state changes and seed verification, independent of the runner/copy pool.
  - Nudges oldest queued TorBox torrents into free slots immediately until full or first refusal.
  - Populates live `slots_telemetry()` (`active_count`, `limit`, `queued_count`, `freed_last`, `updated`, `why`, `slots`) served at `GET /api/plex/status` under `torbox_slots`.

### 3. Lane-Aware Autopilot & Dynamic Queue Messages
- `cinema/acquire/autopilot.py`:
  - Added `in_flight_lanes()` separating active TorBox download/queue work from active qBittorrent downloads (`home_hash`), while excluding finished-at-TorBox local copies (`downloading` without `home_hash`), `scanning`, `done`/`in_plex`, and active qBittorrent seeds from download-slot capacity.
  - Exposes `lanes` in `autopilot.status()`.
  - Confirmed `_free_gb()` / `_used_tb()` / `jobs._room()` strictly inspect the configured media drive (`PLEX_MOVIES_DIR`), never `C:` or `CINEMA_DB_PATH`.
- `cinema/acquire/jobs.py`:
  - `list_jobs()` computes `live_msg` and `lane` dynamically at API time, replacing stale pre-restart `"queued here: N downloads run at a time"` strings with current capacity or live stage descriptions.

### 4. Windows Graceful Stop Command & Cooperative Shutdown
- `cinema/config.py`: added shared `SHUTDOWN = threading.Event()` and background thread registry (`register_thread`, `background_threads`).
- Replaced blocking `time.sleep(...)` loops with cooperative `SHUTDOWN.wait(...)` across `jobs.py`, `home.py`, `autopilot.py`, `selfheal.py`, `watching.py`, `load.py`, `plexhealth.py`, `backup.py`, and `notify.py`.
- Graceful shutdown leaves active jobs in their current active status (never marking them `"cancelled"`) so they resume cleanly on restart.
- `cinema/server.py`: added localhost-only `POST /api/shutdown` (rejects non-localhost clients with `403`), `SIGINT`/`SIGTERM`/`SIGBREAK` signal handlers, bounded background thread joins, and clean `store.close_all()` on exit.
- `cinema/cli.py`: added `python -m cinema stop [--host 127.0.0.1] [--port 8765] [--timeout 10]`.
- `scripts/watchdog.py`: tries graceful `POST /api/shutdown` first (5 s wait) before falling back to `taskkill /F`.

### 5. Legacy "Unpaid" Seeds Triage & UI Enhancements
- `cinema/acquire/home.py`:
  - Split seeding anomalies into `active_recoverable` vs `legacy_audit` (file missing, tracker dead/pruned, or file mismatch), persisted in SQLite `meta`.
  - Added `legacy_audit()` (with CSV and plain-text Tracker Checklist export) and `acknowledge_legacy()`.
  - Separated qBittorrent active downloads (`downloading`, `downloads`) from active seeds (`seeding`, `torrents`) in `home.status()`.
- `cinema/server.py`: added `GET /api/seeding/legacy-audit` (`?format=csv|txt` export supported) and `POST /api/seeding/legacy-audit/ack` (same-origin + optional token guarded).
- `web/app.js` & `web/styles.css`:
  - Renders live 10-slot TorBox telemetry with status pills (`downloading`, `public_finishing`, `verified_reclaimable`, `legacy_private_seed`, `duplicate`, `queued`, `free`).
  - Separates active qBittorrent downloads vs active seeds.
  - Renders `active_recoverable` alerts separately from the collapsible Legacy Unrecoverable Audit section with one-click CSV/Text checklist export and Acknowledge controls.
  - Uses `j.live_msg` for download rows.

## Verification Results
- `pytest tests/test_watching.py tests/test_lanes.py` (3 consecutive runs): `6 passed` on all 3 runs (0 failures / 0 flakes).
- Full `pytest` suite via `python scripts/preflight.py`: `395 passed, 7 skipped` (exit code 0).
- Diff/secrets scan (`scripts/preflight.py`): clean (no `.env` values, secret literals, or staged catalog files).
- Read-only environment check (live server untouched):
  - `C:` drive: `NVMe` (`SSD`)
  - `D:` drive: `SATA` (`HDD`)
  - qBittorrent WebUI (`127.0.0.1:8080/api/v2/app/version`): `v5.3.0` reachable (17 active seeds, 0 active downloads).

## Outstanding / Awaiting Owner Approval
- Live server has NOT been restarted or modified.
- Once PR is merged into `main`, owner can optionally set `CINEMA_DB_PATH=%LOCALAPPDATA%\Cinema\cinema.db` in `.env` (since `C:` is NVMe SSD and `D:` is SATA HDD) and run a single clean restart using `python -m cinema stop` followed by `scripts\windows-serve.bat`.

## Later sessions (PRs #28–#32)
The "Outstanding" items above are done: those workstreams merged, and the owner set `CINEMA_DB_PATH` (the DB now lives
on the NVMe system drive; `doctor` confirms it) and acknowledged the 54 legacy audit items.

- #28 Variety alternation in autopilot (`fill_list.json` 1-for-1 with `plan()` at `variety=0.85`); watchdog/test isolation from the live port.
- #29 `_copy_home()` reports `load.copying()`/`load.copied()` so the copy-lane controller can ramp past 1 lane for qBittorrent downloads.
- #30 `MAX_RUNNERS` 32, Control Plane `_sync_torbox_jobs()`, lane priority (TorBox CDN copies, then highest progress), resume stopped >=95% takeover seeds, repay hash-checks spaced while downloading.
- #31 Private-backlog backpressure, persistent `stall_since` (nudge 10 min, swap dead <1% at 20 min), single final fsync per copy, `plex_incidents` pruning + WAL checkpoint, backups follow the live DB, Plex Health drive wording.
- #32 TorBox "finished without files" (`download_finished`, no `files`, `stalled (no seeds)`) is no longer treated as a >=90% torrent waiting `stall_hours`: no nudge, swapped after `LOST_FILES_MIN` (20). Fixed a flaky `test_line_full` byte-counter race with a leftover `pc-load` thread.

### Throughput notes (measured live, 2026-12-22)
- The PC's line saturates at about 17–20 MB/s. `load.py` trials of 2, 3 and 4 lanes all land in that band, so more lanes won't add speed. TorBox CDN copies get ~2–3 MB/s each while qBittorrent takes the rest.
- Next things worth watching: whether TorBox "lost files" recurs for particular releases, and the qBittorrent backlog (backpressure caps admissions at 8).

## Session 2026-12-23 (PRs #33–#36, merged and live)

- **#33** The watchdog task starts qBittorrent when it isn't running.
- **#34** Rush: `POST /api/plex/rush {id, on}` and a Rush button on active or paused cards. A rushed film starts at once and every other download waits for it. `/api/plex/add` also takes `rush`.
- **#35** Recommendation tuning.
  - Live settings: variety 0.85 → 0.5, min_stars 3.0 → 3.4.
  - `cinema/genrebias.py` learns per-genre offsets from the newest 20% of ratings. Backtest: top-pick 4★+ rate 50.7% → 53.3%, Spearman 0.300 → 0.311. A recency half-life was tested too and rejected.
  - Autopilot gives 25% of its picks to new films out on digital (TMDB release types 4/5) and gives watchlist films a +0.25 bonus.
  - Films started and stopped within 20 min (and over 2 days old) are remembered in meta `autopilot_abandoned` and never fetched again.
  - Genre-page films now face the star floor.
- **#36** `release.cut_first` no longer promotes dub packs (Dub/MVO/AVO/DVO/lektor). Example: a Russian-tracker 1080p BDRip of The Wages of Fear tagged "[director's cut]" had beaten the BFI 4K remux.
- **Owner taste note:** they want to get into classic-era film (Welles, Hitchcock).
  - On 2026-12-23, 22 pre-1970 films were queued as a "path in" through what already works for them: Kurosawa, Kobayashi, epics, noir, then Welles and Hitchcock.
  - The model predicts Hitchcock low (2.8–3.3★), because Vertigo, Psycho and Rear Window were rated 3–3.5★.
  - Possible follow-up: a classics share in autopilot, like the new-on-digital share.
- **Out-of-repo helpers** in `%LOCALAPPDATA%\Cinema\tv\`: `sequence.py` and `tvget.yield` are retired now that Rush exists. `tvget.py` still yields to any rushed job.
