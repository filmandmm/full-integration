"""Fixes taken from the outside upgrade report (December 2026) that main still needed. Offline only."""
import gzip
import json
import os
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cinema.acquire import http, jobs, probe, release

GB = 1e9
DATA = os.urandom(300_001)


# ---------------------------------------------------------------- downloads: never trust the wrong bytes

@pytest.fixture
def web(monkeypatch):
    """A file server whose answers each test can bend: ``mode`` picks how it misbehaves."""
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    st = {"mode": "ok", "asked": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            rng = self.headers.get("Range")
            st["asked"].append(rng)
            if rng and st["mode"] == "416":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(DATA)}")
                self.send_header("Content-Length", "0"); self.end_headers(); return
            if rng:
                a, b = re.match(r"bytes=(\d+)-(\d*)", rng).groups()
                a, b = int(a), min(int(b) if b else len(DATA) - 1, len(DATA) - 1)
                if st["mode"] == "shifted":             # answers with another part of the file than the one asked for
                    a, b = 0, b - a
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
                body = DATA[a:b + 1]
            else:
                self.send_response(200)
                body = DATA
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    st["url"] = f"http://127.0.0.1:{s.server_port}/f"
    yield st
    s.shutdown()


def test_a_416_only_finishes_a_file_of_exactly_the_right_size(web, tmp_path):
    web["mode"] = "416"
    part = tmp_path / "a.mkv.part"
    part.write_bytes(DATA + b"junk from another file")           # bigger than the real file: not "already complete"
    assert http.download(web["url"], tmp_path / "a.mkv").read_bytes() == DATA      # fetched again from the start
    assert web["asked"] == [f"bytes={len(DATA) + 22}-", None]
    (tmp_path / "b.mkv.part").write_bytes(DATA)                  # exactly the server's size: that one is complete
    assert http.download(web["url"], tmp_path / "b.mkv").read_bytes() == DATA


def test_a_resume_answered_with_the_wrong_part_starts_again(web, tmp_path):
    web["mode"] = "shifted"
    (tmp_path / "a.mkv.part").write_bytes(DATA[:1000])
    out = http.download(web["url"], tmp_path / "a.mkv")
    assert out.read_bytes() == DATA                              # the shifted bytes were never appended
    assert web["asked"][0] == "bytes=1000-" and web["asked"][-1] is None


def test_fast_download_never_writes_a_piece_from_the_wrong_offset(web, tmp_path):
    web["mode"] = "shifted"
    with pytest.raises(http.HTTPError):
        http.fetch(lambda: web["url"], tmp_path / "a.mkv", connections=2, piece=64 << 10)
    assert not (tmp_path / "a.mkv").exists()
    web["mode"] = "ok"
    assert http.fetch(lambda: web["url"], tmp_path / "a.mkv", connections=2, piece=64 << 10).read_bytes() == DATA


# ---------------------------------------------------------------- upgrades: the length check really runs

def test_upgrade_length_is_checked_with_what_inspect_saved(tmp_path, monkeypatch):
    from tests.test_phase2 import _ff
    old = tmp_path / "F.1080p.mkv"; old.write_bytes(b"old")
    new = tmp_path / "F.2160p.upgrade.mkv"; new.write_bytes(b"better")
    monkeypatch.setattr(probe, "inspect", lambda p: probe.parse(_ff(dur=25 * 60)))       # a 25-minute sample
    monkeypatch.setattr(jobs, "_runtime_minutes", lambda tid: 118.0)
    monkeypatch.setattr(jobs, "_save_one", lambda j, durable=True: None)
    j = {"id": "u", "tmdb": 5, "title": "F", "status": "downloading"}
    jobs._inspect(j, new)                     # the copy step looks first and keeps what it saw on the job
    assert j["media"]["duration_s"] == 25 * 60
    with pytest.raises(RuntimeError, match="25 min but the film runs 118 min"):
        jobs._swap_in(j, new, 6)
    assert old.read_bytes() == b"old" and new.exists()


def test_hlg_is_not_called_hdr10():
    from tests.test_phase2 import _ff
    d = _ff()
    d["streams"][0]["color_transfer"] = "arib-std-b67"
    assert probe.parse(d)["hdr"] == "hlg"


# ---------------------------------------------------------------- TorBox: one add, even when the answer is lost

class _TB:
    def __init__(self, has=None, queued=False):
        self.adds, self.has, self.queued = 0, has, queued

    def add(self, **kw):
        self.adds += 1
        raise http.HTTPError(0, "cannot reach api: timed out")

    def find(self, hash_=None, name=None):
        return ({"id": 77, "hash": self.has} if self.has else None), self.queued


