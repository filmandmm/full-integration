"""The made-up sample viewer under tests/sample (built by scripts/make_sample.py) runs every recommender page end to
end: Next, Discover, Genres, Profile and the bundle the front end loads. Each check runs in a child process with
CINEMA_HOME pointing at a temp copy of the sample, because the app's paths are fixed when cinema.config is imported,
and a copy because the pages write their own state (shown films, caches) beside the bundle."""
import csv
import json
import shutil
from pathlib import Path

import pytest
from conftest import run_in_sample

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "sample"


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "sample"
    shutil.copytree(SAMPLE, h)
    return h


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


def test_recommender_pages_run_on_the_sample(sample_pages):
    got = sample_pages["direct"]
    assert got["last"] and got["next"] >= 10
    assert len(set(got["next_ids"])) == len(got["next_ids"])
    assert got["lanes"] >= 5
    assert got["genres"] >= 5 and got["genre_items"] > 0
    assert "blocked" in got["profile_keys"]


def test_server_serves_the_sample_bundle_and_pages(sample_pages):
    assert set(sample_pages["served"]) == {"/data/bundle.json", "/api/next", "/api/discover", "/api/genres", "/api/taste"}
    for path, (status, n) in sample_pages["served"].items():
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
