"""Pydantic v2 schemas for the Film Savant & Blindspots vertical slice.

All external TMDB credit responses, cached credit rows, canonical reference datasets,
user mute preferences, and API payloads pass through explicit schema validation here.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CreditStatus = Literal["valid", "partial", "failed"]


# ------------------------------------------------------------------ TMDB raw credit validation

class RawCastMember(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    name: str = ""
    gender: int = 0
    order: int | None = None
    profile_path: str | None = None

    @field_validator("gender", mode="before")
    @classmethod
    def _coerce_gender(cls, v):
        try:
            return int(v) if v is not None else 0
        except (TypeError, ValueError):
            return 0


class RawCrewMember(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    name: str = ""
    job: str = ""
    department: str = ""
    gender: int = 0
    profile_path: str | None = None

    @field_validator("gender", mode="before")
    @classmethod
    def _coerce_gender(cls, v):
        try:
            return int(v) if v is not None else 0
        except (TypeError, ValueError):
            return 0


class RawCredits(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cast: list[RawCastMember] = Field(default_factory=list)
    crew: list[RawCrewMember] = Field(default_factory=list)


class RawGenre(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: int | None = None
    name: str = ""


class RawCountry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    iso_3166_1: str = ""
    name: str = ""


class RawTMDBMovie(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    title: str = ""
    original_title: str = ""
    release_date: str | None = None
    poster_path: str | None = None
    genres: list[RawGenre] = Field(default_factory=list)
    production_countries: list[RawCountry] = Field(default_factory=list)
    vote_average: float | None = None
    vote_count: int | None = None
    runtime: int | None = None
    credits: RawCredits | None = None


# ------------------------------------------------------------------ Cached normalized credits

class PersonRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    name: str = ""
    gender: int = 0
    order: int | None = None
    profile_path: str | None = None


class MovieCreditsRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tmdb_id: int
    status: CreditStatus
    anomalies: list[str] = Field(default_factory=list)
    title: str = ""
    year: int | None = None
    genres: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    poster_path: str | None = None
    directors: list[PersonRef] = Field(default_factory=list)
    lead_actors: list[PersonRef] = Field(default_factory=list)
    lead_actresses: list[PersonRef] = Field(default_factory=list)
    unspecified_leads: list[PersonRef] = Field(default_factory=list)
    original_composers: list[PersonRef] = Field(default_factory=list)
    fetched_at: float = 0.0
    error: str = ""


# ------------------------------------------------------------------ Canonical reference dataset

class CanonFilm(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tmdb_id: int
    canon_rank: int = Field(ge=1)
    title: str = Field(min_length=1)
    year: int = Field(ge=1890, le=2035)
    decade: str = Field(min_length=4)
    director_ids: list[int] = Field(default_factory=list)
    director_names: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    movement: str = ""
    poster_path: str | None = None
    sources: list[str] = Field(default_factory=list)
    craft_significance: str = Field(min_length=25)


class CanonDirector(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tmdb_person_id: int
    canon_rank: int = Field(ge=1)
    name: str = Field(min_length=1)
    profile_path: str | None = None
    nationality: str = Field(min_length=2)
    era: str = Field(min_length=4)
    movement: str = Field(min_length=2)
    craft_signature: str = Field(min_length=25)
    entry_film_id: int
    magnum_opus_id: int
    essential_film_ids: list[int] = Field(default_factory=list)


class CanonPerformer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tmdb_person_id: int
    canon_rank: int = Field(ge=1)
    name: str = Field(min_length=1)
    gender: Literal[1, 2]
    profile_path: str | None = None
    era: str = Field(min_length=4)
    craft_note: str = Field(min_length=25)
    essential_film_ids: list[int] = Field(min_length=2)


class CanonComposer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tmdb_person_id: int
    canon_rank: int = Field(ge=1)
    name: str = Field(min_length=1)
    profile_path: str | None = None
    era: str = Field(min_length=4)
    sonic_signature: str = Field(min_length=25)
    essential_film_ids: list[int] = Field(min_length=2)


class FilmStub(BaseModel):
    """Lightweight metadata for any essential/crash-course film referenced outside the main canon list."""
    model_config = ConfigDict(extra="ignore")

    tmdb_id: int
    title: str = Field(min_length=1)
    year: int | None = None
    poster_path: str | None = None
    director_names: list[str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)


class CanonDataset(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str = Field(min_length=1)
    generated_at: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list)
    films: list[CanonFilm] = Field(default_factory=list)
    directors: list[CanonDirector] = Field(default_factory=list)
    actors: list[CanonPerformer] = Field(default_factory=list)
    actresses: list[CanonPerformer] = Field(default_factory=list)
    composers: list[CanonComposer] = Field(default_factory=list)
    film_index: dict[str, FilmStub] = Field(default_factory=dict)
    genre_baseline: dict[str, float] = Field(default_factory=dict)


# ------------------------------------------------------------------ Preferences & Health

class BlindspotsPrefs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    muted_genres: list[str] = Field(default_factory=list)
    updated_at: float = 0.0


class BlindspotsHealth(BaseModel):
    model_config = ConfigDict(extra="ignore")

    watched_count: int = 0
    cached_credits_count: int = 0
    missing_credits_count: int = 0
    valid_count: int = 0
    partial_count: int = 0
    failed_count: int = 0
    canon_version: str = ""
    canon_counts: dict[str, int] = Field(default_factory=dict)
    last_sync_at: float | None = None
