"""Build the film catalogue: match watched/watchlist titles to TMDB, fetch details, expand candidates.

Outputs (non-personal metadata, committed):   catalog/films.json.gz
Outputs (personal, git-ignored):              data/state/matches.csv
Manual corrections (personal):                data/state/match_overrides.csv  (key,tmdb_id,media_type)
"""
from __future__ import annotations

import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pandas as pd

from .config import PATHS, SETTINGS
from .io_utils import write_gzip_atomic
from .tmdb import TMDB, match_title

CREW_JOBS = {
    "Director": "director", "Director of Photography": "dop", "Editor": "editor",
    "Original Music Composer": "composer", "Music": "composer", "Screenplay": "writer", "Writer": "writer",
    "Production Design": "production_design", "Sound Designer": "sound", "Supervising Sound Editor": "sound",
    "Sound Re-Recording Mixer": "sound_mix", "Producer": "producer", "Novel": "source_author",
}

CATALOG_FILE = PATHS.catalog / "films.json.gz"
MATCHES_FILE = PATHS.state / "matches.csv"


def load_matches() -> pd.DataFrame:
    """Read data/state/matches.csv with stable types on every pandas version
    (pandas 3.x may read an id column as text such as '641.0')."""
    if not MATCHES_FILE.exists():
        return pd.DataFrame(columns=["key", "tmdb_id", "media_type", "confidence", "method"])
    m = pd.read_csv(MATCHES_FILE, dtype={"key": str, "media_type": str, "method": str})
    for col in ("tmdb_id", "confidence"):
        if col in m:
            m[col] = pd.to_numeric(m[col], errors="coerce")
    m["tmdb_id"] = m["tmdb_id"].astype("Int64")
    return m


def compact_movie(d: dict) -> dict:
    """Keep observed catalogue facts (T1) and crowd descriptors (T2) only."""
    cr = d.get("credits") or {}
    crew: dict[str, list] = {}
    for c in cr.get("crew", []):
        role = CREW_JOBS.get(c.get("job"))
        if role:
            lst = crew.setdefault(role, [])
            if not any(p[0] == c["id"] for p in lst):
                lst.append([c["id"], c["name"]])
    cast = [[c["id"], c["name"]] for c in sorted(cr.get("cast", []), key=lambda c: c.get("order", 99))[:8]]
    us_cert = ""
    for r in (d.get("release_dates") or {}).get("results", []):
        if r.get("iso_3166_1") == "US":
            us_cert = next((x["certification"] for x in r["release_dates"] if x.get("certification")), "")
    return {
        "id": d["id"], "media": "movie", "title": d.get("title"), "original_title": d.get("original_title"),
        "year": (d.get("release_date") or "")[:4], "release_date": d.get("release_date"),
        "runtime": d.get("runtime") or None, "genres": [g["name"] for g in d.get("genres", [])],
        "lang": d.get("original_language"), "countries": [c["iso_3166_1"] for c in d.get("production_countries", [])],
        "companies": [c["name"] for c in d.get("production_companies", [])][:6],
        "collection": (d.get("belongs_to_collection") or {}).get("name"),
        "vote_avg": d.get("vote_average"), "vote_count": d.get("vote_count"), "popularity": d.get("popularity"),
        "overview": d.get("overview") or "", "tagline": d.get("tagline") or "",
        "keywords": [k["name"] for k in (d.get("keywords") or {}).get("keywords", [])],
        "poster": d.get("poster_path"), "backdrop": d.get("backdrop_path"),
        "imdb_id": d.get("imdb_id"), "cert_us": us_cert, "crew": crew, "cast": cast,
        "budget": d.get("budget") or None, "adult": d.get("adult", False),
    }


def compact_tv(d: dict) -> dict:
    cr = d.get("aggregate_credits") or {}
    return {
        "id": d["id"], "media": "tv", "title": d.get("name"), "original_title": d.get("original_name"),
        "year": (d.get("first_air_date") or "")[:4], "release_date": d.get("first_air_date"), "runtime": None,
        "genres": [g["name"] for g in d.get("genres", [])], "lang": d.get("original_language"),
        "countries": d.get("origin_country", []), "companies": [c["name"] for c in d.get("production_companies", [])][:6],
        "collection": None, "vote_avg": d.get("vote_average"), "vote_count": d.get("vote_count"),
        "popularity": d.get("popularity"), "overview": d.get("overview") or "", "tagline": d.get("tagline") or "",
        "keywords": [k["name"] for k in (d.get("keywords") or {}).get("results", [])],
        "poster": d.get("poster_path"), "backdrop": d.get("backdrop_path"), "imdb_id": None, "cert_us": "",
        "crew": {"director": [[p["id"], p["name"]] for p in d.get("created_by", [])]},
        "cast": [[c["id"], c["name"]] for c in cr.get("cast", [])[:8]], "budget": None, "adult": False,
    }


