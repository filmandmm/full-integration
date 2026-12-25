import json

import pytest

from cinema.acquire import autopilot as A


def test_list_goes_first_skips_old_drive_and_stops_at_target(monkeypatch, tmp_path):
    (tmp_path / "fill.json").write_text(json.dumps([{"id": i, "t": f"F{i}", "y": 1990, "why": "w"} for i in (1, 2, 3, 4)]))
    (tmp_path / "old.json").write_text(json.dumps({"tmdb": {"1": "F1"}}))
    for k, v in {"FILL": tmp_path / "fill.json", "OLD": tmp_path / "old.json", "STATE": tmp_path / "a.json"}.items():
        monkeypatch.setattr(A, k, v)
    from cinema import nextup
    monkeypatch.setattr(nextup, "_seen", lambda: {2})
    monkeypatch.setattr(A, "library", lambda force=False: {"tmdb": set(), "watched": set()})
    monkeypatch.setattr(A, "_excluded_ids", lambda: set())
    monkeypatch.setattr(A, "load", lambda: type("S", (), {"missing": lambda s: []})())
    monkeypatch.setattr(A, "_free_gb", lambda: 9000)
    used, got = [1.0], []
    monkeypatch.setattr(A, "_used_tb", lambda: used[0])
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    monkeypatch.setattr(A.jobs, "submit", lambda i, t, y, **k: got.append((i, k["max_gb"], k.get("compact"))) or {"id": str(i)})
    A.update_settings({"enabled": True, "target_tb": 7})
    A.step()
    assert got == [(3, None, None)]                  # 1 is on the old drive, 2 is watched; the copy is tier.py's call
    used[0] = 6.9                              # under the limit, but the films on their way would pass it
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [{"id": "9", "status": "downloading", "total_bytes": 90e9, "bytes": 1e9}])
    assert "done" in A.step() and len(got) == 1
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    used[0] = 7.0
    assert "done" in A.step() and len(got) == 1


def test_films_played_in_plex_are_never_fetched_by_the_list(monkeypatch, tmp_path):
    (tmp_path / "fill.json").write_text(json.dumps([{"id": 1, "t": "Ravenous", "y": 1999}, {"id": 2, "t": "Hard Target", "y": 1993}]))
    monkeypatch.setattr(A, "FILL", tmp_path / "fill.json")
    monkeypatch.setattr(A, "OLD", tmp_path / "old.json")
    from cinema import nextup
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    monkeypatch.setattr(A, "_excluded_ids", lambda: set())
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    lib = {"tmdb": set(), "watched": set(), "watched_keys": {"ravenous": {1999}}}
    monkeypatch.setattr(A, "library", lambda force=False: lib)
    assert A._next_listed({"history": []})["id"] == 2
    lib["watched_keys"] = None                 # Plex's history couldn't be read: add nothing
    with pytest.raises(RuntimeError):
        A._next_listed({"history": []})


def test_mix_holds_back_a_kind_that_already_had_its_share():
    assert A._owed("Action", []) == 1
    assert A._owed("Slow cinema", ["Slow cinema"]) < 0 < A._owed("Action", ["Action"])
    assert abs(sum(A.MIX.values()) - 1) < 0.05


def test_autopilot_alternates_between_fill_list_and_variety_plan(monkeypatch, tmp_path):
    (tmp_path / "fill.json").write_text(json.dumps([
        {"id": 10, "t": "List A", "y": 1990, "why": "on your list"},
        {"id": 11, "t": "List B", "y": 1991, "why": "on your list"},
    ]))
    monkeypatch.setattr(A, "FILL", tmp_path / "fill.json")
    monkeypatch.setattr(A, "OLD", tmp_path / "old.json")
    monkeypatch.setattr(A, "STATE", tmp_path / "ap.json")
    from cinema import nextup
    monkeypatch.setattr(nextup, "seen_strict", lambda: set())
    monkeypatch.setattr(A, "library", lambda force=False: {"tmdb": set(), "watched": set(), "watched_keys": {}})
    monkeypatch.setattr(A, "_excluded_ids", lambda: set())
    monkeypatch.setattr(A, "load", lambda: type("S", (), {"missing": lambda s: []})())
    monkeypatch.setattr(A, "_free_gb", lambda: 9000.0)
    monkeypatch.setattr(A, "_used_tb", lambda: 1.0)
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    plan_picks = [
        {"id": 90, "t": "Plan Variety A", "y": 1972, "why": "variety pick"},
        {"id": 91, "t": "Plan Variety B", "y": 1985, "why": "variety pick"},
    ]
    monkeypatch.setattr(A, "plan", lambda n=1, settings=None: [plan_picks.pop(0)] if plan_picks else [])
    got = []
    monkeypatch.setattr(A.jobs, "submit", lambda i, t, y, **k: got.append((i, k["max_gb"])) or {"id": str(i)})
    A.update_settings({"enabled": True, "shelf": 50, "max_active": 10, "variety": 0.85, "max_gb": 35.0})

    for _ in range(4):
        A.step()
    assert got == [(10, None), (90, 35.0), (11, None), (91, 35.0)]
    assert [h["source"] for h in A.state()["history"]] == ["list", "plan", "list", "plan"]
