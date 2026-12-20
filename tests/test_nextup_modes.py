from cinema import nextup


def test_mode_follows_rating_against_your_average():
    assert nextup._mode(5.0, 3.4) == "loved"
    assert nextup._mode(3.5, 3.4) == "liked"       # A Snake of June: more enjoyment than not
    klute = {"overall": 3.5, "craft": 4, "acting": 4.5, "style": 4, "plot": 3, "score": 4, "t": "Klute", "at": 1.8e9}
    assert nextup._mode(3.5, 3.4, klute) == "liked"
    beehive = {"overall": 3.0, "craft": 4, "style": 2.5, "plot": 2, "score": 2.5}
    assert nextup._mode(3.0, 3.4, beehive) == "mixed"
    assert nextup._mode(2.5, 3.4) == "missed"
    assert nextup._mode(None, 3.4) == "unrated"


def test_tier_order_follows_how_it_landed():
    assert nextup.ORDER["loved"][0] == "similar"
    assert nextup.ORDER["missed"][0] == "flip" and nextup.ORDER["missed"][-1] == "similar"
    assert all(sorted(o) == ["flip", "inspired", "similar"] for o in nextup.ORDER.values())


def test_tell_more_overrides_and_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(nextup, "TELL", tmp_path / "tell.json")
    added = []
    from cinema import taste
    monkeypatch.setattr(taste, "rule_of", lambda k: None)
    monkeypatch.setattr(taste, "add_rule", lambda *a, **k: added.append(a))
    monkeypatch.setattr(nextup, "_cat", lambda: {"m7": {"crew": {"composer": [[1, "Some Composer"]]}, "cast": [[2, "Lead One"]]}})
    t = nextup.tell_set(7, "Film", {"overall": 2, "score": 5, "acting": 3, "bogus": 4})
    assert t["overall"] == 2 and "bogus" not in t
    assert nextup.tell_get(7)["score"] == 5
    assert [a[0] for a in added] == ["person:Some Composer"]       # only strong feelings become rules
