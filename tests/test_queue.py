import threading
import time

import pytest

from cinema.acquire import jobs


@pytest.fixture
def q(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "FILE", tmp_path / "jobs.json")
    for n, v in (("_JOBS", {}), ("_HOLD", set()), ("_WAIT", {}), ("_STOP", set()), ("_PAUSE", set()),
                 ("_SPACE", {}), ("_COPYING", set()), ("TB_MAX", 2), ("_room", lambda s, rush=False: 1e15)):
        monkeypatch.setattr(jobs, n, v)

    def mk(i, **kw):
        j = {"id": i, "tmdb": 1, "title": i, "status": "adding", "created": 0, "candidates": [{}], **kw}
        jobs._JOBS[i] = j
        return j
    return mk


def test_clicked_films_go_before_autopilot_and_rush_never_waits(q):
    a, b = q("a"), q("b")
    jobs._take_turn(a); jobs._take_turn(b)
    jobs._take_turn(q("now", rush=True))          # returns at once
    order = []

    def wait(j):
        jobs._take_turn(j); order.append(j["id"])
    ths = [threading.Thread(target=wait, args=(q(i, **k),), daemon=True) for i, k in
           (("auto", {"origin": "autopilot", "created": 1}), ("click", {"origin": "button", "created": 9}))]
    for t in ths:
        t.start()
    time.sleep(0.3)
    assert order == []
    jobs._end_turn(a); time.sleep(0.3)
    assert order == ["click"]
    jobs._end_turn(b); time.sleep(0.3)
    assert order == ["click", "auto"]


def test_cancel_while_waiting_leaves_the_line(q):
    jobs._take_turn(q("a")); jobs._take_turn(q("b"))
    c = q("c"); jobs._STOP.add("c")
    with pytest.raises(InterruptedError):
        jobs._take_turn(c)
    assert "c" not in jobs._WAIT


def test_free_slots_only_stops_our_idle_torrents(q):
    q("live", status="torbox", torbox_id=1)
    q("swapped", status="torbox", torbox_id=9, stalled=["dead"])
    q("done", status="done", torbox_id=3)
    q("done2", status="done", torbox_id=4)

    class TB:
        stopped = []

        def mylist(self):
            return [{"id": 1, "active": True, "hash": "x"}, {"id": 2, "active": True, "hash": "DEAD"},
                    {"id": 3, "active": True, "hash": "y", "download_finished": True, "peers": 0},
                    {"id": 4, "active": True, "hash": "z", "download_finished": True, "peers": 2},
                    {"id": 5, "active": True, "hash": "someone-elses"}]

        def control(self, i, op):
            assert op == "stop_seeding"
            self.stopped.append(i)
    tb = TB(); jobs.free_slots(tb)
    assert tb.stopped == [2, 3]


GB = 1e9


def _until(cond, secs=10.0):
    """Wait for a thread to reach the state we check (first SQLite save on a busy drive can take >0.2 s)."""
    end = time.time() + secs
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


def test_films_that_dont_fit_step_aside_and_start_when_there_is_room(q, monkeypatch):
    room = [30 * GB]
    monkeypatch.setattr(jobs, "_room", lambda s, rush=False: room[0])
    got = []

    def go(i, gb, t):
        j = q(i, candidates=[{"size": gb * GB}], created=t)
        threading.Thread(target=lambda: (jobs._take_turn(j), got.append(i)), daemon=True).start()
    go("big", 60, 1)
    assert _until(lambda: "big" in jobs._WAIT)
    go("small", 20, 2)
    assert _until(lambda: got == ["small"])
    go("also", 15, 3)
    assert _until(lambda: "also" in jobs._WAIT)
    assert got == ["small"]                      # 20 of 30 GB spoken for, so 15 more doesn't fit
    room[0] = 200 * GB
    with jobs._TURN:
        jobs._TURN.notify_all()
    assert _until(lambda: got == ["small", "big"])


