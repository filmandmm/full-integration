# Film Savant & Blindspots — Implementation Plan

## 1. Repository Discovery (Read-Only Audit)

### 1.1 Watched-Film Sources & Existing Schemas
- **Personal watched history** is assembled deterministically by `cinema/nextup.py` (`_seen()`, `_watched_ids()`, `live_seen()`, `feedback_ids()`) from:
  - `data/raw/export/{watched,diary,ratings,reviews}.csv` (2,084 watched / 2,345 diary / 2,055 rated rows), matched to TMDB IDs via `data/state/matches.csv` (`key, tmdb_id, media_type, confidence, method`).
  - `data/state/rss_entries.csv` + `data/state/live_seen.json` (live Letterboxd RSS synced on schedule).
  - `data/state/feedback.jsonl` + `data/state/tell_more.json` (in-app ratings/logs).
  - Live Plex watch history (`autopilot.library()["watched"]`).
  - **Current total:** `2,120` unique watched TMDB movie IDs.
- **Metadata & Credits gap discovered:**
  - `catalog/films.json.gz` (63,164 entries) stores `crew.director` as `[[person_id, name], ...]`, `cast` as top 8 `[[person_id, name], ...]`, and `genres` / `countries` / `year` / `poster` / `imdb_id`. **However**, `catalog.py:compact_movie()` merges `"Original Music Composer"` and `"Music"` into a single `"composer"` list and drops `cast.gender`, `cast.order`, and `profile_path`.
  - `data/cache/tmdb.sqlite` (1.22 GB, 87,933 rows, 47,623 full `/movie/{id}?append_to_response=credits,keywords,release_dates` JSON blobs) **already preserves raw TMDB credits** with exact `crew.job`, `cast.gender`, `cast.order`, and `profile_path`.
  - Currently `436 / 2,120` watched films are already in `tmdb.sqlite` with full credits; the remaining `~1,684` watched films need a one-time cached fetch via the existing `TMDB.movie()` client (~55 s once at 30 RPS, then 0 API calls at runtime).

### 1.2 Existing TMDB Client & Caching
- `cinema/tmdb.py`: `TMDB` class reads `TMDB_API_KEY` and `tmdb_rps` from `.env` via `cinema.config.SETTINGS`, enforces polite rate limiting (`_throttle()`), retries HTTP `429`/`5xx`/network drops with exponential backoff, and caches every response in SQLite WAL (`data/cache/tmdb.sqlite`).

### 1.3 Existing Frontend & Add-to-Plex Wiring
- Vanilla JS SPA (no build step): `web/index.html`, `web/app.js`, `web/styles.css`, served by `cinema/server.py` (`ThreadingHTTPServer`).
- Dark high-contrast projection-booth palette (`--bg: #131111`, `--panel: #1c1918`, `--accent: #f0a640`, `Big Shoulders Display` + `IBM Plex Sans` + `IBM Plex Mono`).
- Navigation: bottom `.tabs` bar (`Next`, `Discover`, `Genres`, `For Me`, `Rewatch`, `Profile`) + sticky header `.labbtn` buttons (`Downloads`, `Plex`, `Lab`).
- Add-to-Plex buttons: `plexBtn(id, title, year)` renders `<span class="plexbtn" data-plex="${id}" data-pt="..." data-py="...">` which triggers `POST /api/plex/add` via the existing delegated click handler (`plexAdd()`), and `data-film="${id}"` opens the existing film detail sheet.

### 1.4 Dependencies
- `pytest` is installed; `pydantic` and `playwright` are not currently installed in the Python environment (`node` / `npm` / `npx` are available on `PATH`). We will add `pydantic>=2` to `pyproject.toml` (and install `pydantic` + `playwright` + Chromium for verification).

---

## 2. Blast Radius & Exact File List

