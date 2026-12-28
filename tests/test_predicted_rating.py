"""Offline checks for separating rating forecasts from recommendation order."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from cinema import explore, genres, nextup, taste
from cinema.acquire import autopilot


def rule(key, weight=1):
    return {"key": key, "label": key.split(":")[1].lower(), "w": weight}


def test_action_request_requires_concrete_evidence(monkeypatch):
    action = "concept:intensity.spectacle_action"
    meta = {"m1": {"genres": ["Adventure"], "keywords": ["sequel"]},
            "m2": {"genres": ["Action"], "keywords": ["franchise", "blockbuster", "based on comic"]},
            "m3": {"genres": ["Crime"], "keywords": ["shootout"]}}
    monkeypatch.setattr(nextup, "_cat", lambda: meta)
    monkeypatch.setattr(taste, "_C", {"feat": {}})
    d = {"rules": [rule(action)], "bad": []}
    assert [taste.adjust(i, d)[0] for i in (1, 2, 3)] == [0, 0, taste.STEP]


@pytest.mark.parametrize("genre", ["genre:Mystery", "genre:Thriller"])
@pytest.mark.parametrize("weights", [(1, 1), (2, 1), (1, 2), (-1, -2)])
def test_mystery_overlap_preserves_stronger_request_and_never(monkeypatch, genre, weights):
    keys = [genre, "combo:layered-mystery", "genre:Crime"]
    monkeypatch.setattr(taste, "features", lambda i: set(keys))
    rules = [rule(k, v) for k, v in zip(keys, (*weights, 1))]
    for order in (rules, rules[::-1]):
        value, reasons = taste.adjust(1, {"rules": order, "bad": []})
        assert value == pytest.approx((max(weights, key=abs) + 1) * taste.STEP)
        assert len(reasons) == 2
        assert all(r.startswith("You asked for ") and "★" not in r for r in reasons)
    rules[0]["w"] = -3
    assert taste.adjust(1, {"rules": rules, "bad": []})[0] is None


def test_autopilot_receives_one_preference_total(monkeypatch):
    row = {"id": 713, "t": "Imaginary Story", "y": "2010", "mu": 3.29, "preference": 1.2}
    monkeypatch.setattr(explore, "_watchlist", lambda: set())
    monkeypatch.setattr(genres, "build", lambda: {"genres": [{"g": "Mystery", "recs": [row]}]})
    monkeypatch.setattr(nextup, "_cat", lambda: {})
    monkeypatch.setattr(autopilot, "_KIND", {})
    pick, = autopilot._pages()
    assert pick["mu"] == 4.49 and pick["ready"]
    assert row["mu"] == 3.29


def test_change_of_pace_explains_differences_without_another_rating(sample_pages):
    reasons = sample_pages["direct"]["flip_reasons"]
    assert reasons
    for why in reasons:
        assert "→" in why[0]
        assert all("★" not in line for line in why)


def test_render_prediction_and_order(monkeypatch):
    """Run the app's actual functions with no boot, browser storage, or service calls."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to run the web client")
    keys = ["genre:Crime", "genre:Adventure", "country:AA", "kw:clock"]
    monkeypatch.setattr(taste, "features", lambda i: set(keys))
    delta, reasons = taste.adjust(1, {"rules": [rule(k) for k in keys], "bad": []})
    assert delta == 1.2
    app = (Path(__file__).parents[1] / "web/app.js").read_text(encoding="utf-8")
    source = app[:app.index("  (async function boot()")]
    script = """
    const assert = require("node:assert/strict");
    global.document = {addEventListener() {}};
    global.window = {addEventListener() {}};
    """ + source + """
    S.b = {films: {}};
    const preference = """ + json.dumps([delta, reasons]) + """;
    setTaste({adj: {1: preference}, blocked: [3]});
    const film = {id: 1, t: "Clock Tower", mu: 3.29, lo: 2.17, hi: 4.41};
    const genre = {...film, preference: preference[0], preferenceReasons: preference[1]};
    const label = "Predicted rating: what the app expects you to give this film.";
    for (const html of [fcard(film, 0), hubCard(film), fcard(genre, 0)]) {
      assert.ok(html.includes('title="' + label + '"') && html.includes('aria-label="' + label + '"'));
      assert.ok(html.replace(/<[^>]*>/g, "").includes("Predicted: 3.3★"));
    }
    for (const it of [film, genre]) {
      const p = pred(it);
      assert.deepEqual([p.mu, p.lo, p.hi, p.order], [3.29, 2.17, 4.41, 4.49]);
    }
    assert.equal(whyOf(film), "You asked for more crime.");
    assert.equal(pred({...film, id: 2}).order, 3.29);
    assert.ok(!fcard({id: 2}, 0).includes("fc-pred"));
    assert.deepEqual(laneItems([{...film, id: 2}, {...film, id: 3}, film]).map(x => x.id), [1, 2]);
    S.adj.set(1, {mu: 3.82, lo: 2.8, hi: 4.8, delta: 0.53});
    const p = pred(genre);
    assert.deepEqual([p.mu, p.lo, p.hi], [3.82, 2.8, 4.8]);
    assert.ok(fcard(film, 0).includes("Predicted: 3.8"));
    S.server = true;
    S.T = {rules: [{id: 1, key: "genre:Crime", label: "Crime", w: 1}], bad: []};
    const profile = controlsView();
    assert.ok(profile.includes("Never hides them from recommendations"));
    assert.ok(profile.includes("predicted ratings stay the same"));
    assert.ok(!profile.includes("★"));
    })();
    """
    subprocess.run([node, "-"], input=script, encoding="utf-8", check=True, timeout=15)
