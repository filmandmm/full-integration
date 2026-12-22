"""Private trackers from this PC: qBittorrent downloads and seeds their films here instead of TorBox.

Why (2026-12-22): TorrentLeech forbids debrid services, wants each film seeded for up to 10 days or to a 1:1 ratio, and
TorBox stops after 24 hours on the smallest plan. Off until QBIT_URL is set; then, for the trackers in HOME_TRACKERS:

  * new films     -> qBittorrent downloads them into the seeding folder, and the film's folder gets a hard link: a second
                     name for the same file, so it takes no extra space and Plex sees its usual name (jobs._start_home).
  * films TorBox stopped seeding too early -> repay(): the copy on the drive is linked under the torrent's own file name,
                     checked against the torrent, and seeded only when it is byte for byte the same release.
  * films still seeding on TorBox to nobody (no peers, nothing uploading) -> the same, and once this PC seeds the whole
                     film, release_torbox() stops it on TorBox. Seeding to nobody there held one of TorBox's download
                     slots for up to 10 days (all 10 on 2026-12-22, so nothing could download).
  * all of them   -> seed until the time or ratio is met, slowly while a film plays in Plex or downloads are paused.

Only torrents in qBittorrent's "cinema" category are touched. No film is ever moved, renamed or deleted: a month after a
film has done its share only the second name goes, and only while the film still has its own (otherwise deleting a film
from Plex would never free its space).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

from ..config import PATHS
from . import hold, release, store, watching
from .http import HTTPError, multipart, request
from .settings import load

LOG = logging.getLogger(__name__)
CATEGORY = "cinema"
FOLDER = "CinemaSeeding"                  # at the top of the film's drive, outside every Plex library folder
MARGIN = 1.05                             # seed 5% longer than asked: the tracker's clock isn't ours
EARLY = 0.10                              # TorrentLeech: 10% or more of a film, once stopped, has to be seeded to 1:1
FILL_IN = 500e6                           # a torrent's missing extras (nfo, samples) are fetched again up to this size
TICK, TEND_EVERY, REPAY_EVERY = 10, 5 * 60, 2 * 60
TIDY_AFTER = 30 * 86400                   # a film that has done its share keeps its second name this long
KICK_EVERY = 3600                         # a torrent in qBittorrent's error state is started again at most this often
AGAIN = 7 * 86400                         # a film that couldn't be seeded is looked at again after this long
PREFS = {"dht": False, "pex": False, "lsd": False,                          # private trackers forbid all three
         "queueing_enabled": False,                                         # else only a few torrents seed at once
         "max_ratio_enabled": False, "max_seeding_time_enabled": False, "max_inactive_seeding_time_enabled": False,
         "temp_path_enabled": False, "incomplete_files_ext": False, "max_active_checking_torrents": 1}
_S: dict = {"thread": None, "ready": None, "limit": None, "down_since": None, "launched": 0.0, "last": {}, "skip": {}, "kicked": {}}
_LOCK = threading.Lock()


def on(s=None) -> bool:
    return bool(getattr(s or load(), "qbit_url", ""))


def _listed(tracker: str | None, s) -> bool:
    names = [x.strip().lower() for x in getattr(s, "home_trackers", "").split(",") if x.strip()]
    return any(n in (tracker or "").lower() for n in names)


def owns(c: dict, s) -> bool:
    """A release from a tracker that must not be used through TorBox."""
    return on(s) and bool(c.get("private")) and _listed(c.get("tracker") or c.get("source"), s)


def wanted(c: dict, s) -> bool:
    """Download this release here? One that TorBox already holds needs no tracker at all, so it still comes from there."""
    return owns(c, s) and not c.get("cached") and bool(c.get("torrent_url"))


# ------------------------------------------------------------------------------------------------ .torrent files
def _bdecode(b: bytes, i: int, span: dict, depth: int = 0):
    ch = b[i:i + 1]
    if ch == b"i":
        e = b.index(b"e", i)
        return int(b[i + 1:e]), e + 1
    if ch in (b"l", b"d"):
        i, items = i + 1, []
        while b[i:i + 1] != b"e":
            start = i
            v, i = _bdecode(b, i, span, depth + 1)
            items.append(v)
            if ch == b"d" and depth == 0 and len(items) % 2 == 0 and items[-2] == b"info":
                span["info"] = (start, i)
        return (items if ch == b"l" else dict(zip(items[::2], items[1::2]))), i + 1
    c = b.index(b":", i)
    n = int(b[i:c])
    if n < 0 or c + 1 + n > len(b):
        raise ValueError("cut off")
    return b[c + 1:c + 1 + n], c + 1 + n


def parse_torrent(blob: bytes) -> dict:
    """{hash, name, piece, files: [{name, size}]} of a .torrent file; ValueError when it isn't one."""
    span: dict = {}
    try:
        top, _ = _bdecode(blob, 0, span)
        info = top[b"info"]
        text = lambda d, k: (d.get(k + b".utf-8") or d.get(k) or b"").decode("utf-8", "replace") if isinstance(d.get(k), bytes) else d.get(k)
        name = text(info, b"name")
        if b"files" in info:
            files = [{"name": "/".join([name, *(p.decode("utf-8", "replace") for p in f.get(b"path.utf-8") or f[b"path"])]),
                      "size": f[b"length"]} for f in info[b"files"]]
        else:
            files = [{"name": name, "size": info[b"length"]}]
        a, z = span["info"]
        return {"hash": hashlib.sha1(blob[a:z]).hexdigest(), "name": name, "piece": info[b"piece length"], "files": files}
    except (KeyError, IndexError, TypeError, ValueError, RecursionError, AttributeError) as e:
        raise ValueError(f"not a usable .torrent file ({type(e).__name__})") from None


