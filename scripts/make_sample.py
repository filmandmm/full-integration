"""Build the made-up sample under tests/sample: a small Letterboxd-style export for an invented viewer, its TMDB
matches, and the app bundle the pipeline trains from them. Nothing in it is anyone's real data: the films are
public catalogue entries from catalog/films.json.gz and every rating, date and review is generated here from a
fixed seed. Offline: no TMDB, no RSS, no .env.

    python scripts/make_sample.py            # rebuild everything (about a minute)
    python scripts/make_sample.py --check    # rebuild into a temp folder and only report what it made

Use the result by pointing CINEMA_HOME at a copy of it (see .claude/skills/verify/SKILL.md):

    cp -r tests/sample /tmp/cinema-sample && CINEMA_HOME=/tmp/cinema-sample python -m cinema serve --port 8799
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "sample"
SEED = 20261220
USER = "sample-viewer"

# The invented viewer's taste, by TMDB genre: loves idea-driven sci-fi and gritty crime, likes thrillers and
# mysteries, lukewarm on broad comedy and romance. Enough of a pattern for the models to learn something.
GENRE_BIAS = {"Science Fiction": 0.6, "Crime": 0.5, "Thriller": 0.35, "Mystery": 0.35, "Drama": 0.1,
              "Action": 0.15, "War": 0.1, "History": 0.0, "Horror": -0.1, "Comedy": -0.35, "Romance": -0.45,
              "Family": -0.8, "Animation": -0.8, "Music": -0.2, "Fantasy": -0.15}
# Short made-up reviews keyed to the rating, so review sentiment means something to the analysis.
REVIEWS = {"high": ["Loved it. The score is wonderful and the cinematography is gorgeous.",
                    "A great story, brilliantly acted. The ending is perfect."],
           "mid": ["Fine. The acting is good but the story drags in the middle.",
                   "Nice cinematography, forgettable plot."],
           "low": ["Boring and messy. The script is weak and the acting is awful.",
                   "Didn't like it: a dull story and an annoying score."]}


def pick_films(cat: dict, rng: random.Random, n_en: int = 250, n_xx: int = 80) -> list[dict]:
    """Well-known features (findable by anyone), mostly English-language with a foreign-language share."""
    pool = [v for v in cat.values() if v.get("media") == "movie" and (v.get("vote_count") or 0) >= 1500
            and v.get("year") and 1970 <= int(v["year"]) <= 2025 and v.get("title")
            and not {"Animation", "Family", "Documentary"} & set(v.get("genres") or [])]
    pool.sort(key=lambda v: v["id"])
    en = [v for v in pool if v.get("lang") == "en"]
    xx = [v for v in pool if v.get("lang") != "en"]
    return rng.sample(en, min(n_en, len(en))) + rng.sample(xx, min(n_xx, len(xx)))


def rating_for(f: dict, rng: random.Random) -> float:
    base = 2.3 + ((f.get("vote_avg") or 6.5) - 6.0) * 0.6
    bias = sum(GENRE_BIAS.get(g, 0.0) for g in f.get("genres") or []) / max(1, len(f.get("genres") or [])) * 2
    r = base + bias + rng.gauss(0, 0.45)
    return min(5.0, max(0.5, round(r * 2) / 2))


def write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def make_inputs(home: Path) -> dict:
    from cinema.ingest import film_key   # the same key the app joins on
    from cinema.catalog import cat_key
    with gzip.open(ROOT / "catalog" / "films.json.gz", "rt", encoding="utf-8") as fh:
        cat = json.load(fh)
    rng = random.Random(SEED)
    films = pick_films(cat, rng)
    rng.shuffle(films)
    start = date(2024, 1, 6)
    ex = home / "data" / "raw" / "export"
    if ex.exists():
        shutil.rmtree(ex)
    watched, ratings, diary, reviews, matches = [], [], [], [], []
    seen_ids = set()
    for i, f in enumerate(films):
        d = (start + timedelta(days=int(i * 3.0))).isoformat()
        uri = f"https://boxd.it/sample{i:04d}"
        r = rating_for(f, rng)
        name, year = f["title"], str(f["year"])
        watched.append([d, name, year, uri])
        ratings.append([d, name, year, uri, r])
        diary.append([d, name, year, uri, r, "", "", d])
        if i % 4 == 0:
            band = "high" if r >= 4 else "low" if r <= 2.5 else "mid"
            reviews.append([d, name, year, uri, r, "", REVIEWS[band][i % 2], "", d])

        matches.append([film_key(name, year), f["id"], "movie", 1.0, "sample"])
        seen_ids.add(f["id"])
    later = [v for v in cat.values() if v.get("media") == "movie" and v["id"] not in seen_ids
             and (v.get("vote_count") or 0) >= 3000 and v.get("year")]
    later.sort(key=lambda v: v["id"])
    watchlist = [[start.isoformat(), v["title"], str(v["year"]), f"https://boxd.it/samplew{j:03d}"]
                 for j, v in enumerate(rng.sample(later, 20))]
    for v in watchlist:

        mid = next(x["id"] for x in later if x["title"] == v[1] and str(x["year"]) == v[2])
        matches.append([film_key(v[1], v[2]), mid, "movie", 1.0, "sample"])

    write_csv(ex / "watched.csv", ["Date", "Name", "Year", "Letterboxd URI"], watched)
    write_csv(ex / "ratings.csv", ["Date", "Name", "Year", "Letterboxd URI", "Rating"], ratings)
    write_csv(ex / "diary.csv", ["Date", "Name", "Year", "Letterboxd URI", "Rating", "Rewatch", "Tags", "Watched Date"], diary)
    write_csv(ex / "reviews.csv", ["Date", "Name", "Year", "Letterboxd URI", "Rating", "Rewatch", "Review", "Tags",
                                   "Watched Date"], reviews)
    write_csv(ex / "watchlist.csv", ["Date", "Name", "Year", "Letterboxd URI"], watchlist)
    write_csv(ex / "profile.csv", ["Date Joined", "Username", "Given Name", "Family Name", "Email Address", "Location",
                                   "Website", "Bio", "Pronoun", "Favorite Films"],
              [["2024-01-01", USER, "Sample", "Viewer", "user@example.com", "", "", "Made-up test profile.", "",
                ", ".join([r[3] for r in ratings if r[4] == 5.0][:4])]])
    state = home / "data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    write_csv(state / "matches.csv", ["key", "tmdb_id", "media_type", "confidence", "method"], matches)
    # candidate pool: every catalogue feature, as the PC's enrich step would leave it
    (state / "candidates.json").write_text(json.dumps(sorted(cat_key("movie", v["id"]) for v in cat.values()
                                                             if v.get("media") == "movie")), encoding="utf-8")
    return {"films": len(films), "watchlist": len(watchlist), "reviews": len(reviews)}


def train(home: Path) -> None:
    """Run the real training pipeline against the sample, in a child process so CINEMA_HOME applies from import."""
    env = dict(os.environ, CINEMA_HOME=str(home))
    for k in ("TMDB_API_KEY", "LETTERBOXD_USER", "CINEMA_TOKEN"):
        env.pop(k, None)
    subprocess.run([sys.executable, "-m", "cinema", "train", "--no-validate"], cwd=ROOT, env=env, check=True)


KEEP = ["data/raw/export", "data/state/matches.csv", "data/out/pool_all.npz",
        "web/data/bundle.json"]


def prune(home: Path) -> None:
    """Keep only what the pages need; drop caches, logs and model files the pipeline also writes."""
    keep = {(home / k).resolve() for k in KEEP}
    for p in sorted(home.rglob("*"), key=lambda p: -len(p.parts)):
        rp = p.resolve()
        if any(rp == k or k in rp.parents for k in keep):
            continue
        if p.is_file():
            p.unlink()
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="build into a temp folder; leave tests/sample alone")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    home = Path(tempfile.mkdtemp(prefix="cinema-sample-")) if a.check else SAMPLE
    info = make_inputs(home)
    train(home)
    prune(home)
    size = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
    print(f"sample at {home}: {info['films']} rated films, {info['watchlist']} on the watchlist, "
          f"{info['reviews']} reviews; {size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
