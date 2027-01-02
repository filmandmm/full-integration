"""Add to Plex: release ranking, and the whole pipeline against fake TorBox / Plex / source servers."""
from __future__ import annotations

import json
import math
import threading
import time
from time import sleep as real_sleep
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from cinema.acquire import release


def test_parse_names():
    p = release.parse("Interstellar.2014.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToRe")
    assert p["res"] == 2160 and p["source"] == "remux" and p["group"] == "FraMeSToRe" and "hdr" in p["extras"]
    p = release.parse("Prisoners (2013) 1080p BluRay x264 [YTS.MX]")
    assert p["res"] == 1080 and p["source"] == "bluray" and p["year"] == 2013
    p = release.parse("The.Spirit.of.the.Beehive.1973.Criterion.1080p.BluRay.x264-FGT")
    assert p["group"] == "FGT" and "criterion" in p["extras"]
    assert release.parse("Sinners.2025.1080p.WEB-DL.DDP5.1.Atmos.H.264-FLUX")["source"] == "web-dl"
    assert release.parse("Show.S01E02.1080p.WEB-DL-NTb")["tv"]


def test_ranking_prefers_remux_and_trusted_groups():
    c = [
        {"title": "Interstellar.2014.1080p.BluRay.x264-YIFY", "size": 2e9, "seeders": 900},
        {"title": "Interstellar.2014.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToRe", "size": 80e9, "seeders": 12},
        {"title": "Interstellar.2014.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-FGT", "size": 35e9, "seeders": 40},
        {"title": "Interstellar.2014.HDCAM.x264", "size": 1e9, "seeders": 5000},
        {"title": "Interstellar.2014.3D.HSBS.1080p.BluRay-XYZ", "size": 9e9, "seeders": 50},
    ]
    r = release.rank(c, max_res=2160, max_gb=120)
    assert r[0]["group"] == "FraMeSToRe"
    assert r[1]["group"] == "FGT"
    assert [x["score"] for x in r[-2:]] == [-math.inf, -math.inf]
    r = release.rank(c, max_res=1080, max_gb=120)
    assert r[0]["group"] == "FGT"                          # 4K over the limit
    r = release.rank(c, max_res=2160, max_gb=50)
    assert r[0]["group"] == "FGT"                          # 80 GB over the size limit


def test_title_match_and_files():
    assert release.title_matches("Prisoners.2013.1080p.BluRay.REMUX-EPSiLON", "Prisoners", 2013)
    assert not release.title_matches("Prisoners.of.the.Ghostland.2021.1080p", "Prisoners", 2013)
    assert not release.title_matches("Prisoners.1983.DVDRip", "Prisoners", 2013)
    files = [{"id": 1, "name": "X/Sample/x-sample.mkv", "size": 50}, {"id": 2, "name": "X/x.mkv", "size": 9000},
             {"id": 3, "name": "X/x.en.srt", "size": 5}, {"id": 4, "name": "X/x.nfo", "size": 1}]
    assert [f["id"] for f in release.pick_files(files)] == [2, 3]


