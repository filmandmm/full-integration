"""``/api/craft/*`` through the real server: who may change things, and what bad requests get back."""
import json
import shutil
import threading
import urllib.error
import urllib.request

import pytest

from conftest import SAMPLE, run_in_sample
from craft_world import craft_db, world  # noqa: F401
from cinema.craft import api


@pytest.fixture
def call(world):
    from cinema.server import Handler, _Server
    srv = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def go(path, body=None, headers=None, raw=None):
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + "/api/craft/" + path, data=data, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    go.base = base
    yield go
    srv.shutdown()
    srv.server_close()


GOOD = {"profile": {"name": "Room", "flags": {}}, "scan": {"what": "stop"}, "debrief": {"tmdb": 1, "scores": {"sound_score": 3}}, "debrief/delete": {"id": 1},
        "programs": {"kind": "double_bill", "title": "x", "films": [2, 3]}, "programs/delete": {"id": 1}}


def test_every_change_is_covered_here():
    assert set(GOOD) == set(api.POSTS)


@pytest.mark.parametrize("path", GOOD)
def test_a_change_from_another_site_or_with_a_bad_token_is_403(call, craft_db, monkeypatch, path):
    def nothing_changed():
        return not craft_db.profiles() and not craft_db.debriefs() and not craft_db.programs()
    assert call(path, GOOD[path], {"Origin": "https://evil.example"})[0] == 403
    assert call(path, GOOD[path], {"Content-Type": "text/plain"})[0] == 403
    monkeypatch.setenv("CINEMA_TOKEN", "placeholder")
    assert call(path, GOOD[path])[0] == 403 and call(path, GOOD[path], {"X-Cinema-Token": "wrong"})[0] == 403
    assert nothing_changed()
    assert call(path, GOOD[path], {"X-Cinema-Token": "placeholder", "Origin": call.base})[0] != 403


def test_reading_needs_the_token_too_and_other_pages_keep_their_401(call, monkeypatch):
    monkeypatch.setenv("CINEMA_TOKEN", "placeholder")
    assert call("status")[0] == 401 and call("status", headers={"X-Cinema-Token": "placeholder"})[0] == 200
    assert call("../feedback", {"events": []})[0] in (401, 403)


@pytest.mark.parametrize("path", ["film/999/dossier", "film/999/presentation", "lineage?from=999", "lineage?from=2&to=999", "double-bills?with=999", "nothing", "film/2/nothing"])
def test_unknown_is_404(call, path):
    assert call(path)[0] == 404


@pytest.mark.parametrize("path,body", [("debrief", {"tmdb": 999, "scores": {"sound_score": 3}}), ("programs", {"kind": "chain", "title": "x", "films": [2, 999]}),
                                       ("scan", {"what": "deep", "films": [999]}), ("scan", {"what": "deep", "films": [2]}), ("debrief/delete", {"id": 5}),
                                       ("programs/delete", {"id": 5}), ("profile", {"delete": 5}), ("profile", {"id": 5, "name": "x", "flags": {}}), ("nothing", {}),
                                       ("debrief", {"tmdb": 1, "scores": {"sound_score": 3}, "profile_id": 9})])
def test_changing_something_unknown_is_404(call, path, body):
    assert call(path, body)[0] == 404


@pytest.mark.parametrize("path", ["double-bills?budget=lots", "double-bills?budget=5", "double-bills?mode=x", "double-bills?source=x", "lineage", "lineage?from=x",
                                  "lineage?from=2&source=x", "route?load=x", "route?ready=Z", "film/abc/dossier", "chemistry?role=x", "double-bills?with=5"])
def test_a_malformed_read_is_400(call, path):
    assert call(path)[0] == 400


@pytest.mark.parametrize("path,body", [("scan", {}), ("scan", {"what": "deep", "films": []}), ("scan", {"what": "deep", "films": "all"}), ("profile", {"name": 1}),
                                       ("programs", {"kind": "x"}), ("programs", {"kind": "double_bill", "title": "x", "films": [2, 2]}),
                                       ("programs", {"kind": "double_bill", "title": "x", "films": [2, 4]}), ("programs", {"kind": "double_bill", "title": "x", "films": [2, 5]}),
                                       ("programs", {"kind": "double_bill", "title": "x", "films": [2, 3], "intermission": -1}), ("debrief/delete", {"id": "1"}), ("debrief", {"tmdb": 1})])
def test_a_malformed_change_is_400(call, craft_db, path, body):
    assert call(path, body)[0] == 400 and craft_db.programs() == [] and craft_db.debriefs() == []


def test_broken_json_is_400(call):
    assert call("debrief", raw=b"{nope")[0] == 400 and call("debrief", raw=b"[1]")[0] == 400