### New Files (Additive Vertical Slice)
1. `cinema/blindspots/__init__.py` — Public package entry point.
2. `cinema/blindspots/schemas.py` — Pydantic v2 schemas validating TMDB credit responses, canonical reference data, muted-genre prefs, and API response payloads (with graceful defaults for missing portraits, `gender == 0`, or missing credits).
3. `cinema/blindspots/credits_cache.py` — Deterministic local credit store (`data/cache/blindspots_credits.sqlite`) reading raw credits first from `data/cache/tmdb.sqlite`, extracting strict role/billing facts (`directors`, `lead_actors` `gender==2 & order<=3`, `lead_actresses` `gender==1 & order<=3`, `original_composers` `job=="Original Music Composer"`), and enriching missing watched/canon IDs via `cinema.tmdb.TMDB` only during build/sync (never blocking page load).
4. `cinema/blindspots/canon.py` — Loader + validator for the versioned local canonical reference dataset (`data/canon_reference.json`), with cached lookup indexes by TMDB Movie ID and TMDB Person ID.
5. `cinema/blindspots/prefs.py` — Persistent muted-genre preferences (`data/state/blindspots_prefs.json`, atomic writes via `cinema.io_utils.write_json_atomic`).
6. `cinema/blindspots/engine.py` — 100% deterministic analytics engine computing all 6 sections + Savant Completion Telemetry + Genre Deficit Score + Decade × Genre Heatmap + 5-Film Crash Courses.
7. `scripts/build_canon_dataset.py` — Reproducible CLI script that resolves the consensus canon backbone (TSPDT Top 1,000 Films / Top 250+ Directors, Sight & Sound, international & genre movements, plus canonical actor/actress/composer pools) strictly to verified TMDB Movie IDs & Person IDs, enriches credits/portraits via `TMDB`, validates with Pydantic, and writes `data/canon_reference.json`.
8. `data/canon_reference.json` — Versioned, non-personal canonical reference seed dataset (public film-history metadata only; zero personal data or secrets).
9. `web/blindspots.js` — Self-contained frontend module rendering the "Blindspots" / Film Savant view (all 6 sections, telemetry bar, instant client-side search/era/movement/country filters, `0 Watched` vs `≤ 1 Watched` toggle, muted-genre controls, Decade × Genre heatmap, 5-Film Crash Course drawer, and one-click `Add to Plex` buttons).
10. `tests/test_blindspots.py` — Isolated unit & data-integrity test suite using synthetic watched-film fixtures and mocked/local credits (zero live network or live user data).

### Minimal Additive Edits to Existing Files
1. `cinema/server.py` — Register 3 read/write routes (preserving existing `_auth()` + `_same_origin()` guards):
   - `GET /api/blindspots?max_watches=0` (full deterministic payload for all 6 sections + telemetry)
   - `POST /api/blindspots/prefs` (update persistent `muted_genres`)
   - `POST /api/blindspots/enrich` (optional manual credit-cache refresh for newly logged films)
2. `web/index.html` — Add header nav button `<button class="labbtn" data-tab="blindspots">Blindspots</button>` and load `<script src="blindspots.js"></script>`.
3. `web/app.js` — Wire `V.blindspots = () => window.CinemaBlindspots.render(...)` and expose existing `plexBtn`, `tokenHeader`, `h`, `openFilm`, `toast`, `S` helpers cleanly (~15 lines).
4. `web/styles.css` — Append scoped `.bs-*` styles matching the dark cinema theme, optimized for desktop and 100-inch TV readability (wide max-width breakpoint for `.bs-view`, crisp typography, accessible heatmap contrast).
5. `pyproject.toml` — Add `pydantic>=2` to dependencies and `cinema.blindspots` to `packages`.

### Explicitly Untouched (Zero Blast Radius)
- `cinema/acquire/*` (TorBox, qBittorrent, Plex sync, autopilot, storage, watching)
- `scripts/windows-schedule.bat`, `scripts/watchdog.py`, `scripts/preflight.py`
- `cinema/nextup.py`, `cinema/explore.py`, `cinema/genres.py`, `cinema/taste.py`, `cinema/pipeline.py`
- `catalog/films.json.gz`

---

## 3. Data Schema & Canon-Matching Strategy

### 3.1 Canonical Reference Dataset (`data/canon_reference.json`)
To guarantee full **Top 100 Directors**, **Top 50 Actors**, **Top 50 Actresses**, and **Top 50 Composers** even for a viewer with 2,120+ watched films, the versioned reference dataset will be sized with headroom:
- **`films` (~1,000 entries):** Consensus film-history canon anchored on *They Shoot Pictures, Don't They?* (TSPDT Top 1,000), *Sight & Sound* Greatest Films, and key international/genre landmarks. Each entry stores:
  - `tmdb_id` (int), `canon_rank` (1..N), `title`, `year`, `director_ids` (list[int]), `director_names`, `countries`, `genres`, `decade`, `movement`, `poster_path`, `sources` (e.g. `["TSPDT #12", "Sight & Sound"]`), `craft_significance` (concise 1–2 sentence film-history/technique note).
- **`directors` (~320 entries):** Ranked canonical directors resolved strictly to `tmdb_person_id`, with `canon_rank`, `name`, `profile_path`, `nationality`, `era`, `movement`, `craft_signature` (1–2 sentences), `entry_film_id`, `magnum_opus_id`, and `essential_film_ids`.
- **`actors` (~180 entries, verified `gender == 2`):** Ranked canonical male actors resolved to `tmdb_person_id`, with `canon_rank`, `name`, `profile_path`, `era`, `craft_note`, and `essential_film_ids` (top 2+ defining lead performances).
- **`actresses` (~180 entries, verified `gender == 1`):** Ranked canonical female actresses resolved to `tmdb_person_id`, with `canon_rank`, `name`, `profile_path`, `era`, `craft_note`, and `essential_film_ids` (top 2+ defining lead performances).
- **`composers` (~130 entries):** Ranked canonical film composers resolved to `tmdb_person_id`, with `canon_rank`, `name`, `profile_path`, `era`, `sonic_signature` (1–2 sentences), and `essential_film_ids` (top 2+ defining scores).
- **`genre_baseline` & `crash_courses`:** Canonical baseline % per genre (derived deterministically from the 1,000-film canon), plus Decade × Genre cells and curated 5-film chronological/accessible-to-advanced crash courses per genre and major movement/era cell.

