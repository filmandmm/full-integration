"""Colour palettes: what your films look like, and which looks you rate highest.

Each film's look is read from its TMDB backdrop (a still from the film, which shows the grade and lighting
better than a poster). Pillow reduces the still to five swatches plus its average lightness and saturation,
and the film is filed under one palette family (monochrome, shadow, amber, crimson, verdant, teal/cold,
violet/neon, pastel). Results are cached per film in ``data/cache/colors.json``; the first run reads about
2,500 stills in the background and later runs only read new films.
"""
from __future__ import annotations

import colorsys
import io
import json
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .config import PATHS
from .io_utils import write_json_atomic

CACHE = PATHS.cache / "colors.json"
IMG = "https://image.tmdb.org/t/p/w300"
_S = {"running": False, "done": 0, "total": 0, "t": 0.0, "report": None, "report_t": 0.0}
_LOCK = threading.Lock()

FAMILIES = {
    "mono": ("Black & white, near-monochrome", "Little or no colour: silver, grey and ink."),
    "muted": ("Muted & desaturated", "Greys, browns and washed-out naturalism."),
    "shadow": ("Low-key shadow", "Mostly darkness, lit in pools."),
    "amber": ("Amber, gold & sodium", "Warm yellows and oranges: magic hour, tungsten, firelight."),
    "crimson": ("Crimson & blood red", "Reds dominate the frame."),
    "verdant": ("Verdant & earthy greens", "Forests, fields, moss and olive tones."),
    "cold": ("Teal & cold blue", "Night blues, steel and sea."),
    "neon": ("Violet, magenta & neon", "Purples, pinks and artificial light."),
    "pastel": ("Bright & pastel", "High-key, airy, washed with light."),
}


