"""A private film still seeding on TorBox to nobody holds one of TorBox's download slots for up to 10 days. With seeding
from this PC on, the PC takes it over (only a byte-for-byte identical copy), and only then is it stopped on TorBox."""
import os

from cinema.acquire import home, jobs, store
from tests.test_home import on_disk, pc, torrent  # noqa: F401


class TorBox:
    def __init__(self, rows, fail=False):
        self.rows, self.stopped, self.fail = rows, [], fail

    def mylist(self):
        return self.rows

    def control(self, tid, op):
        if self.fail:
            raise RuntimeError("TorBox is away")
        assert op == "stop_seeding"                      # never delete
        self.stopped.append(tid)
        for r in self.rows:
            if r["id"] == tid:
                r["active"] = False


def _seed(pc, name, data, tracker="TorrentLeech", tid=7, **kw):
    """A film on the drive, its torrent, a record that it owes 240 h, and TorBox seeding it to nobody."""
    blob, _ = torrent(name + ".mkv", {name + ".mkv": data})
    pc.c.know(blob, data)
    h = home.parse_torrent(blob)["hash"]
    key = store.track_torrent(jobs._db(), job_id=f"j{tid}", torbox_id=tid, hash_=h, name=name, tracker=tracker,
                              private=True, required_seed_hours=240)
    row = {"id": tid, "hash": h, "name": name, "size": len(data), "private": True, "ratio": 0.2, "active": True,
           "download_finished": True, "peers": 0, "upload_speed": 0, "files": [{"name": name + ".mkv", "size": len(data)}], **kw}
    return blob, key, row


def _rec(key):
    return next(r for r in store.torrents(jobs._db()) if r["key"] == key)


def _setup(pc, monkeypatch, blobs):
    monkeypatch.setattr("cinema.acquire.plex.Plex.sections", lambda self: [])
    monkeypatch.setattr(home, "find_torrent", lambda s, o: blobs.get(o["hash"]))
    home.store.set_kv(home._db(), "meta", "home_repay", {})
    home._S["skip"].clear()


def test_an_idle_torbox_seed_moves_to_the_pc_and_frees_its_slot(pc, monkeypatch):
    data = os.urandom(3000)
    on_disk(pc, "Film (1990)", data)
    blob, key, row = _seed(pc, "Film 1990", data)
    tb = TorBox([row])
    _setup(pc, monkeypatch, {row["hash"]: blob})
    assert home.repay(pc.s, tb, pc.c) == "Film 1990: seeding"           # the PC seeds it first ...
    assert tb.stopped == [] and jobs.seed_protected(_rec(key))          # ... and TorBox keeps it until then
    home.repay(pc.s, tb, pc.c)
    assert tb.stopped == [7]                                             # whole film seeding here: TorBox lets go
    r = _rec(key)
    assert r["freed_why"] == "seeding from this PC" and not jobs.seed_protected(r)
    assert home.complete(pc.c.one(row["hash"])) and not home.stopped(pc.c.one(row["hash"]))   # and the PC goes on seeding
    home.repay(pc.s, tb, pc.c)
    assert tb.stopped == [7]                                             # once


def test_a_copy_that_differs_stays_seeding_on_torbox(pc, monkeypatch):
    data = os.urandom(3000)
    on_disk(pc, "Film (1990)", data[:-1] + bytes([data[-1] ^ 1]))       # one byte off
    blob, key, row = _seed(pc, "Film 1990", data)
    tb = TorBox([row])
    _setup(pc, monkeypatch, {row["hash"]: blob})
    home.repay(pc.s, tb, pc.c)
    home.repay(pc.s, tb, pc.c)
    assert tb.stopped == [] and row["active"] and jobs.seed_protected(_rec(key))
    assert row["hash"] not in pc.c.t                                     # nothing left half-made in qBittorrent


def test_seeds_with_peers_other_trackers_and_strangers_stay_on_torbox(pc, monkeypatch):
    rows, blobs = [], {}
    for i, (tracker, kw) in enumerate((("TorrentLeech", {"peers": 2}), ("TorrentLeech", {"upload_speed": 5000}),
                                       ("OtherTracker", {})), start=1):
        data = os.urandom(2000 + i)
        on_disk(pc, f"Film{i} (199{i})", data)
        blob, _, row = _seed(pc, f"Film{i} 199{i}", data, tracker=tracker, tid=i, **kw)
        rows.append(row); blobs[row["hash"]] = blob
    data = os.urandom(2500)                                              # on TorBox, but no record of ours
    on_disk(pc, "Mine (1980)", data)
    blob, _ = torrent("Mine 1980.mkv", {"Mine 1980.mkv": data})
    rows.append({"id": 9, "hash": home.parse_torrent(blob)["hash"], "name": "Mine 1980", "size": 2500, "private": True,
                 "ratio": 0, "active": True, "download_finished": True, "files": [{"name": "Mine 1980.mkv", "size": 2500}]})
    tb = TorBox(rows)
    _setup(pc, monkeypatch, blobs)
    assert home.owed(pc.s, tb) == []
    assert home.repay(pc.s, tb, pc.c) == "" and tb.stopped == [] and pc.c.t == {}


def test_a_failed_stop_on_torbox_keeps_the_record_and_is_tried_again(pc, monkeypatch):
    data = os.urandom(3000)
    on_disk(pc, "Film (1990)", data)
    blob, key, row = _seed(pc, "Film 1990", data)
    tb = TorBox([row], fail=True)
    _setup(pc, monkeypatch, {row["hash"]: blob})
    home.repay(pc.s, tb, pc.c)
    home.repay(pc.s, tb, pc.c)
    assert jobs.seed_protected(_rec(key)) and row["active"]             # TorBox still seeds it; nothing marked
    tb.fail = False
    home.repay(pc.s, tb, pc.c)
    assert tb.stopped == [7] and _rec(key)["freed_why"] == "seeding from this PC"


def test_films_holding_a_torbox_slot_go_first(pc, monkeypatch):
    small, big = os.urandom(1500), os.urandom(4000)
    on_disk(pc, "Small (1990)", small); on_disk(pc, "Big (1991)", big)
    b1, _, held = _seed(pc, "Big 1991", big, tid=1)
    b2, _, done = _seed(pc, "Small 1990", small, tid=2, active=False)    # TorBox already stopped this one
    _setup(pc, monkeypatch, {held["hash"]: b1, done["hash"]: b2})
    tb = TorBox([done, held])
    assert [o["name"] for o in home.owed(pc.s, tb)] == ["Big 1991", "Small 1990"]
    assert home.repay(pc.s, tb, pc.c) == "Big 1991: seeding"

