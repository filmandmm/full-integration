"""Letterboxd public RSS feed sync (free, official feed: https://letterboxd.com/<user>/rss/).

Gives the ~50 most recent diary entries with rating, rewatch flag, watched date and the TMDB id.
Entries are appended (deduplicated by guid) to ``data/state/rss_entries.csv``.
"""
from __future__ import annotations

import urllib.request
import xml.etree.ElementTree as ET

import pandas as pd

from .config import PATHS, SETTINGS
from .ingest import film_key

NS = {"letterboxd": "https://letterboxd.com", "tmdb": "https://themoviedb.org"}
RSS_FILE = PATHS.state / "rss_entries.csv"


def fetch(user: str | None = None) -> list[dict]:
    user = user or SETTINGS.letterboxd_user
    if not user:
        raise ValueError("LETTERBOXD_USER isn't set")
    req = urllib.request.Request(f"https://letterboxd.com/{user}/rss/",
                                 headers={"User-Agent": "cinema-intelligence-personal/0.1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        root = ET.fromstring(r.read())
    out = []
    for it in root.iter("item"):
        g = lambda p: (it.findtext(p, namespaces=NS) or "").strip()
        title = g("letterboxd:filmTitle")
        if not title:          # lists and other non-diary items
            continue
        rating = g("letterboxd:memberRating")
        tid = g("tmdb:movieId") or g("tmdb:tvId")
        out.append({
            "guid": g("guid"), "name": title, "year": g("letterboxd:filmYear"),
            "watched_date": g("letterboxd:watchedDate"), "rewatch": g("letterboxd:rewatch") == "Yes",
            "rating": float(rating) if rating else None, "liked": g("letterboxd:memberLike") == "Yes",
            "tmdb_id": int(tid) if tid else None, "media_type": "tv" if g("tmdb:tvId") else "movie",
            "published": g("pubDate"), "link": g("link"),
        })
    return out


def sync(user: str | None = None) -> tuple[int, pd.DataFrame]:
    new = pd.DataFrame(fetch(user))
    old = pd.read_csv(RSS_FILE) if RSS_FILE.exists() else pd.DataFrame(columns=new.columns)
    allr = pd.concat([old, new]).drop_duplicates("guid", keep="last") if len(new) else old
    n_new = len(allr) - len(old)
    if len(allr):
        allr["key"] = [film_key(n, y) for n, y in zip(allr["name"], allr["year"].astype(str))]
        allr.to_csv(RSS_FILE, index=False)
    return n_new, allr


def load() -> pd.DataFrame:
    if not RSS_FILE.exists():
        return pd.DataFrame()
    df = pd.read_csv(RSS_FILE)
    for col in ("tmdb_id", "rating", "year"):
        if col in df:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["year"] = df["year"].astype("Int64").astype(str).replace("<NA>", "")
    df["key"] = [film_key(n, y) for n, y in zip(df["name"], df["year"])]
    return df