def test_a_lost_answer_from_torbox_is_looked_up_not_sent_again():
    tb = _TB(has="abc")
    r = jobs._add_to_torbox(tb, {"title": "F.2020.1080p.BluRay.REMUX-FGT", "hash": "ABC"})
    assert r == {"torrent_id": 77, "hash": "abc"} and tb.adds == 1
    assert jobs._add_to_torbox(_TB(has="abc", queued=True), {"title": "F", "hash": "abc"}) == {"queued_id": 77, "hash": "abc"}
    with pytest.raises(http.HTTPError):       # TorBox really doesn't have it: the next release is tried as before
        jobs._add_to_torbox(_TB(), {"title": "F", "hash": "abc"})


def test_torbox_add_is_never_retried_by_the_http_layer(monkeypatch):
    from cinema.acquire import torbox
    seen = {}
    monkeypatch.setattr(torbox, "request", lambda *a, **k: seen.update(k) or {"data": {}})
    torbox.TorBox("k").add(magnet="magnet:?xt=urn:btih:abc", name="F")
    assert seen["retries"] == 0


# ---------------------------------------------------------------- queue: paused films and retry

@pytest.fixture
def q(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(jobs, "_JOBS", {})
    monkeypatch.setattr(jobs, "_PAUSE", set())
    monkeypatch.setattr(jobs, "_STOP", set())
    started = []
    monkeypatch.setattr(jobs, "start", lambda i, now=False: started.append(i) or True)
    return started


def test_adding_a_paused_film_carries_it_on_instead_of_a_second_copy(q, monkeypatch):
    jobs._JOBS["p"] = {"id": "p", "tmdb": 4, "title": "F", "status": "paused", "paused_from": "downloading",
                       "created": 0, "log": []}
    jobs._PAUSE.add("p")
    assert jobs.submit(4, "F", 2001, origin="autopilot")["id"] == "p"
    assert jobs._JOBS["p"]["status"] == "paused" and q == []       # autopilot never un-pauses what you paused
    assert jobs.submit(4, "F", 2001)["id"] == "p"
    assert jobs._JOBS["p"]["status"] == "downloading" and q == ["p"] and len(jobs._JOBS) == 1


def test_retry_carries_a_failed_film_on_as_the_same_job(q, tmp_path):
    (tmp_path / "F.mkv").write_bytes(b"x")
    jobs._JOBS["a"] = {"id": "a", "tmdb": 4, "title": "F", "status": "failed", "error": "Plex isn't running",
                       "folder": str(tmp_path), "video": "F.mkv", "torbox_id": 9, "pick": "h", "created": 0, "log": []}
    j = jobs.retry("a")
    assert j["id"] == "a" and len(jobs._JOBS) == 1 and q == ["a"]
    assert j["status"] == "scanning" and j["torbox_id"] == 9 and "error" not in j     # only Plex runs again
    jobs._JOBS["b"] = {"id": "b", "tmdb": 5, "title": "G", "status": "failed", "pick": "h", "max_gb": 30,
                       "torbox_id": 3, "chosen": {"title": "x"}, "created": 0, "log": []}
    j = jobs.retry("b")
    assert j["status"] == "queued" and "torbox_id" not in j and j["pick"] == "h" and j["max_gb"] == 30
    assert jobs.retry("nope") is None


# ---------------------------------------------------------------- Plex: a matched item of another film is not this one

def test_plex_title_fallback_skips_items_matched_to_another_film(monkeypatch):
    from cinema.acquire.plex import Plex
    p = Plex("http://x", "t")
    other = {"title": "Film", "year": 2005, "ratingKey": "1", "Guid": [{"id": "tmdb://111"}]}
    monkeypatch.setattr(p, "_get", lambda *a, **k: {"MediaContainer": {"Metadata": [other]}})
    assert p.find("1", 222, None, "Film", 2005) is None           # same title and year, but Plex knows it's film 111
    bare = {"title": "Film", "year": 2005, "ratingKey": "2", "Guid": []}
    monkeypatch.setattr(p, "_get", lambda *a, **k: {"MediaContainer": {"Metadata": [other, bare]}})
    assert p.find("1", 222, None, "Film", 2005)["key"] == "2"     # an unmatched item still counts by title


def test_plex_not_listing_the_file_is_said_on_the_job(monkeypatch):
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    monkeypatch.setattr(jobs, "_save_one", lambda j, durable=True: None)
    plex = type("P", (), {"by_file": lambda self, sec, path: None})()
    S = type("S", (), {"movies_dir": "D:/M", "plex_path_as_seen_by_plex": ""})()
    j = {"id": "r", "tmdb": 3, "title": "F", "status": "scanning", "log": []}
    jobs._right_film(j, plex, "1", jobs.Path("D:/M/F (2000)/F.mkv"), S, looks=2)
    assert j["plex_match"] is False and "hasn't listed" in j["log"][-1]


# ---------------------------------------------------------------- release picking: the Shield and lossless audio

def test_av1_loses_to_a_copy_the_shield_can_play():
    r = release.rank([{"title": "Film.2024.2160p.WEB-DL.DV.HDR.AV1.Opus-GRP", "size": 12 * GB, "seeders": 90},
                      {"title": "Film.2024.2160p.WEB-DL.DV.HDR.DDP5.1.H.265-FLUX", "size": 16 * GB, "seeders": 40}])
    assert "FLUX" in r[0]["title"]
    out = release.hdr_first(r)
    assert "FLUX" in out[0]["title"]
    sdr = {"title": "Film.2024.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-FGT", "size": 30 * GB, "seeders": 9}
    av1 = {"title": "Film.2024.2160p.BluRay.HDR.AV1-GRP", "size": 14 * GB, "seeders": 90}
    assert "REMUX" in release.hdr_first(release.rank([sdr, av1]))[0]["title"]   # an AV1 "HDR" copy doesn't count


def test_av1_and_lossless_points_apply_with_an_older_personal_prefs_file():
    P = json.loads(open("config/release_prefs.json", encoding="utf-8").read())
    for k in ("av1", "lossless"):
        P["extras"].pop(k)
    av1, _ = release.score({"title": "Film.2024.1080p.WEB-DL.AV1-GRP", "size": 5 * GB}, prefs=P)
    h265, _ = release.score({"title": "Film.2024.1080p.WEB-DL.H.265-GRP", "size": 5 * GB}, prefs=P)
    assert av1 < h265
    lpcm, why = release.score({"title": "Film.1960.1080p.BluRay.REMUX.AVC.LPCM.1.0-GRP", "size": 20 * GB}, prefs=P)
    plain, _ = release.score({"title": "Film.1960.1080p.BluRay.REMUX.AVC.AC3-GRP", "size": 20 * GB}, prefs=P)
    assert lpcm > plain and any("lossless" in w for w in why)
    assert "lossless" in release.parse("Film.1960.1080p.BluRay.FLAC2.0.x264-GRP")["extras"]


def test_reference_releases_still_rank_on_top():
    refs = ["Interstellar.2014.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-FGT",
            "Interstellar.2014.UHD.BluRay.2160p.DTS-HD.MA.5.1.HEVC.REMUX-FraMeSToR"]
    r = release.rank([{"title": t, "size": 60 * GB, "seeders": 5} for t in refs] +
                     [{"title": "Interstellar.2014.2160p.WEB-DL.DV.HDR.AV1-GRP", "size": 15 * GB, "seeders": 500}])
    assert {c["title"] for c in r[:2]} == set(refs)


# ---------------------------------------------------------------- autopilot fails closed, atomic gzip, request bodies

def test_autopilot_adds_nothing_when_it_cant_tell_what_you_have_seen(monkeypatch, tmp_path):
    from cinema import nextup
    from cinema.acquire import autopilot
    film = {"id": 1, "t": "F", "y": 2001, "mu": 4.5, "c": ["US"], "g": ["Action"]}
    monkeypatch.setattr(autopilot, "state", lambda: {"settings": {"min_stars": 3.5, "variety": 0.5,
                                                                   "include_watchlist": False}, "history": []})
    monkeypatch.setattr(autopilot, "library", lambda: {"tmdb": set(), "keys": set(), "countries": {}, "decades": {}})
    monkeypatch.setattr(autopilot, "_excluded_ids", set)
    monkeypatch.setattr(autopilot, "_old_drive", lambda strict=False: set())
    monkeypatch.setattr(autopilot, "_pages", lambda: [film])
    monkeypatch.setattr(autopilot.jobs, "list_jobs", list)

    def broken():
        raise OSError("bundle locked")
    monkeypatch.setattr(nextup, "_seen", broken)
    assert autopilot.plan(3) == []


def test_catalog_and_graph_are_swapped_in_whole(tmp_path, monkeypatch):
    from cinema import catalog, graph
    monkeypatch.setattr(catalog, "CATALOG_FILE", tmp_path / "films.json.gz")
    monkeypatch.setattr(graph, "GRAPH_FILE", tmp_path / "graph.json.gz")
    catalog.save_catalog({"m1": {"title": "É"}})
    graph.save_graph({1: [(2, 0.5)]})
    assert catalog.load_catalog() == {"m1": {"title": "É"}} and graph.load_graph() == {1: [(2, 0.5)]}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["films.json.gz", "graph.json.gz"]   # no temp files left
    with gzip.open(tmp_path / "films.json.gz", "rt", encoding="utf-8") as f:
        assert json.load(f)["m1"]["title"] == "É"


@pytest.fixture
def srv(monkeypatch):
    from cinema import server
    monkeypatch.delenv("CINEMA_TOKEN", raising=False)
    s = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


@pytest.mark.parametrize("body", ["[]", "3", '"x"', "null", b"\xff\xfe{"])
def test_a_body_that_isnt_a_json_object_is_refused_cleanly(srv, body):
    data = body if isinstance(body, bytes) else body.encode()
    req = urllib.request.Request(srv + "/api/feedback", data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 400
