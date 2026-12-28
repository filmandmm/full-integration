"""Stops copying films to the PC while anything is active in Plex (playing, buffering, or paused), so nothing you
stream ever buffers. Copies carry on by themselves 5 minutes after playback fully stops and leaves active Plex
sessions."""
from __future__ import annotations

import json
import logging
import threading
import time

from ..config import PATHS, SHUTDOWN, register_thread
from . import store
from .plex import Plex
from .settings import load

FILE = PATHS.state / "watching.json"         # pre-database format: imported once into cinema.db, then left as is
IDLE = 5 * 60                      # 5-minute cooldown starts only once the Plex session fully stops (not while paused)
ACTIVE_STATES = ("playing", "buffering", "paused")
EVERY = 5
_S: dict = {"t": 0.0, "title": "", "read": False, "thread": None}
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def check(sessions: list[dict] | None = None, now: float | None = None) -> None:
    """Look at what Plex is playing. If Plex doesn't answer, the last answer stands until its 5 minutes are up."""
    if not _S["read"]:
        _S["read"] = True
        try:                                       # survives a restart of the app in the middle of a film
            db = store.db_for(FILE)
            store.ensure_imported(db, "watching", FILE, store.import_watching_json)
            _S.update({k: v for k, v in (store.get_kv(db, "watching", "last") or {}).items() if k in ("t", "title")})
        except Exception as e:
            LOG.warning("couldn't read the last playback from the state database (%s); trying %s", e, FILE.name)
            try:
                _S.update({k: v for k, v in json.loads(FILE.read_text(encoding="utf-8")).items() if k in ("t", "title")})
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e2:
                LOG.warning("couldn't read %s either: %s", FILE.name, e2)
    if sessions is None:
        s = load()
        sessions = ((Plex(s.plex_url, s.plex_token)._get("/status/sessions") or {}).get("MediaContainer") or {}).get("Metadata") or []
    now = now or time.time()
    for m in sessions:
        if (m.get("Player") or {}).get("state") in ACTIVE_STATES:
            _S.update(t=now, title=m.get("title") or "a film")
            if now - _S.get("saved", 0) >= 30 or _S.get("saved_title") != _S["title"]:
                try:                               # every 30 s is plenty: holding() counts 5 minutes from it
                    store.set_kv(store.db_for(FILE), "watching", "last", {"t": now, "title": _S["title"]})
                    _S.update(saved=now, saved_title=_S["title"])
                except Exception as e:             # the hold still works from memory; only a restart would forget it
                    LOG.warning("couldn't save what Plex is playing: %s", e)
            return


def _loop() -> None:
    while not SHUTDOWN.is_set():
        _check_logged()
        if SHUTDOWN.wait(EVERY):
            break


def _check_logged() -> None:
    """check(), with a failure said once per new problem (Plex away, a bad token), not every 5 seconds."""
    try:
        check()
        _S["err"] = ""
    except Exception as e:
        if str(e) != _S.get("err"):
            _S["err"] = str(e)
            LOG.warning("couldn't ask Plex what's playing (the last answer stands for up to 5 min): %s", e)


def start() -> None:
    """The first look happens before any copy starts."""
    with _LOCK:
        t = _S.get("thread")
        if t is not None and t.is_alive():
            return
        _check_logged()
        _S["thread"] = register_thread(threading.Thread(target=_loop, name="plex-watching", daemon=True))
        _S["thread"].start()


def holding(now: float | None = None) -> str:
    """The film that copies are waiting for, or "" when they can run. Cheap: asked for every piece downloaded."""
    return _S["title"] if (now or time.time()) - _S["t"] < IDLE else ""