### 3.2 Strict Deterministic Matching Rules
All cross-referencing operates strictly on integer **TMDB Movie IDs** and **TMDB Person IDs** (zero fuzzy string matching):
1. **Watched Movie Set:** Union of `nextup._seen()` (Letterboxd export via `matches.csv`, live RSS, in-app logs, Plex watched), paired with user ratings where available (`nextup._embeddings()["rated"]` + `ratings.csv` + `feedback.jsonl`).
2. **Credits Resolution:** Every watched movie ID resolves through `blindspots_credits.sqlite` (populated from `tmdb.sqlite` first, with one-time `TMDB.movie()` backfill for uncached IDs):
   - **Director watch count (`dir_counts[pid]`):** Count of distinct watched movies where `crew` contains `{"id": pid, "job": "Director"}`.
   - **Lead Actor watch count (`actor_counts[pid]`):** Count of distinct watched movies where `cast` contains `{"id": pid, "gender": 2, "order": o}` with `o <= 3`.
   - **Lead Actress watch count (`actress_counts[pid]`):** Count of distinct watched movies where `cast` contains `{"id": pid, "gender": 1, "order": o}` with `o <= 3`.
   - **Composer watch count (`composer_counts[pid]`):** Count of distinct watched movies where `crew` contains `{"id": pid, "job": "Original Music Composer"}` (strictly excluding `"Music"`, `"Songs"`, `"Music Supervisor"`).
3. **Depth Toggle (`max_watches`):**
   - Default `0` ("Pure Blindspots"): entities with `watch_count == 0`.
   - Optional `1` ("Surface-Level"): entities with `watch_count <= 1`.
4. **Magnum Opus Gaps (Section A sub-tab):**
   - Directors where `dir_counts[pid] >= 1` and user's mean rating for that director is `>= 3.75★` (or `>= 2` watched), yet the director's `magnum_opus_id` (or #2 essential canonical film) is NOT in `watched_ids`.
5. **Genre Deficit Score (Section F):**
   - For each non-muted canonical genre `g`:
     - `canon_pct(g)` = share of the 1,000-film canon carrying genre `g`.
     - `user_pct(g)` = share of the user's watched movies carrying genre `g`.
     - `deficit_score(g) = (canon_pct(g) - user_pct(g)) * 100` (with relative coverage ratio `user_pct / canon_pct` shown alongside watched count, library %, and user's avg rating in `g`).
   - Prevents obscure genres with tiny canonical baselines from artificially dominating "Weakest Genres".
   - Decade (`1920s`–`2020s`) × Genre heatmap cells show `(watched / canon_count)` intensity and open a curated **5-Film Crash Course** (unseen prioritized, ordered chronological / accessible → advanced) with one-click `Add to Plex`.

---

## 4. Verification Plan (Exit Code 0 Gate)

1. **Automated Unit & Integrity Tests (`pytest tests/test_blindspots.py` + `python scripts/preflight.py`):**
   - Synthetic watched-film fixture verifying exact TMDB ID matching (diacritics/alternate titles like *Yasujirō Ozu*, *Béla Tarr*, *François Truffaut*).
   - Billing guardrail test: actor at `order: 8` in a watched film stays in Unseen Actors; actor at `order: 1` is excluded.
   - Composer guardrail test: `job: "Music"` / `"Songs"` does NOT mark composer as seen; `job: "Original Music Composer"` DOES.
   - Muted genres excluded from Weakest Genres ranking and persisted via `prefs.py`.
   - Exact target counts (up to 100 directors, 50 actors, 50 actresses, 50 composers) with zero duplicate TMDB IDs.
   - Schema validation & graceful fallbacks for missing portraits (`profile_path: None`), `gender: 0`, and missing credits.
2. **Blast-Radius & JS Syntax Check:**
   - `git status`, `git diff --stat`, `node --check web/app.js`, `node --check web/blindspots.js`, `python scripts/preflight.py`.
3. **Headless Browser Verification (Playwright):**
   - Launch server locally and run Playwright against the Blindspots view to confirm:
     - Zero console errors and zero uncaught page errors.
     - All 6 sections render populated data + Savant telemetry bar.
     - Toggling `0 Watched` ↔ `≤ 1 Watched`, muting a genre, clicking a Decade × Genre cell to open the 5-Film Crash Course, and applying search/era/movement filters all update the DOM cleanly without errors.
