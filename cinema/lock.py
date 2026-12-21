"""A simple cross-process lock so scheduled syncs, the nightly run and app-triggered retrains never overlap.

The operating system holds the lock on an open file and drops it the moment the process ends, however it ends. So a
lock is never left behind, and nobody has to judge whether one is stale (two processes could both judge that, both
delete the file and both run). The file itself stays on disk between runs: deleting it would bring that race back.
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from .config import PATHS

LOCK = PATHS.state / ".pipeline.lock"
_AT = 1 << 30            # Windows locks bytes, and locked bytes can't be read: lock one far past the process id

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, _AT, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, _AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def pipeline_lock():
    """Yields True if acquired, False if another run holds it."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR)
    try:
        if not _try_lock(fd):
            yield False
            return
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, str(os.getpid()).encode())      # only so a person can see who holds it
            yield True
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
