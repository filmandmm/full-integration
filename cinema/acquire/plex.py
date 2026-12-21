"""Plex Media Server: find the movie library for a folder, check what's already there, scan one folder."""
from __future__ import annotations

import ntpath
import re

from .http import request


class Plex:
    def __init__(self, url: str, token: str):
        if not token:
            raise ValueError("PLEX_TOKEN is not set")
        self.url, self.h = url.rstrip("/"), {"X-Plex-Token": token, "Accept": "application/json"}

    def _get(self, path: str, **params):
        return request("GET", self.url + path, params=params or None, headers=self.h, timeout=30)

    def sections(self) -> list[dict]:
        d = self._get("/library/sections") or {}
        out = []
        for s in (d.get("MediaContainer") or {}).get("Directory", []):
            out.append({"id": str(s.get("key")), "title": s.get("title"), "type": s.get("type"),
                        "paths": [l.get("path") for l in s.get("Location", []) if l.get("path")]})
        return out

    @staticmethod
    def _norm(p: str) -> str:
        return re.sub(r"[\\/]+", "/", (p or "").strip()).rstrip("/").lower()

    def section_for(self, folder: str, prefer: str = "") -> dict | None:
        secs = [s for s in self.sections() if s["type"] == "movie"]
        if prefer:
            for s in secs:
                if s["id"] == str(prefer):
                    return s
        f = self._norm(folder)
        for s in secs:
            if any(f == self._norm(p) or f.startswith(self._norm(p) + "/") or self._norm(p).startswith(f + "/") for p in s["paths"]):
                return s
        return secs[0] if len(secs) == 1 else None

    def find(self, section: str, tmdb_id: int | None, imdb_id: str | None, title: str, year: int | None) -> dict | None:
        """Is the film already in the library? Checks external ids first, then title + year."""
        year = int(year) if str(year or "").isdigit() else None       # films added from the app carry it as text
        d = self._get(f"/library/sections/{section}/all", type=1, includeGuids=1, title=title) or {}
        items = (d.get("MediaContainer") or {}).get("Metadata", [])
        want = {f"tmdb://{tmdb_id}" if tmdb_id else None, f"imdb://{imdb_id}" if imdb_id else None} - {None}
        for m in items:
            if want & {g.get("id") for g in m.get("Guid", [])}:
                return {"title": m.get("title"), "year": m.get("year"), "key": m.get("ratingKey")}
        for m in items:
            # an item Plex has matched to another film's TMDB/IMDb id is that film, whatever its title: only an
            # unmatched item (no such ids) can be this film by title and year alone
            if want and any(str(g.get("id") or "").startswith(("tmdb://", "imdb://")) for g in m.get("Guid", [])):
                continue
            if (m.get("title") or "").lower() == (title or "").lower() and (not year or abs((m.get("year") or 0) - year) <= 1):
                return {"title": m.get("title"), "year": m.get("year"), "key": m.get("ratingKey")}
        return None

    def by_file(self, section: str, path: str) -> dict | None:
        """The library item that holds this exact file, with its external ids. A film just copied is among the recent
        additions, so those are checked first; the whole library is only fetched when it isn't there."""
        want = self._norm(path)
        for where, extra in (("recentlyAdded", {}), ("all", {"type": 1})):
            d = self._get(f"/library/sections/{section}/{where}", includeGuids=1, **extra) or {}
            for m in (d.get("MediaContainer") or {}).get("Metadata", []):
                if any(self._norm(p.get("file")) == want for x in m.get("Media", []) for p in x.get("Part", [])):
                    return {"key": m.get("ratingKey"), "title": m.get("title"), "year": m.get("year"),
                            "ids": {g.get("id") for g in m.get("Guid", [])}}
        return None

    def fix_match(self, key: str, tmdb_id: int) -> str | None:
        """Match an item to one exact film. Plex's matcher takes 'tmdb-123' as a title."""
        d = self._get(f"/library/metadata/{key}/matches", manual=1, title=f"tmdb-{tmdb_id}", agent="tv.plex.agents.movie") or {}
        hit = next(iter((d.get("MediaContainer") or {}).get("SearchResult", [])), None)
        if not hit:
            return None
        request("PUT", f"{self.url}/library/metadata/{key}/match", params={"guid": hit["guid"], "name": hit.get("name") or ""}, headers=self.h)
        return hit.get("name")

    def scan(self, section: str, folder: str) -> None:
        request("GET", f"{self.url}/library/sections/{section}/refresh", params={"path": folder}, headers=self.h)


def safe_name(s: str) -> str:
    """Windows-safe folder/file name."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s or "").strip().rstrip(".")
    return re.sub(r"\s+", " ", s)[:150] or "Untitled"


def folder_name(title: str, year: int | None) -> str:
    """'Interstellar (2014)': what Plex reads to recognise the film."""
    return safe_name(title) + (f" ({year})" if year else "")


_EXT = re.compile(r"\.(mkv|mp4|avi|m4v|ts|m2ts|mov|wmv)$", re.I)
_QUALITY = re.compile(r"(?i)2160p|1080[pi]|720p|576p|480p|uhd|blu-?ray|web-?(dl|rip)|remux|dvd|bdrip")


def release_name(title: str, file: str, torrent: str = "") -> str:
    """The release's own name, so the file shows which copy you got. Trackers list the fullest name ('... HDR10+ ...-cinepth'),
    but some sites shorten it or add other languages; then the name inside the torrent is used."""
    clean = lambda x: safe_name(_EXT.sub("", re.split(r"[\\/]", x or "")[-1]))
    file, torrent = clean(file), clean(torrent)
    own = file if _QUALITY.search(file) else torrent if _QUALITY.search(torrent) else file or torrent
    title = _EXT.sub("", (title or "").strip())
    group = re.search(r"-([A-Za-z0-9]+)$", title)
    readable = " / " not in title and all(ord(ch) < 0x250 for ch in title) and _QUALITY.search(title)
    if readable and (not _QUALITY.search(own) or group and group.group(1).lower() in (file + " " + torrent).lower()):
        return safe_name(title)
    return own if own != "Untitled" else safe_name(title)


def plex_path(local_folder: str, movies_dir: str, plex_movies_dir: str) -> str:
    """Translate a folder to the path Plex sees (only differs when Plex runs elsewhere, e.g. in Docker)."""
    if not plex_movies_dir:
        return local_folder
    rel = local_folder[len(movies_dir):].lstrip("\\/")
    sep = "\\" if "\\" in plex_movies_dir or ":" in plex_movies_dir[:3] else "/"
    return plex_movies_dir.rstrip("\\/") + sep + rel.replace("\\", sep).replace("/", sep)


__all__ = ["Plex", "folder_name", "release_name", "safe_name", "plex_path", "ntpath"]
