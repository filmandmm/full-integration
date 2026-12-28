"""Deterministic integrity tests for the versioned canonical reference dataset (`data/canon_reference.json`)."""
from __future__ import annotations

from cinema.blindspots.canon import DEFAULT_CANON_PATH, load_canon, validate_canon_dataset


def test_canon_reference_dataset_exists_and_passes_strict_validation():
    assert DEFAULT_CANON_PATH.exists(), f"missing {DEFAULT_CANON_PATH}"
    ds = load_canon(DEFAULT_CANON_PATH)
    errors = validate_canon_dataset(ds, strict_counts=True)
    assert errors == [], f"Canon validation errors: {errors[:10]}"

    assert len(ds.films) >= 900
    assert len(ds.directors) >= 250
    assert len(ds.actors) >= 150
    assert len(ds.actresses) >= 150
    assert len(ds.composers) >= 110
    assert ds.genre_baseline, "genre_baseline must be populated"
    assert all(a.gender == 2 for a in ds.actors)
    assert all(a.gender == 1 for a in ds.actresses)
