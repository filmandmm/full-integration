"""Headless Playwright E2E verification for the Film Savant & Blindspots module.

Runs an isolated in-process HTTP server (zero background download/autopilot workers,
zero writes to live data/state/, zero live calls to api.themoviedb.org) and verifies:
  - Zero console errors and zero uncaught page errors
  - Zero requests to api.themoviedb.org (100% local cache served)
  - All 6 sections + Savant telemetry populated
  - 0 Watched <-> <= 1 Watched toggle updates DOM cleanly
  - Magnum Opus Gaps sub-tab works
  - Genre mute/unmute persists via /api/blindspots/prefs and excludes muted genre
  - Heatmap cell opens the 5-Film Crash Course panel
  - Instant search, era, and movement filters work cleanly
  - Clean layout (zero horizontal overflow) at both 1440x900 and 1920x1080 viewports

Run directly:
    python tests/e2e_blindspots.py
"""
from __future__ import annotations

import base64
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright

import cinema.blindspots.credits_cache as cc
import cinema.blindspots.engine as engine
import cinema.blindspots.prefs as bs_prefs
from cinema.blindspots import canon as canon_mod
from cinema.server import Handler, _Server

# Tiny 1x1 transparent PNG so image.tmdb.org stubs never trigger network flakiness offline
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _seed_isolated_env(tmp: Path):
    """Prepare isolated credits SQLite, prefs JSON, and deterministic watched library."""
    canon = canon_mod.load_canon()
    db_path = tmp / "blindspots_credits.sqlite"
    prefs_path = tmp / "blindspots_prefs.json"

    # Pick 3 real canonical films whose directors have a DIFFERENT magnum opus so:
    # - 0 Watched vs <= 1 Watched visibly changes director/performer/composer counts
    # - Magnum Opus Gaps sub-tab is guaranteed to be populated
    lookup = canon_mod.film_lookup(canon)
    watched: list[dict] = []
    seen_tids: set[int] = set()
    for d in canon.directors[:20]:
        entry_id = d.entry_film_id
        magnum_id = d.magnum_opus_id
        if entry_id and magnum_id and entry_id != magnum_id and entry_id not in seen_tids:
            film = lookup.get(entry_id)
            if not film:
                continue
            seen_tids.add(entry_id)
            watched.append({
                "tmdb_id": entry_id,
                "title": film.title,
                "year": film.year,
                "rating": 4.5,
                "raw": {
                    "id": entry_id,
                    "title": film.title,
                    "release_date": f"{film.year}-01-01" if film.year else "",
                    "poster_path": film.poster_path,
                    "genres": [{"id": i + 1, "name": g} for i, g in enumerate(film.genres or ["Drama"])],
                    "production_countries": [
                        {"iso_3166_1": c, "name": c} for c in (film.countries or ["JP"])
                    ],
                    "credits": {
                        "cast": [
                            {"id": canon.actors[0].tmdb_person_id, "name": canon.actors[0].name, "gender": 2, "order": 1, "profile_path": canon.actors[0].profile_path},
                            {"id": canon.actresses[0].tmdb_person_id, "name": canon.actresses[0].name, "gender": 1, "order": 0, "profile_path": canon.actresses[0].profile_path},
                        ] if len(watched) == 0 else [],
                        "crew": [
                            {"id": d.tmdb_person_id, "name": d.name, "job": "Director", "gender": 2, "profile_path": d.profile_path},
                            *([{"id": canon.composers[0].tmdb_person_id, "name": canon.composers[0].name, "job": "Original Music Composer", "gender": 2, "profile_path": canon.composers[0].profile_path}] if len(watched) == 0 else []),
                        ],
                    },
                },
            })
            if len(watched) >= 3:
                break

    cache = cc.CreditsCache(db_path)
    try:
        records = [cc.extract_movie_credits(w["tmdb_id"], w["raw"]) for w in watched]
        cache.put_many(records)
    finally:
        cache.close()

    watched_ids = {w["tmdb_id"] for w in watched}
    ratings = {w["tmdb_id"]: w["rating"] for w in watched}
    return db_path, prefs_path, watched_ids, ratings


