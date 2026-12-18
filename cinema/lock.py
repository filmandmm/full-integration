"""A simple cross-process lock so scheduled syncs, the nightly run and app-triggered retrains never overlap."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager

from .config import PATHS

LOCK = PATHS.state / ".pipeline.lock"


def _holder_gone() -> bool:
    """The process that took the lock has ended (crashed or killed), so the lock is stale whatever its age."""
    try:
        pid = int(LOCK.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return False                       # unreadable or still being written: let the age rule decide
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        import psutil
        return not psutil.pid_exists(pid)
    except ImportError:
        return False


@contextmanager
def pipeline_lock(stale_after_s: float = 3 * 3600):
    """Yields True if acquired, False if another run holds it. A lock is stale when the process that took it is gone,
    or (when that can't be told) once it is older than 3 h."""
    try:
        if LOCK.exists() and (_holder_gone() or time.time() - LOCK.stat().st_mtime > stale_after_s):
            LOCK.unlink(missing_ok=True)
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
