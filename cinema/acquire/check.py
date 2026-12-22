"""Command-line checks for Add to Plex: ``cinema plex-check`` and ``cinema plex-add``."""
from __future__ import annotations

import math
import re
import time
from pathlib import Path

from . import jobs
from .plex import Plex
from .settings import load
from .torbox import TorBox

OK, BAD, WARN = "  [ok]  ", "  [!!]  ", "  [--]  "


def run() -> int:
    s = load()
    bad = 0
    print("Add to Plex: settings check (values come from .env; nothing is printed that is secret)\n")
    for k in s.missing():
        print(BAD, f"{k} is not set in .env"); bad += 1
    if s.torbox_key:
        try:
            me = TorBox(s.torbox_key).me() or {}
            print(OK, f"TorBox key works (plan {me.get('plan', '?')})")
        except Exception as e:
            print(BAD, f"TorBox: {e}"); bad += 1
    if s.movies_dir:
        p = Path(s.movies_dir)
        if p.is_dir():
            try:
                t = p / ".cinema-write-test"; t.write_text("ok"); t.unlink()
                print(OK, f"Plex folder {p} exists and is writable")
            except OSError as e:
                print(BAD, f"can't write to {p}: {e}"); bad += 1
        else:
            print(BAD, f"PLEX_MOVIES_DIR {p} doesn't exist on this computer"); bad += 1
    if s.plex_token:
        try:
            px = Plex(s.plex_url, s.plex_token)
            secs = px.sections()
            print(OK, f"Plex reachable at {s.plex_url}: " + "; ".join(f"{x['id']}={x['title']} ({x['type']})" for x in secs))
            sec = px.section_for(s.movies_dir, s.plex_section) if s.movies_dir else None
            if sec:
                print(OK, f"downloads go to library '{sec['title']}' (id {sec['id']}) {sec['paths']}")
            else:
                print(BAD, "no movie library contains PLEX_MOVIES_DIR: add that folder to a Plex movie library, or set PLEX_SECTION_ID"); bad += 1
        except Exception as e:
            print(BAD, f"Plex: {e}"); bad += 1
    film = {"tmdb": 157336, "title": "Interstellar", "year": 2014, "imdb": "tt0816692", "alt": []}
    print(f"\nRelease sources (test search: {film['title']}):")
    if not s.sources():
        print(BAD, "no sources configured"); bad += 1
    from .sources import SOURCES
    for n in s.sources():
        t0 = time.time()
        try:
            rows = SOURCES[n](s, film)
            print(OK if rows else WARN, f"{n}: {len(rows)} releases in {time.time() - t0:.1f}s")
        except Exception as e:
            print(BAD, f"{n}: {e}")
    off = [n for n, ok in (("seedpool", s.seedpool_key), ("TorrentLeech via Prowlarr", s.prowlarr_key)) if not ok]
    if off:
        print(WARN, "not configured: " + ", ".join(off))
    print("\nAll good." if not bad else f"\n{bad} problem(s) above.")
    return 1 if bad else 0


def _resolve(q: str) -> tuple[int, str, int | None]:
    if q.strip().isdigit():
        return int(q), "", None
    m = re.match(r"(.+?)\s*\(?((?:19|20)\d{2})\)?\s*$", q)
    title, year = (m.group(1), m.group(2)) if m else (q, None)
    from ..tmdb import TMDB
    res = TMDB().search_movie(title, year)
    if not res:
        raise SystemExit(f"TMDB has no film called {q!r}")
    r = res[0]
    return r["id"], r.get("title", ""), int((r.get("release_date") or "0")[:4]) or None


def add(q: str, dry_run: bool = False, seen_ok: bool = False) -> int:
    s = load()
    tid, title, year = _resolve(q)
    film = jobs.film_info(tid, title, year)
    print(f"{film['title']} ({film['year']})  TMDB {tid}  IMDb {film['imdb']}")
    cands, report = jobs.find_candidates(s, film)
    print("sources: " + ", ".join(f"{k} {v['n']}" + (" (error)" if v["error"] else "") for k, v in report.items()))
    for i, c in enumerate(cands[:12]):
        sc = "rejected" if c["score"] == -math.inf else f"{c['score']:6.1f}"
        gb = f"{(c.get('size') or 0) / 1e9:5.1f} GB"
        print(f"{'>' if i == 0 else ' '} {sc}  {gb}  {str(c.get('seeders') or '-'):>4} seeds  {'C' if c.get('cached') else ' '}  {c['title'][:90]}  [{c['source']}]")
    if dry_run:
        return 0
    if not seen_ok and jobs.seen_already(tid, film["title"], film["year"]):
        print("you've already seen this film, so it wasn't added; run again with --seen-ok to fetch it anyway")
        return 1
    j = jobs.submit(tid, film["title"], film["year"])
    print(f"started job {j['id']}; follow it in the app, or wait here (Ctrl+C leaves it running only while this window is open)")
    last = None
    while True:
        j = jobs.get(j["id"])
        line = f"{j['status']} {round((j.get('progress') or 0) * 100)}%"
        if line != last:
            print(" ", line, "-", (j.get("log") or [""])[-1]); last = line
        if j["status"] not in jobs.ACTIVE:
            return 0 if j["status"] in ("done", "in_plex") else 1
        time.sleep(3)
