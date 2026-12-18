"""``python -m cinema plex-audit``: a read-only check of the movies folder and the Plex library.

Reports
  * duplicates: two or more copies of the same film (same TMDB id), with their sizes;
  * leftovers: ``.part`` / ``.part.json`` downloads and ``.upgrade.*`` files that no running job owns;
  * foreign-language films without English subtitles (embedded, or a sidecar beside the video);
  * the 20 files that cost the most storage per hour of film (GB per hour).
Nothing is deleted or changed; the report says what to look at.
"""
from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

from . import jobs

LEFTOVER_SUFFIXES = (".part", ".part.json")


def _is_leftover(name: str) -> bool:
    n = name.lower()
    return n.endswith(LEFTOVER_SUFFIXES) or ".upgrade." in n or n.endswith(".upgrade")


def find_orphans(root: str | Path, active_folders: set[str]) -> list[dict]:
    """Partial and upgrade files under ``root`` whose folder no active job is writing to."""
    root = Path(root)
    busy = {os.path.normcase(os.path.normpath(f)) for f in active_folders if f}
    out = []
    if not root.is_dir():
        return out
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if not _is_leftover(f):
                continue
            if os.path.normcase(os.path.normpath(dirpath)) in busy:
                continue
            p = Path(dirpath) / f
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append({"path": str(p), "gb": round(size / 1e9, 2)})
    return sorted(out, key=lambda x: -x["gb"])


def active_folders() -> set[str]:
    """Folders that running (or paused / waiting-for-an-answer) jobs write into."""
    busy = jobs.ACTIVE | {"paused", "asking"}
    return {jobs.where(j) for j in jobs.list_jobs() if j.get("status") in busy}


def _tmdb(m: dict) -> int | None:
    for g in m.get("Guid", []) or []:
        gid = str(g.get("id", ""))
        if gid.startswith("tmdb://") and gid[7:].isdigit():
            return int(gid[7:])
    return None


def plex_items(plex) -> list[dict]:
    """Every film file Plex knows about: tmdb id, title, year, rating key, file, size and duration."""
    out = []
    for sec in [x for x in plex.sections() if x["type"] == "movie"]:
        d = plex._get(f"/library/sections/{sec['id']}/all", type=1, includeGuids=1) or {}
        for m in (d.get("MediaContainer") or {}).get("Metadata", []) or []:
            for md in m.get("Media", []) or []:
                for pt in md.get("Part", []) or []:
                    out.append({"tmdb": _tmdb(m), "title": m.get("title"), "year": m.get("year"), "key": m.get("ratingKey"),
                                "file": pt.get("file"), "size": pt.get("size") or 0,
                                "duration_ms": pt.get("duration") or md.get("duration") or m.get("duration") or 0,
                                "watched": bool(m.get("viewCount"))})
    return out


def find_duplicates(items: list[dict]) -> list[dict]:
    """Films with more than one file (by TMDB id): the extra copies are what costs space."""
    by = defaultdict(list)
    for it in items:
        if it.get("tmdb") and it.get("file"):
            by[it["tmdb"]].append(it)
    out = []
    for tid, its in by.items():
        files = {os.path.normcase(i["file"]): i for i in its}
        if len(files) > 1:
            fs = sorted(files.values(), key=lambda i: -(i.get("size") or 0))
            out.append({"tmdb": tid, "title": fs[0].get("title"), "year": fs[0].get("year"),
                        "files": [{"path": f["file"], "gb": round((f.get("size") or 0) / 1e9, 1)} for f in fs],
                        "extra_gb": round(sum(f.get("size") or 0 for f in fs[1:]) / 1e9, 1)})
    return sorted(out, key=lambda d: -d["extra_gb"])


def gb_per_hour(items: list[dict], top: int = 20, runtime_of=None) -> list[dict]:
    """The files that cost the most storage per hour of film. Runtime comes from Plex, else ``runtime_of(tmdb)``."""
    rows = []
    for it in items:
        size = it.get("size") or 0
        hours = (it.get("duration_ms") or 0) / 3_600_000
        if not hours and runtime_of and it.get("tmdb"):
            hours = (runtime_of(it["tmdb"]) or 0) / 60
        if size <= 0 or hours <= 0:
            continue
        rows.append({"title": it.get("title"), "year": it.get("year"), "path": it.get("file"), "gb": round(size / 1e9, 1),
                     "hours": round(hours, 2), "gb_per_hour": round(size / 1e9 / hours, 1)})
    return sorted(rows, key=lambda r: -r["gb_per_hour"])[:top]


