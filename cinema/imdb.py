"""IMDb public ratings (https://datasets.imdbws.com, free for personal non-commercial use; not
redistributed, so kept in git-ignored data/imdb). Larger vote counts than TMDB, so a steadier crowd signal."""
from __future__ import annotations

import time
import urllib.request

import pandas as pd

from .config import PATHS

FILE = PATHS.data / "imdb" / "title.ratings.tsv.gz"
URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"


def refresh(max_age_days: float = 7, log=print) -> bool:
    if FILE.exists() and time.time() - FILE.stat().st_mtime < max_age_days * 86400:
        return True
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FILE.with_suffix(".part")
        with urllib.request.urlopen(URL, timeout=120) as r, open(tmp, "wb") as f:
            f.write(r.read())
        tmp.replace(FILE)
        log("IMDb ratings refreshed")
        return True
    except Exception as e:
        log(f"IMDb refresh skipped: {e}")
        return FILE.exists()


def augment(cat: dict) -> int:
    """Add imdb_avg / imdb_votes to catalogue entries in place. Returns how many were matched."""
    if not FILE.exists():
        return 0
    r = pd.read_csv(FILE, sep="\t", dtype={"tconst": str}).set_index("tconst")
    avg, votes = r["averageRating"].to_dict(), r["numVotes"].to_dict()
    n = 0
    for f in cat.values():
        i = f.get("imdb_id")
        if i and i in avg:
            f["imdb_avg"], f["imdb_votes"] = float(avg[i]), int(votes[i])
            n += 1
    return n
