"""Build a single self-contained HTML file (app + data) — e.g. to AirDrop to the phone or open offline.

fragment=True writes the page body only (no doctype/html/head wrapper), for hosts that add their own.
"""
from __future__ import annotations

import base64
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import PATHS

POSTER_CACHE = PATHS.cache / "posters"


def _poster_paths(b: dict) -> list[tuple[str, str]]:
    """(poster path, size) in priority order: what you see first gets embedded first."""
    seen, out = set(), []

    def add(p, size="w92"):
        if p and p not in seen:
            seen.add(p); out.append((p, size))

    def walk(o, size="w92"):
        if isinstance(o, dict):
            if isinstance(o.get("p"), str) and o["p"].startswith("/"):
                add(o["p"], size)
            for v in o.values():
                walk(v, size)
        elif isinstance(o, list):
            for v in o:
                walk(v, size)

    fav = b.get("favorites") or {}
    rated = {r["id"]: r for r in b.get("rated", [])}
    walk((fav.get("chart") or {}).get("items", []), "w154")
    for hall in fav.get("halls", []):
        walk([rated[i] for i in hall.get("ids", []) if i in rated], "w154" if hall.get("star") == 5 else "w92")
    for k in ("best", "safe", "discovery", "auto_watchlist"):
        walk(b["feed"].get(k, [])[:40], "w154")
    for k in ("experiments", "your_watchlist", "best", "safe", "discovery"):
        walk(b["feed"].get(k, []))
    for lane in b.get("recent", {}).get("lanes", []):
        walk(lane.get("items", []), "w154")
    walk(b.get("recent", {}).get("films", [])[:50])
    walk(b.get("fingerprint")); walk(b.get("lenses")); walk(b.get("hypotheses"))
    walk(b.get("negative")); walk(b.get("ambition"))
    for role in ("director", "dop", "composer", "writer", "editor", "cast"):
        for r in b["people"].get(role, [])[:40]:
            walk(r.get("films", [])[:4]); walk(r.get("unseen", []))
    walk(sorted(b.get("rated", []), key=lambda r: -r["r"])[:300])
    return out


def _fetch(path: str, size: str) -> bytes | None:
    POSTER_CACHE.mkdir(parents=True, exist_ok=True)
    f = POSTER_CACHE / f"{size}{path.replace('/', '_')}"
    if f.exists():
        return f.read_bytes()
    try:
        with urllib.request.urlopen(f"https://image.tmdb.org/t/p/{size}{path}", timeout=20) as r:
            data = r.read()
        f.write_bytes(data)
        return data
    except Exception:
        return None


def embed_posters(b: dict, budget_bytes: int = 9_000_000, log=print) -> dict[str, str]:
    paths = _poster_paths(b)
    with ThreadPoolExecutor(12) as ex:
        imgs = list(ex.map(lambda ps: _fetch(*ps), paths))
    out, total = {}, 0
    for (p, _), data in zip(paths, imgs):
        if not data:
            continue
        uri = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        if total + len(uri) > budget_bytes:
            break
        out[p] = uri
        total += len(uri)
    log(f"embedded {len(out)} of {len(paths)} posters ({total / 1e6:.1f} MB)")
    return out


def build(out: Path, fragment: bool = False, posters: bool = True) -> Path:
    css = (PATHS.web / "styles.css").read_text(encoding="utf-8")
    js = (PATHS.web / "app.js").read_text(encoding="utf-8")
    b = json.loads(PATHS.bundle.read_text(encoding="utf-8"))
    if posters:
        b["posters"] = embed_posters(b)
    data = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
    # keep </script> sequences inside JSON from closing the tag
    data = data.replace("</", "<\\/")
    fonts = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Big+Shoulders+Display:wght@600;700;800'
             '&family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@400;500;600&display=swap">')
    body = f"""<header class="top"><div class="brand">Cine<span>·</span>Intel</div><div class="edge"></div><button class="labbtn" data-tab="lab" aria-label="Lab: accuracy, sync and export">Lab</button></header>
<main><div class="empty">Loading your film data…</div></main>
<nav class="tabs" aria-label="Sections"></nav>
<script>window.__BUNDLE__ = {data};</script>
<script>{js}</script>"""
    head = f"""<title>Cinematic Intelligence</title>
<meta name="claude:viewport-fit-sides" content="cover">
{fonts}
<style>{css}</style>"""
    if fragment:
        html = head + "\n" + body
    else:
        html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">{head}</head><body>{body}</body></html>"""
    out.write_text(html, encoding="utf-8")
    return out
