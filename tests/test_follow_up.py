"""After a film you loved, autopilot adds its closest Next matches (never rushed) by lesser-known directors you haven't watched
lately (Trespass, 2026-12-23): one per director, never a famous one, and at most three per film."""
import time

import pytest

from cinema import nextup
from cinema.acquire import autopilot

NOW = time.time()
REAL = autopilot.follow_up        # conftest switches it off for every other test


def item(i, d, lane="similar", mu=3.3):
    return {"id": i, "t": f"Film {i}", "y": "1990", "mu": mu, "lane": lane, "dir": [d], "c": ["US"], "g": ["Action"]}


@pytest.fixture
def fake(monkeypatch):
    w = {"last": {"id": 1, "t": "Trespass", "rating": 4.5, "at": NOW - 3600},
         "items": [], "cat": {}, "rated": {7: {"id": 7, "r": 3.0, "d": "2020-01-01", "dir": ["Old"]}}, "jobs": []}
    monkeypatch.setattr(autopilot, "follow_up", REAL)
    monkeypatch.setattr(nextup, "last_watch", lambda: w["last"])
    monkeypatch.setattr(nextup, "tell_get", lambda i: None)
    monkeypatch.setattr(nextup, "picks", lambda last, n=10: {"items": w["items"]})
    monkeypatch.setattr(nextup, "details", lambda i: {"dir": ["Walter Hill"]})
    monkeypatch.setattr(nextup, "_embeddings", lambda: {"rated": w["rated"]})
    monkeypatch.setattr(autopilot.jobs, "list_jobs", lambda: w["jobs"])
    monkeypatch.setattr(autopilot, "abandoned", lambda: set())
    monkeypatch.setattr(autopilot, "_excluded_ids", lambda: set())
    monkeypatch.setattr(autopilot, "_director_fame", lambda: {"Famous": 9000, "Quiet": 400, "Other": 300})
    monkeypatch.setattr(nextup, "_cat", lambda: w["cat"])
    w["cat"].update({f"m{i}": {"vote_avg": 7.0, "vote_count": 400} for i in range(100)})
    return w


def st(*hist):
    return {"settings": dict(autopilot.DEFAULTS), "history": list(hist)}


LIB = {"tmdb": set()}


def test_a_loved_film_brings_its_closest_match_by_a_lesser_known_director(fake):
    fake["items"] = [item(10, "Famous"), item(11, "Walter Hill"), item(12, "Quiet")]
    got = autopilot.follow_up(st(), LIB, NOW)
    assert got["id"] == 12 and got["seed"] == 1         # not the famous director, not the one you just watched


def test_a_director_you_watched_lately_waits(fake):
    fake["rated"][8] = {"id": 8, "r": 4.0, "d": time.strftime("%Y-%m-%d"), "dir": ["Quiet"]}
    fake["items"] = [item(12, "Quiet"), item(13, "Other")]
    assert autopilot.follow_up(st(), LIB, NOW)["id"] == 13


def test_one_film_per_director_and_three_per_loved_film(fake):
    fake["items"] = [item(12, "Quiet"), item(13, "Quiet"), item(14, "Other"), item(15, "New one")]
    first = {"tmdb": 12, "seed": 1, "t": NOW, "dir": ["Quiet"]}
    assert autopilot.follow_up(st(first), LIB, NOW)["id"] == 14       # 13 shares a director with the follow-up already added
    full = [{"tmdb": 90 + k, "seed": 1, "t": NOW, "dir": [f"d{k}"]} for k in range(3)]
    assert autopilot.follow_up(st(*full), LIB, NOW) is None


def test_only_after_a_film_you_loved_and_watched_this_week(fake):
    fake["items"] = [item(12, "Quiet")]
    fake["last"] = {**fake["last"], "rating": 3.0}
    assert autopilot.follow_up(st(), LIB, NOW) is None
    fake["last"] = {**fake["last"], "rating": 4.5, "at": NOW - 10 * 86400}
    assert autopilot.follow_up(st(), LIB, NOW) is None


def test_skips_the_180_tier_owned_queued_and_low_predictions(fake):
    fake["items"] = [item(20, "Quiet", lane="flip"), item(21, "Other", mu=2.7), item(22, "New one"), item(23, "Fourth")]
    fake["jobs"] = [{"tmdb": 22, "status": "downloading"}]
    assert autopilot.follow_up(st(), LIB, NOW)["id"] == 23
    assert autopilot.follow_up(st(), {"tmdb": {23}}, NOW) is None


def test_the_crowd_has_to_rate_it_well_too(fake):
    fake["items"] = [item(30, "Quiet"), item(31, "Other")]
    fake["cat"]["m30"] = {"vote_avg": 6.2, "vote_count": 900}      # well seen, middling: not "clearly highly capable"
    fake["cat"]["m31"] = {"vote_avg": 7.4, "vote_count": 600}
    assert autopilot.follow_up(st(), LIB, NOW)["id"] == 31


def test_autopilot_steps_follow_up_ahead_of_the_shelf_but_never_rushed(fake, monkeypatch, tmp_path):
    """step() submits the follow-up ahead of the shelf, records it with its seed film, and never rushes it: only the
    owner rushes a film (2026-12-24)."""
    from tests.test_autopilot import _setup
    _setup(monkeypatch, tmp_path, [])
    fake["items"] = [item(12, "Quiet")]
    monkeypatch.setattr(autopilot, "follow_up", lambda st, lib, now=None: {**item(12, "Quiet"), "seed": 1, "seed_t": "Trespass"})
    got = []
    monkeypatch.setattr(autopilot.jobs, "submit", lambda tid, *a, **k: got.append((tid, k.get("rush"))) or {"id": "j1"})
    monkeypatch.setattr(autopilot, "_free_gb", lambda: 9000.0)
    monkeypatch.setattr(autopilot, "_used_tb", lambda: 1.0)
    monkeypatch.setattr(autopilot, "_coming_tb", lambda: 0.0)
    monkeypatch.setattr(autopilot, "load", lambda: type("S", (), {"missing": lambda self: []})())
    monkeypatch.setattr(autopilot.hold, "on", lambda: False)
    autopilot.update_settings({"enabled": True, "shelf": 0, "min_free_gb": 100})
    msg = autopilot.step()
    assert msg.startswith("adding Film 12") and got == [(12, None)]
    assert autopilot.state()["history"][-1]["source"] == "follow" and autopilot.state()["history"][-1]["seed"] == 1
