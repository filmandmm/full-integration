"""Crash-safe JSON writes.

The server answers phone requests while background threads rewrite state files, and this PC has crashed mid-write
before (a blue screen once left plex_jobs.json full of blanks). ``write_json_atomic`` writes to a unique sibling temp
file, forces it to disk, then swaps it into place, so a reader sees either the old file or the new one, never half.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

_REPLACE_WAITS = (0.05, 0.1, 0.2, 0.5, 1.0)     # Windows refuses os.replace while another process has the file open


def backup_path(path: str | os.PathLike) -> Path:
    p = Path(path)
    return p.with_name(p.name + ".backup")


def _replace(src: str, dst: Path) -> None:
    for wait in _REPLACE_WAITS:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)                           # last try: let the error reach the caller


def _write_bytes_atomic(path: Path, blob: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_gzip_atomic(path: str | os.PathLike, raw: bytes) -> None:
    """Gzip ``raw`` into ``path`` atomically: a reader sees the old file or the new one, never half of it."""
    import gzip
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_bytes_atomic(p, gzip.compress(raw, compresslevel=9, mtime=0))


def write_json_atomic(path: str | os.PathLike, data, indent=None, ensure_ascii: bool = False, separators=None,
                      allow_nan: bool = True, backup: bool = False, default=None) -> None:
    """Write ``data`` as JSON to ``path`` atomically (temp file + fsync + os.replace).

    With ``backup=True`` the file that was there before (if it parses) is first copied to ``<name>.backup``, also
    atomically, so a later corruption can be recovered with :func:`read_json`.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii, separators=separators, allow_nan=allow_nan,
                      default=default).encode("utf-8")
    if backup and p.exists():
        try:
            old = p.read_bytes()
            json.loads(old.decode("utf-8"))        # only a copy that parses is worth keeping
            _write_bytes_atomic(backup_path(p), old)
        except (OSError, ValueError):
            pass
    _write_bytes_atomic(p, blob)


def read_json(path: str | os.PathLike, default=None, backup: bool = True):
    """Read JSON from ``path``; on a missing or damaged file fall back to ``<name>.backup``, then ``default``."""
    p = Path(path)
    for q in ((p, backup_path(p)) if backup else (p,)):
        try:
            return json.loads(q.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return default
