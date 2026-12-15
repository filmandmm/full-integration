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
            if (m.get("title") or "").lower() == (title or "").lower() and (not year or abs((m.get("year") or 0) - year) <= 1):
                return {"title": m.get("title"), "year": m.get("year"), "key": m.get("ratingKey")}
        return None

    def scan(self, section: str, folder: str) -> None:
        request("GET", f"{self.url}/library/sections/{section}/refresh", params={"path": folder}, headers=self.h)


def safe_name(s: str) -> str:
    """Windows-safe folder/file name."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s or "").strip().rstrip(".")
    return re.sub(r"\s+", " ", s)[:150] or "Untitled"


def folder_name(title: str, year: int | None, tmdb_id: int | None) -> str:
    """Plex's recommended layout, with a TMDB hint so the match is exact: 'Interstellar (2014) {tmdb-157336}'."""
    base = safe_name(title) + (f" ({year})" if year else "")
    return base + (f" {{tmdb-{tmdb_id}}}" if tmdb_id else "")


def plex_path(local_folder: str, movies_dir: str, plex_movies_dir: str) -> str:
    """Translate a folder to the path Plex sees (only differs when Plex runs elsewhere, e.g. in Docker)."""
    if not plex_movies_dir:
        return local_folder
    rel = local_folder[len(movies_dir):].lstrip("\\/")
    sep = "\\" if "\\" in plex_movies_dir or ":" in plex_movies_dir[:3] else "/"
    return plex_movies_dir.rstrip("\\/") + sep + rel.replace("\\", sep).replace("/", sep)


__all__ = ["Plex", "folder_name", "safe_name", "plex_path", "ntpath"]
