"""A simple cross-process lock so scheduled syncs, the nightly run and app-triggered retrains never overlap."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager

from .config import PATHS

LOCK = PATHS.state / ".pipeline.lock"


@contextmanager
def pipeline_lock(stale_after_s: float = 3 * 3600):
    """Yields True if acquired, False if another run holds it (a lock older than 3 h is treated as stale)."""
    try:
        if LOCK.exists() and time.time() - LOCK.stat().st_mtime > stale_after_s:
            LOCK.unlink()
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        yield False
        return
    try:
        yield True
    finally:
        try:
            LOCK.unlink()
        except FileNotFoundError:
            pass
