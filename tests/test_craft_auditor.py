"""Reading files and grading them for a room. ffprobe and ffmpeg are stood in for, except where a test makes its own clip."""
import json
import shutil
import subprocess
import sys
import time

import pytest

from craft_world import craft_db  # noqa: F401
from cinema.acquire import probe
from cinema.craft import auditor as A
from cinema.craft import bitstream as B


def room(**flags):
    return A.clean_profile({"name": "Room", "flags": flags})


def facts(**kw):
    base = {"video_codec": "hevc", "width": 3840, "height": 2160, "fps": 24, "video_bps": 60e6, "video_bps_exact": True, "hdr": None, "dv_profile": None,
            "dv_compat": None, "hdr10plus": False, "duration_s": 6000, "subs": [], "audio": [{"codec": "truehd", "profile": "", "channels": 8, "lang": "eng"}]}
    return {**base, **kw}


def texts(g, level=None):
    return " | ".join(f["text"] for f in g["findings"] if level in (None, f["level"]))


# ------------------------------------------------------------------------------------------ ffprobe facts
PROBE = {"format": {"duration": "6000", "bit_rate": "30000000"}, "streams": [
    {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}, "width": 100, "height": 100},
    {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 1600, "avg_frame_rate": "24000/1001", "color_transfer": "smpte2084"},
    {"codec_type": "audio", "codec_name": "truehd", "profile": "Dolby TrueHD + Dolby Atmos", "channels": 8, "tags": {"language": "eng", "BPS-eng": "4000000"}},
    {"codec_type": "audio", "codec_name": "ac3", "channels": 2, "tags": {"language": "eng", "title": "Director's Commentary"}, "bit_rate": "192000"},
    {"index": 4, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
    {"index": 5, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]}


def test_details_adds_to_the_existing_probe():
    d, old = probe.details(PROBE), probe.parse(PROBE)
    assert {k: d[k] for k in old} == old
    assert (d["width"], d["fps"]) == (3840, 23.976) and d["video_bps"] == 30e6 - 4e6 - 192e3 and not d["video_bps_exact"]
    assert [a["commentary"] for a in d["audio"]] == [False, True] and [s["text"] for s in d["subs"]] == [False, True]
    assert probe.details(None) is None


# ------------------------------------------------------------------------------------------ grading
def test_dolby_vision_5_has_no_fallback():
    f = facts(hdr="dv", dv_profile=5, dv_compat=0)
    assert A.grade(f, 2020, room(dolby_vision="no", hdr10="yes", truehd="yes"))["grade"] in "DF"
    assert A.grade(f, 2020, room(dolby_vision="yes", truehd="yes"))["grade"] == "A"
    unsure = A.grade(f, 2020, room(truehd="yes"))
    assert "no HDR10 fallback" in texts(unsure, "unverified") and unsure["score"] == 100 and unsure["confidence"] != "high"


def test_disc_dolby_vision_falls_back_to_hdr10():
    g = A.grade(facts(hdr="dv", dv_profile=7, dv_compat=6), 2020, room(dolby_vision="yes", hdr10="yes", truehd="yes"))
    assert "falls back to HDR10" in texts(g, "unverified") and g["grade"] == "A"
    assert "plays as HDR10" in texts(A.grade(facts(hdr="dv", dv_profile=8, dv_compat=1), 2020, room(dolby_vision="no", hdr10="yes")))


@pytest.mark.parametrize("flag,kw,worse", [("av1", {"video_codec": "av1"}, "hardware"), ("hdr10", {"hdr": "hdr10"}, "converted"),
                                           ("truehd", {}, "convert the sound")])
def test_each_no_costs_and_each_unverified_does_not(flag, kw, worse):
    ok = {"hdr10": "yes", "truehd": "yes", "av1": "yes", "channels": 8}
    yes, no, unsure = (A.grade(facts(**kw), 2020, room(**{**ok, flag: v})) for v in ("yes", "no", "unverified"))
    assert no["score"] < yes["score"] == unsure["score"] and worse in texts(no) and unsure["confidence"] == "medium" and yes["confidence"] == "high"


def test_a_better_track_in_the_same_language_is_pointed_out_but_never_a_dub():
    two = [{"codec": "ac3", "channels": 6, "lang": "eng"}, {"codec": "dts", "profile": "DTS-HD MA", "channels": 6, "lang": "eng"}]
    g = A.grade(facts(audio=two), 2020, room(dts_hd="yes", channels=6))
    assert g["sound"].startswith("DTS-HD MA") and "Pick audio track 2" in texts(g)
    two[1]["lang"] = "fra"
    assert A.grade(facts(audio=two), 2020, room(dts_hd="yes", channels=6))["sound"].startswith("Dolby Digital")


def test_dts_hd_on_plain_dts_gear_plays_the_core():
    a = [{"codec": "dts", "profile": "DTS-HD MA", "channels": 6, "lang": "eng"}]
    assert "plain DTS inside" in texts(A.grade(facts(audio=a), 2020, room(dts="yes", dts_hd="no", channels=6)))


def test_bitrate_is_judged_by_codec_and_era():
    h264, hevc = (A.bitrate(facts(video_codec=c, video_bps=22e6), 2020)["effective"] for c in ("h264", "hevc"))
    assert hevc > h264 and A.bitrate(facts(video_bps=22e6), 1975)["effective"] < A.bitrate(facts(video_bps=22e6), 2020)["effective"]
    assert "rule of thumb" in A.bitrate(facts(), 2020)["rule"] and A.bitrate(facts(video_bps=None), 2020) is None


def test_what_nobody_knows_says_unverified():
    g = A.grade(facts(), 2020, room(truehd="yes"))
    assert "Original theatrical aspect ratio: not in local catalog" in texts(g, "unverified")
    assert A.grade(None, 2020, room())["grade"] == "unverified"


def test_a_planned_room_never_counts_as_the_best_one():
    rep = {"rooms": [{"state": "planned", "grade": "A", "score": 99}, {"state": "ready", "grade": "C", "score": 70}]}
    assert A.best_room(rep)["grade"] == "C"


@pytest.mark.parametrize("bad", [{}, {"name": " ", "flags": {}}, {"name": "x"}, {"name": "x", "flags": {"warp": "yes"}}, {"name": "x", "flags": {"av1": True}},
                                 {"name": "x", "flags": {"channels": 0}}, {"name": "x", "flags": {}, "state": "maybe"}, {"name": "x", "flags": {}, "screen_in": "big"},
                                 {"name": "x", "flags": {}, "id": "1"}, {"name": "x", "flags": {}, "notes": 5}])
def test_a_room_that_makes_no_sense_is_refused(bad):
    with pytest.raises(A.Invalid):
        A.clean_profile(bad)


def test_the_example_room_in_the_code_is_generic():
    assert A.DEFAULT["name"] == "Example room" and set(A.DEFAULT["flags"].values()) <= {"unverified", "yes", 2}


# ------------------------------------------------------------------------------------------ picture shape and subtitles
def win(w, h):
    return {"w": w, "h": h, "x": 0, "y": 0, "ratio": round(w / h, 2)}


def test_picture_shape():
    S = B.summarise_aspect
    assert S([win(1920, 800)] * 6)["kind"] == "constant"
    imax = S([win(3840, 1600)] * 5 + [win(3840, 2160)])
    assert (imax["kind"], imax["ratio"], imax["ratios"], imax["crop"][:2]) == ("variable", 2.4, [1.78, 2.4], [3840, 2160])
    assert S([win(1440, 1080)] * 5 + [win(1440, 860)])["kind"] == "constant", "one dark shot only looks smaller"
    assert S([win(1920, 1080)] * 4 + [win(1920, 800)] * 2)["kind"] == "variable"
    assert S([win(1920, 1080)] * 2)["kind"] == "unclear"


def test_subtitle_density():
    srt = "\n\n".join(f"{i}\n00:00:{i * 4:02d},000 --> 00:00:{i * 4 + 2:02d},000\none two three four" for i in range(10))
    srt += "\n\n11\n00:00:50,000 --> 00:00:52,000\n[door slams]"
    d = B.density(B.read_srt(srt), 80, "x")
    assert (d["cues"], d["words"], d["wpm"], d["no_subs_pct"], d["words_per_film_min"]) == (10, 40, 120, 75.0, 30.0) and d["cps"] == 9.0
    assert B.density([(0, 1, "hi")], 80, "x") is None


def test_loudness_range_follows_the_standard():
    even = {str(k): 100 for k in range(-40, -20)}            # -40..-21, evenly spread: 10% to 95%
    assert B.loudness_range(even) == pytest.approx(17, abs=1)
    assert B.loudness_range({**even, "-69": 500}) == B.loudness_range(even), "near silence is gated out"
    assert B.loudness_range({"-20": 5}) is None


def test_shots_merge_flashes_and_reach_both_ends():
    raw = {"cuts": [10, 10.1, 40], "light": [[0, 10, 20, 200, "#000000"], [2, 10, 100, 200, "#ffffff"]], "loud": {}, "lines": []}
    d = B.finish(raw, {"duration_s": 100, "hdr": None})
    assert (d["shots"], d["longest_s"], d["dark_pct"], d["lra"], sum(d["light_hist"])) == (3, 60, 50.0, None, 2)


# ------------------------------------------------------------------------------------------ the worker
def _queued(db, path, *kinds):
    st = path.stat() if path.exists() else None
    db.upsert_files([{"path": str(path), "tmdb": 1, "title": "A", "year": 2000, "size": st.st_size if st else 1, "mtime_ns": st.st_mtime_ns if st else 1}])
    db.queue([db.files()[0]["id"]], {k: B.KINDS[k] for k in kinds})


@pytest.mark.parametrize("tool,kind", [("ffprobe_path", "facts"), ("ffmpeg_path", "aspect"), ("ffmpeg_path", "deep")])
def test_a_missing_tool_is_unavailable_not_a_crash(craft_db, monkeypatch, tmp_path, tool, kind):
    monkeypatch.setattr(probe, tool, lambda: None)
    f = tmp_path / "a.mkv"
    f.write_bytes(b"x")
    _queued(craft_db, f, kind)
    if kind != "facts":
        monkeypatch.setattr(B, "facts", lambda p: facts())
    assert B.run_one(craft_db.next_scan(list(B.KINDS))) == "unavailable"
    s = craft_db.scans()[0]
    assert s["status"] == "unavailable" and "isn't installed" in s["note"] and A.tools()[tool[:-5]] == "unavailable"


@pytest.mark.parametrize("empty,kept", [(0.9, False), (0.02, True)])
def test_an_unfinished_download_is_an_f_and_ffmpeg_never_opens_it(craft_db, monkeypatch, tmp_path, empty, kept):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"x" * int(8e6 * (1 - empty)) + bytes(int(8e6 * empty)))
    monkeypatch.setattr(probe, "ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr(probe, "probe", lambda p: PROBE)
    monkeypatch.setattr(probe, "hdr10plus", lambda p: False)
    monkeypatch.setattr(B, "ffmpeg", lambda *a, **k: "" if kept else pytest.fail("ffmpeg was started"))
    _queued(craft_db, f, "facts", "aspect")
    first, second = (B.run_one(craft_db.next_scan(list(B.KINDS))) for _ in range(2))
    (rep,) = A.library()
    assert (first, second) == ("done", "done" if kept else "unavailable") and (rep["rooms"][0]["grade"] == "F") != kept
    assert kept or "unfinished download" in rep["rooms"][0]["findings"][0]["text"] and "unfinished" in rep["scans"]["aspect"]["note"]


def _playing(monkeypatch):
    from cinema.acquire import watching
    monkeypatch.setattr(watching, "_S", {"t": time.time(), "title": "Some Film", "read": True, "thread": None})


def test_nothing_starts_while_plex_is_playing(craft_db, monkeypatch, tmp_path):
    _playing(monkeypatch)
    monkeypatch.setattr(probe, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("ffmpeg was started"))
    monkeypatch.setattr(B, "facts", lambda p: facts())
    _queued(craft_db, tmp_path / "a.mkv", "aspect")
    assert B.run_one(craft_db.next_scan(list(B.KINDS))) == "queued" and "Some Film" in craft_db.scans()[0]["note"]


def test_ffmpeg_is_killed_the_moment_playback_starts(monkeypatch):
    import sys
    real, started = subprocess.Popen, []

    def popen(cmd, **kw):                              # a stand-in that would run for a minute
        p = real([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
        started.append(p)
        _playing(monkeypatch)
        return p
    monkeypatch.setattr(probe, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", popen)
    t = time.time()
    with pytest.raises(B.Yielded):
        B.ffmpeg(["x"])
    assert time.time() - t < 5 and started[0].poll() is not None


def test_the_worker_waits_for_pause_all_and_shutdown(monkeypatch):
    from cinema import config
    from cinema.acquire import hold
    assert B.hold_reason() == ""
    monkeypatch.setattr(hold, "on", lambda: True)
    assert "paused" in B.hold_reason()
    config.SHUTDOWN.set()
    assert "closing" in B.hold_reason()


def test_an_interrupted_deep_scan_keeps_its_finished_pieces(craft_db, monkeypatch, tmp_path):
    _queued(craft_db, tmp_path / "a.mkv", "deep")
    monkeypatch.setattr(B, "facts", lambda p: facts(duration_s=900))
    asked = []

    def segment(path, start, *a):
        asked.append(start)
        if len(asked) == 2:
            raise B.Yielded("a film is playing")
        return {"cuts": [start + 10], "light": [], "loud": {"-20": 200}, "lines": []}
    monkeypatch.setattr(B, "segment", segment)
    assert B.run_one(craft_db.next_scan(list(B.KINDS))) == "queued" and 0.3 < craft_db.scans()[0]["progress"] < 0.4
    assert B.run_one(craft_db.next_scan(list(B.KINDS))) == "done" and asked == [0, 300, 300, 600]
    assert craft_db.scans()[0]["result"]["shots"] == 4


def test_the_worker_is_registered_and_starts_only_when_asked(craft_db, monkeypatch):
    import cinema.craft.bitstream as fresh
    from cinema import config
    seen = []
    monkeypatch.setattr(config, "register_thread", lambda t: seen.append(t) or t)
    monkeypatch.setattr(fresh, "_loop", lambda: None)
    start = START
    start()
    assert not seen and not craft_db.exists(), "no database yet: nothing to do, and none is made"
    start(force=True)
    assert [t.name for t in seen] == ["craft-scanner"]


START = B.start                                      # the fixture swaps it out


# ------------------------------------------------------------------------------------------ a real clip, end to end
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg isn't installed")
def test_a_clip_made_here_is_measured_and_left_untouched(craft_db, tmp_path):
    clip = tmp_path / "clip.mkv"
    parts = "color=red:s=320x134:r=24:d=3[a];color=blue:s=320x134:r=24:d=3[b];color=white:s=320x134:r=24:d=3[c];[a][b][c]concat=n=3,pad=320:180:0:23[v]"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", parts, "-f", "lavfi", "-i", "sine=440:d=9", "-map", "[v]", "-map", "0:a",
                    "-c:v", "mpeg4", "-c:a", "ac3", str(clip)], check=True, timeout=60)
    before = (clip.read_bytes(), clip.stat().st_mtime_ns)
    _queued(craft_db, clip, "facts", "deep")
    while s := craft_db.next_scan(list(B.KINDS)):
        assert B.run_one(s) == "done", craft_db.scans()
    got = {s["kind"]: s["result"] for s in craft_db.scans()}
    assert (got["facts"]["width"], got["facts"]["audio"][0]["codec"]) == (320, "ac3")
    assert got["deep"]["shots"] == 3 and got["deep"]["shot_median_s"] == pytest.approx(3, abs=.2), json.dumps(got["deep"])
    assert (clip.read_bytes(), clip.stat().st_mtime_ns) == before and [p.name for p in tmp_path.glob("clip*")] == ["clip.mkv"]


# ------------------------------------------------------------------------------------------ files that never finished
def test_one_small_gap_is_enough_to_call_a_file_unfinished(monkeypatch, tmp_path):
    film = tmp_path / "film.mkv"
    film.write_bytes(b"x" * 1000)
    monkeypatch.setattr(B.probe, "ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr(B.probe, "probe", lambda p: PROBE)
    monkeypatch.setattr(B.probe, "hdr10plus", lambda p: False)
    monkeypatch.setattr(B, "unwritten_pct", lambda p: 10.6)
    got = B.facts(str(film))
    assert got["blank_pct"] == 11 and A.grade(got, 2009, room())["grade"] == "F"
    monkeypatch.setattr(B, "unwritten_pct", lambda p: 0.2)
    assert B.facts(str(film))["blank_pct"] == 1
    monkeypatch.setattr(B, "unwritten_pct", lambda p: 0.0)          # blank blocks of its own don't make a whole film unfinished
    monkeypatch.setattr(B, "blank_pct", lambda p: 2)
    assert "blank_pct" not in B.facts(str(film))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows keeps count of what was written")
def test_reserved_but_unwritten_space_is_measured(tmp_path):
    whole, part = tmp_path / "whole.mkv", tmp_path / "part.mkv"
    whole.write_bytes(b"\0" * 4_000_000)
    part.touch()
    if subprocess.run(["fsutil", "sparse", "setflag", str(part)], capture_output=True).returncode:
        pytest.skip("this drive has no sparse files")
    with open(part, "r+b") as f:
        f.write(b"x" * 1_048_576)
        f.truncate(4 * 1_048_576)
    assert B.unwritten_pct(str(whole)) == 0 and 60 < B.unwritten_pct(str(part)) <= 75.1


# ------------------------------------------------------------------------------------------ the right film, in its language
def said(*langs):
    return facts(audio=[{"codec": "truehd", "profile": "", "channels": 6, "lang": x} for x in langs])


def test_a_dub_fails_and_english_only_asks_you_to_check():
    film = {"lang": "id", "countries": ["ID"], "runtime": 100}
    dub, eng, both = (A.grade(said(*x), 2024, room(truehd="yes"), film=film) for x in (["fre"], ["eng"], ["fre", "ind"]))
    assert dub["grade"] == "F" and "French" in texts(dub, "bad") and "Indonesian" in texts(dub, "bad")
    assert eng["grade"] == "A" and "Check the language" in texts(eng, "unverified") and eng["confidence"] != "high"
    assert "language" not in texts(both) and both["grade"] == "A"


def test_language_is_only_judged_when_it_can_be_told():
    ok = lambda langs, **film: probe.dubbed(langs, film) == ("", "")
    assert ok(["ara"], lang="en", countries=["DK", "MA"])            # paid for in Europe, made in Morocco
    assert ok(["per"], lang="fr", countries=["IR", "FR"]) and ok(["eng"], lang="it", countries=["IT", "US"])
    assert ok(["und"], lang="ja", countries=["JP"]) and ok(["fre"], lang="xx", countries=["US"]) and ok(["fre"], lang="ja", countries=["ZZ"])
    assert ok([], lang="ja", countries=["JP"]) and probe.dubbed(["fre"], None) == ("", "")
    assert ok(["en-gb"], lang="en", countries=["GB"])
    assert probe.dubbed(["spa"], {"lang": "en", "countries": ["US"]})[0] == "dub"


def test_a_length_that_doesnt_match_is_pointed_out():
    f = lambda m: A.grade(facts(duration_s=m * 60), 2020, room(truehd="yes"), film={"runtime": 112, "lang": "en", "countries": ["US"]})
    assert "Runs 97 minutes" in texts(f(97), "unverified") and f(97)["score"] == f(110)["score"] and "Runs" not in texts(f(110))


def test_4k_with_hardly_any_data_is_called_out():
    f = lambda bps: A.grade(facts(video_bps=bps), 2020, room(truehd="yes"))
    assert "4K in size only" in texts(f(1.9e6)) and "4K in size only" in texts(f(5e6)) and "4K in size only" not in texts(f(60e6))
    assert f(1.9e6)["score"] < f(5e6)["score"]


def test_the_library_page_uses_the_catalogue(craft_db, monkeypatch, tmp_path):  # noqa: F811
    from cinema.acquire import jobs
    p = tmp_path / "f.mkv"
    p.write_bytes(b"x")
    A.db.upsert_files([{"path": str(p), "tmdb": 77, "title": "F", "year": 2024, "size": 1, "mtime_ns": 5}])
    m = A.db.files()[0]
    monkeypatch.setattr(A.db, "scans", lambda *a: [{"file_id": m["id"], "kind": "facts", "status": "done", "size": 1, "mtime_ns": 5, "result": said("spa"),
                                                    "progress": 1, "note": ""}])
    monkeypatch.setattr(jobs, "_catalog", lambda: {"m77": {"lang": "en", "countries": ["US"]}})
    assert A.library()[0]["rooms"][0]["grade"] == "F"
    monkeypatch.setattr(jobs, "_catalog", lambda: 1 / 0)
    assert A.library()[0]["rooms"][0]["grade"] == "A" or A.library()[0]["rooms"][0]["score"] > 80
