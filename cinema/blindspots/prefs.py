"""Persistent local preferences (muted genres) for the Film Savant & Blindspots module."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from pydantic import ValidationError

from ..config import PATHS
from ..io_utils import write_json_atomic
from .schemas import BlindspotsPrefs

DEFAULT_PREFS_PATH = PATHS.state / "blindspots_prefs.json"
_LOCK = threading.Lock()


def load_prefs(path: Path | None = None) -> BlindspotsPrefs:
    p = Path(path) if path is not None else DEFAULT_PREFS_PATH
    with _LOCK:
        if not p.exists():
            return BlindspotsPrefs()
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return BlindspotsPrefs.model_validate(raw)
        except (OSError, ValueError, ValidationError):
            return BlindspotsPrefs()


def save_prefs(muted_genres: list[str], path: Path | None = None) -> BlindspotsPrefs:
    p = Path(path) if path is not None else DEFAULT_PREFS_PATH
    cleaned = sorted({str(g).strip() for g in muted_genres if str(g).strip()})
    prefs = BlindspotsPrefs(muted_genres=cleaned, updated_at=time.time())
    with _LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(p, prefs.model_dump(), indent=1, ensure_ascii=False, backup=True)
    return prefs
