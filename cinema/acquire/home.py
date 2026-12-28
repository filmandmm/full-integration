"""Private trackers from this PC: qBittorrent downloads and seeds their films here instead of TorBox.

Why (2026-12-22): TorrentLeech forbids debrid services, wants each film seeded for up to 10 days or to a 1:1 ratio, and
TorBox stops after 24 hours on the smallest plan. Off until QBIT_URL is set; then, for the trackers in HOME_TRACKERS:

  * new films     -> qBittorrent downloads them into the seeding folder, and the film's folder gets a hard link: a second
                     name for the same file, so it takes no extra space and Plex sees its usual name (jobs._start_home).
  * films TorBox stopped seeding too early -> repay(): the copy on the drive is linked under the torrent's own file name,
                     checked against the torrent, and seeded only when it is byte for byte the same release.
  * all of them   -> seed until the time or ratio is met, slowly while a film plays in Plex or downloads are paused.

Only torrents in qBittorrent's "cinema" category are touched. No film is ever moved, renamed or deleted: a month after a
film has done its share only the second name goes, and only while the film still has its own (otherwise deleting a film
from Plex would never free its space).
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ..config import PATHS, SHUTDOWN, register_thread
from . import hold, release, store, watching
from .http import UA, HTTPError, multipart, request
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
# qBittorrent's own settings are left alone (other torrents may live there): a private torrent keeps DHT, PeX and LSD
# off by itself, and the share limits, the upload cap and queueing are set on the app's own torrents only.
UP_FOR = 120                              # qBittorrent counts as up while its last good answer is this recent
RECOVER_TRIES, RECOVER_WITHIN = 3, 6 * 3600   # a seed that keeps stopping is started again this often, then reported
def _fresh() -> dict:
    return {"thread": None, "repay": None, "ready": None, "limit": None, "dl_limit": None, "down_since": None, "launched": 0.0, "last": {},
            "skip": {}, "kicked": {}, "q": None, "last_ok": 0.0, "error": "", "auth": "", "beat": 0.0, "restarted": False,
            "limited": set(), "running": None, "downloading_hashes": set(), "recover": {}, "recoveries": 0, "queueing": False, "kv": {}, "said_gone": set(), "verified": {}}


_S: dict = _fresh()
_LOCK = threading.Lock()
_START = threading.Lock()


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
class Refused(RuntimeError):
    """qBittorrent answered, but won't let the app in (no password set, a wrong one, or too many wrong tries)."""


class BadAnswer(RuntimeError):
    """qBittorrent answered with something its Web API never sends (a web page, a cut-off reply)."""


_STOPPED_HERE: dict[str, float] = {}     # hash -> when the app itself stopped it (a stop not listed here was yours)


def _rows(r, what: str) -> list[dict]:
    if r is None or r == "":
        return []
    if isinstance(r, list) and all(isinstance(x, dict) for x in r):
        return r
    raise BadAnswer(f"qBittorrent's answer about {what} isn't what its Web API sends")