# ------------------------------------------------------------------------------------------------ qBittorrent
class Qbit:
    """qBittorrent's Web API on this PC, with its "skip the password on localhost" setting on. Speaks 4.6 and 5.x."""

    def __init__(self, url: str):
        self.url = url.rstrip("/") + "/api/v2/"

    def _get(self, path: str, **params):
        return request("GET", self.url + path, params=params or None, timeout=30, retries=0)

    def _post(self, path: str, **fields):
        return request("POST", self.url + path, data=urllib.parse.urlencode(fields).encode(), timeout=60, retries=0,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})

    def version(self) -> str:
        return str(self._get("app/version") or "")

    def set_prefs(self, prefs: dict) -> None:
        import json
        self._post("app/setPreferences", json=json.dumps(prefs))

    def upload_limit(self, bytes_s: int) -> None:
        self._post("transfer/setUploadLimit", limit=int(bytes_s))

    def mine(self) -> list[dict]:
        return self._get("torrents/info", category=CATEGORY) or []

    def one(self, h: str) -> dict | None:
        r = self._get("torrents/info", hashes=h)
        return r[0] if isinstance(r, list) and r else None

    def files(self, h: str) -> list[dict]:
        return self._get("torrents/files", hash=h) or []

    def pieces(self, h: str) -> list[int]:
        """One number per piece of the torrent: 2 = here and matching."""
        return self._get("torrents/pieceStates", hash=h) or []

    def add(self, blob: bytes, folder: Path) -> None:
        """Added stopped. It only counts once qBittorrent lists it (the answer differs between versions)."""
        body, ct = multipart({"savepath": str(folder), "category": CATEGORY, "autoTMM": "false", "contentLayout": "Original",
                              "paused": "true", "stopped": "true"}, {"torrents": ("film.torrent", blob)})
        h = parse_torrent(blob)["hash"]
        try:
            request("POST", self.url + "torrents/add", data=body, headers={"Content-Type": ct}, timeout=60, retries=0)
        except HTTPError as e:
            if e.code != 409:             # 409: it already has this torrent
                raise
        for _ in range(40):
            if self.one(h):
                return
            time.sleep(0.5)
        raise RuntimeError("qBittorrent didn't take the torrent")

    def _new_or_old(self, new: str, old: str, h: str) -> None:
        try:
            self._post("torrents/" + new, hashes=h)
        except HTTPError as e:
            if e.code != 404:
                raise
            self._post("torrents/" + old, hashes=h)          # before qBittorrent 5

    def start(self, h: str) -> None:
        self._new_or_old("start", "resume", h)

    def stop(self, h: str) -> None:
        self._new_or_old("stop", "pause", h)

    def recheck(self, h: str) -> None:
        self._post("torrents/recheck", hashes=h)

    def delete(self, h: str, files: bool = False) -> None:
        self._post("torrents/delete", hashes=h, deleteFiles="true" if files else "false")


