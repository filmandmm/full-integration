from cinema import taste


def test_parse_plain_words():
    keys = {(r["key"], r["w"]) for r in taste.parse("more Iranian cinema, less horror, never anything over 3 hours")}
    assert ("country:IR", 1) in keys
    assert ("genre:Horror", -1) in keys
    assert ("runtime:>180", -3) in keys


def test_parse_decades_and_strength():
    keys = {(r["key"], r["w"]) for r in taste.parse("I love 70s films")}
    assert ("decade:197", 2) in keys


def test_rules_adjust_and_block(tmp_path, monkeypatch):
    monkeypatch.setattr(taste, "STATE", tmp_path / "t.json")
    monkeypatch.setattr(taste, "features", lambda i: {"genre:Horror", "country:IR", "_rt:200"} if i == 1 else {"genre:Drama"})
    taste.add_rule("country:IR", 1)
    taste.add_rule("genre:Horror", -2)
    d, why = taste.adjust(1)
    assert round(d, 2) == round(taste.STEP * (1 - 2), 2) and len(why) == 2
    assert taste.adjust(2)[0] == 0.0
    taste.add_rule("runtime:>180", -3)
    assert taste.adjust(1)[0] is None                      # "never" blocks it
    taste.report_bad(2, "Some drama", "too slow", [{"key": "genre:Drama", "label": "Drama"}])
    assert taste.adjust(2)[0] is None                      # the flagged film itself is gone
    assert any(r["key"] == "genre:Drama" and r["w"] == -1 for r in taste.load()["rules"])
    res = taste.pool_adjustments([1, 2])
    assert set(res["blocked"]) == {1, 2}
