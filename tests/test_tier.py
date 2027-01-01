"""Which copy a film gets (acquire/tier.py): showcase, standard or light, and why. Made-up films only."""
import json
from types import SimpleNamespace

import pytest

from cinema.acquire import jobs, release, tier

REAL_FACTS = tier.facts


def f(**k):
    base = {"genres": ["Drama"], "keywords": [], "crowd": 6.8, "votes": 400, "mu": 3.7, "dop": "", "fav_dop": False,
            "renowned_dop": False}
    return {**base, **k}


@pytest.mark.parametrize("facts,rush,origin,want", [
    (f(), True, "button", tier.SHOWCASE),                                   # asked for by name, first in line
    (f(), True, "autopilot", tier.STANDARD),                                # autopilot's rush isn't you asking
    (f(crowd=8.1, votes=6000, mu=3.3), False, "button", tier.SHOWCASE),     # canonical, however the model guesses
    (f(fav_dop=True, dop="A. Lenser"), False, "button", tier.SHOWCASE),
    (f(renowned_dop=True, dop="A. Lenser"), False, "button", tier.SHOWCASE),
    (f(keywords=["visually striking"]), False, "button", tier.SHOWCASE),
    (f(mu=4.2), False, "button", tier.SHOWCASE),                            # a likely keeper
    (f(genres=["Documentary"], mu=None), False, "button", tier.LIGHT),
    (f(genres=["Documentary"], crowd=7.9, votes=1600), False, "button", tier.SHOWCASE),
    (f(genres=["Comedy", "Crime"]), False, "button", tier.LIGHT),
    (f(genres=["Crime", "Comedy"]), False, "button", tier.STANDARD),        # a comedy first, not a crime film with jokes
    (f(mu=3.3), False, "button", tier.LIGHT),                               # a long shot
    (f(mu=3.4, crowd=7.7, votes=900), False, "button", tier.STANDARD),      # acclaimed: a low guess is the model's blind spot
    (f(), False, "button", tier.STANDARD),
])
def test_each_film_gets_the_copy_its_reasons_call_for(facts, rush, origin, want):
    got, why = tier.decide(1, rush, origin, f=facts)
    assert got == want and why


def test_a_great_cinematographer_alone_doesnt_buy_a_long_shot_the_big_copy():
    assert tier.decide(1, f=f(renowned_dop=True, dop="A. Lenser", mu=3.3, crowd=6.9))[0] == tier.LIGHT


def test_the_reason_says_what_decided_it():
    assert "A. Lenser" in tier.decide(1, f=f(fav_dop=True, dop="A. Lenser"))[1]
    assert "4.2" in tier.decide(1, f=f(mu=4.2))[1]


def test_facts_read_the_catalogue_predictions_and_your_cinematographers(monkeypatch, tmp_path):
    import numpy as np
    from cinema import config, nextup
    cat = {"m5": {"genres": ["Crime"], "keywords": ["neon"], "vote_avg": 7.6, "vote_count": 300,
                  "crew": {"dop": [[77, "A. Lenser"]]}}}
    for i in range(tier.RENOWNED_N):           # four acclaimed films shot by the same person
        cat[f"m{100 + i}"] = {"vote_avg": 7.9, "vote_count": tier.ACCLAIM_VOTES, "crew": {"dop": [[77, "A. Lenser"]]}}
    monkeypatch.setattr(nextup, "_cat", lambda: cat)
    out, bundle = tmp_path / "out", tmp_path / "bundle.json"
    out.mkdir()
    np.savez(out / "pool_all.npz", ids=np.array([5]), mu=np.array([3.9]))
    bundle.write_text(json.dumps({"favorites": {"roles": {"dop": {"rows": [{"id": 77, "name": "A. Lenser", "score": 4.2}]}}}}))
    monkeypatch.setattr(config, "PATHS", SimpleNamespace(out=out, bundle=bundle))     # PATHS itself is frozen
    monkeypatch.setattr(tier, "_C", {})
    got = REAL_FACTS(5)
    assert got["mu"] == pytest.approx(3.9) and got["fav_dop"] and got["renowned_dop"] and got["dop"] == "A. Lenser"
    assert REAL_FACTS(999)["mu"] is None       # not in the pool: no guess, rather than a made-up one


def test_a_light_copy_takes_a_good_encode_over_a_remux_that_wont_fit():
    cands = release.rank([
        {"title": "Film.1990.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-GRP", "size": 30e9, "seeders": 20, "hash": "a"},
        {"title": "Film.1990.1080p.BluRay.x265.10bit-GRP", "size": 14e9, "seeders": 20, "hash": "b"},
    ], max_res=2160, max_gb=200)
    assert release.compact(cands, ["Film"], 1990)[0]["hash"] == "a"           # standard: the 1080p remux
    light = release.compact(cands, ["Film"], 1990, cap_gb=tier.LIGHT_GB)
    assert light[0]["hash"] == "b" and [c["hash"] for c in light][-1] == "a"  # the remux stays as a last resort


def test_a_smaller_copy_never_falls_back_to_junk_ahead_of_the_big_good_one():
    cands = release.rank([
        {"title": "Film.1990.1080p.BluRay.x264-YIFY", "size": 2e9, "seeders": 900, "hash": "y"},
        {"title": "Film.1990.2160p.UHD.BluRay.REMUX.HDR.HEVC-GRP", "size": 80e9, "seeders": 12, "hash": "r"},
    ], max_res=2160, max_gb=200)
    for cap in (None, tier.LIGHT_GB):
        assert [c["hash"] for c in release.compact(cands, ["Film"], 1990, cap_gb=cap)] == ["r", "y"]


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(jobs, "start", lambda jid, now=False: None)
    monkeypatch.setattr(jobs, "_save", lambda: None)


