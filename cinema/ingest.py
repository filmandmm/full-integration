"""Parse a Letterboxd export (zip or directory) into normalised tables.

Observed facts only (tier T0). Nothing here is inferred.

Key structural facts (verified on the 2026-11-07 export):
* ``watched``/``ratings`` URIs identify films; ``diary``/``reviews`` URIs identify entries,
  so files are joined on normalised (title, year).
* ``ratings.csv`` holds the *current* rating; ``diary.csv`` holds the rating at viewing time.
* ``likes/films.csv`` is ~identical to "rated >= 4" and is kept only for reference.
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from .config import PATHS


def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def film_key(name: str, year: str | int | None) -> str:
    return f"{norm_title(name)}|{year or ''}"


def unpack(zip_path: Path, dest: Path = PATHS.export) -> Path:
    """Unpack an export zip into ``data/raw/export`` (replacing the previous one)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            target = (dest / m.filename).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ValueError(f"unsafe path in zip: {m.filename}")
        z.extractall(dest)
    return dest


def _read(d: Path, name: str) -> pd.DataFrame:
    p = d / name
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_csv(p, dtype=str, keep_default_na=False)
    if "Name" in df.columns:
        df["key"] = [film_key(n, y) for n, y in zip(df["Name"], df.get("Year", [""] * len(df)))]
    return df


def read_list(path: Path) -> dict:
    """Letterboxd list export: a metadata block, blank line, then the items block."""
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    meta = {}
    if len(rows) > 2 and rows[1][:2] == ["Date", "Name"]:
        meta = dict(zip(rows[1], rows[2]))
    hdr = next((i for i, r in enumerate(rows) if r[:2] == ["Position", "Name"]), None)
    items = []
    if hdr is not None:
        cols = rows[hdr]
        for r in rows[hdr + 1:]:
            if len(r) >= 3 and r[1]:
                d = dict(zip(cols, r))
                items.append({"position": int(d["Position"]) if d.get("Position", "").isdigit() else None,
                              "name": d["Name"], "year": d.get("Year", ""), "uri": d.get("URL", ""),
                              "key": film_key(d["Name"], d.get("Year", ""))})
    return {"slug": path.stem, "title": meta.get("Name", path.stem), "tags": meta.get("Tags", ""),
            "description": meta.get("Description", ""), "url": meta.get("URL", ""), "date": meta.get("Date", ""),
            "items": items}


@dataclass
class Export:
    watched: pd.DataFrame
    ratings: pd.DataFrame
    diary: pd.DataFrame
    reviews: pd.DataFrame
    watchlist: pd.DataFrame
    likes: pd.DataFrame
    lists: list[dict]
    favorites: list[str]          # film URIs from profile.csv
    username: str


def load_export(d: Path = PATHS.export) -> Export:
    watched, ratings, diary = _read(d, "watched.csv"), _read(d, "ratings.csv"), _read(d, "diary.csv")
    reviews, watchlist = _read(d, "reviews.csv"), _read(d, "watchlist.csv")
    likes = _read(d, "likes/films.csv")
    if len(ratings):
        ratings["rating"] = ratings["Rating"].astype(float)
    for df in (diary, reviews):
        if len(df):
            df["rating"] = pd.to_numeric(df["Rating"], errors="coerce")
            df["watched_date"] = pd.to_datetime(df["Watched Date"].where(df["Watched Date"] != "", df["Date"]))
            df["rewatch"] = df["Rewatch"].eq("Yes")
    lists = [read_list(p) for p in sorted((d / "lists").glob("*.csv"))] if (d / "lists").exists() else []
    prof = _read(d, "profile.csv")
    favs, user = [], ""
    if len(prof):
        favs = [u.strip() for u in prof.iloc[0].get("Favorite Films", "").split(",") if u.strip()]
        user = prof.iloc[0].get("Username", "")
    return Export(watched, ratings, diary, reviews, watchlist, likes, lists, favs, user)


def film_table(ex: Export) -> pd.DataFrame:
    """One row per watched film with observed personal facts."""
    w = ex.watched.rename(columns={"Name": "name", "Year": "year", "Letterboxd URI": "uri", "Date": "marked_date"})
    w = w[["key", "name", "year", "uri", "marked_date"]].copy()
    r = ex.ratings.set_index("key")
    w["rating"] = w["key"].map(r["rating"])
    w["rating_date"] = w["key"].map(r["Date"])
    di = ex.diary
    if len(di):
        g = di.sort_values("watched_date").groupby("key")
        w["first_watch"] = w["key"].map(g["watched_date"].min())
        w["last_watch"] = w["key"].map(g["watched_date"].max())
        w["n_views"] = w["key"].map(g.size()).fillna(0).astype(int)
        w["n_rewatch"] = w["key"].map(g["rewatch"].sum()).fillna(0).astype(int)
        rated = di[di["rating"].notna()].sort_values("watched_date").groupby("key")["rating"]
        w["diary_first_rating"] = w["key"].map(rated.first())
        w["diary_last_rating"] = w["key"].map(rated.last())
        tags = di[di["Tags"] != ""].groupby("key")["Tags"].agg(lambda s: ",".join(s).lower())
        w["tags"] = w["key"].map(tags).fillna("")
    # chronology: watched date if logged, else rating date, else date marked watched
    w["view_date"] = pd.to_datetime(w.get("first_watch")).fillna(pd.to_datetime(w["rating_date"])).fillna(
        pd.to_datetime(w["marked_date"]))
    w["view_date_source"] = "diary"
    w.loc[w.get("first_watch").isna(), "view_date_source"] = "rating_or_marked"
    w["theatrical"] = w["tags"].str.contains(
        r"theat|imax|70mm|35mm|cinema|regal|amc|xscape|museum|lexlive|gateway|film center", regex=True)
    w["favorite"] = w["uri"].isin(ex.favorites)
    rv = ex.reviews
    if len(rv):
        txt = rv.groupby("key")["Review"].agg(lambda s: "\n\n".join(s))
        w["review"] = w["key"].map(txt).fillna("")
    else:
        w["review"] = ""
    w["on_watchlist_export"] = w["key"].isin(set(ex.watchlist.get("key", [])))
    return w.reset_index(drop=True)


def personal_ranked_lists(ex: Export, watched_keys: set[str], min_watched: float = 0.9) -> list[dict]:
    """Lists that are the user's own rankings (>=90% of entries watched)."""
    out = []
    for L in ex.lists:
        it = L["items"]
        if not it or any(i["position"] is None for i in it):
            continue
        share = sum(i["key"] in watched_keys for i in it) / len(it)
        L = dict(L, watched_share=share, personal=share >= min_watched)
        out.append(L)
    return out
