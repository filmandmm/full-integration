"""Stops copying films to the PC while anything plays in Plex, so nothing you stream ever buffers. Copies carry on by
themselves once nothing has played for 15 minutes."""
from __future__ import annotations

import json
import threading
import time

from ..config import PATHS
from ..io_utils import write_json_atomic
from .plex import Plex
from .settings import load

FILE = PATHS.state / "watching.json"
IDLE = 15 * 60                     # pausing the film counts as stopped; pressing play again starts the count over
EVERY = 5
_S: dict = {"t": 0.0, "title": "", "read": False, "thread": None}
_LOCK = threading.Lock()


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
        if (m.get("Player") or {}).get("state") in ("playing", "buffering"):
            _S.update(t=now, title=m.get("title") or "a film")
            try:
                write_json_atomic(FILE, {"t": now, "title": _S["title"]})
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