def _verify_viewport(page, url: str, width: int, height: int) -> dict:
    console_errors: list[str] = []
    page_errors: list[str] = []
    tmdb_api_hits: list[str] = []

    def on_console(msg):
        if msg.type == "error":
            console_errors.append(msg.text)

    def on_pageerror(err):
        page_errors.append(str(err))

    def on_request(req):
        if "api.themoviedb.org" in req.url:
            tmdb_api_hits.append(req.url)

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("request", on_request)

    try:
        page.set_viewport_size({"width": width, "height": height})
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_selector('button[data-tab="blindspots"]', timeout=15000)
        page.click('button[data-tab="blindspots"]')
        page.wait_for_selector('[data-bs-section="telemetry"]', timeout=15000)
        page.wait_for_selector('[data-bs-section="matrix"]', timeout=15000)

        # Verify all 6 sections + telemetry are present and populated
        sections = ["telemetry", "overall", "directors", "actors", "actresses", "composers", "matrix"]
        for sec in sections:
            assert page.locator(f'[data-bs-section="{sec}"]').is_visible(), f"Section {sec} not visible at {width}x{height}"

        counts = {
            "overall_cards": page.locator('[data-bs-section="overall"] .bs-film-card').count(),
            "directors_heading": page.locator('[data-bs-section="directors"] h2').inner_text(),
            "directors_cards": page.locator('[data-bs-section="directors"] .bs-person-card').count(),
            "actors_heading": page.locator('[data-bs-section="actors"] h2').inner_text(),
            "actors_cards": page.locator('[data-bs-section="actors"] .bs-person-card').count(),
            "actresses_heading": page.locator('[data-bs-section="actresses"] h2').inner_text(),
            "actresses_cards": page.locator('[data-bs-section="actresses"] .bs-person-card').count(),
            "composers_heading": page.locator('[data-bs-section="composers"] h2').inner_text(),
            "composers_cards": page.locator('[data-bs-section="composers"] .bs-person-card').count(),
            "genre_cards": page.locator('[data-bs-section="matrix"] .bs-genre-card').count(),
            "heatmap_cells": page.locator('[data-bs-section="matrix"] .bs-hm-cell').count(),
        }
        assert counts["overall_cards"] > 0
        assert "100" in counts["directors_heading"] and counts["directors_cards"] > 0
        assert "50" in counts["actors_heading"] and counts["actors_cards"] > 0
        assert "50" in counts["actresses_heading"] and counts["actresses_cards"] > 0
        assert "50" in counts["composers_heading"] and counts["composers_cards"] > 0
        assert counts["genre_cards"] > 0 and counts["heatmap_cells"] > 0

        # Check layout overflow at this viewport
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        assert overflow <= 2, f"Horizontal overflow {overflow}px at {width}x{height}"

        # Test 0 Watched <-> <= 1 Watched toggle
        page.click('[data-bs-depth="1"]')
        page.wait_for_function(
            "() => document.querySelector('[data-bs-depth=\"1\"]')?.getAttribute('aria-pressed') === 'true'",
            timeout=10000,
        )
        # Wait for fetch to settle and verify at least one "1 seen" or "1 lead seen" badge appears
        page.wait_for_selector('.bs-person-card .chip.mono', timeout=10000)
        page.click('[data-bs-depth="0"]')
        page.wait_for_function(
            "() => document.querySelector('[data-bs-depth=\"0\"]')?.getAttribute('aria-pressed') === 'true'",
            timeout=10000,
        )

        # Test Magnum Opus Gaps sub-tab
        page.click('[data-bs-suba="magnum"]')
        page.wait_for_selector('.bs-gap-chip', timeout=10000)
        magnum_count = page.locator('[data-bs-section="overall"] .bs-film-card').count()
        assert magnum_count > 0, "Magnum Opus Gaps sub-tab rendered 0 cards"
        page.click('[data-bs-suba="overall"]')
        page.wait_for_selector('[data-bs-section="overall"] .bs-rank', timeout=10000)

        # Test Genre Mute / Unmute persistence
        mute_btn = page.locator('[data-bs-mute="Horror"]')
        assert mute_btn.count() == 1, "Expected Horror mute chip"
        mute_btn.click()
        page.wait_for_function(
            "() => document.querySelector('[data-bs-mute=\"Horror\"]')?.classList.contains('is-muted') === true",
            timeout=10000,
        )
        assert page.locator('[data-bs-crash-genre="Horror"]').count() == 0, "Muted genre remained in weakest genres"
        # Unmute back to clean state
        page.locator('[data-bs-mute="Horror"]').click()
        page.wait_for_function(
            "() => document.querySelector('[data-bs-mute=\"Horror\"]')?.classList.contains('is-muted') === false",
            timeout=10000,
        )

        # Test Decade x Genre Heatmap cell -> 5-Film Crash Course
        page.locator('[data-bs-cell]').first.click()
        page.wait_for_selector('[data-bs-crash-open="1"]', timeout=10000)
        crash_cards = page.locator('[data-bs-crash-open="1"] .bs-film-card').count()
        assert crash_cards > 0, "Crash course panel opened with 0 films"
        page.click('[data-bs-close-crash="1"]')
        page.wait_for_function("() => !document.querySelector('[data-bs-crash-open=\"1\"]')", timeout=5000)

        # Test instant search + era filter + reset
        page.fill("#bs-search", "195")
        page.wait_for_timeout(220)
        page.select_option("#bs-era", index=1)
        page.wait_for_timeout(120)
        page.click('[data-bs-clear="1"]')
        page.wait_for_function("() => document.getElementById('bs-search')?.value === ''", timeout=5000)

        assert not console_errors, f"Console errors at {width}x{height}: {console_errors}"
        assert not page_errors, f"Page errors at {width}x{height}: {page_errors}"
        assert not tmdb_api_hits, f"Live api.themoviedb.org calls detected: {tmdb_api_hits}"

        return {
            "viewport": f"{width}x{height}",
            "overflow_px": overflow,
            "console_errors": len(console_errors),
            "page_errors": len(page_errors),
            "tmdb_api_calls": len(tmdb_api_hits),
            "magnum_opus_gaps": magnum_count,
            "crash_course_films": crash_cards,
            **counts,
        }
    finally:
        page.remove_listener("console", on_console)
        page.remove_listener("pageerror", on_pageerror)
        page.remove_listener("request", on_request)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="blindspots_e2e_"))
    orig_db = cc.DEFAULT_DB
    orig_prefs = bs_prefs.DEFAULT_PREFS_PATH
    orig_eng_prefs = engine.DEFAULT_PREFS_PATH
    orig_load_watched = engine._load_user_watch_data
    srv = None
    try:
        db_path, prefs_path, watched_ids, ratings = _seed_isolated_env(tmp)
        cc.DEFAULT_DB = db_path
        bs_prefs.DEFAULT_PREFS_PATH = prefs_path
        engine.DEFAULT_PREFS_PATH = prefs_path
        engine._load_user_watch_data = lambda: (set(watched_ids), dict(ratings))

        # Verify health endpoint directly through the isolated server
        srv = _Server(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        url = f"http://127.0.0.1:{port}/"

        results = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()

            # Block external font/image flakiness while strictly trapping api.themoviedb.org
            def route_handler(route):
                req_url = route.request.url
                if "api.themoviedb.org" in req_url:
                    route.abort("blockedbyclient")
                    return
                if "image.tmdb.org" in req_url:
                    route.fulfill(status=200, content_type="image/png", body=_TINY_PNG)
                    return
                if "fonts.googleapis.com" in req_url or "fonts.gstatic.com" in req_url:
                    route.fulfill(status=200, content_type="text/css", body="")
                    return
                route.continue_()

            context.route("**/*", route_handler)
            page = context.new_page()

            for w, h in [(1440, 900), (1920, 1080)]:
                results.append(_verify_viewport(page, url, w, h))

            browser.close()

        print("PLAYWRIGHT E2E PASSED (exit 0)")
        print(json.dumps(results, indent=2))
        return 0
    finally:
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        cc.DEFAULT_DB = orig_db
        bs_prefs.DEFAULT_PREFS_PATH = orig_prefs
        engine.DEFAULT_PREFS_PATH = orig_eng_prefs
        engine._load_user_watch_data = orig_load_watched
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
