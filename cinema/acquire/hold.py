"""The "Pause all downloads" switch: nothing copies to the PC and no new film starts until you resume.

One switch over the whole queue, not a pause on every film: each film keeps its step and its partial file, films you
paused one by one stay paused when you resume, and autopilot's own on/off setting isn't touched. Films TorBox is
already downloading finish on its servers, which doesn't use your internet. Survives a restart of the app.
"""
from __future__ import annotations

import logging
import threading
import time

from ..config import PATHS
from . import store

FILE = PATHS.state / "hold.json"          # never written: only says which folder's cinema.db holds the switch
KEY = "downloads_paused_at"
MSG = "all downloads are paused: carries on when you press Resume all downloads"
_S: dict = {"at": 0.0, "read": False}
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def since() -> float:
    """When everything was paused, or 0 when downloads run. Cheap: asked for every piece downloaded."""
    if not _S["read"]:
        with _LOCK:
            if not _S["read"]:
                try:
                    _S["at"] = float(store.get_kv(store.db_for(FILE), "meta", KEY) or 0)
                except Exception as e:
                    LOG.warning("couldn't read whether downloads are paused: %s", e)
                _S["read"] = True
    return _S["at"]


def on() -> bool:
    return bool(since())


def switch(paused: bool) -> float:
    """Pause or resume everything. Pressing it twice changes nothing. Returns since()."""
    at = since()
    if paused == bool(at):
        return at
    with _LOCK:
        _S["at"] = time.time() if paused else 0.0
        try:
            store.set_kv(store.db_for(FILE), "meta", KEY, _S["at"])
        except Exception as e:                 # it still works from memory; only a restart would forget it
            LOG.warning("couldn't save that downloads are %s: %s", "paused" if paused else "resumed", e)
    from . import notify
    notify.publish({"type": "hold", "paused_all": _S["at"]})
    return _S["at"]