def stopped(t: dict) -> bool:
    return str(t.get("state")).startswith(("paused", "stopped"))


def checking(t: dict) -> bool:
    return str(t.get("state")).startswith("checking") or t.get("state") == "moving"


def broken_state(t: dict) -> bool:
    """qBittorrent stopped it by itself: a disk error, or its files are gone. It seeds nothing until that's fixed."""
    return t.get("state") in ("error", "missingFiles")


def complete(t: dict) -> bool:
    return not checking(t) and t.get("amount_left") == 0 and float(t.get("progress") or 0) >= 1


def _launch(s) -> None:
    exe = Path(getattr(s, "qbit_exe", "") or "")
    if not str(exe) or not exe.is_file() or time.time() - _S["launched"] < 600:
        return
    _S["launched"] = time.time()
    try:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([str(exe), "--no-splash"], creationflags=flags, close_fds=True)
        LOG.info("started qBittorrent")
    except OSError as e:
        LOG.warning("couldn't start qBittorrent: %s", e)


def client(s=None) -> Qbit:
    """qBittorrent, set up for private trackers. Not answering: it's started, and the caller tries again later."""
    s = s or load()
    q = Qbit(s.qbit_url)
    try:
        v = q.version()
    except HTTPError:
        _S["down_since"] = _S["down_since"] or time.time()
        _S["ready"] = _S["limit"] = None
        _launch(s)
        raise
    _S["down_since"] = None
    if _S["ready"] != (s.qbit_url, v):
        q.set_prefs(PREFS)
        _S["ready"] = (s.qbit_url, v)
    return q


def problem() -> str:
    if not on():
        return ""
    if _S["down_since"] and time.time() - _S["down_since"] > 1800:
        return "qBittorrent isn't answering, so films from private trackers aren't being seeded"
    return ""


# ------------------------------------------------------------------------------------------------ files
def seed_folder(near: Path, s) -> Path:
    """The seeding folder on the same drive as ``near`` (a hard link can't reach another drive)."""
    if getattr(s, "home_seed_dir", ""):
        return Path(s.home_seed_dir)
    return Path(near.anchor) / FOLDER if near.drive else Path(near).parent / FOLDER


def link(src: Path, dst: Path) -> None:
    """Give the file a second name. Where the drive can't do that, copy it."""
    if dst.exists():
        if os.path.samefile(src, dst) or dst.stat().st_size == src.stat().st_size:
            return
        raise RuntimeError(f"{dst.name} is already there with another size")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError as e:
        LOG.warning("couldn't give %s a second name in %s (%s), so it was copied and now takes its space twice. Put "
                    "HOME_SEED_DIR on the same drive as the films", src.name, dst.parent, e)
        part = dst.with_name(dst.name + ".part")
        shutil.copyfile(src, part)
        os.replace(part, dst)


def _inside(folder: Path, name: str) -> Path:
    """A path from a torrent, refused when it points outside the folder."""
    p = folder / name
    if not p.resolve().is_relative_to(folder.resolve()):
        raise ValueError("the torrent has an unsafe file name")
    return p


def paths(q: Qbit, h: str) -> list[Path]:
    """Where qBittorrent keeps each of the torrent's files, in the torrent's order."""
    base = Path(q.one(h)["save_path"])
    return [_inside(base, f["name"]) for f in sorted(q.files(h), key=lambda f: f.get("index", 0))]


