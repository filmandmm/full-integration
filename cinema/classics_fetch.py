"""Fetch a deep pool of 1910-1969 films from TMDB discover (most-watched and most-acclaimed per decade)."""
from __future__ import annotations

from .catalog import cat_key, fetch_details, load_catalog, save_catalog
from .tmdb import TMDB


def classic_ids(api: TMDB, pages_popular: int = 6, pages_acclaimed: int = 4) -> set[int]:
    ids: set[int] = set()
    for dec in range(1910, 1970, 10):
        for sort, pages, vmin in (("vote_count.desc", pages_popular, 50), ("vote_average.desc", pages_acclaimed, 150)):
            for page in range(1, pages + 1):
                d = api.get("/discover/movie", **{"primary_release_date.gte": f"{dec}-01-01",
                                                  "primary_release_date.lte": f"{dec + 9}-12-31",
                                                  "sort_by": sort, "vote_count.gte": vmin, "page": page,
                                                  "include_adult": "false", "without_genres": "99,10770"})
                for r in (d or {}).get("results", []):
                    ids.add(r["id"])
    return ids


def run(log=print) -> set[str]:
    api = TMDB()
    ids = classic_ids(api)
    cat = load_catalog()
    n = fetch_details(api, [("movie", i) for i in sorted(ids)], cat)
    save_catalog(cat)
    log(f"classics: {len(ids)} films from 1910-1969 ({n} newly fetched)")
    return {cat_key("movie", i) for i in ids}
