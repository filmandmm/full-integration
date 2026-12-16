"""Stops copying films to the PC while a big film plays in Plex. Both use the same hard drive, and a 4K remux needs
over 100 Mbps from it without a hitch, so a copy running alongside makes the film buffer. Copies carry on by
themselves once nothing big has played for 15 minutes."""
from __future__ import annotations

import json
import threading
import time

from ..config import PATHS
from .plex import Plex
from .settings import load

FILE = PATHS.state / "watching.json"
BIG_GB, BIG_KBPS = 20, 25_000      # remuxes and full 4K copies; a small web copy plays fine next to a download
IDLE = 15 * 60                     # pausing the film counts as stopped; pressing play again starts the count over
EVERY = 5
_S: dict = {"t": 0.0, "title": "", "read": False, "thread": None}
_LOCK = threading.Lock()


def _big(m: dict) -> bool:
    media = m.get("Media") or []
    size = sum(p.get("size") or 0 for x in media for p in x.get("Part") or [])
    return size >= BIG_GB * 1e9 or any((x.get("bitrate") or 0) >= BIG_KBPS for x in media)


def check(sessions: list[dict] | None = None, now: float | None = None) -> None:
    """Look at what Plex is playing. If Plex doesn't answer, the last answer stands until its 15 minutes are up."""
    if not _S["read"]:
        _S["read"] = True
        try:                                       # survives a restart of the app in the middle of a film
            _S.update({k: v for k, v in json.loads(FILE.read_text(encoding="utf-8")).items() if k in ("t", "title")})
        except (OSError, ValueError):
            pass
    if sessions is None:
        s = load()
        sessions = ((Plex(s.plex_url, s.plex_token)._get("/status/sessions") or {}).get("MediaContainer") or {}).get("Metadata") or []
    now = now or time.time()
    for m in sessions:
        if (m.get("Player") or {}).get("state") in ("playing", "buffering") and _big(m):
            _S.update(t=now, title=m.get("title") or "a film")
            try:
                FILE.write_text(json.dumps({"t": now, "title": _S["title"]}), encoding="utf-8")
            except OSError:
                pass
            return


def _loop() -> None:
    while True:
        try:
            check()
        except Exception:
            pass
        time.sleep(EVERY)


def start() -> None:
    """The first look happens before any copy starts."""
    with _LOCK:
        if _S["thread"]:
            return
        try:
            check()
        except Exception:
            pass
        _S["thread"] = threading.Thread(target=_loop, name="plex-watching", daemon=True)
        _S["thread"].start()


def holding(now: float | None = None) -> str:
    """The film that copies are waiting for, or "" when they can run. Cheap: asked for every piece downloaded."""
    return _S["title"] if (now or time.time()) - _S["t"] < IDLE else ""
