"""The made-up sample viewer under tests/sample (built by scripts/make_sample.py) runs every recommender page end to
end: Next, Discover, Genres, Profile and the bundle the front end loads. Each check runs in a child process with
CINEMA_HOME pointing at a temp copy of the sample, because the app's paths are fixed when cinema.config is imported,
and a copy because the pages write their own state (shown films, caches) beside the bundle."""
import csv
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "sample"


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "sample"
    shutil.copytree(SAMPLE, h)
    return h


def run_in_sample(home: Path, code: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("TMDB_API_KEY", "LETTERBOXD_USER", "CINEMA_TOKEN",
                                                              "PLEX_URL", "PLEX_TOKEN", "TORBOX_API_KEY")}
    env["CINEMA_HOME"] = str(home)
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=env, capture_output=True,
                       text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_sample_is_made_up_and_complete():
    ex = SAMPLE / "data" / "raw" / "export"
    prof = list(csv.DictReader(open(ex / "profile.csv", encoding="utf-8")))[0]
    assert prof["Username"] == "sample-viewer" and prof["Email Address"].endswith("@example.com")
    uris = [r["Letterboxd URI"] for r in csv.DictReader(open(ex / "ratings.csv", encoding="utf-8"))]
    assert len(uris) >= 310 and all(u.startswith("https://boxd.it/sample") for u in uris)
    for p in ("data/state/matches.csv", "data/out/pool_all.npz", "web/data/bundle.json"):
        assert (SAMPLE / p).exists(), p
    b = json.loads((SAMPLE / "web" / "data" / "bundle.json").read_text(encoding="utf-8"))
    assert b["recent"]["films"], "the sample needs enough history for Next to find a last watch"


def test_cinema_home_moves_only_personal_paths(home):
    got = run_in_sample(home, """
        import json
        from cinema.config import PATHS, ROOT
        print(json.dumps({"bundle": str(PATHS.bundle), "state": str(PATHS.state), "web": str(PATHS.web),
                          "catalog": str(PATHS.catalog), "root": str(ROOT)}))
    """)
    assert got["bundle"] == str(home / "web" / "data" / "bundle.json")
    assert got["state"] == str(home / "data" / "state")
    assert got["web"] == str(ROOT / "web") and got["catalog"] == str(ROOT / "catalog")


def test_recommender_pages_run_on_the_sample(home):
    got = run_in_sample(home, """
        import json
        from cinema import explore, genres, nextup, taste
        from cinema.nextup import _embeddings, live_seen
        nx = nextup.report()
        ds = explore.lanes("")
        gs = genres.summary()
        g1 = genres.one(gs["genres"][0]["g"])
        ids = [int(i) for i in _embeddings()["pool"]["ids"]]
        P = taste.pool_adjustments(ids)
        prof = {**taste.load(), **P}
        print(json.dumps({"last": nx["last"]["t"], "next": len(nx["items"]),
                          "next_ids": [i["id"] for i in nx["items"]], "lanes": len(ds["lanes"]),
                          "genres": len(gs["genres"]), "genre_items": len(g1.get("recs") or []),
                          "profile_keys": sorted(prof)}))
    """)
    assert got["last"] and got["next"] >= 10
    assert len(set(got["next_ids"])) == len(got["next_ids"])
    assert got["lanes"] >= 5
    assert got["genres"] >= 5 and got["genre_items"] > 0
    assert "blocked" in got["profile_keys"]


def test_server_serves_the_sample_bundle_and_pages(home):
    got = run_in_sample(home, """
        import json, threading, urllib.request
        from cinema.server import Handler, _Server
        srv = _Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        out = {}
        for path in ("/data/bundle.json", "/api/next", "/api/discover", "/api/genres", "/api/taste"):
            with urllib.request.urlopen(base + path, timeout=300) as r:
                out[path] = [r.status, len(json.loads(r.read()))]
        srv.shutdown()
        print(json.dumps(out))
    """)
    for path, (status, n) in got.items():
        assert status == 200 and n > 0, path


def test_fingerprint_skips_a_review_aspect_with_no_correlation():
    """Reviews whose sentiment never varies give no correlation (None); training used to crash formatting it."""
    from cinema import analysis as A
    reviews = {"method": "m", "aspects": [{"aspect": "score", "corr_sentiment_rating": None}]}
    st = A.fingerprint([], [], {"quarters": []}, {"interactions": []},
                       {"corr_with_crowd": 0.5, "you_rate_above_crowd": []}, reviews, [3.0, 4.0])
    assert not any(s["kind"] == "words" for s in st)
    reviews["aspects"][0]["corr_sentiment_rating"] = 0.4
    st = A.fingerprint([], [], {"quarters": []}, {"interactions": []},
                       {"corr_with_crowd": 0.5, "you_rate_above_crowd": []}, reviews, [3.0, 4.0])
    assert any(s["kind"] == "words" and "r = 0.40" in s["text"] for s in st)