# ------------------------------------------------------------------------------------------------ films seeded too little
def _db() -> Path:
    return store.db_for(PATHS.state / "home.json")


def _notes() -> dict:
    return store.get_kv(_db(), "meta", "home_repay") or {}


def _note(h: str, why: str, name: str) -> None:
    with _LOCK:
        store.set_kv(_db(), "meta", "home_repay", {**_notes(), h: {"t": time.time(), "why": why, "name": name}})


def owed(s, tb, have: set[str] = frozenset()) -> list[dict]:
    """Private films that still owe their tracker and could seed from here: ones TorBox finished and stopped seeding
    before the ratio was met, and ones still seeding there to nobody from a tracker in HOME_TRACKERS. Those still on
    TorBox come first (each holds one of its download slots), then smallest first (checked soonest).
    [{hash, name, size, tracker, files, torbox_id, seeding}]. Ones TorBox had ready never touched the tracker, so owe
    nothing. One somebody is downloading from on TorBox stays there: that's ratio earned."""
    from . import jobs
    try:
        rows = {str(r["hash"]).lower(): r for r in store.torrents(jobs._db()) if r.get("hash") and r.get("private")}
    except Exception:
        rows = {}
    out = []
    for t in tb.mylist():
        h = str(t.get("hash") or "").lower()
        if not h or h in have or not t.get("private") or not t.get("download_finished") or not t.get("files"):
            continue
        r, seeding = rows.get(h) or {}, bool(t.get("active"))
        if str(t.get("download_state") or "").startswith("cached") or float(t.get("ratio") or 0) >= s.private_min_ratio:
            continue
        if r and not _listed(r.get("tracker"), s):
            continue
        if seeding and (not r or t.get("peers") or t.get("upload_speed")):
            continue                  # not one of ours, or somebody is downloading from it on TorBox
        out.append({"hash": h, "name": str(t.get("name") or r.get("name") or ""), "size": t.get("size") or 0,
                    "tracker": r.get("tracker"), "files": t["files"], "torbox_id": t.get("id"), "seeding": seeding})
    return sorted(out, key=lambda x: (not x["seeding"], x["size"]))


def release_torbox(q: Qbit, tb) -> list[str]:
    """Stop seeding on TorBox each private film this PC now seeds in full, which frees one of TorBox's download slots.
    Only once qBittorrent holds the whole film and is seeding it (or has done its share), and only stop_seeding:
    nothing is deleted from TorBox. Its record is marked as seeding from this PC, so TorBox's side no longer holds it.
    A stop that fails is simply tried again on the next pass."""
    from . import jobs
    s = load()
    here = {str(t.get("hash")).lower(): t for t in q.mine()
            if complete(t) and not broken_state(t) and (not stopped(t) or met(t, s))}
    out = []
    for t in tb.mylist():
        hs = {str(x).lower() for x in [t.get("hash"), *(t.get("alternative_hashes") or [])] if x}
        if not t.get("active") or not t.get("private") or not t.get("download_finished") or not hs & set(here):
            continue
        try:
            tb.control(t["id"], "stop_seeding")
        except Exception as e:
            LOG.warning("seeding from this PC: couldn't stop %s on TorBox: %s", t.get("name"), e)
            continue
        jobs.seeding_moved_home(hs, t.get("id"))
        out.append(str(t.get("name")))
        LOG.info("seeding from this PC: %s now seeds here; stopped it on TorBox, which frees a download slot", t.get("name"))
    return out


def on_drive(s) -> dict[int, Path]:
    """Every film file in the Plex movie folders on this PC, by its exact size."""
    from .plex import Plex
    roots = {s.movies_dir}
    try:
        roots |= {p for x in Plex(s.plex_url, s.plex_token).sections() if x["type"] == "movie" for p in x["paths"]}
    except Exception as e:
        LOG.info("couldn't ask Plex for its folders: %s", e)
    out: dict[int, Path] = {}
    for root in roots:
        for folder, _, names in os.walk(root):
            for n in names:
                if n.lower().endswith(release.VIDEO_EXT) and ".upgrade" not in n:
                    try:
                        out.setdefault(os.path.getsize(os.path.join(folder, n)), Path(folder) / n)
                    except OSError:
                        pass
    return out


