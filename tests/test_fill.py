import json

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
    monkeypatch.setattr(A.jobs, "submit", lambda i, t, y, **k: got.append((i, k["max_gb"], k["compact"])) or {"id": str(i)})
    A.update_settings({"enabled": True, "target_tb": 7})
    A.step()
    assert got == [(3, None, True)]                  # 1 is on the old drive, 2 is watched
    used[0] = 6.9                              # under the limit, but the films on their way would pass it
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [{"id": "9", "status": "downloading", "total_bytes": 90e9, "bytes": 1e9}])
    assert "done" in A.step() and len(got) == 1
    monkeypatch.setattr(A.jobs, "list_jobs", lambda: [])
    used[0] = 7.0
    assert "done" in A.step() and len(got) == 1


def test_mix_holds_back_a_kind_that_already_had_its_share():
    assert A._owed("Action", []) == 1
    assert A._owed("Slow cinema", ["Slow cinema"]) < 0 < A._owed("Action", ["Action"])
    assert abs(sum(A.MIX.values()) - 1) < 0.05
