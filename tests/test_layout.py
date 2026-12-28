"""The page uses a wide screen (sidebar, full-width content) and still fits a phone (bottom tab bar, nothing cut off).

Runs web/ in headless Chromium with every request answered from the repo and the sample bundle, so there is no server and
no network. Skipped where Playwright or its browser isn't installed (it is not a project dependency)."""
from __future__ import annotations

import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
BUNDLE = ROOT / "tests" / "sample" / "web" / "data" / "bundle.json"
TABS = ["next", "discover", "genres", "forme", "rewatch", "profile", "blindspots", "downloads", "health", "lab"]


def test_offline_shell_lists_every_script_the_page_loads():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    shell = re.search(r"SHELL\s*=\s*\[(.*?)\]", (WEB / "sw.js").read_text(encoding="utf-8"), re.S).group(1)
    for name in re.findall(r'<script src="([^"?]+)', html):
        assert f'"{name}"' in shell, name


@pytest.fixture(scope="module")
def browser():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:
            pytest.skip(f"no Chromium for Playwright: {type(e).__name__}")
        yield b
        b.close()


def _answer(route):
    u = urlsplit(route.request.url)
    f = BUNDLE if u.path == "/data/bundle.json" else WEB / (u.path.lstrip("/") or "index.html")
    if u.hostname == "cinema.test" and f.is_file():
        route.fulfill(body=f.read_bytes(), content_type=mimetypes.guess_type(f.name)[0] or "application/octet-stream")
    else:
        route.fulfill(status=404, body="")


@pytest.fixture
def open_page(browser):
    ctxs = []

    def go(width, tab="next", height=900):
        c = browser.new_context(viewport={"width": width, "height": height}, service_workers="block",
                                reduced_motion="reduce")
        ctxs.append(c)
        c.route("**/*", _answer)
        c.add_init_script(f"localStorage.setItem('cinema.tab2', {json.dumps(json.dumps(tab))})")
        pg = c.new_page()
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.goto("http://cinema.test/")
        pg.wait_for_selector(f'[data-tab="{tab}"][aria-current="page"]')
        return pg
    yield go
    for c in ctxs:
        c.close()


BOX = """() => { const r = (q) => { const b = document.querySelector(q).getBoundingClientRect();
  return {x: b.left, y: b.top, w: b.width, h: b.height, r: b.right, b: b.bottom}; };
  return {main: r("main"), tabs: r(".tabs"), lab: r('.labbtn[data-tab="lab"]'),
          over: document.documentElement.scrollWidth - innerWidth}; }"""


@pytest.mark.parametrize("width", [1000, 1440, 1920, 2280])
def test_a_wide_screen_gets_a_sidebar_and_full_width_pages(open_page, width):
    pg = open_page(width)
    for tab in TABS:
        pg.click(f'.shell [data-tab="{tab}"]')
        m = pg.evaluate(BOX)
        assert m["over"] <= 0, (tab, m)
        assert m["tabs"]["r"] <= m["main"]["x"] + 1 and m["tabs"]["w"] < 220, (tab, m)
        assert m["tabs"]["w"] + m["main"]["w"] > width * 0.95, (tab, m)
        assert m["lab"]["y"] > m["tabs"]["b"] - 1, (tab, m)
    assert pg.errors == []


@pytest.mark.parametrize("width", [360, 390, 768])
def test_a_phone_keeps_the_bottom_bar_and_nothing_is_cut_off(open_page, width):
    pg = open_page(width)
    for tab in TABS:
        pg.click(f'.shell [data-tab="{tab}"]')
        m = pg.evaluate(BOX)
        assert m["over"] <= 0, (tab, m)
        assert abs(m["tabs"]["b"] - 900) < 1 and m["tabs"]["w"] == width, (tab, m)
        assert m["lab"]["r"] <= width, (tab, m)
    assert pg.errors == []


def test_the_film_window_has_two_columns_and_closes(open_page):
    for width, columns in ((1440, 2), (390, 1)):
        pg = open_page(width, "profile")
        pg.click("main [data-film]")
        pg.wait_for_selector(".film-sheet .form")
        xs = pg.evaluate("[...document.querySelectorAll('.film-sheet .panel')].map(e => Math.round(e.getBoundingClientRect().left))")
        assert len(set(xs)) == columns, (width, xs)
        if columns == 2:
            pg.click(".film-sheet .grab button")
        else:
            pg.keyboard.press("Escape")
        pg.wait_for_selector(".film-sheet", state="detached")
        assert pg.errors == []
