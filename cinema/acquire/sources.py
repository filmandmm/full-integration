"""Where releases come from. Each source returns a list of candidates:

    {"title": release name, "size": bytes, "seeders": int|None, "hash": info hash|None, "magnet": str|None,
     "torrent_url": url of a .torrent (private trackers)|None, "private": bool, "source": name}

Verified 2026-12-13 (see docs/ADD_TO_PLEX.md for links):
  * seedpool runs UNIT3D: GET /api/torrents/filter?imdbId=&api_token=  (response fields checked defensively)
  * Prowlarr: GET /api/v1/search?query=&categories=2000  with X-Api-Key. TorrentLeech goes through Prowlarr,
    the route TorrentLeech members use for automation, because TorrentLeech has no public API.
  * Zilean (indexes Debrid Media Manager's public hashlists): GET /dmm/filtered?ImdbId=
  * Torrentio: GET /stream/movie/<imdb>.json   (public; release name, seeders and size are parsed from text)
  * TorBox search API: GET /torrents/imdb:<id>  GUESS: endpoint and fields not confirmed from docs yet.
Debrid Media Manager's own search needs a CAPTCHA-backed token, so it is reached through Zilean instead.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from .http import request
from .release import title_matches
from .settings import AcquireSettings

LOG = logging.getLogger(__name__)
_SIZE = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4}


def _size(v) -> int | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.search(r"([\d.,]+)\s*(tib|gib|mib|kib|tb|gb|mb|kb|b)\b", str(v).lower())
    return int(float(m.group(1).replace(",", "")) * _SIZE[m.group(2)]) if m else None


def _hash_from_magnet(m: str | None) -> str | None:
    x = re.search(r"btih:([a-fA-F0-9]{40}|[A-Za-z2-7]{32})", m or "")
    return x.group(1).lower() if x else None


def magnet_for(h: str, name: str = "") -> str:
    return f"magnet:?xt=urn:btih:{h}" + (f"&dn={urllib.parse.quote(name)}" if name else "")


def _first(d: dict, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None


# ------------------------------------------------------------------ sources
def torbox_search(s: AcquireSettings, film: dict) -> list[dict]:
    if not film.get("imdb"):
        return []
    d = request("GET", f"{s.torbox_search_url}/torrents/imdb:{film['imdb']}",
                params={"check_cache": "true", "search_user_engines": "true", "metadata": "false"},
                headers={"Authorization": f"Bearer {s.torbox_key}"}, timeout=45)
    data = d.get("data", d) if isinstance(d, dict) else {}
    rows = data.get("torrents", data) if isinstance(data, dict) else data
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        mag = _first(r, "magnet")
        h = (_first(r, "hash", "info_hash") or _hash_from_magnet(mag) or "").lower() or None
        out.append({"title": _first(r, "raw_title", "title", "name") or "", "size": _size(_first(r, "size")),
                    "seeders": _first(r, "last_known_seeders", "seeders"), "hash": h, "magnet": mag,
                    "cached": bool(r.get("cached")), "private": False, "tracker": _first(r, "tracker"), "source": "TorBox search"})
    return out


def seedpool(s: AcquireSettings, film: dict) -> list[dict]:
    params = {"api_token": s.seedpool_key, "perPage": 100, "categories[]": None}
    if film.get("imdb"):
        params["imdbId"] = film["imdb"].removeprefix("tt")
    elif film.get("tmdb"):
        params["tmdbId"] = film["tmdb"]
    else:
        params["name"] = film["title"]
    d = request("GET", f"{s.seedpool_url}/api/torrents/filter", params=params, timeout=45) or {}
    out = []
    for r in d.get("data", []) if isinstance(d, dict) else []:
        a = r.get("attributes", r)
        out.append({"title": a.get("name") or "", "size": _size(a.get("size")), "seeders": a.get("seeders"),
                    "hash": (a.get("info_hash") or "").lower() or None, "magnet": None,
                    "torrent_url": a.get("download_link"), "private": True, "tracker": "seedpool",
                    "remux_tag": a.get("type"), "source": "seedpool"})
    return out


# Public trackers by name, for when Prowlarr can't say which kind an indexer is.
_PUBLIC = re.compile(r"(?i)pirate ?bay|\b(tpb|1337x|yts|limetorrents?|torrentgalaxy|eztv|nyaa|kickass(torrents)?|"
                     r"rutor|torrentdownloads?|torlock|bitsearch|solidtorrents|knaben|internet archive|therarbg|magnetdl)\b")
_PRIVACY: dict = {"t": 0.0, "url": None, "by_id": {}}


def public_tracker(name: str | None) -> bool:
    """A tracker known to be public by its name. Anything else is treated as private: seeding too long is harmless,
    stopping early on a private tracker is a hit-and-run."""
    return bool(_PUBLIC.search(name or ""))


def _privacy(s: AcquireSettings) -> dict:
    """Prowlarr's own word on each indexer (id -> public | semiPrivate | private), asked for once an hour. Its search
    results leave this out, so Pirate Bay copies used to be seeded for 10 days like TorrentLeech ones (2026-12-21)."""
    if _PRIVACY["url"] != s.prowlarr_url or time.time() - _PRIVACY["t"] > 3600:
        by = _PRIVACY["by_id"] if _PRIVACY["url"] == s.prowlarr_url else {}
        try:
            rows = request("GET", f"{s.prowlarr_url}/api/v1/indexer", headers={"X-Api-Key": s.prowlarr_key}, timeout=30)
            by = {r["id"]: r.get("privacy") for r in rows or [] if isinstance(r, dict) and "id" in r} or by
        except Exception as e:
            LOG.info("couldn't ask Prowlarr which trackers are private: %s", e)
        _PRIVACY.update(t=time.time(), url=s.prowlarr_url, by_id=by)
    return _PRIVACY["by_id"]


def _is_private(r: dict, by_id: dict) -> bool:
    kind = r.get("indexerPrivacy") or by_id.get(r.get("indexerId"))
    return str(kind).lower() != "public" if kind else not public_tracker(r.get("indexer"))


def prowlarr(s: AcquireSettings, film: dict) -> list[dict]:
    q = f"{film['title']} {film.get('year') or ''}".strip()
    params = {"query": q, "type": "search", "categories": [2000], "limit": 100}
    if s.prowlarr_indexers:
        params["indexerIds"] = [x.strip() for x in s.prowlarr_indexers.split(",") if x.strip()]
    rows = request("GET", f"{s.prowlarr_url}/api/v1/search", params=params, headers={"X-Api-Key": s.prowlarr_key},
                   timeout=90) or []
    by_id = _privacy(s) if isinstance(rows, list) and any(not r.get("indexerPrivacy") for r in rows) else {}
    out = []
    for r in rows if isinstance(rows, list) else []:
        if r.get("protocol") not in (None, "torrent"):
            continue
        t = r.get("title") or ""
        if not title_matches(t, film["title"], film.get("year"), film.get("alt")):
            continue
        mag = r.get("magnetUrl") if str(r.get("magnetUrl") or "").startswith("magnet:") else None
        out.append({"title": t, "size": r.get("size"), "seeders": r.get("seeders"),
                    "hash": (r.get("infoHash") or _hash_from_magnet(mag) or "").lower() or None, "magnet": mag,
                    "torrent_url": r.get("downloadUrl"), "private": _is_private(r, by_id),
                    "tracker": r.get("indexer"), "source": f"Prowlarr · {r.get('indexer') or '?'}"})
    return out


def zilean(s: AcquireSettings, film: dict) -> list[dict]:
    if not film.get("imdb"):
        return []
    rows = request("GET", f"{s.zilean_url}/dmm/filtered", params={"ImdbId": film["imdb"]}, timeout=45) or []
    out = []
    for r in rows if isinstance(rows, list) else []:
        h = (_first(r, "info_hash", "infoHash", "hash") or "").lower()
        if not h:
            continue
        out.append({"title": _first(r, "raw_title", "rawTitle", "filename", "title") or "", "size": _size(_first(r, "size")),
                    "seeders": None, "hash": h, "magnet": magnet_for(h), "private": False, "tracker": "DMM hashlists",
                    "source": "DMM (Zilean)"})
    return out


def torrentio(s: AcquireSettings, film: dict) -> list[dict]:
    if not film.get("imdb"):
        return []
    d = request("GET", f"{s.torrentio_url}/stream/movie/{film['imdb']}.json", timeout=45) or {}
    out = []
    for r in d.get("streams", []) if isinstance(d, dict) else []:
        h = (r.get("infoHash") or "").lower()
        if not h:
            continue
        text = (r.get("title") or "")
        lines = text.split("\n")
        seeds = re.search(r"👤\s*(\d+)", text)
        size = re.search(r"💾\s*([\d.,]+\s*[KMGT]i?B)", text)
        trk = re.search(r"⚙️\s*([^\n]+)", text)
        out.append({"title": lines[0].strip() if lines else "", "size": _size(size.group(1)) if size else None,
                    "seeders": int(seeds.group(1)) if seeds else None, "hash": h, "magnet": magnet_for(h, lines[0] if lines else ""),
                    "private": False, "tracker": trk.group(1).strip() if trk else None, "source": "Torrentio"})
    return out


def knaben(s: AcquireSettings, film: dict) -> list[dict]:
    """Knaben: a free index that aggregates the big public trackers, where FraMeSToR, CiNEPHiLES, FGT and other remux
    groups' releases get mirrored. Two passes (plain title+year, and title+year+remux) so remuxes aren't buried."""
    if not film.get("title"):
        return []
    base = f"{film['title']} {film.get('year') or ''}".strip()
    out, got = [], set()
    for q in (base, base + " remux", base + " 2160p"):
        d = request("POST", s.knaben_url, json_body={"search_type": "score", "search_field": "title", "query": q, "size": 100,
                                                 "hide_unsafe": True, "hide_xxx": True, "categories": [3000000]},
                    headers={"User-Agent": "Mozilla/5.0"}, timeout=30) or {}
        for r in d.get("hits", []) if isinstance(d, dict) else []:
            h = (r.get("hash") or "").lower()
            t = r.get("title") or ""
            # right film, right year: the name must start with the title (a substring test let "Rocks" match
            # "On the Rocks" and short titles match unrelated films)
            if not h or h in got or not title_matches(t, film["title"], film.get("year"), film.get("alt")):
                continue
            got.add(h)
            out.append({"title": t, "size": r.get("bytes"), "seeders": r.get("seeders"), "hash": h,
                        "magnet": magnet_for(h, t), "private": False, "tracker": r.get("tracker"), "source": "Knaben"})
    return out


def archive(s: AcquireSettings, film: dict) -> list[dict]:
    """Internet Archive: free, legal copies of old and public-domain films (silents, pre-1970s, orphan works), often
    the only copy of an obscure film. Used for films before 1980; each item has a torrent that TorBox can fetch."""
    try:
        y = int(film.get("year") or 0)
    except ValueError:
        y = 0
    if not film.get("title") or not y or y >= 1980:
        return []
    t = re.sub(r'["()]', " ", film["title"]).strip()
    d = request("GET", "https://archive.org/advancedsearch.php",
                params={"q": f'title:("{t}") AND year:[{y - 1} TO {y + 1}] AND mediatype:movies', "fl[]": ["identifier", "title", "item_size", "downloads"],
                        "rows": 8, "output": "json", "sort[]": "downloads desc"}, timeout=30) or {}
    out = []
    for x in (d.get("response") or {}).get("docs", []):
        i = x.get("identifier")
        if not i:
            continue
        out.append({"title": f"{x.get('title')} ({y}) [Internet Archive]", "size": x.get("item_size"), "seeders": None,
                    "hash": None, "magnet": None, "torrent_url": f"https://archive.org/download/{i}/{i}_archive.torrent",
                    "private": False, "tracker": "Internet Archive", "source": "Internet Archive"})
    return out


SOURCES = {"archive": archive, "knaben": knaben, "torbox": torbox_search, "seedpool": seedpool, "prowlarr": prowlarr, "zilean": zilean, "torrentio": torrentio}


def search_all(s: AcquireSettings, film: dict, log=print) -> tuple[list[dict], dict]:
    """Query every configured source in parallel. Returns (deduplicated candidates, per-source report)."""
    names = s.sources()
    report: dict = {}
    found: list[dict] = []

    def run(n):
        try:
            return n, SOURCES[n](s, film), None
        except Exception as e:  # one broken source must not stop the others
            return n, [], str(e)[:200]

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
        for n, rows, err in ex.map(run, names):
            report[n] = {"n": len(rows), "error": err}
            if err:
                log(f"  {n}: {err}")
            found += rows
    # dedupe on info hash; keep the richest record (private torrent file > magnet; most seeders)
    best: dict = {}
    loose = []
    for c in found:
        h = c.get("hash")
        if not h:
            loose.append(c)
            continue
        o = best.get(h)
        if o is None:
            best[h] = c
        else:
            o["seeders"] = max(o.get("seeders") or 0, c.get("seeders") or 0) or o.get("seeders")
            o["size"] = o.get("size") or c.get("size")
            o["cached"] = o.get("cached") or c.get("cached")
            if _richer(c, o):
                # the same torrent from a private tracker: upload its .torrent (seed=2, keeps ratio) instead of
                # degrading to the public magnet. The source it replaces is remembered in ``also``.
                o.setdefault("also", []).append(o.get("source"))
                o.update(torrent_url=c.get("torrent_url") or o.get("torrent_url"),
                         private=bool(o.get("private") or c.get("private")),
                         tracker=c.get("tracker") or o.get("tracker"), source=c.get("source"))
            else:
                o.setdefault("also", []).append(c.get("source"))
    return list(best.values()) + loose, report


def _richer(c: dict, o: dict) -> bool:
    """Is ``c`` a better record of the same hash than ``o``: private where ``o`` is public, or (same privacy) it
    carries a .torrent file where ``o`` has none."""
    if c.get("private") and not o.get("private"):
        return True
    return bool(c.get("private")) == bool(o.get("private")) and bool(c.get("torrent_url")) and not o.get("torrent_url")