def test_two_copies_at_once_cannot_both_claim_the_same_space(q, monkeypatch):
    monkeypatch.setattr(jobs, "_room", lambda s, rush=False: 40 * GB)
    got = []
    S = type("S", (), {"min_free_gb": 50})()
    ja, jb = q("a"), q("b")
    threading.Thread(target=lambda: (jobs._claim_room(ja, S, 30 * GB), got.append("a")), daemon=True).start()
    assert _until(lambda: got == ["a"])
    threading.Thread(target=lambda: (jobs._claim_room(jb, S, 30 * GB), got.append("b")), daemon=True).start()
    assert _until(lambda: "b" in jobs._SPACE)
    assert got == ["a"]
    with jobs._TURN:
        jobs._COPYING.discard("a"); jobs._SPACE.pop("a"); jobs._TURN.notify_all()
    assert _until(lambda: got == ["a", "b"])


def test_upgrade_replaces_the_old_file_only_when_complete(tmp_path):
    old, new = tmp_path / "F.mkv", tmp_path / "F.upgrade.mkv"
    old.write_bytes(b"old"); new.write_bytes(b"better")
    with pytest.raises(RuntimeError):
        jobs._swap_in({}, new, 99)
    assert old.read_bytes() == b"old"
    jobs._swap_in({}, new, 6)
    assert old.read_bytes() == b"better" and not new.exists()


def test_upgrade_with_another_name_removes_only_the_copy_it_replaces(tmp_path):
    for n in ("F.1080p-OLD.mkv", "F.2160p-MINE.mkv"):
        (tmp_path / n).write_bytes(b"x")
    new = tmp_path / "F.2160p-NEW.upgrade.mkv"; new.write_bytes(b"better")
    jobs._swap_in({"replaces": ["F.1080p-OLD.mkv"]}, new, 6)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["F.2160p-MINE.mkv", "F.2160p-NEW.mkv"]


def test_queue_survives_a_damaged_file(q):
    q("a"); jobs._save(); jobs._save()
    jobs.FILE.write_bytes(bytes(500))              # what the PC crash left behind
    jobs._JOBS.clear(); jobs._load()
    assert list(jobs._JOBS) == ["a"]


def test_release_names():
    from cinema.acquire.plex import release_name as r
    f = "The.Devils.Directors.Cut.1971.2160p.AMZN.WEB-DL.DDP2.0.HDR.H.265-cinepth.mkv"
    assert r("The Devils 1971 Directors Cut  2160p AMZN WEB-DL DDP2 0 HDR10+ H 265-cinepth", f) == \
        "The Devils 1971 Directors Cut 2160p AMZN WEB-DL DDP2 0 HDR10+ H 265-cinepth"
    assert r("Отчаянный / Desperado (1995) UHD BDRemux 2160p", "Desperado.1995.2160p.REMUX-X.mkv") == "Desperado.1995.2160p.REMUX-X"
    assert r("The Message 1976 1080p BluRay", "a/movie.mkv", "The.Message.1976.1080p-[YTS.MX]") == "The.Message.1976.1080p-[YTS.MX]"


def test_lean_prefers_a_good_smaller_copy():
    from cinema.acquire.release import lean
    big = {"title": "big", "size": 60 * GB, "res": 2160, "source": "remux", "score": 9}
    enc = {"title": "enc", "size": 11 * GB, "res": 2160, "source": "bluray", "score": 8}
    rem = {"title": "rem", "size": 31 * GB, "res": 1080, "source": "remux", "score": 7}
    assert [c["title"] for c in lean([big, enc, rem])] == ["rem", "enc", "big"]
    assert lean([big])[0] is big


def test_a_locked_job_file_never_fails_a_film(q, monkeypatch):
    j = q("a")
    monkeypatch.setattr(jobs.time, "sleep", lambda s: None)
    monkeypatch.setattr(jobs.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError()))
    jobs._upd(j, msg="still going")
    assert j["msg"] == "still going"


def test_space_is_kept_for_films_asked_for_by_name(q, monkeypatch):
    monkeypatch.setattr(jobs, "_room", lambda s, rush=False: 30 * GB)
    now = q("now", rush=True, status="downloading", files=[{"name": "a.mkv", "size": 20 * GB}])
    other = q("other", candidates=[{"size": 15 * GB}])
    assert not jobs._fits(other, 30 * GB)
    now["status"] = "done"
    assert jobs._fits(other, 30 * GB)


