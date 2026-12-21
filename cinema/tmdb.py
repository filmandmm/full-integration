"""TMDB client (free, non-commercial API) with an on-disk cache and polite rate limiting.

Data source: The Movie Database (TMDB) — https://www.themoviedb.org
"This product uses the TMDB API but is not endorsed or certified by TMDB."
"""
from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

from .config import PATHS, SETTINGS
from .ingest import norm_title

API = "https://api.themoviedb.org/3"


class TMDB:
    def __init__(self, key: str | None = None, rps: float | None = None):
        self.key = key or SETTINGS.tmdb_key
        if not self.key or "PASTE" in self.key.upper():
            raise RuntimeError("TMDB_API_KEY is missing or still the placeholder. Put your key in the .env file "
                               "in the repository folder (run `python -m cinema doctor` to check).")
        self.min_interval = 1.0 / (rps or SETTINGS.tmdb_rps)
        self._lock = threading.Lock()
        self._last = 0.0
        # timeout + WAL: the server (Add to Plex) and a retrain share this cache; without them a lookup
        # fails with "database is locked" while the other process writes.
        self.db = sqlite3.connect(PATHS.cache / "tmdb.sqlite", check_same_thread=False, timeout=30)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        self.db.execute("CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, v TEXT, t REAL)")
        self._dblock = threading.Lock()
        self.calls = 0

    def _throttle(self):
        with self._lock:
            wait = self._last + self.min_interval - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def get(self, path: str, max_age_days: float | None = None, **params) -> dict | None:
        q = urllib.parse.urlencode(sorted(params.items()))
        k = f"{path}?{q}"
        with self._dblock:
            row = self.db.execute("SELECT v, t FROM cache WHERE k=?", (k,)).fetchone()
        if row and (max_age_days is None or time.time() - row[1] < max_age_days * 86400):
            return json.loads(row[0])
        url = f"{API}{path}?{q}{'&' if q else ''}api_key={self.key}"
        for attempt in range(5):
            self._throttle()
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    data = json.load(r)
                self.calls += 1
                break
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise RuntimeError("TMDB rejected the API key (HTTP 401). Check TMDB_API_KEY in .env: it must be "
                                       "the 32-character 'API Key', not the long 'Read Access Token'. "
                                       "Run `python -m cinema doctor`.") from None
                if e.code == 404:
                    data = None
                    break
                if e.code == 429 or e.code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                raise
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                # connection resets / timeouts / truncated responses: back off and retry
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError(f"TMDB request failed repeatedly: {path}")
        with self._dblock:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (k, json.dumps(data), time.time()))
            self.db.commit()
        return data

    # ---- endpoints -------------------------------------------------------------------
    def movie(self, mid: int, max_age_days: float | None = None) -> dict | None:
        return self.get(f"/movie/{mid}", max_age_days=max_age_days, append_to_response="credits,keywords,release_dates")

    def tv(self, tid: int) -> dict | None:
        return self.get(f"/tv/{tid}", append_to_response="aggregate_credits,keywords")

    def search_movie(self, title: str, year: str | None = None) -> list[dict]:
        p = {"query": title, "include_adult": "false"}
        if year:
            p["year"] = year
        d = self.get("/search/movie", **p)
        return (d or {}).get("results", [])

    def search_tv(self, title: str, year: str | None = None) -> list[dict]:
        p = {"query": title}
        if year:
            p["first_air_date_year"] = year
        d = self.get("/search/tv", **p)
        return (d or {}).get("results", [])

    def recommendations(self, mid: int) -> list[dict]:
        return (self.get(f"/movie/{mid}/recommendations", page=1) or {}).get("results", [])

    def similar(self, mid: int) -> list[dict]:
        return (self.get(f"/movie/{mid}/similar", page=1) or {}).get("results", [])

    def discover(self, max_age_days: float = 30, **params) -> list[dict]:
        d = self.get("/discover/movie", max_age_days=max_age_days, **params) or {}
        return d.get("results", [])

    def search_person(self, name: str) -> list[dict]:
        return (self.get("/search/person", max_age_days=90, query=name) or {}).get("results", [])

    def search_keyword(self, q: str) -> list[dict]:
        return (self.get("/search/keyword", max_age_days=90, query=q) or {}).get("results", [])

    def person_movies(self, pid: int) -> dict:
        return self.get(f"/person/{pid}/movie_credits") or {}


# ---- matching -----------------------------------------------------------------------

def _title_sim(a: str, b: str) -> float:
    a, b = norm_title(a), norm_title(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def score_candidate(name: str, year: str, c: dict, kind: str = "movie") -> float:
    t = c.get("title") or c.get("name") or ""
    ot = c.get("original_title") or c.get("original_name") or ""
    sim = max(_title_sim(name, t), _title_sim(name, ot))
    d = (c.get("release_date") or c.get("first_air_date") or "")[:4]
    if year and d.isdigit():
        dy = abs(int(d) - int(year))
        ys = {0: 1.0, 1: 0.75}.get(dy, 0.2 if dy <= 3 else 0.0)
    else:
        ys = 0.5
    pop = min(1.0, (c.get("vote_count") or 0) / 500)
    return 0.6 * sim + 0.3 * ys + 0.1 * pop


def match_title(api: TMDB, name: str, year: str) -> dict:
    """Return {tmdb_id, media_type, confidence, method}. Confidence in [0, 1]."""
    best, method = None, ""
    tries = [("movie", year, "movie+year")]
    if year:
        tries += [("movie", str(int(year) - 1), "movie+year-1"), ("movie", str(int(year) + 1), "movie+year+1")]
    tries += [("movie", None, "movie"), ("tv", year, "tv+year"), ("tv", None, "tv")]
    for kind, y, m in tries:
        res = api.search_movie(name, y) if kind == "movie" else api.search_tv(name, y)
        for c in res[:10]:
            s = score_candidate(name, year, c, kind)
            if kind == "tv":
                s -= 0.05      # Letterboxd is film-first; prefer movies on ties
            if best is None or s > best[0]:
                best, method = (s, c, kind), m
        if best and best[0] >= 0.9:
            break
    if not best:
        return {"tmdb_id": None, "media_type": None, "confidence": 0.0, "method": "no_result"}
    s, c, kind = best
    return {"tmdb_id": c["id"], "media_type": kind, "confidence": round(s, 3), "method": method,
            "matched_title": c.get("title") or c.get("name"),
            "matched_year": (c.get("release_date") or c.get("first_air_date") or "")[:4]}