def missing_english(items: list[dict], lang_of, has_english) -> list[dict]:
    """Films whose original language isn't English and that have no English subtitles. ``lang_of(tmdb)`` gives the
    language (None = unknown, skipped); ``has_english(item)`` checks sidecar files and Plex's streams."""
    out, done = [], set()
    for it in items:
        tid = it.get("tmdb")
        if not tid or tid in done:
            continue
        done.add(tid)
        lang = lang_of(tid)
        if lang in (None, "", "en"):
            continue
        if not has_english(it):
            out.append({"tmdb": tid, "title": it.get("title"), "year": it.get("year"), "lang": lang, "path": it.get("file")})
    return sorted(out, key=lambda x: (str(x.get("title")), x.get("year") or 0))


def _catalog_lang(tid: int) -> str | None:
    try:
        return (jobs._catalog().get(f"m{tid}") or {}).get("lang")
    except Exception:
        return None


def run(s=None, plex=None, top: int = 20, log=print) -> dict:
    """The whole audit. Works without Plex too (then only the leftover files are checked)."""
    from .settings import load
    s = s or load()
    report: dict = {"movies_dir": s.movies_dir, "duplicates": [], "orphans": [], "missing_english": [], "gb_per_hour": [],
                    "plex": True}
    report["orphans"] = find_orphans(s.movies_dir, active_folders()) if s.movies_dir else []
    try:
        if plex is None:
            from .plex import Plex
            plex = Plex(s.plex_url, s.plex_token)
        items = plex_items(plex)
    except Exception as e:
        report.update(plex=False, plex_error=str(e)[:200])
        return report
    on_disk = [i for i in items if i.get("file") and os.path.exists(i["file"])]
    report["films"] = len({i["tmdb"] for i in on_disk if i.get("tmdb")})
    report["duplicates"] = find_duplicates(on_disk)
    report["gb_per_hour"] = gb_per_hour(on_disk, top, runtime_of=jobs._runtime_minutes)

    from . import subtitles

    def has_en(it) -> bool:
        v = Path(it["file"])
        try:
            if subtitles.has_english_file(v):
                return True
        except OSError:
            pass
        verdict = subtitles.plex_has_english(plex, it["key"]) if it.get("key") else None
        return verdict is not False            # unknown (Plex hasn't read the streams) isn't reported as missing
    report["missing_english"] = missing_english(on_disk, _catalog_lang, has_en)
    return report


def format_report(r: dict) -> str:
    lines = [f"Plex audit of {r.get('movies_dir') or '(PLEX_MOVIES_DIR not set)'}"]
    if not r.get("plex"):
        lines.append(f"  Plex not reachable ({r.get('plex_error', '')}): only leftover files were checked.")
    else:
        lines.append(f"  {r.get('films', 0)} films on disk in Plex")
    d = r.get("duplicates") or []
    lines.append(f"\nDuplicate copies: {len(d)}" + (f" ({sum(x['extra_gb'] for x in d):.0f} GB in extra copies)" if d else ""))
    for x in d:
        lines.append(f"  {x['title']} ({x['year']}), tmdb {x['tmdb']}")
        lines += [f"    {f['gb']:>6.1f} GB  {f['path']}" for f in x["files"]]
    o = r.get("orphans") or []
    lines.append(f"\nLeftover partial / upgrade files not tied to a running job: {len(o)}"
                 + (f" ({sum(x['gb'] for x in o):.1f} GB)" if o else ""))
    lines += [f"  {x['gb']:>6.2f} GB  {x['path']}" for x in o]
    m = r.get("missing_english") or []
    lines.append(f"\nForeign-language films without English subtitles: {len(m)}"
                 + ("  (python -m cinema plex-subs fetches them)" if m else ""))
    lines += [f"  [{x['lang']}] {x['title']} ({x['year']})" for x in m]
    g = r.get("gb_per_hour") or []
    lines.append(f"\nLargest files by GB per hour of film (top {len(g)}):")
    lines += [f"  {x['gb_per_hour']:>5.1f} GB/h  {x['gb']:>6.1f} GB  {x['title']} ({x['year']})" for x in g]
    return "\n".join(lines)


__all__ = ["run", "format_report", "find_orphans", "find_duplicates", "gb_per_hour", "missing_english"]