def test_plex_lookup_takes_the_year_as_text(monkeypatch):
    from cinema.acquire.plex import Plex
    p = Plex("http://x", "t")
    monkeypatch.setattr(p, "_get", lambda *a, **k: {"MediaContainer": {"Metadata": [{"title": "Film", "year": 2016, "ratingKey": "5"}]}})
    assert p.find("1", None, None, "Film", "2017")["key"] == "5"
    assert p.find("1", None, None, "Film", "2010") is None


def test_where_a_copy_comes_from_earns_nothing():
    """2026-12-21: "it doesnt matter if fewer come from torrentleech ... i want the highest quality always"."""
    from cinema.acquire import release
    n = "Film.2026.2160p.AMZN.WEB-DL.DDP5.1.H.265-{}"
    r = release.rank([{"title": n.format("FLUX"), "size": 13 * GB, "seeders": 900, "source": "Torrentio"},
                      {"title": n.format("BYNDR"), "size": 13 * GB, "seeders": 300, "source": "Prowlarr · TorrentLeech", "tracker": "TorrentLeech"},
                      {"title": "Film.2026.1080p.BluRay.REMUX.AVC-FraMeSToR", "size": 30 * GB, "seeders": 5, "source": "Knaben"}])
    assert [c["group"] for c in r] == ["FraMeSToR", "FLUX", "BYNDR"]      # a remux still beats any web copy


def test_hdr_always_beats_a_copy_without_it():
    from cinema.acquire import release
    W = "Film.2026.2160p.AMZN.WEB-DL.DDP5.1.{}H.265-{}"
    def order(*cs):
        return [c["title"] for c in release.hdr_first(release.rank([{"seeders": 50, "source": "x", **c} for c in cs]))]
    sdr = {"title": W.format("", "BYNDR"), "size": 13 * GB, "seeders": 900, "cached": True, "tracker": "TorrentLeech"}
    for tag in ("HDR.", "DV.", "DV.HDR10P.", "HDR10+.", "DoVi."):
        assert order(sdr, {"title": W.format(tag, "CHORTLE"), "size": 17 * GB})[0] != sdr["title"], tag
    disc = {"title": "Film.1995.2160p.UHD.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-FGT", "size": 60 * GB}
    enc = {"title": "Film.1995.UHD.BluRay.2160p.DV.HDR.x265-BHDStudio", "size": 20 * GB}
    remux = {"title": "Film.1995.1080p.BluRay.REMUX.AVC-FraMeSToR", "size": 25 * GB, "seeders": 900}
    assert order(remux, disc)[0] == disc["title"]                       # a big HDR copy beats a small one without it
    assert order(disc, enc) == [enc["title"], disc["title"]]            # and a smaller HDR one leads
    assert order(remux, disc, enc) == [disc["title"], remux["title"], enc["title"]]     # but no encode passes a named group's disc copy
    # a dead, tiny or SDR-labelled copy doesn't count
    assert order(remux, {**disc, "seeders": 0}, {"title": W.format("HDR.", "x"), "size": 4 * GB},
                 {"title": "Film.1995.2160p.UHD.BluRay.SDR.REMUX.HEVC-FGT", "size": 60 * GB})[0] == remux["title"]


def test_waiting_films_look_again_when_an_hdr_copy_exists(q, tmp_path):
    S = type("S", (), {"max_size_gb": 70, "movies_dir": str(tmp_path)})()
    sdr = {"title": "F.1990.1080p.BluRay.REMUX.AVC-FraMeSToR", "size": 30 * GB, "score": 9, "seeders": 5}
    hdr = {"title": "F.1990.2160p.UHD.BluRay.DV.HDR.x265-BiTOR", "size": 16 * GB, "score": 5, "seeders": 5, "res": 2160, "source": "bluray"}
    a = q("a", year=1990, status="downloading", torbox_id=4, chosen=sdr, candidates=[sdr, hdr], files=[{"name": "f.mkv", "size": 9}])
    jobs._repick(a, S)
    assert a["status"] == "queued" and "torbox_id" not in a and a["stalled_ids"] == [4]
    b = q("b", year=1990, candidates=[sdr]); jobs._repick(b, S)
    assert b["status"] == "adding"