# ------------------------------------------------------------------ end to end with fakes
HASH = "a" * 40
STATE = {"polls": 0, "added": [], "scanned": [], "deleted": []}
VIDEO = b"\x1aE\xdf\xa3" + b"x" * 200_000


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _j(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path.startswith("/stream/movie/"):   # torrentio
            return self._j({"streams": [
                {"infoHash": HASH, "title": "Interstellar.2014.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToRe\n👤 25 💾 45.1 GB ⚙️ TorrentLeech"},
                {"infoHash": "b" * 40, "title": "Interstellar.2014.1080p.BluRay.x264-YIFY\n👤 900 💾 2.1 GB ⚙️ YTS"}]})
        if u.path == "/v1/api/torrents/mylist":
            STATE["polls"] += 1
            done = STATE["polls"] >= 2
            return self._j({"success": True, "data": {"id": 7, "progress": 1.0 if done else 0.4, "download_state": "downloading",
                            "download_finished": done, "download_present": done,
                            "files": [{"id": 0, "name": "Interstellar/Interstellar.mkv", "size": len(VIDEO)},
                                      {"id": 1, "name": "Interstellar/Interstellar.en.srt", "size": 3}] if done else None}})
        if u.path == "/v1/api/torrents/requestdl":
            assert q["token"] == ["tb-key"]
            return self._j({"success": True, "data": f"http://127.0.0.1:{self.server.server_port}/cdn/{q['file_id'][0]}"})
        if u.path.startswith("/cdn/"):
            body = VIDEO if u.path.endswith("/0") else b"1\n"
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
        if u.path == "/library/sections":
            assert self.headers["X-Plex-Token"] == "plex-token"
            return self._j({"MediaContainer": {"Directory": [{"key": "3", "title": "Films", "type": "movie",
                            "Location": [{"path": self.server.movies}]}]}})
        if u.path == "/library/sections/3/all":
            return self._j({"MediaContainer": {"Metadata": []}})
        if u.path == "/library/sections/3/refresh":
            STATE["scanned"].append(q["path"][0]); return self._j({})
        self._j({"error": "nope"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(n)
        if u.path == "/v1/api/torrents/checkcached":
            return self._j({"success": True, "data": [{"hash": HASH, "name": "x", "size": 1}]})
        if u.path == "/v1/api/torrents/createtorrent":
            assert self.headers["Authorization"] == "Bearer tb-key"
            STATE["added"].append(body.decode("latin1"))
            return self._j({"success": True, "data": {"hash": HASH, "torrent_id": 7}})
        self._j({"error": "nope"}, 404)


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    srv.movies = str(tmp_path / "Movies")
    (tmp_path / "Movies").mkdir()
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    from cinema.acquire import jobs, torbox
    monkeypatch.setattr(torbox, "BASE", base + "/v1/api")
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    monkeypatch.setattr(jobs, "film_info", lambda tid, t="", y=None: {"tmdb": tid, "title": "Interstellar", "year": 2014, "imdb": "tt0816692", "alt": []})
    for k, v in {"TORBOX_API_KEY": "tb-key", "TORBOX_SEARCH": "0", "PLEX_URL": base, "PLEX_TOKEN": "plex-token",
                 "PLEX_MOVIES_DIR": srv.movies, "ZILEAN_URL": "off", "TORRENTIO_URL": base, "KNABEN_URL": base + "/knaben", "SEEDPOOL_API_KEY": "",
                 "PROWLARR_API_KEY": ""}.items():
        monkeypatch.setenv(k, v)
    jobs._JOBS.clear()
    yield srv
    srv.shutdown()


def test_pipeline_end_to_end(fake, monkeypatch):
    from cinema.acquire import jobs
    monkeypatch.setattr(jobs, "_room", lambda s, rush=False: 1e15)
    j = jobs.submit(157336, "Interstellar", 2014)
    for _ in range(1600):      # the first run on a busy PC can take a while
        j = jobs.get(j["id"])
        if j["status"] not in jobs.ACTIVE:
            break
        real_sleep(0.05)
    assert j["status"] == "done", j.get("log")
    assert j["chosen"]["group"] == "FraMeSToRe" and j["chosen"]["cached"]
    assert HASH in STATE["added"][0]
    from pathlib import Path
    folder = Path(fake.movies) / "Interstellar (2014)"
    vid = next(folder.glob("*.mkv"))
    assert vid.read_bytes() == VIDEO
    assert "FraMeSToRe" in vid.name and "tmdb" not in vid.name
    assert (folder / (vid.stem + ".en.srt")).exists()
    assert STATE["scanned"] == [str(folder)]
    assert not list(folder.glob("*.part"))


def test_cedrics_model_releases_rank_top():
    """Cedric's examples of great releases (2026-12-13) must beat unknown-group remuxes with more seeders."""
    great = ["Interstellar.2014.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-FGT",
             "Interstellar.2014.IMAX.4K.HDR.DV.2160p.BDRemux Ita Eng x265-NAHOM",
             "Interstellar.2014.UHD.BluRay.2160p.DTS-HD.MA.5.1.HEVC.REMUX-FraMeSToR",
             "Interstellar 2014 1080p Blu-ray Remux AVC DTS-HD MA 5.1 - KRaLiMaRKo"]
    for n in great:
        p = release.parse(n)
        assert p["source"] == "remux", n
    others = [{"title": "Interstellar 2014 2160p PROPER IMAX REMUX DV HDR10+ TrueHD 7.1 Atmos-jennaortega", "size": 95e9, "seeders": 246},
              {"title": "Interstellar.2014.2160p.UHD.BluRay.x265.10bit.HDR.DTS-HD.MA.5.1-TERMiNAL", "size": 33e9, "seeders": 167}]
    r = release.rank([{"title": n, "size": 60e9, "seeders": 25} for n in great[:3]] + others)
    assert {x["group"] for x in r[:3]} == {"FGT", "NAHOM", "FraMeSToR"}
    r = release.rank([{"title": great[3], "size": 35e9, "seeders": 25}] + others, max_res=1080)
    assert r[0]["group"] == "KRaLiMaRKo"


def test_large_4k_dolby_vision_from_a_good_source_always_wins():
    from cinema.acquire import release as R

    def c(t, gb, **k):
        return {"title": t, "size": gb * 1e9, "seeders": 20, **k}
    big = c("The Driver 1978 2160p UHD BluRay REMUX DV HDR HEVC FLAC 2 0-EPSiLON", 62)
    small = c("The Driver 1978 UHD BluRay 2160p DD2 0 DV HDR x265-BHDStudio", 11, tracker="TorrentLeech")
    hdr = c("The Driver 1978 2160p UHD BluRay REMUX HDR HEVC FLAC 2 0-EPSiLON", 60)
    assert R.hdr_first(R.rank([small, hdr, big]))[0]["title"] == big["title"]
    assert R.hdr_first(R.rank([small, hdr]))[0]["title"] == hdr["title"]          # a named group's disc copy needs no Dolby Vision
    nobody = c("The Driver 1978 2160p UHD BluRay REMUX HDR HEVC FLAC 2 0-Nobody", 60)
    assert R.hdr_first(R.rank([small, nobody]))[0]["title"] == small["title"]     # anyone else's still does
    assert not R.best_dv(c("The Driver 1978 2160p UHD BluRay REMUX DV HEVC-Nobody", 62))
    assert not R.best_dv(c("The Driver 1978 2160p UHD BluRay REMUX DV HEVC-Nobody", 62, tracker="TorrentLeech"))
    other = c("The Driver 1978 2160p UHD BluRay REMUX DV HDR HEVC TrueHD Atmos-ZQ", 70, seeders=500, tracker="TorrentLeech")
    assert R.hdr_first(R.rank([other, big]))[0]["title"] == big["title"]           # the groups he named come first
    fra, fix = (c(f"The Driver 1978 {x}UHD BluRay 2160p TrueHD Atmos 7 1 DV HEVC REMUX-FraMeSToR", 64, seeders=s, tracker="TorrentLeech")
                for x, s in (("", 60), ("REPACK ", 40)))
    cine = c("The Driver 1978 2160p UHD Blu-ray Remux DV HDR HEVC FLAC 1 0-CiNEPHiLES", 63, seeders=5)
    assert [x["title"] for x in R.hdr_first(R.rank([fra, fix, cine]))] == [x["title"] for x in (cine, fix, fra)]
    assert not R.best_dv(c("The Driver 1978 2160p UHD Blu-ray DV HDR HEVC DTS-HD MA 2 0-EPSiLON", 66))      # a whole disc
    dead = {**big, "seeders": 0}
    assert R.hdr_first(R.rank([small, dead]))[0]["title"] == small["title"]


def test_compact_prefers_sensible_sizes():
    """Films that load by themselves: the best copy of a sensible size, HDR/DV first, a full remux only as a last resort."""
    def c(t, gb, seeds=20):
        return {"title": t, "size": gb * 1e9, "seeders": seeds}
    remux = c("Excalibur 1981 2160p UHD Blu-ray Remux DV HDR HEVC DTS-HD MA 5 1-CiNEPHiLES", 93)
    dv = c("Excalibur 1981 UHD BluRay 2160p DD 5 1 DV HDR x265-BHDStudio", 17.6)
    hd = c("Excalibur 1981 1080p BluRay DD5 1 x264-DON", 13)
    small_remux = c("Excalibur 1981 BluRay 1080p DTS-HD MA 5 1 AVC REMUX-FraMeSToR", 28)
    tiny = c("Excalibur 1981 1080p BluRay x265-YTS", 2.5)
    fake = c("Excalibur 1981 Upscaled 2160p BluRay HDR x265-DON", 15)
    top = lambda *x: release.compact(release.rank(list(x)))[0]["title"]
    assert top(remux, dv, hd, small_remux, tiny, fake) == small_remux["title"]      # "still looking for 1080 remuxes"
    assert top(remux, dv, hd, tiny, fake) == dv["title"]
    assert top(remux, hd, tiny, fake) == hd["title"]
    assert top(remux) == remux["title"]
    assert top(hd, {**dv, "seeders": 0}) == hd["title"]          # nobody is sharing the HDR one


def test_compact_does_not_take_another_film():
    def c(t, gb):
        return {"title": t, "size": gb * 1e9, "seeders": 20}
    wild = c("The.Call.of.the.Wild.2020.REPACK.1080p.UHD.BluRay.DD+7.1.DoVi.x265-SA89.mkv", 11)
    right = c("The Call 2020 1080p NF WEB-DL DDP5 1 x264-NTG", 6)
    assert release.compact(release.rank([wild, right]), ["The Call"], 2020, "ko")[0]["title"] == right["title"]
    assert release.named("Rubber s Lover 1996 1080p BluRay", "Rubber's Lover", 1996)
    assert not release.named("On.the.Rocks.2020.2160p.WEB-DL", "Rocks", 2020)


def test_bluray_goes_ahead_of_web():
    web = {"title": "Heat 1995 2160p WEB-DL DV HDR H265-FLUX", "size": 20e9, "seeders": 30}
    disc = {"title": "Heat 1995 1080p BluRay x264-DON", "size": 14e9, "seeders": 5}
    assert release.disc_first(release.hdr_first(release.rank([web, disc])))[0]["title"] == disc["title"]
    assert release.disc_first(release.rank([web]))[0]["title"] == web["title"]


def test_the_same_release_torbox_already_has_beats_the_copy_that_must_download():
    """Pocahontas, Pat Garrett (2026-12-21): the app picked a TorrentLeech copy that waits for one of TorBox's 3 slots
    while TorBox held the identical release, ready at once."""
    from cinema.acquire import release
    tl = {"title": "Pocahontas 1995 1080p BluRay REMUX AVC DTS-HD MA 5.1-FraMeSToR", "size": 16.0e9, "source": "TorrentLeech",
          "private": True, "hash": "a1"}
    other = {"title": "Pocahontas.1995.1080p.BluRay.x264-GRP", "size": 9e9, "cached": True, "hash": "b2"}
    twin = {"title": "Pocahontas.1995.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-FraMeSToR", "size": 16.1e9, "cached": True,
            "hash": "c3"}
    assert [c["hash"] for c in release.prefer_instant([tl, other, twin])] == ["c3", "a1", "b2"]
    # a different release (or a size that doesn't match) isn't the same copy, so nothing moves
    assert [c["hash"] for c in release.prefer_instant([tl, other])] == ["a1", "b2"]
    assert [c["hash"] for c in release.prefer_instant([tl, {**twin, "size": 12e9}])] == ["a1", "c3"]


def test_an_upscale_tagged_hdr_doesnt_beat_a_real_remux():
    """The Wild Bunch (2026-12-21): "Upscaled 4K HDR10" went ahead of the FraMeSToR 1080p Blu-ray remux."""
    from cinema.acquire import release
    up = {"title": "The Wild Bunch 1969 Upscaled 2160p HDR10 x265-E", "size": 29.5e9, "seeders": 10, "cached": True, "hash": "u"}
    rx = {"title": "The Wild Bunch 1969 1080p BluRay REMUX AVC DTS-HD MA 5.1-FraMeSToR", "size": 20.8e9, "seeders": 58, "hash": "r"}
    out = release.disc_first(release.hdr_first(release.rank([up, rx])))
    assert out[0]["hash"] == "r"


def test_a_directors_cut_always_goes_first():
    """Cedric (2026-12-21): "will always want directors cut in all cases"."""
    from cinema.acquire import release
    th = {"title": "Kingdom of Heaven 2005 2160p UHD BluRay REMUX DV HDR HEVC TrueHD 7.1-FraMeSToR", "size": 60e9, "seeders": 30, "hash": "t"}
    dc = {"title": "Kingdom of Heaven 2005 Directors Cut 1080p BluRay REMUX AVC DTS-HD MA 5.1-KRaLiMaRKo", "size": 40e9, "seeders": 12, "hash": "d"}
    dead = {"title": "Kingdom.of.Heaven.2005.Director's.Cut.2160p.UHD.BluRay.REMUX-GRP", "size": 70e9, "seeders": 0, "hash": "z"}
    up = {"title": "Kingdom of Heaven Directors Cut Upscaled 2160p HDR", "size": 20e9, "seeders": 50, "hash": "u"}
    out = release.cut_first(release.disc_first(release.hdr_first(release.rank([th, dc, dead, up]))))
    assert out[0]["hash"] == "d"                 # the real, seeded director's cut; not the dead one or the upscale
    assert release.cut_first(release.rank([th])) [0]["hash"] == "t"       # no cut on offer: nothing changes


def test_a_dub_pack_labelled_directors_cut_doesnt_jump_the_line():
    """The Wages of Fear (2026-12-23): a 1080p re-encode with Russian dubs, tagged "[director's cut]", went ahead of the
    BFI 4K remux of the same full-length version. Real director's cuts still go first."""
    from cinema.acquire import release
    rx = {"title": "Le salaire de la peur 1953 AKA The Wages of Fear REPACK 2160p BFI UHD Blu-ray Remux DV HDR HEVC FLAC 1.0-CiNEPHiLES",
          "size": 81e9, "seeders": 39, "hash": "r"}
    dub = {"title": "Плата за страх / The wages of fear [1953 BDRip 1080p] [director's cut] Dub + MVO + Sub (Rus Eng) + Original Fra",
           "size": 19.5e9, "seeders": 3, "hash": "d"}
    out = release.cut_first(release.disc_first(release.hdr_first(release.rank([dub, rx]))))
    assert out[0]["hash"] == "r"
    assert {c["hash"] for c in out} == {"r", "d"}          # the dub pack is still there to fall back on
    dc = {"title": "The Wages of Fear 1953 Director's Cut 1080p BluRay REMUX AVC FLAC-GRP", "size": 30e9, "seeders": 5, "hash": "c"}
    assert release.cut_first(release.disc_first(release.hdr_first(release.rank([dub, rx, dc]))))[0]["hash"] == "c"