def _film_file(files: list[dict]) -> int | None:
    """Index of the film itself among a torrent's files."""
    vids = [i for i, f in enumerate(files) if str(f["name"]).lower().endswith(release.VIDEO_EXT)]
    return max(vids, key=lambda i: files[i].get("size") or 0) if vids else None


def find_torrent(s, o: dict) -> bytes | None:
    """The same torrent (same hash) from its tracker, through Prowlarr."""
    head = {"X-Api-Key": s.prowlarr_key}
    ids = [r["id"] for r in request("GET", f"{s.prowlarr_url}/api/v1/indexer", headers=head, timeout=30) or []
           if _listed(r.get("name"), s)]
    if not ids:
        return None
    full = re.sub(r"[._]+", " ", re.sub(r"\.(mkv|mp4)$", "", o["name"])).strip()
    short = re.match(r".+?[ (]+(?:19|20)\d\d\b", full)
    seen, tried = set(), 0
    for q in dict.fromkeys((full, short.group(0).replace("(", "") if short else full)):
        rows = request("GET", f"{s.prowlarr_url}/api/v1/search", headers=head, timeout=90,
                       params={"query": q, "type": "search", "limit": 100, "indexerIds": ids}) or []
        near = [r for r in rows if r.get("downloadUrl") and r["downloadUrl"] not in seen and
                (str(r.get("infoHash") or "").lower() == o["hash"] or
                 not r.get("infoHash") and abs((r.get("size") or 0) - o["size"]) <= 0.01 * o["size"])]
        for r in sorted(near, key=lambda r: abs((r.get("size") or 0) - o["size"])):
            seen.add(r["downloadUrl"])
            if tried == 4:
                return None
            tried += 1
            blob = request("GET", r["downloadUrl"], raw=True, timeout=60)
            try:
                if parse_torrent(blob)["hash"] == o["hash"]:
                    return blob
            except ValueError:
                continue
    return None


def seed_existing(q: Qbit, blob: bytes, film: Path, s, wait: float = 6 * 3600) -> str:
    """Seed a film that's already on the drive. Returns "" when it's seeding, else why not. The film is only read:
    qBittorrent starts on it only once it has proved to be the torrent's own file."""
    t = parse_torrent(blob)
    h, i = t["hash"], _film_file(t["files"])
    if i is None or film.stat().st_size != t["files"][i]["size"]:
        return "the file on the drive isn't this release"
    if sum(f["size"] for k, f in enumerate(t["files"]) if k != i) > FILL_IN:
        return "too much of the torrent is missing"
    if q.one(h):
        return "it's already in qBittorrent"
    q.add(blob, seed_folder(film, s))
    mine = paths(q, h)[i]
    made = not mine.exists()
    if made:
        mine.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(film, mine)
        except OSError as e:
            q.delete(h)
            return f"this drive can't give the file a second name ({e})"
    ok = _check(q, h, wait)
    if ok and _same(q.pieces(h), t, i):
        q.start(h)
        return ""
    q.delete(h)
    if made and os.path.samefile(film, mine):
        _unlink(mine)                    # only the second name made above
    return "the file on the drive isn't the same as the torrent's" if ok else "checking the file took too long"


def _unlink(second: Path) -> None:
    """Remove a film's second name, and its folder when that leaves it empty."""
    for _ in range(10):
        try:
            second.unlink()
            break
        except PermissionError:          # qBittorrent is still letting go of it
            time.sleep(1)
    if second.parent.name != FOLDER:
        try:
            second.parent.rmdir()
        except OSError:
            pass


