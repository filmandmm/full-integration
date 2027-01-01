"""Private trackers from this PC (cinema/acquire/home.py), against a made-up qBittorrent and tracker."""
import hashlib
import os
import time
from types import SimpleNamespace

import pytest

from cinema.acquire import hold, home, jobs, store, watching
from cinema.acquire.http import HTTPError
from cinema.acquire.settings import AcquireSettings
from tests.test_queue import q  # noqa: F401

PIECE = 1000
URL = "http://prowlarr.test/t/1"


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, (bytes, str)):
        x = x.encode() if isinstance(x, str) else x
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(x.items())) + b"e"


def torrent(name, files):
    """(.torrent bytes, the whole content) for {file name: bytes}; one file named like the torrent = no folder."""
    data = b"".join(files.values())
    info = {"name": name, "piece length": PIECE, "private": 1,
            "pieces": b"".join(hashlib.sha1(data[i:i + PIECE]).digest() for i in range(0, len(data), PIECE))}
    if list(files) == [name]:
        info["length"] = len(data)
    else:
        info["files"] = [{"length": len(b), "path": n.split("/")} for n, b in files.items()]
    return bencode({"announce": "http://tracker.test/secret", "info": info}), data


class Client:
    """qBittorrent: real files on disk, piece checks included."""

    def __init__(self):
        self.t, self.data, self.log, self.limit, self.tr = {}, {}, [], None, {}

    def know(self, blob, data):
        self.data[home.parse_torrent(blob)["hash"]] = data

    def one(self, h):
        t = self.t.get(h)
        if t and t["state"] == "downloading":
            self._write(h)
            t.update(progress=1.0, amount_left=0, state="stalledUP")
        elif t and t["state"] == "checkingUP":
            ok = self.pieces(h)
            t.update(state="pausedUP" if all(x == 2 for x in ok) else "pausedDL", amount_left=ok.count(0) * PIECE,
                     progress=ok.count(2) / len(ok))
        return dict(t) if t else None

    def mine(self):
        return [self.one(h) for h in list(self.t)]

    def files(self, h):
        return [{"index": i, "name": f["name"], "size": f["size"]} for i, f in enumerate(self.t[h]["files"])]

    def _disk(self, h):
        out = b""
        for f in self.t[h]["files"]:
            p = self.t[h]["folder"] / f["name"]
            out += p.read_bytes() if p.exists() else b"\0" * f["size"]
        return out

    def pieces(self, h):
        have, want = self._disk(h), self.data[h]
        return [2 if have[i:i + PIECE] == want[i:i + PIECE] else 0 for i in range(0, len(want), PIECE)]

    def _write(self, h):
        at = 0
        for f in self.t[h]["files"]:
            p = self.t[h]["folder"] / f["name"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(self.data[h][at:at + f["size"]])
            at += f["size"]

    def add(self, blob, folder):
        m = home.parse_torrent(blob)
        self.t[m["hash"]] = {"hash": m["hash"], "name": m["name"], "files": m["files"], "folder": folder, "save_path": str(folder),
                             "state": "pausedDL", "progress": 0.0, "amount_left": 1, "ratio": 0, "seeding_time": 0,
                             "completion_on": time.time()}

    def start(self, h):
        home._STOPPED_HERE.pop(h, None)               # the real client keeps this list too
        self.log.append(("start", h))
        t = self.t[h]
        t["state"] = "stalledUP" if t["progress"] >= 1 else "downloading"

    def stop(self, h):
        home._STOPPED_HERE[h] = time.time()
        self.log.append(("stop", h))
        self.t[h]["state"] = "pausedUP" if self.t[h]["progress"] >= 1 else "pausedDL"

    def pause_in_qbittorrent(self, h):
        """You, pressing pause in qBittorrent's own window: the app isn't told."""
        self.t[h]["state"] = "stoppedUP" if self.t[h]["progress"] >= 1 else "stoppedDL"

    def no_share_limit(self, h):
        self.log.append(("no_share_limit", h))

    def force_start(self, h):
        self.log.append(("force_start", h))
        self.t[h]["state"] = "forcedUP"

    def torrent_upload_limit(self, hashes, n):
        self.limit, self.limited = n, list(hashes)

    def trackers(self, h):
        return self.tr.get(h, [{"url": "** [DHT] **", "status": 0}, {"url": "https://tracker.example-host/a/user", "status": 2, "msg": ""}])

    def recheck(self, h):
        self.t[h]["state"] = "checkingUP"

    def delete(self, h, files=False):
        self.log.append(("delete", h, files))
        self.t.pop(h)


@pytest.fixture
def pc(monkeypatch, tmp_path):
    """A Plex folder, settings with home seeding on, and a client that answers."""
    monkeypatch.setattr(home.time, "sleep", lambda s: None)
    monkeypatch.setattr(watching, "holding", lambda now=None: "")
    s = AcquireSettings()
    s.qbit_url, s.home_trackers, s.movies_dir, s.prowlarr_url = "http://127.0.0.1:1", "torrentleech", str(tmp_path / "Katt1/Movies"), "http://p"
    s.home_seed_dir, s.home_upload_kbps = str(tmp_path / "Katt1/CinemaSeeding"), 1500      # blank means the drive letter's top
    s.private_seed_hours, s.private_min_ratio = 240, 1.0
    c = Client()
    monkeypatch.setattr(home, "client", lambda s=None: c)
    monkeypatch.setattr(home, "load", lambda: s)
    monkeypatch.setattr(jobs, "load", lambda: s)
    (tmp_path / "Katt1/Movies").mkdir(parents=True)
    return SimpleNamespace(s=s, c=c, movies=tmp_path / "Katt1/Movies", seeds=tmp_path / "Katt1/CinemaSeeding")


def on_disk(pc, name, data):
    p = pc.movies / name / f"{name}.mkv"
    p.parent.mkdir()
    p.write_bytes(data)
    return p


def test_reads_a_torrent_file_and_refuses_anything_else():
    blob, _ = torrent("Film", {"film.mkv": b"x" * 2500, "Subs/en.srt": b"hi"})
    t = home.parse_torrent(blob)
    i = blob.index(b"4:info") + 6
    assert t["hash"] == hashlib.sha1(blob[i:-1]).hexdigest() and t["piece"] == PIECE
    assert t["files"] == [{"name": "Film/film.mkv", "size": 2500}, {"name": "Film/Subs/en.srt", "size": 2}]
    for bad in (b"<html>log in</html>", b"", blob[:80], b"d4:infoi1ee", b"l" * 5000):
        with pytest.raises(ValueError):
            home.parse_torrent(bad)
    assert home._inside(home.Path("/a"), "b/c.mkv")
    with pytest.raises(ValueError):
        home._inside(home.Path("/a"), "../c.mkv")


def test_only_the_named_private_trackers_and_only_when_switched_on(pc):
    tl = {"private": True, "tracker": "TorrentLeech", "torrent_url": URL}
    assert home.owns(tl, pc.s) and home.wanted(tl, pc.s)
    assert home.owns({**tl, "cached": True}, pc.s) and not home.wanted({**tl, "cached": True}, pc.s)
    assert not home.owns({**tl, "tracker": "seedpool"}, pc.s) and not home.owns({**tl, "private": False}, pc.s)
    pc.s.qbit_url = ""
    assert not home.owns(tl, pc.s) and home.status() is None


def test_a_film_on_the_drive_is_seeded_without_a_second_copy(pc):
    film = os.urandom(5300)
    blob, data = torrent("Film.1995-GRP", {"film.1995.mkv": film, "info.nfo": b"n" * 40})
    pc.c.know(blob, data)
    have = on_disk(pc, "Film (1995)", film)
    assert home.seed_existing(pc.c, blob, have, pc.s) == ""
    second = pc.seeds / "Film.1995-GRP/film.1995.mkv"
    assert os.path.samefile(second, have) and have.read_bytes() == film
    assert pc.c.log[-1][0] == "start"
    assert home.seed_existing(pc.c, blob, have, pc.s) == "it's already in qBittorrent"


@pytest.mark.parametrize("byte", [0, 2500, 5299])
def test_a_film_that_differs_by_one_byte_is_never_started_or_changed(pc, byte):
    film = os.urandom(5300)
    blob, data = torrent("film.mkv", {"film.mkv": film})
    pc.c.know(blob, data)
    other = bytearray(film); other[byte] ^= 1
    have = on_disk(pc, "Film (1995)", bytes(other))
    assert "isn't the same" in home.seed_existing(pc.c, blob, have, pc.s)
    assert not [x for x in pc.c.log if x[0] == "start"] and pc.c.t == {}
    assert have.read_bytes() == bytes(other) and not (pc.seeds / "film.mkv").exists()


def test_repay_takes_the_smallest_owed_film_and_skips_what_owes_nothing(pc, monkeypatch):
    small, big = os.urandom(2000), os.urandom(3000)
    ts = {n: torrent(n + ".mkv", {n + ".mkv": b}) for n, b in (("Small 1990", small), ("Big 1991", big))}
    for blob, data in ts.values():
        pc.c.know(blob, data)
    on_disk(pc, "Small (1990)", small); on_disk(pc, "Big (1991)", big)

    def row(n, size, **kw):
        return {"hash": home.parse_torrent(ts[n][0])["hash"] if n in ts else n, "name": n, "size": size, "private": True, "ratio": 0.1,
                "download_finished": True, "active": False, "files": [{"name": n + ".mkv", "size": size}], **kw}
    rows = [row("Big 1991", 3000), row("Small 1990", 2000), row("gone", 10), row("paid", 5, ratio=1.2), row("public", 5, private=False),
            row("ready", 5, download_state="cached"), row("running", 5, active=True)]
    tb = SimpleNamespace(mylist=lambda: rows)
    monkeypatch.setattr("cinema.acquire.plex.Plex.sections", lambda self: [])
    boom = [True]

    def find(s, o):
        if boom[0]:
            raise HTTPError(503, "prowlarr is away")
        return ts[o["name"]][0]
    monkeypatch.setattr(home, "find_torrent", find)
    with pytest.raises(HTTPError):
        home.repay(pc.s, tb, pc.c)
    boom[0] = False
    assert home.repay(pc.s, tb, pc.c) == "Big 1991: seeding"                # the one that failed waits an hour
    home._S["skip"].clear()
    assert home.repay(pc.s, tb, pc.c) == "Small 1990: seeding"
    assert home.repay(pc.s, tb, pc.c) == "" and home.status()["owed"] == 0
    assert home._notes()["gone"]["why"] == "the film isn't on this PC any more"
    hold.switch(True)
    home.store.set_kv(home._db(), "meta", "home_repay", {})
    pc.c.t.clear()
    assert home.repay(pc.s, tb, pc.c) == ""                                 # paused: nothing new starts


def test_finds_the_same_torrent_and_nothing_else(pc, monkeypatch):
    right, _ = torrent("Film 1995 1080p-GRP.mkv", {"Film 1995 1080p-GRP.mkv": b"a" * 3000})
    wrong, _ = torrent("Film 1995 1080p-GRP.mkv", {"Film 1995 1080p-GRP.mkv": b"b" * 3000})
    blobs = {"u1": wrong, "u2": right}

    def req(m, url, params=None, raw=False, **kw):
        if url.endswith("/indexer"):
            return [{"id": 3, "name": "TorrentLeech"}, {"id": 4, "name": "Other"}]
        if raw:
            return blobs[url]
        assert params["indexerIds"] == [3]
        return [{"downloadUrl": u, "size": 3000} for u in blobs]
    monkeypatch.setattr(home, "request", req)
    o = {"name": "Film.1995.1080p-GRP.mkv", "size": 3000, "hash": home.parse_torrent(right)["hash"]}
    assert home.find_torrent(pc.s, o) == right
    assert home.find_torrent(pc.s, {**o, "hash": "0" * 40}) is None


def test_seeds_until_its_share_is_done_then_lets_go_but_keeps_the_film(pc):
    film = os.urandom(2000)
    blob, data = torrent("film.mkv", {"film.mkv": film})
    pc.c.know(blob, data)
    have = on_disk(pc, "Film (1995)", film)
    home.seed_existing(pc.c, blob, have, pc.s)
    h = home.parse_torrent(blob)["hash"]
    home._note(h, "", "Film")
    pc.c.stop(h)
    home.tend(pc.c, pc.s)
    assert not home.stopped(pc.c.one(h)) and home.status()["seeding"] == 0   # counted at the next look
    home.tend(pc.c, pc.s)
    assert home.status()["seeding"] == 1
    pc.c.t[h]["seeding_time"] = 241 * 3600
    home.tend(pc.c, pc.s)
    assert not home.stopped(pc.c.one(h))                                    # 5% longer than asked
    pc.c.t[h]["seeding_time"] = 253 * 3600
    home.tend(pc.c, pc.s); home.tend(pc.c, pc.s)
    assert home.stopped(pc.c.one(h))
    pc.c.t[h]["completion_on"] -= 31 * 86400
    have.rename(have.with_name("kept.tmp")); (pc.movies / "Film (1995)/kept.tmp").rename(have)
    home.tend(pc.c, pc.s)
    assert pc.c.t == {} and have.read_bytes() == film and not (pc.seeds / "film.mkv").exists()


def test_the_only_copy_left_is_never_removed(pc):
    film = os.urandom(2000)
    blob, data = torrent("film.mkv", {"film.mkv": film})
    pc.c.know(blob, data)
    have = on_disk(pc, "Film (1995)", film)
    home.seed_existing(pc.c, blob, have, pc.s)
    h = home.parse_torrent(blob)["hash"]
    have.unlink()
    pc.c.stop(h)
    pc.c.t[h].update(ratio=2, completion_on=1)
    home.tend(pc.c, pc.s)
    assert (pc.seeds / "film.mkv").read_bytes() == film and h in pc.c.t


def test_uploads_slow_down_while_a_film_plays(pc, monkeypatch):
    home._limit(pc.c, pc.s)
    assert pc.c.limit is None                                               # nothing of ours seeds: nothing is set
    home._S["running"] = {"a" * 40, "b" * 40}
    home._limit(pc.c, pc.s)
    assert pc.c.limit == 750_000 and sorted(pc.c.limited) == ["a" * 40, "b" * 40]   # the cap, shared out per torrent
    monkeypatch.setattr(watching, "holding", lambda now=None: "Shield")
    home._limit(pc.c, pc.s)
    assert pc.c.limit == 15_000


# ------------------------------------------------------------------------------------------------ new downloads
class TB:
    """TorBox: records what it's asked."""

    def __init__(self, found=(None, False)):
        self.calls, self.found = [], found

    def find(self, h):
        return self.found

    def delete_queued(self, i):
        self.calls.append(("delete_queued", i))

    def add(self, **kw):
        self.calls.append(("add", kw))
        return {"torrent_id": 7, "hash": "c" * 40}


def cand(title, **kw):
    return {"title": title, "size": 2000, "seeders": 3, "private": True, "tracker": "TorrentLeech", "torrent_url": URL, "why": [], **kw}


@pytest.fixture
def film(pc, q, monkeypatch):  # noqa: F811
    name = "Film.1995.1080p.BluRay.REMUX.AVC-GRP"
    blob, data = torrent(name, {name + ".mkv": os.urandom(2000), "en.srt": b"1"})
    pc.c.know(blob, data)
    pc.blob, pc.name, pc.data = blob, name, data
    monkeypatch.setattr(jobs, "request", lambda *a, **k: blob)
    monkeypatch.setattr(jobs, "_LANES", [])
    monkeypatch.setattr(jobs, "_inspect", lambda *a: None)
    monkeypatch.setattr(jobs, "_easiest_first", lambda *a: None)
    monkeypatch.setattr(jobs, "_finish", lambda j, *a: jobs._upd(j, status="done"))
    monkeypatch.setattr(jobs.pc, "start", lambda: None)
    monkeypatch.setattr(jobs, "Plex", lambda *a: None)
    return q


def test_a_new_film_goes_straight_to_the_pc_and_never_near_torbox(pc, film, monkeypatch):
    tb = TB()
    monkeypatch.setattr(jobs, "TorBox", lambda k: tb)
    pc.s.torbox_key = pc.s.plex_token = "x"
    j = film("a", title="Film", year=1995, candidates=[cand(pc.name)])
    jobs._pipeline(j)
    assert j["status"] == "done" and tb.calls == []
    got = pc.movies / "Film (1995)"
    video = next(got.glob("*.mkv"))
    assert video.read_bytes() == pc.data[:2000] and video.stat().st_nlink == 2
    assert not home.stopped(pc.c.one(j["home_hash"])) and jobs._LANES == []
    row = store.torrents(jobs._db(), "a")[0]
    assert row["torbox_id"] == "home" and row["private"] and row["finished_at"]
    assert jobs.release_seeds(SimpleNamespace(mylist=lambda: []), now=time.time() + 1e8) == []


def test_a_login_page_instead_of_a_torrent_moves_on_to_the_next_release(pc, film, monkeypatch):
    monkeypatch.setattr(jobs, "request", lambda *a, **k: b"<html>")
    j = film("a", candidates=[cand("one"), cand("two")])
    jobs._start_home(j, pc.s, j["candidates"][0])
    assert j["status"] == "adding" and jobs._next_home(j, pc.s)["title"] == "two"

    def away(*a, **k):
        raise HTTPError(503, "away")
    monkeypatch.setattr(jobs, "request", away)
    with pytest.raises(HTTPError):
        jobs._start_home(j, pc.s, j["candidates"][1])
    assert j["stalled_titles"] == ["one"]


def test_stopping_a_film_early_drops_its_partial_file_but_a_half_done_one_stays(pc, film, monkeypatch):
    monkeypatch.setattr(jobs, "_claim_room", lambda *a: None)
    for p, gone in ((0.05, True), (0.5, False)):
        pc.c.log.clear()
        j = film("a", title="Film", year=1995, candidates=[cand(pc.name)])
        jobs._start_home(j, pc.s, j["candidates"][0])
        pc.c.t[j["home_hash"]]["progress"] = p
        jobs._STOP.add("a")
        with pytest.raises(InterruptedError):
            jobs._copy_home(j, pc.s)
        assert (("delete", j["home_hash"], True) in pc.c.log) is gone
        jobs._STOP.clear()


def test_a_film_waiting_in_torboxs_queue_is_taken_out_but_a_started_one_stays(pc, film):
    c = cand(pc.name, hash="a" * 40)

    def waiting(i):
        return film(i, status="torbox", torbox_queued=5, torbox_hash="a" * 40, chosen=jobs._chosen(c), candidates=[c])
    tb = TB(({"id": 9}, True))
    j = waiting("a")
    assert jobs._ready_now(j, set(), pc.s)
    jobs._bring_home(j, pc.s, tb)
    assert tb.calls == [("delete_queued", 9)] and j["status"] == "adding" and jobs._next_home(j, pc.s)
    tb = TB(({"id": 9}, False))
    j = waiting("b")
    jobs._bring_home(j, pc.s, tb)
    assert tb.calls == [] and j["status"] == "torbox"
    pc.s.qbit_url = ""
    j = waiting("c")
    jobs._bring_home(j, pc.s, TB(({"id": 9}, True)))
    assert j["status"] == "torbox"


def test_a_copy_torbox_already_holds_is_taken_without_the_tracker(pc, monkeypatch):
    monkeypatch.setattr(jobs, "request", lambda *a, **k: pytest.fail("asked the tracker"))
    tb = TB()
    jobs._add_to_torbox(tb, cand("Film", cached=True, hash="a" * 40))
    kw = tb.calls[0][1]
    assert "a" * 40 in kw["magnet"] and not kw.get("torrent") and kw["seed"] == 3


def test_a_private_film_qbittorrent_gave_up_on_is_reported_and_started_again(pc, monkeypatch):
    film, other = os.urandom(2000), os.urandom(2500)
    seeded = []
    for name, data in (("Film 1995", film), ("Other 1996", other)):
        blob, d = torrent(name + ".mkv", {name + ".mkv": data})
        pc.c.know(blob, d)
        home.seed_existing(pc.c, blob, on_disk(pc, name.replace(" 19", " (19") + ")", data), pc.s)
        seeded.append(home.parse_torrent(blob)["hash"])
    a, b = seeded
    monkeypatch.setitem(home._S, "kicked", {})
    pc.c.t[a]["state"], pc.c.t[b]["state"] = "error", "missingFiles"
    pc.c.log.clear()
    home.tend(pc.c, pc.s)
    assert sorted(home.status()["broken"]) == ["Film 1995.mkv", "Other 1996.mkv"]
    assert pc.c.log == [("start", a)]                                      # missing files: starting it wouldn't help
    pc.c.t[a]["state"] = "error"                                           # the disk error comes back
    pc.c.log.clear()
    home.tend(pc.c, pc.s)
    assert ("start", a) not in pc.c.log                                    # at most once an hour
    pc.c.t[b].update(state="pausedUP", ratio=2)                            # it did its share after all: nothing to report
    pc.c.t[a]["seeding_time"] = 300 * 3600
    home.tend(pc.c, pc.s)
    assert home.status()["broken"] == []


def test_a_film_that_still_owes_seeding_but_cant_be_seeded_is_named(pc, monkeypatch):
    rows = [{"hash": "gone", "name": "Gone 1990", "size": 10, "private": True, "ratio": 0.1, "download_finished": True,
             "active": False, "files": [{"name": "Gone 1990.mkv", "size": 10}]}]
    tb = SimpleNamespace(mylist=lambda: rows)
    monkeypatch.setattr("cinema.acquire.plex.Plex.sections", lambda self: [])
    home.store.set_kv(home._db(), "meta", "home_repay", {})
    assert home.repay(pc.s, tb, pc.c) == ""
    assert home.status()["unpaid"] == [{"name": "Gone 1990", "why": "the film isn't on this PC any more"}]
    rows[0]["ratio"] = 1.5                                                  # paid up on TorBox after all
    home.repay(pc.s, tb, pc.c)
    assert home.status()["unpaid"] == []


def test_a_hard_link_that_fails_says_the_film_was_copied(tmp_path, monkeypatch, caplog):
    src = tmp_path / "seed" / "film.mkv"
    src.parent.mkdir()
    src.write_bytes(b"x" * 100)

    def no_link(a, b):
        raise OSError("not the same device")
    monkeypatch.setattr(home.os, "link", no_link)
    home.link(src, tmp_path / "Movies" / "Film" / "film.mkv")
    assert (tmp_path / "Movies" / "Film" / "film.mkv").read_bytes() == b"x" * 100
    assert "copied" in caplog.text and "HOME_SEED_DIR" in caplog.text


def test_share_limits_send_what_each_qbittorrent_version_requires(monkeypatch):
    for accepts in (5, 3, 2):                     # fields this qBittorrent needs: 5.x, 4.6+, older
        sent = []

        def post(path, **f):
            sent.append(set(f) - {"hashes"})
            if len(f) - 1 != accepts:
                raise HTTPError(400, "Missing required parameters")
        q = home.Qbit("http://127.0.0.1:8080")
        monkeypatch.setattr(q, "_post", post)
        q.no_share_limit("abc")
        assert len(sent[-1]) == accepts and {"ratioLimit", "seedingTimeLimit"} <= sent[-1]
    assert sent[0] >= {"shareLimitAction", "shareLimitsMode", "inactiveSeedingTimeLimit"}


# ------------------------------------------------------------------------------------------ films that never finished
def half_done(pc, film, p=0.5, **kw):
    """A film stopped part way: its file already has its full size, as qBittorrent leaves it."""
    j = film("a", title="Film", year=1995, candidates=[cand(pc.name)], **kw)
    jobs._start_home(j, pc.s, j["candidates"][0])
    h = j["home_hash"]
    pc.c._write(h)
    seeding = next(p for p in home.paths(pc.c, h) if p.suffix == ".mkv")
    seeding.write_bytes(pc.data[:1000] + b"\0" * 1000)
    pc.c.t[h].update(progress=p, amount_left=1000, state="stoppedDL")
    return j, h, seeding


def test_closing_the_app_never_puts_a_waiting_film_in_plex(pc, film, monkeypatch):
    from cinema.config import SHUTDOWN
    j, h, _ = half_done(pc, film)
    monkeypatch.setattr(jobs, "_claim_room", lambda *a: None)
    monkeypatch.setattr(jobs, "_enter_lane", lambda i: None)
    monkeypatch.setattr(jobs, "_my_lane", lambda j: False)
    monkeypatch.setattr(jobs, "_LANE_EV", SimpleNamespace(wait=lambda timeout=0: SHUTDOWN.set(), set=lambda: None, clear=lambda: None))
    try:
        with pytest.raises(InterruptedError):
            jobs._copy_home(j, pc.s)
    finally:
        SHUTDOWN.clear()
    assert j["status"] == "downloading" and not list(pc.movies.rglob("*.mkv"))
    assert home.stopped(pc.c.t[h]) and not store.torrents(jobs._db(), "a")[0]["finished_at"]


def reopenable(pc, film, monkeypatch, **kw):
    """...and a restart that linked it into Plex and called it done."""
    j, h, seeding = half_done(pc, film, **kw)
    in_plex = pc.movies / "Film (1995)" / "Film.mkv"
    home.link(seeding, in_plex)
    jobs._upd(j, status="done", folder=str(in_plex.parent), video=in_plex.name, progress=1.0)
    jobs._seed_update(j, finished_at=123.0)
    started = []
    monkeypatch.setattr(jobs, "start", lambda i, now=False: started.append(i))
    monkeypatch.setattr(jobs, "_ACTIVE_RUN", {})
    return j, h, in_plex, started


def test_a_film_marked_done_too_early_carries_on_and_fills_in_where_it_is(pc, film, monkeypatch):
    j, h, in_plex, started = reopenable(pc, film, monkeypatch)
    monkeypatch.setattr(jobs, "_dest", lambda j, s, f: in_plex)
    seeding = next(p for p in home.paths(pc.c, h) if p.suffix == ".mkv")
    assert jobs.reopen_unfinished(pc.c, pc.s) == ["Film"] and started == ["a"]
    assert j["status"] == "downloading" and "video" not in j       # or self-heal would call it finished again
    assert store.torrents(jobs._db(), "a")[0]["finished_at"] is None
    assert in_plex.exists() and not [x for x in pc.c.log if x[0] == "delete"]
    assert jobs.reopen_unfinished(pc.c, pc.s) == []

    def fill(p):                                                   # qBittorrent writes into the file it has
        with open(p, "r+b") as f:
            f.write(pc.data[:2000])
    monkeypatch.setattr(pc.c, "_write", lambda h: fill(seeding))
    pc.s.torbox_key = pc.s.plex_token = "x"
    monkeypatch.setattr(jobs, "TorBox", lambda k: TB())
    jobs._pipeline(j)
    assert j["status"] == "done" and in_plex.read_bytes() == pc.data[:2000] and in_plex.stat().st_nlink == 2


def test_only_films_that_really_are_unfinished_are_reopened(pc, film, monkeypatch):
    j, h, in_plex, started = reopenable(pc, film, monkeypatch)
    files = pc.c.files
    monkeypatch.setattr(pc.c, "files", lambda h: [{**f, "progress": float(f["name"].endswith(".mkv"))} for f in files(h)])
    assert jobs.reopen_unfinished(pc.c, pc.s) == []                # only the subtitle is missing
    monkeypatch.setattr(pc.c, "files", files)
    other = film("b", status="downloading")
    assert jobs.reopen_unfinished(pc.c, pc.s) == []                # another job is already fetching this film
    del jobs._JOBS[other["id"]]
    in_plex.unlink()
    in_plex.write_bytes(b"a whole copy from somewhere else")
    assert jobs.reopen_unfinished(pc.c, pc.s) == [] and started == [] and j["status"] == "done"


def test_a_reopened_film_nobody_shares_keeps_what_it_has(pc, film, monkeypatch):
    """Going to the next release would leave the unfinished file in Plex beside the new one."""
    monkeypatch.setattr(jobs, "_claim_room", lambda *a: None)
    monkeypatch.setattr(jobs, "_enter_lane", lambda i: None)
    monkeypatch.setattr(jobs, "_my_lane", lambda j: True)
    monkeypatch.setattr(jobs, "_held", lambda j=None: False)
    monkeypatch.setattr(jobs, "_step_aside", lambda j: jobs._STOP.add("a") if len(looks) > 3 else looks.append(1))
    for kept in (True, False):
        looks = []
        jobs._STOP.clear()
        j, h, _ = half_done(pc, film, p=0.05, reopened=kept)
        monkeypatch.setattr(pc.c, "one", lambda h: dict(pc.c.t[h]))   # never moves
        monkeypatch.setattr(jobs, "SLOW_FOR", -1)
        pc.s.stall_hours = -1
        if kept:
            with pytest.raises(InterruptedError):
                jobs._copy_home(j, pc.s)
            assert "home_hash" in j
        else:
            jobs._copy_home(j, pc.s)
            assert j["status"] == "adding" and "home_hash" not in j