def _load() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def analyse(data: bytes) -> dict:
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((160, 90))
    px = list(im.getdata())
    hls = [colorsys.rgb_to_hls(r / 255, g / 255, b / 255) for r, g, b in px]
    hls = [x for x in hls if x[1] > 0.035] or hls          # ignore letterbox bars
    n = len(hls) or 1
    light = sum(x[1] for x in hls) / n
    sat_px = [(h, l, s) for h, l, s in hls if s > 0.25 and 0.12 < l < 0.88]
    sat = sum(x[2] * (1 - abs(2 * x[1] - 1)) for x in hls) / n          # chroma-ish, so grey-dark pixels count low
    hist = [0.0] * 24
    for h, l, s in sat_px:
        hist[int(h * 24) % 24] += s
    q = im.quantize(colors=5, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()[:15]
    counts = sorted(q.getcolors(), reverse=True)
    rgb = [tuple(pal[i * 3:i * 3 + 3]) for _, i in counts[:5]]
    vis = [c for c in rgb if 18 < sum(c) / 3 < 245] or rgb
    sw = ["#%02x%02x%02x" % c for c in vis + [c for c in rgb if c not in vis]][:5]
    colourful = len(sat_px) / n
    if sat < 0.035 or colourful < 0.02:
        fam = "mono"
    elif light < 0.2:
        fam = "shadow"
    elif light > 0.58 and sat < 0.3:
        fam = "pastel"
    elif sat < 0.1:
        fam = "muted"
    else:
        b = max(range(24), key=lambda i: hist[i])
        deg = b * 15 + 7.5
        fam = ("crimson" if deg < 15 or deg >= 335 else "amber" if deg < 65 else "verdant" if deg < 165
               else "cold" if deg < 255 else "neon")
    return {"f": fam, "sw": sw, "l": round(light, 3), "s": round(sat, 3), "h": [round(x, 1) for x in hist]}


def _fetch(path: str) -> dict | None:
    try:
        req = urllib.request.Request(IMG + path, headers={"User-Agent": "cinema-app"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return analyse(r.read())
    except Exception:
        return None


def _targets() -> list[tuple[int, str]]:
    from .nextup import _cat, _embeddings
    emb = _embeddings()
    ids = list(emb["rated"].keys())
    P = emb["pool"]
    order = sorted(range(len(P["ids"])), key=lambda i: -float(P["mu"][i]))[:700]
    ids += [int(P["ids"][i]) for i in order]
    cat, out, seen = _cat(), [], set()
    for i in ids:
        if i in seen:
            continue
        seen.add(i)
        c = cat.get(f"m{i}") or {}
        b = c.get("backdrop") or c.get("poster")
        if b and b != "None":
            out.append((int(i), b))
    return out


def build() -> None:
    with _LOCK:
        if _S["running"]:
            return
        _S["running"] = True
    try:
        have = _load()
        todo = [(i, p) for i, p in _targets() if str(i) not in have]
        _S.update(done=0, total=len(todo), t=time.time())
        CACHE.parent.mkdir(parents=True, exist_ok=True)      # before the first checkpoint, not after the last
        with ThreadPoolExecutor(8) as ex:
            for k, ((i, _), res) in enumerate(zip(todo, ex.map(lambda t: _fetch(t[1]), todo))):
                if res:
                    have[str(i)] = res
                _S["done"] = k + 1
                if (k + 1) % 200 == 0:
                    write_json_atomic(CACHE, have)
        write_json_atomic(CACHE, have)
        _S["report"] = None
    finally:
        _S["running"] = False


def report(start: bool = False) -> dict:
    col = _load()
    if start and not _S["running"] and (not col or time.time() - _S["t"] > 6 * 3600):
        threading.Thread(target=build, daemon=True, name="palettes").start()
    prog = {"running": _S["running"], "done": _S["done"], "total": _S["total"]}
    if _S["report"] and _S["report_t"] > time.time() - 300 and not _S["running"]:
        return {**_S["report"], "progress": prog}
    from .nextup import _embeddings
    emb = _embeddings()
    rated = emb["rated"]
    P = emb["pool"]
    pool = {int(i): k for k, i in enumerate(P["ids"])}
    mean = sum(r.get("r") or 0 for r in rated.values()) / max(1, len(rated))
    fams = {k: {"key": k, "name": v[0], "blurb": v[1], "films": [], "unseen": []} for k, v in FAMILIES.items()}
    for sid, c in col.items():
        i = int(sid)
        F = fams.get(c["f"])
        if not F:
            continue
        if i in rated and rated[i].get("r") is not None:
            r = rated[i]
            F["films"].append({"id": i, "t": r.get("t"), "y": r.get("y"), "p": r.get("p"), "r": r["r"], "sw": c["sw"]})
        elif i in pool:
            k = pool[i]
            F["unseen"].append({"id": i, "t": P["t"][k], "y": P["y"][k], "p": P["p"][k], "mu": round(float(P["mu"][k]), 2), "sw": c["sw"]})
    out = []
    for F in fams.values():
        fl = F["films"]
        if len(fl) < 5:
            continue
        avg = sum(f["r"] for f in fl) / len(fl)
        n = len(fl)
        shrunk = (avg * n + mean * 8) / (n + 8)
        fl.sort(key=lambda f: -f["r"])
        F["unseen"].sort(key=lambda f: -f["mu"])
        sw = [f["sw"][0] for f in fl[:40]]
        out.append({**{k: F[k] for k in ("key", "name", "blurb")}, "n": n, "avg": round(avg, 2),
                    "diff": round(shrunk - mean, 2), "share": round(n / max(1, len(rated)), 3),
                    "swatch": [f["sw"][0] for f in fl[:6]] if sw else [], "films": fl[:24], "unseen": F["unseen"][:16],
                    "fives": sum(1 for f in fl if f["r"] >= 5)})
    out.sort(key=lambda x: -x["diff"])
    rep = {"palettes": out, "mean": round(mean, 2), "n_read": len(col)}
    _S.update(report=rep, report_t=time.time())
    return {**rep, "progress": prog}