def _same(states: list[int], t: dict, i: int) -> bool:
    """Every piece that lies wholly inside the film matched the torrent. One wrong piece is enough for a no, because
    qBittorrent would "repair" it, in the file Plex plays. (A piece at either end can hold bits of a missing extra.)"""
    start = sum(f["size"] for f in t["files"][:i])
    end, n = start + t["files"][i]["size"], t["piece"]
    total = sum(f["size"] for f in t["files"])
    first = -(-start // n)
    last = len(states) if end == total else end // n
    return last > first and all(x == 2 for x in states[first:last])


def _check(q: Qbit, h: str, wait: float) -> bool:
    """Have qBittorrent compare the files with the torrent. Reading a whole film is heavy, so it stops while one plays."""
    end, going, idle = time.time() + wait, False, 0
    while time.time() < end:
        t = q.one(h) or {}
        if watching.holding():
            if checking(t):
                q.stop(h)
                going = False
            time.sleep(5)
            continue
        if not going:
            q.recheck(h)
            going, idle = True, 0
            time.sleep(1)
            continue
        idle = 0 if checking(t) else idle + 1
        if idle >= 3:                    # it needs a moment before it says "checking"
            q.stop(h)
            return True
        time.sleep(1)
    return False


def repay(s=None, tb=None, q: Qbit | None = None) -> str:
    """Take the next film that still owes seeding and seed it from the drive. One per call. Returns what it did."""
    from .torbox import TorBox
    s = s or load()
    if watching.holding() or hold.on() or not s.prowlarr_url:
        return ""
    q = q or client(s)
    tb = tb or TorBox(s.torbox_key)
    try:
        release_torbox(q, tb)
    except Exception as e:                       # the next pass tries again; never stops the seeding below
        LOG.warning("seeding from this PC: couldn't free TorBox's slots: %s", e)
    notes, now = _notes(), time.time()
    mine = {str(t.get("hash")).lower() for t in q.mine()}
    later = ({h for h, n in notes.items() if now - n["t"] < AGAIN or not n["why"]}
             | {h for h, t in _S["skip"].items() if now - t < 3600})
    every = owed(s, tb, mine)
    todo = [o for o in every if o["hash"] not in later]
    _S["last"]["owed"] = len(todo)
    try:
        return _repay_next(q, s, todo, now) if todo else ""
    finally:      # still owed, and the last try to seed it from here failed: the tracker counts these against you
        notes = _notes()
        _S["last"]["unpaid"] = [{"name": o["name"], "why": notes[o["hash"]]["why"]} for o in every
                                if (notes.get(o["hash"]) or {}).get("why")]


def _repay_next(q: Qbit, s, todo: list[dict], now: float) -> str:
    here = on_drive(s)
    for o in todo:
        i = _film_file(o["files"])
        film = here.get(o["files"][i].get("size")) if i is not None else None
        if film is None:
            _note(o["hash"], "the film isn't on this PC any more", o["name"])
            continue
        try:
            blob = find_torrent(s, o)
            why = seed_existing(q, blob, film, s) if blob else "the tracker doesn't list this release any more"
        except Exception:
            _S["skip"][o["hash"]] = now              # the next film goes first; this one again in an hour
            raise
        _note(o["hash"], why, o["name"])
        LOG.info("seeding from this PC: %s: %s", o["name"], why or "started")
        return f"{o['name']}: {why or 'seeding'}"
    return ""


# ------------------------------------------------------------------------------------------------ looking after them
def met(t: dict, s) -> bool:
    return (float(t.get("ratio") or 0) >= s.private_min_ratio * MARGIN or
            float(t.get("seeding_time") or 0) >= s.private_seed_hours * 3600 * MARGIN)


def tend(q: Qbit, s) -> None:
    """Keep every finished film seeding until it has done its share, then stop it. No finished film is removed."""
    from . import jobs
    ts, done = q.mine(), 0
    dropped = {j.get("home_hash") for j in list(jobs._JOBS.values()) if j.get("status") == "cancelled"} - \
              {j.get("home_hash") for j in list(jobs._JOBS.values()) if j.get("status") != "cancelled"} - {None}
    ours = {j.get("home_hash") for j in list(jobs._JOBS.values())}
    checked = {h for h, n in _notes().items() if not n["why"]}
    broken = []
    for t in ts:
        h = str(t.get("hash")).lower()
        if broken_state(t) and not met(t, s):
            broken.append(str(t.get("name")))
            if t.get("state") == "error" and time.time() - _S["kicked"].get(h, 0) > KICK_EVERY:
                _S["kicked"][h] = time.time()        # a passing disk error: starting it again clears it
                q.start(h)
            continue
        if not complete(t):
            if h in dropped and stopped(t) and float(t.get("progress") or 0) < EARLY:
                q.delete(h, files=True)          # a film you stopped before it got going: only its own partial file
            continue
        if met(t, s):
            done += 1
            if not stopped(t):
                q.stop(h)
                LOG.info("%s has done its seeding (%.0f h, ratio %.2f)", t.get("name"), float(t.get("seeding_time") or 0) / 3600,
                         float(t.get("ratio") or 0))
            elif time.time() - float(t.get("completion_on") or time.time()) > TIDY_AFTER:
                _tidy(q, h)
        elif stopped(t) and (h in checked or h in ours):
            q.start(h)
    _S["last"].update(t=time.time(), broken=broken, seeding=sum(complete(t) and not stopped(t) for t in ts), done=done,
                      uploaded=sum(t.get("uploaded") or 0 for t in ts))


def _tidy(q: Qbit, h: str) -> None:
    """Let go of a film that did its share, when every video in it still has its own name in the Plex folder."""
    vids = [p for p in paths(q, h) if p.name.lower().endswith(release.VIDEO_EXT)]
    if vids and all(p.exists() and p.stat().st_nlink > 1 for p in vids):
        q.delete(h)
        for p in vids:
            _unlink(p)


def _limit(q: Qbit, s) -> None:
    """Upload gently, and barely at all while a film plays or everything is paused (seeding time still counts)."""
    want = int(1000 * (30 if watching.holding() or hold.on() else s.home_upload_kbps))
    if want != _S["limit"]:
        q.upload_limit(want)
        _S["limit"] = want


def status() -> dict | None:
    if not on():
        return None
    return {"up": _S["down_since"] is None, **{k: _S["last"].get(k, 0) for k in ("seeding", "done", "owed", "uploaded")},
            "broken": list(_S["last"].get("broken") or []), "unpaid": list(_S["last"].get("unpaid") or [])}


def _loop() -> None:
    tended, said = 0.0, ""
    while True:
        try:
            s = load()
            if on(s):
                q = client(s)
                _limit(q, s)
                if time.time() - tended > TEND_EVERY:
                    tended = time.time()
                    tend(q, s)
            said = ""
        except Exception as e:
            if str(e) != said:                   # once per problem, not every few seconds
                said = str(e)
                LOG.warning("seeding from this PC: %s", e)
        time.sleep(TICK)


def _repay_loop() -> None:
    while True:
        time.sleep(REPAY_EVERY)
        try:
            if on():
                repay()
        except Exception as e:
            LOG.warning("couldn't seed the next film: %s", e)


def start() -> None:
    if not _S["thread"]:
        _S["thread"] = threading.Thread(target=_loop, name="home-seeding", daemon=True)
        _S["thread"].start()
        threading.Thread(target=_repay_loop, name="home-repay", daemon=True).start()


def plan() -> list[dict]:
    """Read-only: what repay() would work through, and where each film is."""
    from .torbox import TorBox
    s = load()
    here = on_drive(s)
    out = []
    for o in owed(s, TorBox(s.torbox_key)):
        i = _film_file(o["files"])
        out.append({"name": o["name"], "gb": round(o["size"] / 1e9, 1), "tracker": o["tracker"],
                    "film": str(here.get(o["files"][i].get("size")) or "") if i is not None else ""})
    return out
