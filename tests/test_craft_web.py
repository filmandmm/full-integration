"""The Craft Studio page: its scripts parse, it's in the offline shell, and every tab renders and reacts, in a headless
browser with every answer made up here. Skipped where Playwright, its browser or node isn't installed."""
import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_layout import BUNDLE, WEB, browser  # noqa: F401

MODULES = sorted((WEB / "modules").glob("*.js"))
MIME = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json", ".svg": "image/svg+xml"}


@pytest.mark.skipif(not shutil.which("node"), reason="node isn't installed")
@pytest.mark.parametrize("path", [WEB / "app.js", *MODULES], ids=lambda p: p.name)
def test_scripts_parse(path):
    r = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_the_modules_are_in_the_offline_shell_and_the_update_check():
    shell, app = (WEB / "sw.js").read_text(encoding="utf-8"), (WEB / "app.js").read_text(encoding="utf-8")
    assert MODULES
    for f in (WEB / "modules").iterdir():
        assert f'"modules/{f.name}"' in shell and f'"{f.name}"' in app, f.name


def card(i, t, **kw):
    return {"id": i, "t": t, "y": 2000, "p": None, "rt": 100, "lang": "fr", "countries": ["FR"], "genres": ["Drama"], "dir": ["A <b>Director</b>"], "mu": 3.9, "tone": 0,
            "pace": {"level": "slow", "basis": "measured"}, "load": {"level": "light", "basis": "measured", "words_per_min": 20}, "file": None, **kw}


LINK = {"type": "crew", "person": "Shared Hand", "person_id": 1, "roles": [["editor"], ["editor"]], "years_apart": 2}
ROOM = {"id": 1, "name": "Den", "state": "ready", "screen_in": 65, "notes": "", "flags": {"av1": "no", "channels": 2}}
FINDING = {"id": 1, "name": "Den", "state": "ready", "grade": "D", "score": 50, "confidence": "high", "findings": [{"area": "sound", "level": "bad", "text": "No <i>sound</i>", "cost": 40}]}
DEEP = {"shots": 3, "shot_median_s": 3, "longest_s": 4, "shot_hist": [["under 2 s", 1], ["2-5 s", 2]], "light_hist": [1, 2], "dark_pct": 5, "lra": 12.0, "hdr_scale": False, "strip": ["#ff0000", "#00ff00"]}
SCORES = {"direction_staging": "Direction and staging", "sound_score": "Sound and score"}
SEEN = {"id": 9, "t": "Old Film", "y": "1999", "p": None, "r": 3.0, "d": "2020-01-01"}
API = {
    "route": {"items": [card(1, "First <script>x</script>")], "considered": 10, "left_out": {"too long": 9}, "source": "all_unseen"},
    "double-bills": {"mode": "lineage", "mode_text": "Text", "order": "slower first", "pairs": [{"first": card(1, "First"), "second": card(2, "Second"), "links": [LINK], "intermission": 15, "total_min": 215, "spare_min": 25, "sub_min": 0}]},
    "programs": {"programs": [{"id": 1, "kind": "chain", "title": "Mine", "items": [{"film": {"t": "First", "y": 2000}}]}]},
    "find": {"results": [{"id": 1, "t": "First", "y": 2000, "seen": False}]},
    "lineage": {"found": True, "note": "", "films": [card(1, "First"), card(2, "Second")], "links": [LINK]},
    "profile": {"rooms": [ROOM], "using": [ROOM], "flags": {"av1": "AV1 video"}, "answers": ["yes", "no", "unverified"], "states": ["ready", "planned", "off"]},
    "library": {"files": [{"file_id": 1, "tmdb": 1, "title": "First", "year": 2000, "file": "a.mkv", "gb": 9, "scans": {}, "rooms": [{**FINDING, "worst": "No sound"}], "width": 1920, "height": 1080,
                           "codec": "h264", "hdr": None, "bitrate": None, "sound": None}], "tools": {"ffprobe": "available", "ffmpeg": "unavailable"}, "counts": {}, "rooms": [ROOM]},
    "film/1/presentation": {"film": {"id": 1}, "status": "measured", "copies": [{"file_id": 1, "tmdb": 1, "file": "a.mkv", "gb": 9, "scans": {}, "rooms": [FINDING], "shape": None, "subs": None, "subs_why": "none found", "deep": DEEP}]},
    "film/1/dossier": {"film": card(1, "First"), "seen": False, "rating": None, "context": {"year": 2000, "yours": [], "widely_seen": []}, "copies": [], "missing_roles": ["editor"], "original_ratio": "unverified", "left_out": "",
                       "people": [{"role": "composer", "name": "Shared Hand", "rated": 1, "mean": 5, "anchors": [{"id": 9, "t": "Loved Film", "y": 1999, "r": 5}]}]},
    "reevaluate": {"note": "n", "context": {"total": 1, "items": [{**SEEN, "why": [{"person": "Shared Hand", "role": "editor", "n": 3, "films": [SEEN]}]}]},
                   "presentation": {"total": 1, "items": [{**SEEN, "text": "You now own a grade A copy"}]}, "deviation": {"total": 1, "items": [{**SEEN, "expected": 4.6, "gap": -1.6, "because": ["in the canon list"]}]}},
    "chemistry": {"rows": [{"director": "Dee", "person": "Pea", "roles": ["editor"], "n": 3, "mean": 4, "effect": -0.004, "ci": [-0.1, 0.1], "separable": False, "films": [SEEN]}], "total": 1, "films": 9, "note": "n"},
    "drift": {"quarters": ["2024Q1", "2024Q2"], "undated": 0, "note": "n", "groups": [{"kind": "all", "label": "All films", "cells": [[10, 30, 10, -5], [10, 40, 10, 5]]}, {"kind": "runtime", "label": "under 90 min", "cells": [[2, 6, 2, 0], None]}]},
    "debriefs": {"items": [], "means": {k: {"n": 0, "mean": None} for k in SCORES}, "labels": SCORES, "tags": ["fresh", "fatigued"], "note": "n"},
}