def test_submit_records_the_copy_and_its_reason(quiet, monkeypatch):
    monkeypatch.setattr(tier, "safe_decide", lambda t, rush=False, origin="button": (tier.SHOWCASE, "a canonical film"))
    j = jobs.submit(1, "Film", 1990)
    assert (j["tier"], j["tier_why"], j.get("compact")) == (tier.SHOWCASE, "a canonical film", False)
    monkeypatch.setattr(tier, "safe_decide", lambda t, rush=False, origin="button": (tier.LIGHT, "a documentary"))
    j = jobs.submit(2, "Doc", 2010)
    assert j["tier"] == tier.LIGHT and j["compact"] is True and jobs._cap(j) == tier.LIGHT_GB


def test_a_release_you_picked_or_an_upgrade_is_fetched_as_asked(quiet, monkeypatch):
    monkeypatch.setattr(tier, "safe_decide", lambda *a, **k: pytest.fail("weighed a film you chose a copy of"))
    assert "tier" not in jobs.submit(1, "Film", 1990, pick_hash="abc")
    assert "tier" not in jobs.submit(2, "Film", 1990, upgrade=["Film.1990.2160p.REMUX"])


def test_a_quality_you_ask_for_wins_and_compact_caps_a_showcase(quiet, monkeypatch):
    monkeypatch.setattr(tier, "safe_decide", lambda *a, **k: (tier.SHOWCASE, "a likely keeper"))
    assert jobs.submit(1, "Film", 1990, quality="light")["tier"] == tier.LIGHT
    j = jobs.submit(2, "Film", 1990, compact=True)
    assert j["tier"] == tier.STANDARD and "capped" in j["tier_why"]


def test_a_film_queued_before_the_rationale_is_weighed_when_it_starts_looking(monkeypatch):
    monkeypatch.setattr(jobs, "_save_one", lambda j, durable=False: None)
    monkeypatch.setattr(tier, "safe_decide", lambda t, rush=False, origin="button": (tier.LIGHT, "a long shot"))
    old = {"id": "o", "tmdb": 1, "status": "looking", "log": []}
    jobs._settle_tier(old)
    assert (old["tier"], old["compact"]) == (tier.LIGHT, True) and "light copy: a long shot" in old["log"][-1]
    for j in ({"id": "p", "tmdb": 2, "pick": "abc"}, {"id": "u", "tmdb": 3, "upgrade": ["x"]},
              {"id": "k", "tmdb": 4, "big_ok": True}, {"id": "t", "tmdb": 5, "tier": tier.SHOWCASE}):
        jobs._settle_tier(j)
        assert j.get("tier") in (None, tier.SHOWCASE) and "compact" not in j


def test_retry_keeps_the_copy_and_its_reason(quiet, monkeypatch):
    monkeypatch.setattr(jobs, "_JOBS", {"o": {"id": "o", "tmdb": 9, "title": "Film", "year": 1990, "status": "cancelled",
                                              "tier": tier.SHOWCASE, "tier_why": "shot by A. Lenser", "origin": "button"}})
    monkeypatch.setattr(jobs, "_load", lambda: None)
    monkeypatch.setattr(jobs, "_save_one", lambda j, durable=False: None)
    monkeypatch.setattr(tier, "safe_decide", lambda *a, **k: pytest.fail("weighed again"))
    new = jobs.retry("o")
    assert (new["tier"], new["tier_why"]) == (tier.SHOWCASE, "shot by A. Lenser")


def test_a_catalogue_that_cant_be_read_gives_the_middle_copy(monkeypatch):
    monkeypatch.setattr(tier, "facts", lambda tmdb: 1 / 0)
    assert tier.safe_decide(1)[0] == tier.STANDARD


def test_add_refuses_a_quality_it_doesnt_know(monkeypatch):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from cinema import server
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: pytest.fail("added with an unknown quality"))
    s = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{s.server_address[1]}/api/plex/add", method="POST",
                                     data=json.dumps({"tmdb_id": 1, "quality": "huge", "seen_ok": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        assert e.value.code == 400
    finally:
        s.shutdown()


@pytest.mark.parametrize("facts", [f(genres=["Documentary"], mu=None), f(genres=["Comedy", "Crime"]), f(mu=3.3)])
def test_the_queue_never_picks_a_compressed_copy_by_itself(monkeypatch, facts):
    """Runaway Train (2027-01-01): autopilot chose a 14 GB encode while an 84 GB disc copy was there."""
    monkeypatch.setattr(tier, "facts", lambda t: facts)
    assert tier.decide(1)[0] == tier.LIGHT                          # the old rationale would still say so
    for origin in ("button", "autopilot"):
        t, why = tier.safe_decide(1, origin=origin)
        assert t == tier.STANDARD and "disc copy" in why


def test_the_rule_leaves_the_other_choices_alone(monkeypatch):
    monkeypatch.setattr(tier, "facts", lambda t: f(mu=4.3))
    assert tier.safe_decide(1)[0] == tier.SHOWCASE
    monkeypatch.setattr(tier, "facts", lambda t: f())
    assert tier.safe_decide(1) == tier.decide(1)