def test_a_saved_bill_gets_its_links_from_the_catalogue(call):
    code, d = call("programs", {"kind": "double_bill", "title": "Lamps", "films": [2, 3], "intermission": 15, "links": [{"person": "Made Up"}]})
    (p,) = d["programs"]
    assert code == 200 and [i["tmdb"] for i in p["items"]] == [2, 3] and [x["person_id"] for x in p["items"][1]["link"]["links"] if x["type"] == "crew"] == [20]
    assert call("programs/delete", {"id": p["id"]}) == (200, {"programs": []})


def test_rooms_round_trip(call):
    d = call("profile", {"name": "Den", "state": "planned", "flags": {"av1": "no", "channels": 6}})[1]
    assert d["rooms"][0]["state"] == "planned" and d["rooms"][0]["flags"]["hdr10"] == "unverified"
    rid = d["rooms"][0]["id"]
    assert call("profile", {"name": "den", "flags": {}})[0] == 400, "two rooms can't share a name"
    assert call("profile", {"id": rid, "name": "Den", "state": "ready", "flags": {}})[1]["rooms"][0]["state"] == "ready"
    assert call("profile", {"delete": rid})[1]["rooms"] == []


def test_without_plex_or_tools_the_scan_says_unavailable(call, craft_db, monkeypatch):
    from cinema.acquire import probe
    code, d = call("scan", {"what": "quick"})
    assert (code, d["status"]) == (503, "unavailable")
    monkeypatch.setattr(probe, "ffprobe_path", lambda: None)
    monkeypatch.setattr(probe, "ffmpeg_path", lambda: None)
    assert call("status")[1]["tools"] == call("library")[1]["tools"] == {"ffprobe": "unavailable", "ffmpeg": "unavailable"}
    craft_db.upsert_files([{"path": "C:/films/secret folder/a.mkv", "tmdb": 2, "title": "Slow Lamp", "year": 2002, "size": 1, "mtime_ns": 1}])
    assert call("scan", {"what": "deep", "films": [2]})[1]["status"] == "unavailable"
    assert "secret folder" not in json.dumps([call("library"), call("film/2/presentation"), call("film/2/dossier")]), "only a file's own name is sent"


def test_find_looks_only_at_the_local_catalogue(call, monkeypatch):
    from cinema import nextup
    monkeypatch.setattr(nextup, "_TITLES", {"cat": None, "idx": {}})
    assert [f["t"] for f in call("find?q=slow%20l")[1]["results"]] == ["Slow Lamp"] and call("find?q=a")[1]["results"] == []


# ------------------------------------------------------------------------------------------ the sample viewer, whole
def test_on_the_sample_every_recommendation_obeys_the_rules(tmp_path):
    """Each page on the made-up viewer: nothing seen, nothing poolrules or autopilot excludes, no two films by one director."""
    home = tmp_path / "sample"
    shutil.copytree(SAMPLE, home)
    out = run_in_sample(home, """
        import json, time
        from cinema import nextup
        from cinema.acquire import autopilot
        from cinema.craft import api, forensics, programmer as P
        from cinema.poolrules import Rules
        from cinema.explore import _watchlist
        nextup._from_rss = lambda: None
        def get(p, **q):
            code, d = api.get("/api/craft/" + p, {k: [str(v)] for k, v in q.items()})
            assert code == 200, (p, code, d)
            return d
        picks, pairs = [], []
        for mode in P.MODES:
            for p in get("double-bills", mode=mode, budget=240)["pairs"]:
                pairs.append([p["first"]["id"], p["second"]["id"], p["total_min"], p["links"][0]["type"]])
        picks += [i for p in pairs for i in p[:2]]
        for q in ({}, {"pace": "slow"}, {"load": "none", "max_min": 95}):
            picks += [f["id"] for f in get("route", **q)["items"]]
        seed = next(iter(nextup._embeddings()["rated"]))
        picks += [f["id"] for f in get("lineage", **{"from": seed})["films"][1:]]
        cat, seen, wl = nextup._cat(), nextup._seen(), _watchlist()
        rules, bad = Rules(cat, seen), {}
        for i in set(picks):
            c = cat[f"m{i}"]
            why = rules.reason_excluded(c, i in wl) or autopilot._never({"id": i, "t": c["title"], "g": c["genres"], "l": c["lang"], "c": autopilot._home_first(c["countries"], c["lang"])})
            if why or {"Animation", "Family"} & set(c["genres"]):
                bad[i] = why
        looks = get("reevaluate")
        print(json.dumps({"n": len(set(picks)), "pairs": pairs, "bad": bad, "seen": [i for i in picks if i in seen],
                          "same": [p for p in pairs if P.directors(p[0]) & P.directors(p[1])],
                          "chem": get("chemistry")["films"], "quarters": len(get("drift")["quarters"]), "looks": looks["deviation"]["total"]}))
    """)
    assert out["n"] > 40 and len(out["pairs"]) > 20
    assert out["bad"] == {} and out["seen"] == [] and out["same"] == []
    assert all(p[2] <= 240 and p[3] in ("crew", "graph") for p in out["pairs"])
    assert out["chem"] > 300 and out["quarters"] > 5 and out["looks"] >= 1
