"""Loader and deterministic integrity validator for the versioned canonical reference dataset."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from ..config import PATHS
from .schemas import CanonDataset, CanonFilm, FilmStub

DEFAULT_CANON_PATH = Path(__file__).resolve().parent / "canon_reference.json"

_LOCK = threading.Lock()
_CACHE: dict = {"path": None, "mtime": None, "dataset": None}

_PLACEHOLDER_RX = re.compile(r"\b(todo|tbd|placeholder|lorem ipsum|fixme|n/a|unknown blurb)\b", re.I)


def validate_blurb(text: str, label: str, min_len: int = 35) -> list[str]:
    """Ensure every craft/signature/significance blurb is complete, substantive, and non-placeholder."""
    errs: list[str] = []
    s = (text or "").strip()
    if len(s) < min_len:
        errs.append(f"{label}: blurb too short ({len(s)} < {min_len} chars)")
    if s.endswith(("...", "…")):
        errs.append(f"{label}: blurb appears truncated ({s[-24:]!r})")
    if _PLACEHOLDER_RX.search(s):
        errs.append(f"{label}: blurb contains placeholder text")
    if s and s[-1] not in ".!?\"'":
        errs.append(f"{label}: blurb does not end with terminal punctuation")
    return errs


def validate_canon_dataset(ds: CanonDataset, *, strict_counts: bool = True) -> list[str]:
    """Deterministic integrity checks for a CanonDataset. Returns a list of errors (empty = valid)."""
    errors: list[str] = []
    if strict_counts:
        if len(ds.films) < 900:
            errors.append(f"films count {len(ds.films)} < 900")
        if len(ds.directors) < 250:
            errors.append(f"directors count {len(ds.directors)} < 250")
        if len(ds.actors) < 150:
            errors.append(f"actors count {len(ds.actors)} < 150")
        if len(ds.actresses) < 150:
            errors.append(f"actresses count {len(ds.actresses)} < 150")
        if len(ds.composers) < 110:
            errors.append(f"composers count {len(ds.composers)} < 110")

    film_ids = set()
    for f in ds.films:
        if f.tmdb_id <= 0 or f.tmdb_id in film_ids:
            errors.append(f"duplicate or invalid film tmdb_id={f.tmdb_id}")
        film_ids.add(f.tmdb_id)
        errors.extend(validate_blurb(f.craft_significance, f"film:{f.tmdb_id}:{f.title}"))

    known_films = film_ids | {int(k) for k in ds.film_index.keys() if str(k).isdigit()}

    dir_ids = set()
    for d in ds.directors:
        if d.tmdb_person_id <= 0 or d.tmdb_person_id in dir_ids:
            errors.append(f"duplicate or invalid director person_id={d.tmdb_person_id}")
        dir_ids.add(d.tmdb_person_id)
        errors.extend(validate_blurb(d.craft_signature, f"director:{d.tmdb_person_id}:{d.name}"))
        for fid in (d.entry_film_id, d.magnum_opus_id, *d.essential_film_ids):
            if fid not in known_films:
                errors.append(f"director:{d.name} references unknown film_id={fid}")

    actor_ids = set()
    for a in ds.actors:
        if a.tmdb_person_id <= 0 or a.tmdb_person_id in actor_ids:
            errors.append(f"duplicate or invalid actor person_id={a.tmdb_person_id}")
        actor_ids.add(a.tmdb_person_id)
        if a.gender != 2:
            errors.append(f"actor:{a.name} has gender={a.gender}, expected 2")
        errors.extend(validate_blurb(a.craft_note, f"actor:{a.tmdb_person_id}:{a.name}"))
        if len(a.essential_film_ids) < 2:
            errors.append(f"actor:{a.name} has fewer than 2 essential films")
        for fid in a.essential_film_ids:
            if fid not in known_films:
                errors.append(f"actor:{a.name} references unknown film_id={fid}")

    actress_ids = set()
    for a in ds.actresses:
        if a.tmdb_person_id <= 0 or a.tmdb_person_id in actress_ids:
            errors.append(f"duplicate or invalid actress person_id={a.tmdb_person_id}")
        actress_ids.add(a.tmdb_person_id)
        if a.gender != 1:
            errors.append(f"actress:{a.name} has gender={a.gender}, expected 1")
        errors.extend(validate_blurb(a.craft_note, f"actress:{a.tmdb_person_id}:{a.name}"))
        if len(a.essential_film_ids) < 2:
            errors.append(f"actress:{a.name} has fewer than 2 essential films")
        for fid in a.essential_film_ids:
            if fid not in known_films:
                errors.append(f"actress:{a.name} references unknown film_id={fid}")

    comp_ids = set()
    for c in ds.composers:
        if c.tmdb_person_id <= 0 or c.tmdb_person_id in comp_ids:
            errors.append(f"duplicate or invalid composer person_id={c.tmdb_person_id}")
        comp_ids.add(c.tmdb_person_id)
        errors.extend(validate_blurb(c.sonic_signature, f"composer:{c.tmdb_person_id}:{c.name}"))
        if len(c.essential_film_ids) < 2:
            errors.append(f"composer:{c.name} has fewer than 2 essential films")
        for fid in c.essential_film_ids:
            if fid not in known_films:
                errors.append(f"composer:{c.name} references unknown film_id={fid}")

    return errors


def load_canon(path: Path | None = None) -> CanonDataset:
    """Load and cache the validated CanonDataset (auto-reloads if file mtime changes)."""
    p = Path(path) if path is not None else DEFAULT_CANON_PATH
    mtime = p.stat().st_mtime
    with _LOCK:
        if _CACHE["dataset"] is not None and _CACHE["path"] == p and _CACHE["mtime"] == mtime:
            return _CACHE["dataset"]
        raw = json.loads(p.read_text(encoding="utf-8"))
        ds = CanonDataset.model_validate(raw)
        _CACHE.update(path=p, mtime=mtime, dataset=ds)
        return ds


def film_lookup(ds: CanonDataset) -> dict[int, FilmStub]:
    """Unified TMDB movie_id -> FilmStub index combining ds.films and ds.film_index."""
    out: dict[int, FilmStub] = {}
    for k, stub in ds.film_index.items():
        if str(k).isdigit():
            out[int(k)] = stub
    for f in ds.films:
        out[f.tmdb_id] = FilmStub(
            tmdb_id=f.tmdb_id,
            title=f.title,
            year=f.year,
            poster_path=f.poster_path,
            director_names=list(f.director_names),
            genres=list(f.genres),
            countries=list(f.countries),
        )
    return out