@pytest.fixture
def studio(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block", reduced_motion="reduce")
    posts = []

    def answer(route):
        u, req = urlsplit(route.request.url), route.request
        name = u.path.removeprefix("/api/craft/")
        if u.path.startswith("/api/craft/"):
            if req.method == "POST":
                posts.append((name, json.loads(req.post_data)))
            d = API.get(name)
            return route.fulfill(status=200 if d or req.method == "POST" else 404, content_type="application/json", body=json.dumps(d or {}))
        f = BUNDLE if u.path == "/data/bundle.json" else WEB / (u.path.lstrip("/") or "index.html")
        if u.hostname == "cinema.test" and f.is_file():
            return route.fulfill(body=f.read_bytes(), content_type=MIME.get(f.suffix, "application/octet-stream"))
        return route.fulfill(status=404, body="")
    ctx.route("**/*", answer)
    ctx.add_init_script("localStorage.setItem('cinema.tab2', '\"craft\"')")
    pg = ctx.new_page()
    pg.errors, pg.posts = [], posts
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto("http://cinema.test/")
    pg.wait_for_selector("#craft .cf-film")
    yield pg
    assert pg.errors == []
    ctx.close()


def tab(pg, name, wait):
    pg.click(f'[data-cftab="{name}"]')
    pg.wait_for_selector(wait)
    assert not pg.locator("#craft .cf-problem").count() and pg.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    return pg.inner_text(".cf-body")


def test_every_tab_shows_its_answer(studio):
    pg = studio
    assert "First <script>x</script>" in tab(pg, "tonight", ".cf-film") and not pg.locator("#craft script, .cf-film b").count(), "titles and names are never markup"
    assert "Shared Hand, editor on both" in (t := tab(pg, "bills", ".cf-bill")) and "100 + 15 break + 100 = 215 min" in t
    assert "A gap" in tab(pg, "looks", ".cf-look").replace("a gap", "A gap")
    assert "None of these pairings stands clear of zero" in (t := tab(pg, "people", ".cf-table")) and "\u22120.00" not in t
    text = tab(pg, "files", "[data-open]")
    assert "ffmpeg: unavailable" in text
    pg.click("[data-open]")
    pg.wait_for_selector(".cf-strip")
    assert "No <i>sound</i>" in pg.inner_text(".cf-detail")


def test_taste_over_time_follows_the_slider(studio):
    tab(studio, "drift", ".cf-multi figure")
    assert studio.inner_text(".cf-multi .v") == "3.50★" and studio.locator(".cf-multi figure").count() == 1, "a group with 2 films is not drawn"
    studio.fill('input[type="range"]', "0")
    assert studio.inner_text(".cf-multi .v") == "3.00★" and studio.inner_text("#craft output") == "March 2024"
    studio.select_option("[data-what]", "gap")
    assert studio.inner_text(".cf-multi .v") == "−0.50★"


def test_a_chain_and_the_page_before_you_watch(studio):
    tab(studio, "chains", ".cf-pick input")
    studio.fill('[data-end="a"] input', "fir")
    studio.click('[data-end="a"] [data-hit]')
    studio.wait_for_selector(".cf-chain li")
    assert "2 years apart" in studio.inner_text(".cf-chain")
    studio.click("[data-cfdossier]")
    studio.wait_for_selector("dialog[open] .cf-dtitle")
    assert "Loved Film" in studio.inner_text("dialog") and "Not in local catalog: editor" in studio.inner_text("dialog")
    studio.click("[data-shut]")
    assert not studio.locator("dialog[open]").count()


def test_a_debrief_survives_a_redraw_and_is_sent_whole(studio):
    tab(studio, "debrief", ".cf-debrief")
    studio.fill(".cf-debrief .cf-pick input", "fir")
    studio.click(".cf-debrief [data-hit]")
    studio.click('[data-k="sound_score"][data-n="4"]')
    studio.check('[name="tag"][value="fresh"]')
    studio.click('.shell [data-tab="lab"]')
    studio.click('.shell [data-tab="craft"]')
    studio.wait_for_selector(".cf-debrief")
    assert studio.get_attribute('[data-k="sound_score"][data-n="4"]', "aria-pressed") == "true"
    studio.click(".cf-debrief .btn.primary")
    studio.wait_for_selector(".toast")
    name, body = studio.posts[-1]
    assert name == "debrief" and (body["tmdb"], body["scores"], body["tags"], body["profile_id"]) == (1, {"sound_score": 4}, ["fresh"], None)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", body["watched_on"])


def test_a_room_is_saved_with_every_answer(studio):
    tab(studio, "files", "[data-edit='1']")
    studio.click("[data-edit='1']")
    studio.select_option('[name="state"]', "planned")
    studio.click(".cf-roomform .primary")
    studio.wait_for_selector(".toast")
    assert studio.posts[-1] == ("profile", {"id": 1, "name": "Den", "state": "planned", "screen_in": 65, "notes": "", "flags": {"av1": "no", "channels": 2}})


@pytest.mark.parametrize("width", [360, 390])
def test_five_header_buttons_fit_a_phone_with_a_download_count(browser, width):
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    pg = ctx.new_page()
    html = (WEB / "index.html").read_text(encoding="utf-8")
    pg.set_content(re.sub(r"<(link|script)[^>]*>(</script>)?", "", html).replace("<span>Downloads</span>", "<span>Downloads 12</span>"))
    pg.add_style_tag(content=(WEB / "styles.css").read_text(encoding="utf-8"))
    rights = pg.evaluate("[...document.querySelectorAll('.labbtn')].map((b) => b.getBoundingClientRect().right)")
    ctx.close()
    assert len(rights) == 5 and max(rights) <= width, rights