def load_catalog() -> dict[str, dict]:
    if CATALOG_FILE.exists():
        with gzip.open(CATALOG_FILE, "rt", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_catalog(cat: dict[str, dict]) -> None:
    """Written whole beside the old file, then swapped in: a crash mid-write used to leave a broken catalogue."""
    blob = json.dumps(cat, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    write_gzip_atomic(CATALOG_FILE, blob)


def cat_key(media: str, tid: int) -> str:
    return f"{'m' if media == 'movie' else 't'}{tid}"


def fetch_details(api: TMDB, ids: list[tuple[str, int]], cat: dict, workers: int = 8) -> int:
    todo = [(m, i) for m, i in ids if cat_key(m, i) not in cat]

    def one(mi):
        m, i = mi
        d = api.movie(i) if m == "movie" else api.tv(i)
        return mi, d

    n = 0
    if todo:
        print(f"  fetching details for {len(todo)} films", flush=True)
    with ThreadPoolExecutor(workers) as ex:
        for k, ((m, i), d) in enumerate(ex.map(one, todo), 1):
            if d and d.get("id"):
                cat[cat_key(m, i)] = compact_movie(d) if m == "movie" else compact_tv(d)
                n += 1
            if k % 500 == 0:
                print(f"  details {k}/{len(todo)}", flush=True)
    return n


def match_all(api: TMDB, titles: pd.DataFrame, known: dict[str, dict] | None = None,
              workers: int = 8) -> pd.DataFrame:
    """titles: columns key,name,year. ``known`` maps key -> {tmdb_id, media_type, method} (e.g. RSS ids)."""
    known = known or {}
    prev = MATCHES_FILE
    old = load_matches().set_index("key").to_dict("index") if prev.exists() else {}
    ov_path = PATHS.state / "match_overrides.csv"
    overrides = pd.read_csv(ov_path).set_index("key").to_dict("index") if ov_path.exists() else {}
    rows, todo = [], []
    for r in titles.itertuples():
        if r.key in overrides:
            o = overrides[r.key]
            rows.append({"key": r.key, "tmdb_id": int(o["tmdb_id"]), "media_type": o.get("media_type", "movie"),
                         "confidence": 1.0, "method": "manual_override"})
        elif r.key in known:
            rows.append({"key": r.key, **known[r.key], "confidence": 1.0})
        elif r.key in old and not pd.isna(old[r.key].get("tmdb_id")):
            rows.append({"key": r.key, **old[r.key]})
        else:
            todo.append(r)

    def one(r):
        return {"key": r.key, **match_title(api, r.name, str(r.year) if r.year else "")}

    print(f"  {len(rows)} already matched, looking up {len(todo)} on TMDB", flush=True)
    with ThreadPoolExecutor(workers) as ex:
        for n, row in enumerate(ex.map(one, todo), 1):
            rows.append(row)
            if n % 250 == 0 or n == len(todo):
                print(f"  matched {n}/{len(todo)}", flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(prev, index=False)
    return df


def expand_candidates(api: TMDB, films: pd.DataFrame, cat: dict, workers: int = 8) -> set[tuple[str, int]]:
    """Candidate generation from documented TMDB endpoints:
    recommendations + similar for top-rated films, and filmographies of favoured directors/DoPs/composers."""
    rated = films[films["rating"].notna() & films["tmdb_id"].notna() & (films["media_type"] == "movie")]
    # Seeds come from each kind of film you like, not just your overall top-rated (which skew art-house because you
    # rate art films higher): the best-rated third from art-house, middle-ground and kinetic genre films alike.
    from .nextup import register
    regs = rated["tmdb_id"].astype(int).map(lambda i: register(i) or 0.0)
    per = SETTINGS.recs_seed_films // 3
    seeds = pd.concat([rated[m].sort_values("rating", ascending=False).head(per)
                       for m in (regs < 0.4, (regs >= 0.4) & (regs <= 1.3), regs > 1.3)])["tmdb_id"].astype(int).drop_duplicates()
    out: set[tuple[str, int]] = set()
    # Broad catalogue sweep: the most-watched films per genre and five-year window, plus commercial genre cinema from
    # the big non-English film industries, so well-known studio, action, thriller and comedy films can enter the pool.
    G = {"action": 28, "thriller": 53, "crime": 80, "scifi": 878, "horror": 27, "comedy": 35, "adventure": 12, "mystery": 9648, "war": 10752}
    jobs = [dict(with_genres=g, sort_by="vote_count.desc", page=p, **{"primary_release_date.gte": f"{y}-01-01", "primary_release_date.lte": f"{y + 4}-12-31"})
            for g in list(G.values()) + [10749] for y in range(1960, date.today().year + 1, 5) for p in (1, 2, 3)]
    # bulk sweep (5x database): every year's most-watched films, deep, so the pool covers the whole of film history
    # that has a following (40+ votes), not only what your history points at; filters still apply downstream
    jobs += [dict(sort_by="vote_count.desc", page=p, **{"primary_release_year": y, "vote_count.gte": 8})
             for y in range(1915, date.today().year + 1) for p in range(1, (250 if y >= 1990 else 100 if y >= 1960 else 50) + 1)]
    # go deeper for the genre-driven heart of your taste (action, thriller, sci-fi): mid-budget films live on pages 4-8
    jobs += [dict(with_genres=g, **{"primary_release_date.gte": f"{y}-01-01", "primary_release_date.lte": f"{y + 4}-12-31"},
                  sort_by="vote_count.desc", page=p) for g in (28, 53, 878) for y in range(1975, date.today().year + 1, 5) for p in (4, 5, 6, 7, 8)]
    # blind spots named in your directive: Black cinema, working-class stories, hip-hop and music, sports, heists
    kws = []
    for q in ("african american", "hood film", "blaxploitation", "working class", "hip-hop", "musician", "boxing",
              "sports", "heist", "street gang", "occult", "cult film", "high concept"):
        try:
            kws += [k["id"] for k in api.search_keyword(q)[:1]]
        except Exception:
            pass
    jobs += [dict(with_keywords=k, sort_by="vote_count.desc", page=p) for k in kws for p in (1, 2, 3)]
    jobs += [dict(with_genres=g, with_original_language=l, sort_by="vote_count.desc", page=p)
             for g in (28, 53, 27, 878, 80) for l in ("ko", "ja", "zh", "cn", "fr", "es", "it", "de", "th") for p in (1, 2)]
    # studio and genre filmmakers your directive names: their whole directing filmographies
    STUDIO = ("Tony Scott", "Paul Verhoeven", "John Woo", "Walter Hill", "John McTiernan", "Kathryn Bigelow", "Michael Mann",
              "Brian De Palma", "Renny Harlin", "Peter Hyams", "Antoine Fuqua", "John Carpenter", "Alex Proyas",
              "Mark Neveldine", "Brian Taylor", "Ilya Naishuller", "Tsui Hark", "Johnnie To", "Ringo Lam", "Park Chan-wook",
              "Kim Jee-woon", "Takashi Miike", "Sion Sono", "F. Gary Gray", "John Singleton", "Spike Lee", "Ernest R. Dickerson",
              "Bill Duke", "Hype Williams", "Tony Gilroy", "Joe Carnahan", "David Ayer", "Simon West", "Jan de Bont",
              "Paul W.S. Anderson", "Russell Mulcahy", "Stephen Norrington", "Len Wiseman", "Kurt Wimmer", "Neil Marshall",
              "Christophe Gans", "Andrzej Bartkowiak", "Paul Anderson", "Robert Rodriguez", "Luc Besson", "Pierre Morel",
              "Louis Leterrier", "Chad Stahelski", "David Leitch", "Timur Bekmambetov", "Michael Davis",
              "Alex Cox", "Alejandro Jodorowsky", "Ken Russell", "Guy Maddin", "Monte Hellman", "Paul Bartel", "Nicolas Roeg",
              "Dušan Makavejev", "Shinya Tsukamoto", "Nobuhiko Obayashi", "Quentin Dupieux", "Seijun Suzuki", "Robert Downey Sr.",
              "Frank Henenlotter", "Bob Rafelson", "Hal Ashby", "Samuel Fuller", "Derek Jarman", "John Waters", "Peter Greenaway")
    def _pid(n):
        r = api.search_person(n)
        return r[0]["id"] if r else None
    with ThreadPoolExecutor(workers) as ex:
        pids = [p for p in ex.map(_pid, STUDIO) if p]
        for d in ex.map(api.person_movies, pids):
            for c in d.get("crew", []):
                if c.get("job") == "Director" and (c.get("vote_count") or 0) >= SETTINGS.min_candidate_votes and not c.get("adult"):
                    out.add(("movie", c["id"]))
    with ThreadPoolExecutor(workers) as ex:
        for res in ex.map(lambda q: api.discover(**q), jobs):
            for c in res:
                if (c.get("vote_count") or 0) >= SETTINGS.min_candidate_votes and not c.get("adult"):
                    out.add(("movie", c["id"]))

    def recs(mid):
        return api.recommendations(mid) + api.similar(mid)

    with ThreadPoolExecutor(workers) as ex:
        for res in ex.map(recs, seeds):
            for c in res:
                if (c.get("vote_count") or 0) >= SETTINGS.min_candidate_votes:
                    out.add(("movie", c["id"]))
    # people you rate highly (>= 2 rated films, mean >= your mean + 0.25)
    mu = rated["rating"].mean()
    people: dict[int, list[float]] = {}
    for r in rated.itertuples():
        f = cat.get(cat_key("movie", int(r.tmdb_id)))
        if not f:
            continue
        for role in ("director", "dop", "composer", "writer"):
            for pid, _ in f["crew"].get(role, []):
                people.setdefault(pid, []).append(r.rating)
    fav = [p for p, v in people.items() if len(v) >= 2 and sum(v) / len(v) >= mu + 0.25]

    def pm(pid):
        d = api.person_movies(pid)
        return [c for c in d.get("crew", []) if c.get("job") in ("Director", "Director of Photography",
                                                                   "Original Music Composer", "Screenplay")]

    with ThreadPoolExecutor(workers) as ex:
        for res in ex.map(pm, fav):
            for c in res:
                if (c.get("vote_count") or 0) >= SETTINGS.min_candidate_votes and not c.get("adult"):
                    out.add(("movie", c["id"]))
    return out