def test_over_50_gb_asks_first(q, monkeypatch):
    big = {"title": "F.1990.2160p.UHD.BluRay.REMUX.HDR-FraMeSToR", "size": 80 * GB, "res": 2160}
    small = {"title": "F.1990.1080p.BluRay.REMUX-FraMeSToR", "size": 30 * GB, "res": 1080}
    j = q("a", status="looking")
    assert jobs._ask_first(j, [big, small]) and j["status"] == "asking"
    assert j["ask"]["big"]["gb"] == 80 and j["ask"]["small"]["hdr"] is False
    ran = []
    monkeypatch.setattr(jobs, "_run", lambda i: ran.append(i))
    assert jobs.answer_size("a", False)
    assert j["candidates"] == [small] and j["status"] == "adding" and "small" not in j
    assert not jobs.answer_size("a", True)                              # already answered
    b = q("b", status="looking")
    jobs._ask_first(b, [big, small]); jobs.answer_size("b", True)
    assert b["candidates"][0] is big and b["big_ok"]
    assert not jobs._ask_first(b, [big])                                # doesn't ask twice
    assert not jobs._ask_first(q("c"), [{**big, "size": 49 * GB}])


def test_torbox_slots_come_from_the_plan_setting(q, monkeypatch):
    monkeypatch.setattr(jobs, "TB_MAX", None)
    monkeypatch.delenv("TORBOX_SLOTS", raising=False)
    for i in range(10):                           # Pro plan by default: ten start straight away, not three
        jobs._take_turn(q(f"pro{i}"))
    assert len(jobs._HOLD) == 10

    for i in list(jobs._HOLD):
        jobs._end_turn(jobs._JOBS[i])
    monkeypatch.setenv("TORBOX_SLOTS", "3")       # an Essential plan
    for i in range(3):
        jobs._take_turn(q(f"ess{i}"))
    late = q("late", created=9)
    threading.Thread(target=jobs._take_turn, args=(late,), daemon=True).start()
    time.sleep(0.3)
    assert "late" not in jobs._HOLD and late["msg"] == "queued here: 3 downloads run at a time"
    jobs._end_turn(jobs._JOBS["ess0"]); time.sleep(0.3)
    assert "late" in jobs._HOLD


def test_a_slot_is_freed_and_filled_even_when_no_waiting_film_holds_a_runner(q, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(jobs, "_SLOTS", {})
    monkeypatch.setattr(jobs.hold, "on", lambda: False)
    monkeypatch.setattr(jobs, "load", lambda: SimpleNamespace(torbox_key="k", torbox_slots=2))
    q("done", status="done", torbox_id=3)

    class TB:
        stopped, started = [], []

        def __init__(self, key):
            pass

        def mylist(self):
            return [{"id": 3, "active": True, "hash": "y", "download_finished": True, "peers": 0},
                    {"id": 4, "active": True, "hash": "busy"}]

        def control(self, i, op):
            self.stopped.append(i)

        def find(self, h):
            return ({"id": {"a": 71, "b": 72}[h]}, True)

        def start_queued(self, i):
            self.started.append(i)
    monkeypatch.setattr(jobs, "TorBox", TB)
    assert jobs.free_slots_now() == [] and TB.stopped == []          # nothing waits in TorBox's queue: leave it
    a = q("a", status="torbox", torbox_state="queued", torbox_hash="a", created=1)   # no runner, never looked
    b = q("b", status="torbox", torbox_state="queued", torbox_hash="b", created=2)
    assert jobs.free_slots_now() and TB.stopped == [3]
    assert TB.started == [71]                     # 2 slots, 1 still busy: one free, so only the oldest is started
    assert a["msg"].startswith("a TorBox slot was free") and b["msg"].startswith("freed a TorBox slot")


# ------------------------------------------------------------------ replacing a copy: language, and copies kept elsewhere
def _swap(monkeypatch, tmp_path, langs, film=None, size=9, minutes=100, **job):
    from cinema.acquire import probe
    folder = tmp_path / "Movies" / "F (2020)"
    folder.mkdir(parents=True, exist_ok=True)
    new = folder / "F.2160p.upgrade.mkv"
    new.write_bytes(b"n" * size)
    monkeypatch.setattr(jobs, "_catalog", lambda: {"m5": film or {"lang": "en", "countries": ["US"], "runtime": 100}})
    monkeypatch.setattr(jobs, "_save", lambda *a, **k: None)
    monkeypatch.setattr(probe, "inspect", lambda p: {"duration_s": minutes * 60, "audio_langs": langs})
    j = {"id": "a", "tmdb": 5, "title": "F", "year": 2020, "media": {"file": "F.2160p.mkv", "duration_s": minutes * 60, "audio_langs": langs}, **job}
    jobs._swap_in(j, new, size)
    return j, folder / "F.2160p.mkv"


def test_a_dubbed_copy_never_replaces_yours(q, monkeypatch, tmp_path):
    old = tmp_path / "Movies" / "F (2020)" / "old.mkv"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"o")
    with pytest.raises(RuntimeError, match="Spanish.*old copy was kept"):
        _swap(monkeypatch, tmp_path, ["spa"], replaces=["old.mkv"])
    assert old.exists()
    _swap(monkeypatch, tmp_path, ["eng"], replaces=["old.mkv"])
    assert not old.exists()


