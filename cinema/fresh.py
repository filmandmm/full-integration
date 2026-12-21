"""Keeps the film catalogue current by itself, a little every night.

New films used to enter only on a full rebuild run by hand, and a film's votes stayed as they were the day it was
first fetched. So a new film never gathered the votes it needs to be recommended (nextup.findable).

Each night:
  * the most-voted films of this year and the two before it are listed again (20 films a call). Their votes are
    updated, and films that now have a following (Settings.min_candidate_votes) join the candidates;
  * films released in that time have their full details fetched again once a month, because cast, keywords and
    synopsis fill in after release;
  * one ninetieth of the older films get fresh details, so the whole catalogue is renewed every three months.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from .catalog import cat_key, compact_movie, fetch_details
from .config import PATHS, SETTINGS
from .io_utils import write_json_atomic

YEARS = 3                    # this year and the two before it
PAGES = 150                  # at most this many pages of 20 a year; it stops at films hardly anyone has seen
RECENT_DAYS, OLD_DAYS = 30, 80
SLICES = 90
VOTES = ("vote_count", "vote_avg", "popularity")


def sweep(api, today: date, workers: int = 8) -> dict[int, dict]:
    """TMDB id -> its current votes, for every film of the last YEARS with a following."""
    out: dict[int, dict] = {}

    def page(y: int, p: int) -> list[dict]:
        return api.discover(max_age_days=0.8, sort_by="vote_count.desc", page=p, primary_release_year=y,
                            **{"vote_count.gte": SETTINGS.min_candidate_votes})
    with ThreadPoolExecutor(workers) as ex:
        for y in range(today.year - YEARS + 1, today.year + 1):
            for start in range(1, PAGES + 1, workers):
                got = list(ex.map(lambda p, y=y: page(y, p), range(start, min(start + workers, PAGES + 1))))
                for r in (r for rows in got for r in rows):
                    if r.get("id") and not r.get("adult"):
                        out[int(r["id"])] = {"vote_count": r.get("vote_count"), "vote_avg": r.get("vote_average"),
                                             "popularity": r.get("popularity")}
                if any(len(rows) < 20 for rows in got):          # the last page
                    break
    return out


def _renew(api, keys: list[str], cat: dict, max_age: float, workers: int = 8) -> int:
    """Fetch these films' details again when the saved copy is older than ``max_age`` days. A film TMDB no longer
    answers for keeps the record it has."""
    def one(k):
        try:
            return k, api.movie(int(k[1:]), max_age_days=max_age)
        except RuntimeError:
            return k, None
    n = 0
    with ThreadPoolExecutor(workers) as ex:
        for k, d in ex.map(one, keys):
            if d and d.get("id"):
                new = {**cat[k], **compact_movie(d)}             # what other steps added to the record stays
                n += new != cat[k]
                cat[k] = new
    return n


def update(api, cat: dict, today: date | None = None, log=print) -> dict:
    """Bring ``cat`` (changed in place) and the candidate list up to date. Returns what changed."""
    today = today or date.today()
    votes = sweep(api, today)
    new = [("movie", i) for i in votes if cat_key("movie", i) not in cat]
    added = fetch_details(api, new, cat)
    moved = 0
    since = f"{today.year - YEARS + 1}-01-01"
    recent = [k for k, v in cat.items() if v.get("media") == "movie" and (v.get("release_date") or "") >= since]
    older = [k for k, v in cat.items() if v.get("media") == "movie" and (v.get("release_date") or "") < since
             and int(k[1:]) % SLICES == today.toordinal() % SLICES]
    renewed = _renew(api, recent, cat, RECENT_DAYS) + _renew(api, older, cat, OLD_DAYS)
    for i, v in votes.items():                                   # last: these are tonight's numbers
        c = cat.get(cat_key("movie", i))
        if c and v["vote_count"] is not None:
            moved += c.get("vote_count") != v["vote_count"]
            c.update({k: v[k] for k in VOTES if v[k] is not None})
    f = PATHS.state / "candidates.json"
    try:
        have = set(json.loads(f.read_text(encoding="utf-8"))) if f.exists() else set()
    except ValueError:
        have = None                                              # damaged: leave it for a full rebuild
    joined = {cat_key("movie", i) for i in votes} & cat.keys()
    if have is not None and joined - have:
        write_json_atomic(f, sorted(have | joined))
    out = {"seen": len(votes), "new_films": added, "votes_changed": moved, "details_renewed": renewed,
           "new_candidates": len(joined - have) if have is not None else 0}
    log(f"catalogue update: {out}")
    return out