class Qbit:
    """qBittorrent's Web API on this PC. Speaks 4.6 and 5.x. Logs in with QBIT_USERNAME/QBIT_PASSWORD when they're
    set (once, then again only when the session ends); without them its "skip the password on localhost" option
    has to be on. Every answer is checked before it's used."""

    def __init__(self, url: str, user: str = "", password: str = ""):
        self.base = url.rstrip("/")
        self.url = self.base + "/api/v2/"
        self.user, self.password, self.cookie = user, password, None

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Referer": self.base + "/", "Origin": self.base}       # its cross-site check wants both to match
        if self.cookie:
            h["Cookie"] = self.cookie
        return {**h, **(extra or {})}

    def login(self) -> None:
        if not self.password:
            raise Refused("qBittorrent asks for a password: put its Web UI login in .env (QBIT_USERNAME, QBIT_PASSWORD) "
                          "or tick \"Bypass authentication for clients on localhost\" in its Web UI options")
        body = urllib.parse.urlencode({"username": self.user, "password": self.password}).encode()
        req = urllib.request.Request(self.url + "auth/login", data=body, method="POST",
                                     headers=self._headers({"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA}))
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                said = r.read(200).decode("utf-8", "replace").strip()
                cookies = r.headers.get_all("Set-Cookie") or []
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise Refused("qBittorrent has locked the app out after too many wrong passwords; it lets it try "
                              "again after a while (Web UI options: ban duration)") from None
            raise HTTPError(e.code, "qBittorrent's login didn't work") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise HTTPError(0, f"cannot reach qBittorrent: {e}") from None
        if said != "Ok.":                           # a 200 with "Fails." is a wrong name or password
            raise Refused("qBittorrent turned down the username or password in .env")
        sid = next((c.split(";", 1)[0].strip() for c in cookies
                    if re.match(r"\s*(SID|QBT_SID_\d+)=", c)), None)
        if not sid:                                 # 4.x calls it SID, 5.x QBT_SID_<port>
            raise BadAnswer("qBittorrent accepted the login but sent no session cookie")
        self.cookie = sid

    def _call(self, method: str, path: str, *, params: dict | None = None, data: bytes | None = None,
              headers: dict | None = None, timeout: float = 30):
        for again in (False, True):
            try:
                return request(method, self.url + path, params=params, data=data, headers=self._headers(headers),
                               timeout=timeout, retries=0)
            except HTTPError as e:
                if e.code != 403:
                    raise
                if again:
                    raise Refused("qBittorrent still refuses the app after logging in (HTTP 403)") from None
                self.cookie = None
                self.login()                        # no session yet, or it ran out: log in once and try again

    def _get(self, path: str, **params):
        return self._call("GET", path, params=params or None)

    def _post(self, path: str, **fields):
        return self._call("POST", path, data=urllib.parse.urlencode(fields).encode(), timeout=60,
                          headers={"Content-Type": "application/x-www-form-urlencoded"})

    def version(self) -> str:
        v = self._get("app/version")
        if not isinstance(v, str) or not re.fullmatch(r"v?\d+(\.\d+)+\S{0,20}", v.strip()):
            raise BadAnswer("qBittorrent's version answer isn't a version")
        return v.strip()

    def prefs(self) -> dict:
        r = self._get("app/preferences")
        if not isinstance(r, dict):
            raise BadAnswer("qBittorrent's preferences answer isn't a list of settings")
        return r

    def mine(self) -> list[dict]:
        return _rows(self._get("torrents/info", category=CATEGORY), "its torrents")

    def all_torrents(self) -> list[dict]:
        """Every torrent in qBittorrent (all categories), for infohash-based TorBox slot verification."""
        return _rows(self._get("torrents/info"), "its torrents")

    def one(self, h: str) -> dict | None:
        r = _rows(self._get("torrents/info", hashes=h), "a torrent")
        return r[0] if r else None

    def files(self, h: str) -> list[dict]:
        return _rows(self._get("torrents/files", hash=h), "a torrent's files")

    def trackers(self, h: str) -> list[dict]:
        return _rows(self._get("torrents/trackers", hash=h), "a torrent's trackers")

    def pieces(self, h: str) -> list[int]:
        """One number per piece of the torrent: 2 = here and matching."""
        r = self._get("torrents/pieceStates", hash=h)
        if r is None:
            return []
        if not isinstance(r, list) or not all(isinstance(x, int) for x in r):
            raise BadAnswer("qBittorrent's piece check answer isn't a list of pieces")
        return r

    def add(self, blob: bytes, folder: Path) -> None:
        """Added stopped. It only counts once qBittorrent lists it (the answer differs between versions)."""
        body, ct = multipart({"savepath": str(folder), "category": CATEGORY, "autoTMM": "false", "contentLayout": "Original",
                              "paused": "true", "stopped": "true"}, {"torrents": ("film.torrent", blob)})
        h = parse_torrent(blob)["hash"]
        _STOPPED_HERE[h] = time.time()
        try:
            self._call("POST", "torrents/add", data=body, headers={"Content-Type": ct}, timeout=60)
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
        _STOPPED_HERE.pop(h.lower(), None)
        self._new_or_old("start", "resume", h)

    def stop(self, h: str) -> None:
        _STOPPED_HERE[h.lower()] = time.time()
        self._new_or_old("stop", "pause", h)

    def recheck(self, h: str) -> None:
        self._post("torrents/recheck", hashes=h)

    def delete(self, h: str, files: bool = False) -> None:
        self._post("torrents/delete", hashes=h, deleteFiles="true" if files else "false")

    def no_share_limit(self, h: str) -> None:
        """This torrent ignores qBittorrent's own "stop at ratio / after so long" settings: its share is the app's
        to judge. Set on the torrent itself, so your other torrents keep your settings."""
        limits = {"ratioLimit": -1, "seedingTimeLimit": -1, "inactiveSeedingTimeLimit": -1,
                  "shareLimitAction": "Default", "shareLimitsMode": "Default"}   # 5.x builds refuse the call without these
        for drop in ((), ("shareLimitAction", "shareLimitsMode"),                 # before 5.x
                     ("shareLimitAction", "shareLimitsMode", "inactiveSeedingTimeLimit")):   # before 4.6
            try:
                return self._post("torrents/setShareLimits", hashes=h,
                                  **{k: v for k, v in limits.items() if k not in drop})
            except HTTPError as e:
                if e.code != 400 or "inactiveSeedingTimeLimit" in drop:
                    raise

    def force_start(self, h: str) -> None:
        """Seed even when qBittorrent's queue would hold it back (queueing is your setting, left as it is)."""
        self._post("torrents/setForceStart", hashes=h, value="true")

    def torrent_upload_limit(self, hashes: list[str], bytes_s: int) -> None:
        self._post("torrents/setUploadLimit", hashes="|".join(hashes), limit=int(bytes_s))

    def torrent_download_limit(self, hashes: list[str], bytes_s: int) -> None:
        """Per-torrent download limit on cinema torrents only (0 = unlimited). Never touches global qBit settings."""
        self._post("torrents/setDownloadLimit", hashes="|".join(hashes), limit=int(bytes_s))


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


def _down(why: str) -> None:
    _S["down_since"] = _S["down_since"] or time.time()
    _S["error"], _S["ready"], _S["limit"] = why, None, None


def client(s=None) -> Qbit:
    """qBittorrent, checked to be answering. Not answering: it's started, and the caller tries again later. Answering
    but refusing the app (login) or talking nonsense: said so, and it isn't started a second time."""
    s = s or load()
    key = (s.qbit_url, getattr(s, "qbit_user", ""), getattr(s, "qbit_password", ""))
    if not _S["q"] or _S["q"][0] != key:
        _S["q"] = (key, Qbit(*key))                 # kept, so a login lasts as long as qBittorrent's session does
    q = _S["q"][1]
    try:
        v = q.version()
    except HTTPError as e:
        _down(f"qBittorrent isn't answering at {s.qbit_url} ({e})")
        _launch(s)
        raise
    except (Refused, BadAnswer) as e:
        _down(str(e))
        raise
    if _S["down_since"]:
        _S["restarted"] = True     # it was away: a seed found stopped next was interrupted, not paused by you
    _S.update(down_since=None, last_ok=time.time(), error="", auth="password" if q.cookie else "localhost bypass")
    if _S["ready"] != (s.qbit_url, v):
        _S["ready"] = (s.qbit_url, v)
        _S["limited"], _S["limit"], _S["dl_limit"] = set(), None, None
        try:
            _S["queueing"] = bool(q.prefs().get("queueing_enabled"))
        except (HTTPError, BadAnswer):
            _S["queueing"] = True                   # unknown: queued seeds get started by force, which is harmless
    return q


def problem() -> str:
    if not on():
        return ""
    if _S["down_since"] and time.time() - _S["down_since"] > 1800:
        return f"{_S['error'] or 'qBittorrent is not answering'}, so films from private trackers aren't being seeded"
    w = workers()
    if w != "ok":
        return f"the seeding worker has {w}, so films from private trackers aren't being looked after"
    return ""


# ------------------------------------------------------------------------------------------------ files
def seed_folder(near: Path, s) -> Path:
    """The seeding folder on the same drive as ``near`` (a hard link can't reach another drive)."""
    if getattr(s, "home_seed_dir", ""):
        return Path(s.home_seed_dir)
    return Path(near.anchor) / FOLDER if near.drive else Path(near).parent / FOLDER


def _same_bytes(a: Path, b: Path, window: int = 1 << 20) -> bool:
    """Two files of the same size hold the same bytes at the start, middle and end (a film is never re-read whole)."""
    n = a.stat().st_size
    if n != b.stat().st_size:
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        for at in dict.fromkeys((0, max(0, n // 2 - window // 2), max(0, n - window))):
            fa.seek(at)
            fb.seek(at)
            if fa.read(window) != fb.read(window):
                return False
    return True


SEEDING_STATES = {"uploading", "stalledUP", "forcedUP"}
DOWNLOADING_STATES = {"downloading", "metaDL", "forcedDL", "stalledDL", "allocating", "checkingDL", "queuedDL"}


def live_qbit_state(s=None, q: Qbit | None = None) -> dict[str, dict]:
    """Live normalized-lowercase infohash map from qBittorrent (all categories) with tracker verification.
    Never raises when qBittorrent is off or temporarily unreachable; returns {} in that case."""
    s = s or load()
    if q is None and not on(s):
        return {}
    try:
        q = q or client(s)
        rows = q.all_torrents() if hasattr(q, "all_torrents") else q.mine()
    except Exception as e:
        LOG.debug("live_qbit_state: couldn't query qBittorrent: %s", e)
        return {}
    now = time.time()
    out: dict[str, dict] = {}
    for t in rows:
        h = str(t.get("hash") or "").strip().lower()
        if not h:
            continue
        prog = float(t.get("progress") or 0.0)
        st = str(t.get("state") or "")
        seeding = prog >= 0.9999 and st in SEEDING_STATES
        downloading = not complete(t) and not stopped(t) and st in DOWNLOADING_STATES
        tr_status, tr_msg = ("", "")
        working = False
        if seeding:
            try:
                tr_status, tr_msg = tracker(q, h)
                working = tr_status == "working"
            except Exception as e:
                LOG.debug("live_qbit_state: tracker check failed for %s: %s", h[:10], e)
        if working:
            _S["verified"][h] = now
        elif h in _S["verified"] and not seeding:
            _S["verified"].pop(h, None)
        out[h] = {"hash": h, "name": str(t.get("name") or ""), "progress": prog, "state": st,
                  "seeding": seeding, "downloading": downloading, "working": working,
                  "tracker": tr_status, "tracker_msg": tr_msg,
                  "size": int(t.get("size") or 0), "completed": int(t.get("completed") or 0),
                  "amount_left": int(t.get("amount_left") or 0), "dlspeed": int(t.get("dlspeed") or 0),
                  "upspeed": int(t.get("upspeed") or 0), "eta": int(t.get("eta") or 0)}
    return out


def link(src: Path, dst: Path, s=None) -> None:
    """Give the file a second name. A file already there must be this one, or the same bytes; nothing is overwritten.
    Where the drive can't make a second name, it's copied, but only when that still leaves the free space asked for."""
    if dst.exists():
        if os.path.samefile(src, dst) or _same_bytes(src, dst):
            return
        raise RuntimeError(f"{dst.name} is already there and isn't the same file")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.stat(src).st_dev != os.stat(dst.parent).st_dev:
            raise OSError("source and destination are on different volumes")
        os.link(src, dst)
    except OSError as e:
        from . import storage
        cfg = s or load()
        need = src.stat().st_size
        keep = storage.effective_reserve_gb(cfg) * 1e9
        if shutil.disk_usage(dst.parent).free - need < keep:
            raise RuntimeError(f"couldn't give {src.name} a second name in {dst.parent} ({e}), and a copy would leave less "
                               f"than {keep / 1e9:.0f} GB free. Put HOME_SEED_DIR on the same drive as the films") from None
        LOG.warning("couldn't give %s a second name in %s (%s), so it was copied and now takes its space twice. Put "
                    "HOME_SEED_DIR on the same drive as the films", src.name, dst.parent, e)
        part = dst.with_name(dst.name + ".part")
        shutil.copyfile(src, part)
        if part.stat().st_size != need:
            part.unlink()
            raise RuntimeError(f"the copy of {src.name} came out the wrong size") from None
        os.replace(part, dst)
        return
    if not os.path.samefile(src, dst):
        raise RuntimeError(f"{dst.name} was made but isn't a second name for {src.name}")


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
    """Private films TorBox finished whose ratio isn't met: ones it still seeds (each holds one of its download slots,
    so those go first) and ones it stopped seeding too early; then smallest first.
    [{hash, name, size, tracker, files, held}]. Ones that TorBox had ready never touched the tracker, so owe nothing.
    This PC seeds each one for the whole obligation again, from zero: what TorBox did is never counted twice."""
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
        r = rows.get(h) or {}
        if str(t.get("download_state") or "").startswith("cached") or float(t.get("ratio") or 0) >= s.private_min_ratio:
            continue
        held = bool(t.get("active"))
        # Inactive historical seeds are restricted to HOME_TRACKERS; active TorBox slot-holders from ANY configured
        # private tracker (e.g. seedpool) are also eligible so qBittorrent can take over seeding and free TorBox slots.
        if r and not held and not _listed(r.get("tracker"), s):
            continue
        out.append({"hash": h, "name": str(t.get("name") or r.get("name") or ""), "size": t.get("size") or 0,
                    "tracker": r.get("tracker"), "files": t["files"], "held": held})
    return sorted(out, key=lambda x: (not x["held"], x["size"]))


VERIFIED_FOR = 3 * TEND_EVERY             # a seed counts as confirmed while it was last seen confirmed this recently


def verified(h: str | None) -> bool:
    """Is this film seeding from this PC, checked: qBittorrent has every piece (hash-checked when it was added),
    it's running, and its tracker answered at the last look. Only then may TorBox stop seeding the same torrent."""
    at = _S["verified"].get(str(h or "").lower())
    return bool(at) and on() and time.time() - at < VERIFIED_FOR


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
    all_idx = request("GET", f"{s.prowlarr_url}/api/v1/indexer", headers=head, timeout=30) or []
    trk = str(o.get("tracker") or "").strip().lower()
    trk_tok = trk.split("(")[0].strip() if trk else ""
    ids = [r["id"] for r in all_idx if trk_tok and trk_tok in str(r.get("name") or "").lower()]
    if not ids:
        ids = [r["id"] for r in all_idx if _listed(r.get("name"), s)]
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
        q.no_share_limit(h)
        q.start(h)
        _S["running"] = {*(_S["running"] or ()), h}
        _S["limit"] = None                 # its share of the upload cap at the next tick, not the next look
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


_LEGACY_RE = re.compile(
    r"isn't on this pc|not on this pc|missing|doesn't list this release|dead|pruned|unregistered|"
    r"isn't this release|isn't the same|too much of the torrent is missing", re.I
)


def _is_legacy_reason(why: str) -> bool:
    """True when an unpaid seeding failure is permanently unrecoverable (file gone, tracker pruned, or release mismatch)."""
    return bool(_LEGACY_RE.search(why or ""))


def _ack_map() -> dict[str, dict]:
    return dict(_kv("home_legacy_ack", {}))


def _record_anomalies(every: list[dict], notes: dict) -> tuple[list[dict], list[dict]]:
    """Split unpaid seeding failures into active_recoverable vs legacy_audit and persist the audit list."""
    acks = _ack_map()
    active_rec: list[dict] = []
    legacy: list[dict] = []
    unpaid: list[dict] = []
    for o in every:
        h = str(o.get("hash") or "").lower()
        n = notes.get(h) or {}
        why = n.get("why") or ""
        if not why:
            continue
        is_legacy = _is_legacy_reason(why)
        ack_info = acks.get(h)
        rec = {"hash": h, "name": o["name"], "tracker": o.get("tracker") or "private", "why": why,
               "bucket": "legacy_audit" if is_legacy else "active_recoverable",
               "acknowledged": bool(ack_info), "ack_at": (ack_info or {}).get("t"), "t": n.get("t")}
        if is_legacy:
            legacy.append(rec)
            if not ack_info:
                unpaid.append({"name": o["name"], "why": why})
        else:
            active_rec.append(rec)
            unpaid.append({"name": o["name"], "why": why})
    _save("home_legacy_audit", {"active_recoverable": active_rec, "legacy_audit": legacy, "t": time.time()})
    _S["last"]["unpaid"] = unpaid
    _S["last"]["active_recoverable"] = active_rec
    _S["last"]["legacy_audit"] = legacy
    return active_rec, legacy


def _format_checklist(items: list[dict]) -> tuple[str, str]:
    """Return (csv_text, plain_text) tracker checklist for legacy_audit items."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["tracker", "title", "infohash", "reason", "acknowledged"])
    lines = []
    for it in items:
        w.writerow([it.get("tracker") or "private", it.get("name") or "", it.get("hash") or "",
                    it.get("why") or "", "yes" if it.get("acknowledged") else "no"])
        mark = "[ACK]" if it.get("acknowledged") else "[CHECK]"
        lines.append(f"{mark} [{it.get('tracker') or 'private'}] {it.get('name') or ''} | "
                     f"{it.get('hash') or ''} | {it.get('why') or ''}")
    return buf.getvalue(), "\n".join(lines)


def legacy_audit() -> dict:
    """Bucketed seeding anomalies (active_recoverable vs legacy_audit) plus exportable Tracker Checklist."""
    saved = _kv("home_legacy_audit", {}) or {}
    acks = _ack_map()
    active_rec = list(_S["last"].get("active_recoverable") if "active_recoverable" in _S["last"]
                      else saved.get("active_recoverable") or [])
    raw_legacy = list(_S["last"].get("legacy_audit") if "legacy_audit" in _S["last"]
                      else saved.get("legacy_audit") or [])
    # Re-apply current acks so newly acknowledged items reflect immediately even without a fresh repay() pass
    legacy_all = [{**it, "acknowledged": bool(acks.get(it["hash"])), "ack_at": (acks.get(it["hash"]) or {}).get("t")}
                  for it in raw_legacy]
    unack = [it for it in legacy_all if not it["acknowledged"]]
    acked = [it for it in legacy_all if it["acknowledged"]]
    csv_text, txt = _format_checklist(legacy_all)
    return {"active_recoverable": active_rec, "legacy_audit": unack, "acknowledged": acked,
            "all_legacy": legacy_all, "unacknowledged_count": len(unack), "acknowledged_count": len(acked),
            "checklist_csv": csv_text, "checklist_text": txt}


def acknowledge_legacy(hashes: list[str] | None = None, all_items: bool = False) -> dict:
    """Mark verified historical legacy_audit items acknowledged so they stop obscuring live seeding alerts."""
    cur = legacy_audit()
    targets = ([it["hash"] for it in cur["all_legacy"]] if all_items
               else [str(x).strip().lower() for x in (hashes or []) if str(x).strip()])
    acks = _ack_map()
    now = time.time()
    for h in targets:
        acks[h] = {"t": now}
    _save("home_legacy_ack", acks)
    # Refresh in-memory unpaid list immediately so live alerts clear right away
    active_rec = cur["active_recoverable"]
    updated_legacy = [{**it, "acknowledged": bool(acks.get(it["hash"])), "ack_at": (acks.get(it["hash"]) or {}).get("t")}
                      for it in cur["all_legacy"]]
    _S["last"]["legacy_audit"] = updated_legacy
    _S["last"]["active_recoverable"] = active_rec
    _S["last"]["unpaid"] = ([{"name": x["name"], "why": x["why"]} for x in active_rec] +
                            [{"name": x["name"], "why": x["why"]} for x in updated_legacy if not x["acknowledged"]])
    return legacy_audit()


def repay(s=None, tb=None, q: Qbit | None = None) -> str:
    """Take the next film that still owes seeding and seed it from the drive. One per call. Returns what it did."""
    from .torbox import TorBox
    s = s or load()
    if watching.holding() or hold.on() or not s.prowlarr_url:
        return ""
    q = q or client(s)
    notes, now = _notes(), time.time()
    mine = {str(t.get("hash")).lower() for t in q.mine()}
    finished = _kv("home_done", {})
    gone = {h for h, n in notes.items() if not n["why"] and h not in mine and h not in finished}
    for h in gone - _S.setdefault("said_gone", set()):
        LOG.warning("%s was seeding from this PC but isn't in qBittorrent any more, and hadn't done its share: "
                    "seeding it again", notes[h].get("name"))
    _S["said_gone"] |= gone
    # a film that couldn't be seeded is looked at again after AGAIN; one that's seeding (or did its share) is done
    # with, but one that vanished from qBittorrent before doing its share is owed again
    later = ({h for h, n in notes.items() if n["why"] and now - n["t"] < AGAIN}
             | {h for h, n in notes.items() if not n["why"] and h not in gone}
             | {h for h, t in _S["skip"].items() if now - t < 3600})
    every = owed(s, tb or TorBox(s.torbox_key), mine)
    todo = [o for o in every if o["hash"] not in later]
    _S["last"]["owed"] = len(todo)
    try:
        return _repay_next(q, s, todo, now) if todo else ""
    finally:      # still owed, and the last try to seed it from here failed: split into active_recoverable vs legacy_audit
        _record_anomalies(every, _notes())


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
def _kv(name: str, default):
    """A small record kept in the database (read once, then from memory)."""
    if name not in _S["kv"]:
        try:
            _S["kv"][name] = store.get_kv(_db(), "meta", name)
        except Exception as e:
            LOG.warning("couldn't read %s: %s", name, e)
            _S["kv"][name] = None
        if _S["kv"][name] is None:
            _S["kv"][name] = default
    return _S["kv"][name]


def _save(name: str, value) -> None:
    """Written only when it changed."""
    if store.get_kv(_db(), "meta", name) != value:
        store.set_kv(_db(), "meta", name, value)
    _S["kv"][name] = value


def seeded(t: dict, lost: float = 0.0) -> float:
    """Seconds this torrent has seeded with its tracker hearing about it: qBittorrent's own count, less the time the
    app saw every tracker failing or not yet contacted (that seeding never reached the tracker)."""
    return max(0.0, float(t.get("seeding_time") or 0) - lost)


def met(t: dict, s, lost: float = 0.0) -> bool:
    return (float(t.get("ratio") or 0) >= s.private_min_ratio * MARGIN or
            seeded(t, lost) >= s.private_seed_hours * 3600 * MARGIN)


def tracker(q: Qbit, h: str) -> tuple[str, str]:
    """(working | updating | waiting | failing | none, its last message). Only real trackers count; qBittorrent's own
    DHT/PeX/LSD lines are skipped. Tracker addresses hold your passkey, so only the message is ever kept."""
    rows = [r for r in q.trackers(h) if not str(r.get("url") or "").startswith("** [")]
    st = {int(r.get("status") or 0) for r in rows}
    msg = next((str(r.get("msg") or "") for r in rows if r.get("msg")), "")[:160]
    if 2 in st:
        return "working", msg
    if 3 in st:
        return "updating", msg
    if 4 in st:
        return "failing", msg
    if 1 in st:
        return "waiting", msg
    return "none", msg


def _recover(h: str, now: float) -> bool:
    """May a seed that stopped by itself be started again? Bounded, so one that keeps stopping is reported instead."""
    tries = [x for x in _S["recover"].get(h, []) if now - x < RECOVER_WITHIN]
    if len(tries) >= RECOVER_TRIES:
        _S["recover"][h] = tries
        return False
    _S["recover"][h] = [*tries, now]
    _S["recoveries"] += 1
    return True


def tend(q: Qbit, s) -> None:
    """Keep every finished film seeding until it has done its share, then stop it. No finished film is removed.
    Each state is what qBittorrent and the tracker said this time, never a guess:
      seeding / idle (seeding, nobody downloading) / queued / paused (by you: left alone) / resuming / broken."""
    from . import jobs
    now = time.time()
    ts, done = q.mine(), 0
    dropped = {j.get("home_hash") for j in list(jobs._JOBS.values()) if j.get("status") == "cancelled"} - \
              {j.get("home_hash") for j in list(jobs._JOBS.values()) if j.get("status") != "cancelled"} - {None}
    active_home = {str(j.get("home_hash") or "").lower() for j in list(jobs._JOBS.values())
                   if j.get("status") in jobs.ACTIVE and j.get("home_hash")}
    paused = dict(_kv("home_paused", {}))
    before = set(_kv("home_running", []))
    lost = dict(_kv("home_lost", {}))
    finished = dict(_kv("home_done", {}))
    restarted, _S["restarted"] = _S["restarted"], False
    dt = min(max(0.0, now - (_S["last"].get("t") or now)), 2 * TEND_EVERY)    # app downtime isn't counted either way
    broken, running, rows, dl_rows = [], set(), [], []

    def row(t, state, tr=("", "")):
        rows.append({"name": str(t.get("name")), "state": state, "ratio": round(float(t.get("ratio") or 0), 3),
                     "uploaded": int(t.get("uploaded") or 0), "upspeed": int(t.get("upspeed") or 0),
                     "peers": int(t.get("num_leechs") or 0), "seeded_h": round(seeded(t, lost.get(h, 0)) / 3600, 1),
                     "need_h": round(s.private_seed_hours * MARGIN, 1), "need_ratio": round(s.private_min_ratio * MARGIN, 2),
                     "tracker": tr[0], "tracker_msg": tr[1]})

    for t in ts:
        h = str(t.get("hash")).lower()
        if broken_state(t) and not met(t, s, lost.get(h, 0)):
            broken.append(str(t.get("name")))
            row(t, "broken")
            if t.get("state") == "error" and now - _S["kicked"].get(h, 0) > KICK_EVERY:
                _S["kicked"][h] = now                # a passing disk error: starting it again clears it
                q.start(h)
            continue
        if not complete(t):
            if h in dropped and stopped(t) and float(t.get("progress") or 0) < EARLY:
                q.delete(h, files=True)          # a film you stopped before it got going: only its own partial file
            elif stopped(t) and float(t.get("progress") or 0) >= 0.95 and h not in dropped and h not in paused and h not in active_home:
                if _recover(h, now):
                    q.start(h)
                    LOG.info("%s was left stopped at %.1f%% (takeover extra); starting it so it can seed",
                             t.get("name"), float(t.get("progress") or 0) * 100)
            elif not stopped(t):
                dl_rows.append({"hash": h, "name": str(t.get("name")), "state": str(t.get("state") or "downloading"),
                                "progress": round(float(t.get("progress") or 0), 3),
                                "dlspeed": int(t.get("dlspeed") or 0), "eta": int(t.get("eta") or 0)})
            continue
        if met(t, s, lost.get(h, 0)):
            done += 1
            finished.setdefault(h, {"t": now, "ratio": round(float(t.get("ratio") or 0), 3),
                                    "seeded_h": round(seeded(t, lost.get(h, 0)) / 3600, 1)})
            paused.pop(h, None)
            if not stopped(t):
                q.stop(h)
                LOG.info("%s has done its seeding (%.0f h with the tracker, ratio %.2f)", t.get("name"),
                         seeded(t, lost.get(h, 0)) / 3600, float(t.get("ratio") or 0))
            elif now - float(t.get("completion_on") or now) > TIDY_AFTER:
                _tidy(q, h, s)
            continue
        if stopped(t):
            if h in paused:
                row(t, "paused")
            elif h in before and h not in _STOPPED_HERE and not restarted:
                paused[h] = str(t.get("name"))       # it was seeding and the app didn't stop it: you did
                LOG.info("%s was paused in qBittorrent; it stays paused until you start it there", t.get("name"))
                row(t, "paused")
            else:   # complete (so every piece hash-checked) and in the app's category: it seeds, record or not
                if _recover(h, now):
                    q.start(h)
                    row(t, "resuming")
                else:
                    broken.append(f"{t.get('name')} (keeps stopping)")
                    row(t, "broken")
            continue
        paused.pop(h, None)                          # running again: a pause you lifted
        running.add(h)
        if h not in _S["limited"]:
            q.no_share_limit(h)
            _S["limited"].add(h)
        if str(t.get("state")) == "queuedUP":
            q.force_start(h)
            row(t, "queued")
            continue
        tr = tracker(q, h)
        if tr[0] in ("failing", "waiting") and dt:
            lost[h] = lost.get(h, 0.0) + dt          # seeding the tracker didn't hear about doesn't count
        if tr[0] == "working":
            _S["verified"][h] = now
        else:
            _S["verified"].pop(h, None)
        row(t, "seeding" if int(t.get("upspeed") or 0) or int(t.get("num_leechs") or 0) else "idle", tr)
    _S["verified"] = {h: at for h, at in _S["verified"].items() if h in running}   # stopped or gone: not confirmed
    for name, value in (("home_paused", paused), ("home_running", sorted(running)), ("home_lost", lost), ("home_done", finished)):
        _save(name, value)
    if running != (_S["running"] or set()):
        _S["limit"] = None                           # new seeds get their share of the upload cap at once
    _S["running"] = running
    _S["downloading_hashes"] = {d["hash"] for d in dl_rows}
    mine = [t for t in ts if str(t.get("hash")).lower() in running]
    _S["last"].update(t=now, broken=broken, seeding=len(running), downloading=len(dl_rows), downloads=dl_rows,
                      done=done, torrents=rows,
                      paused=[n for n in paused.values()], uploaded=sum(int(t.get("uploaded") or 0) for t in ts),
                      upspeed=sum(int(t.get("upspeed") or 0) for t in mine))
    if _S["verified"]:
        try:
            jobs.wake_control_plane()
        except Exception:
            pass


def _in_seed_folder(p: Path, s) -> bool:
    seed = getattr(s, "home_seed_dir", "")
    inside = Path(p).resolve().is_relative_to(Path(seed).resolve()) if seed else FOLDER in Path(p).parts
    plex = getattr(s, "movies_dir", "")
    return inside and not (plex and Path(p).resolve().is_relative_to(Path(plex).resolve()))


def _tidy(q: Qbit, h: str, s=None) -> None:
    """Let go of a film that did its share, when every video in it still has its own name elsewhere. Only names
    inside the seeding folder are ever removed: nothing in a Plex folder is touched, whatever qBittorrent says."""
    s = s or load()
    if not q.one(h):
        return
    vids = [p for p in paths(q, h) if p.name.lower().endswith(release.VIDEO_EXT)]
    if not vids or not all(_in_seed_folder(p, s) for p in vids):
        LOG.warning("not tidying %s: its files aren't in the seeding folder", h[:8])
        return
    if all(p.exists() and p.stat().st_nlink > 1 for p in vids):
        q.delete(h)
        for p in vids:
            _unlink(p)


def _limit(q: Qbit, s) -> None:
    """Upload gently, and barely at all while a film plays or everything is paused (seeding time still counts). The
    cap is shared out among the app's own seeds, so your other torrents keep their own limits."""
    want = int(1000 * (30 if watching.holding() or hold.on() else s.home_upload_kbps))
    hs = sorted(_S["running"] or ())
    if not hs:
        return
    key = (max(1000, want // len(hs)), tuple(hs))
    if key != _S["limit"]:
        q.torrent_upload_limit(hs, key[0])
        _S["limit"] = key


def balance_download_limit(q: Qbit | None = None, s=None) -> int:
    """Dynamically share downlink bandwidth between TorBox copies and cinema-category qBittorrent downloads.
    Stops incomplete cinema downloads immediately while Plex is playing or all downloads are paused (never touches
    completed seeding torrents). Otherwise sets per-torrent download limits ONLY on active cinema downloading torrents
    (0 = unlimited when TorBox is idle). Returns the aggregate cap applied (0 = unlimited)."""
    from . import load as pc
    if q is None:
        return 0
    s = s or load()
    with _LOCK:
        dl_hs = sorted(_S.get("downloading_hashes") or ())
    if not dl_hs:
        _S["dl_limit"] = None
        return 0
    if watching.holding() or hold.on():
        from . import jobs as _jobs
        rush_hs = set() if hold.on() else {
            str(x.get("home_hash") or "").lower()
            for x in list(_jobs._JOBS.values())
            if x.get("rush") and x.get("status") in _jobs.ACTIVE and x.get("home_hash")
        }
        to_stop = [h for h in dl_hs if h.lower() not in rush_hs]
        for h in to_stop:
            try:
                q.stop(h)
            except Exception as e:
                LOG.debug("balance_download_limit stop %s failed: %s", h[:8], e)
        with _LOCK:
            _S["downloading_hashes"] = {h for h in (_S.get("downloading_hashes") or set()) if h.lower() in rush_hs}
        _S["dl_limit"] = None
        if not rush_hs:
            return 0
        dl_hs = sorted(rush_hs)
    if not hasattr(q, "torrent_download_limit"):
        return 0
    tb_busy = int(pc._S.get("tb_busy") or 0) > 0
    cap = pc.qbit_download_cap_bytes(torbox_active=tb_busy, home_active=True)
    # Per-torrent cap: give each active torrent a fair slice (or 0 for unlimited when TorBox isn't copying)
    per = 0 if cap <= 0 else max(500_000, cap // max(1, len(dl_hs)))
    key = (per, tuple(dl_hs))
    if key != _S.get("dl_limit"):
        try:
            q.torrent_download_limit(dl_hs, per)
            _S["dl_limit"] = key
        except Exception as e:
            LOG.debug("balance_download_limit failed: %s", e)
    return cap


def workers() -> str:
    """ok | stopped | stalled: is the seeding worker alive and still going round?"""
    alive = all(_S.get(k) is not None and _S[k].is_alive() for k in ("thread", "repay"))
    if not alive:
        return "stopped"
    return "ok" if time.time() - _S["beat"] < max(300.0, 10 * TICK) else "stalled"


def status() -> dict | None:
    """What was actually seen: qBittorrent's last good answer, each seed's state, and what's still owed."""
    if not on():
        return None
    now, last = time.time(), _S["last"]
    up = bool(_S["last_ok"]) and now - _S["last_ok"] < UP_FOR and not _S["down_since"]
    audit = legacy_audit()
    return {"up": up, "checked": _S["last_ok"] or None, "tended": last.get("t"), "error": _S["error"], "auth": _S["auth"],
            "workers": workers(), "recoveries": _S["recoveries"],
            **{k: last.get(k, 0) for k in ("seeding", "downloading", "done", "owed", "uploaded", "upspeed")},
            "broken": list(last.get("broken") or []), "unpaid": list(last.get("unpaid") or []),
            "active_recoverable": audit["active_recoverable"],
            "legacy_audit_count": audit["unacknowledged_count"], "legacy_ack_count": audit["acknowledged_count"],
            "paused": list(last.get("paused") or []), "torrents": list(last.get("torrents") or []),
            "downloads": list(last.get("downloads") or [])}


def _loop() -> None:
    tended, said = 0.0, ""
    while not SHUTDOWN.is_set():
        _S["beat"] = time.time()
        try:
            s = load()
            if on(s):
                q = client(s)
                _limit(q, s)
                balance_download_limit(q, s)
                if time.time() - tended > TEND_EVERY:
                    tended = time.time()
                    tend(q, s)
            said = ""
        except Exception as e:
            if str(e) != said:                   # once per problem, not every few seconds
                said = str(e)
                LOG.warning("seeding from this PC: %s", e)
        if SHUTDOWN.wait(TICK):
            break


def _repay_loop() -> None:
    from . import jobs
    while not SHUTDOWN.is_set():
        # While downloads are actively writing to the HDD, space out background hash-checks so D: isn't thrashed
        # every 2 minutes; if TorBox slots are actively blocked by owed private seeds, take them over promptly (3 min).
        slots_blocked = bool(jobs._SLOTS.get("owed")) and int(jobs._SLOTS.get("active") or 0) >= int(jobs._SLOTS.get("slots") or 10)
        wait_s = 3 * 60 if slots_blocked else (10 * 60 if jobs._LANES else REPAY_EVERY)
        if SHUTDOWN.wait(wait_s):
            break
        try:
            if on():
                repay()
        except Exception as e:
            LOG.warning("couldn't seed the next film: %s", e)


def start() -> None:
    """Start both workers, or start again one that has stopped. Safe to call often (the self-heal pass does)."""
    with _START:
        for key, target, name in (("thread", _loop, "home-seeding"), ("repay", _repay_loop, "home-repay")):
            t = _S.get(key)
            if t is not None and t.is_alive():
                continue
            if t is not None:
                _S["recoveries"] += 1
                LOG.warning("the %s worker had stopped; started it again", name)
            _S[key] = register_thread(threading.Thread(target=target, name=name, daemon=True))
            _S[key].start()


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