def test_the_old_copy_on_another_drive_goes_once_the_new_one_is_proven(q, monkeypatch, tmp_path):
    other = tmp_path / "Other"
    other.mkdir()
    old, big, notes, unread = other / "old.mp4", other / "big.mkv", other / "old.srt", other / "unread.mkv"
    old.write_bytes(b"o"); big.write_bytes(b"b" * 50); notes.write_bytes(b"s"); unread.write_bytes(b"u")
    _, new = _swap(monkeypatch, tmp_path, ["eng"], replaces_at=[str(old), str(big), str(notes), str(other / "gone.mkv")])
    assert new.exists() and not old.exists() and big.exists() and notes.exists()
    _swap(monkeypatch, tmp_path, ["eng"], media=None, replaces_at=[str(unread)])                 # ffprobe couldn't read the new one
    assert unread.exists()
    _swap(monkeypatch, tmp_path, ["eng"], film={"lang": "en", "countries": ["US"]}, replaces_at=[str(unread)])   # length unknown
    assert unread.exists()


def test_only_this_films_files_outside_its_folder_count(monkeypatch, tmp_path):
    from cinema.acquire import audit
    home = tmp_path / "Movies" / "F (2020)"
    rows = [{"tmdb": 5, "file": str(home / "a.mkv")}, {"tmdb": 5, "file": str(tmp_path / "Other" / "b.mkv")}, {"tmdb": 6, "file": str(tmp_path / "Other" / "c.mkv")},
            {"tmdb": None, "file": str(tmp_path / "Other" / "d.mkv")}]
    monkeypatch.setattr(jobs, "Plex", lambda *a: None)
    monkeypatch.setattr(audit, "plex_items", lambda p: rows)
    s = type("S", (), {"movies_dir": str(tmp_path / "Movies"), "plex_url": "", "plex_token": ""})()
    assert jobs._elsewhere({"tmdb": 5, "title": "F", "year": 2020}, s) == [str(tmp_path / "Other" / "b.mkv")]
    monkeypatch.setattr(audit, "plex_items", lambda p: 1 / 0)
    assert jobs._elsewhere({"tmdb": 5, "title": "F", "year": 2020}, s) == []


def test_an_upgrade_finds_the_release_it_named_with_or_without_the_file_ending():
    good = [{"title": "F.2020.1080p-A.mkv"}, {"title": "F 2020 2160p-B"}, {"title": "F 2020 720p-C"}]
    assert jobs._asked_for(good, ["F 2020 2160p-B.mkv", "F.2020.1080p-A.mkv", "F.2020.1080p-A", "gone"]) == [good[1], good[0]]
