"""Registry of system capabilities, labelled by what they need.

The app shows this table on its "Data & AI" screen so it is always clear what runs for free.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from ..config import SETTINGS


@dataclass(frozen=True)
class Capability:
    name: str
    cost: str          # "free" | "paid-external"
    where: str         # "local" | "free API" | "external AI"
    active: bool
    description: str


CAPABILITIES = [
    Capability("Letterboxd export + RSS sync", "free", "local / free feed", True,
               "Ratings, diary, reviews, ranked lists; new ratings via your public RSS feed."),
    Capability("TMDB metadata", "free", "free API", True,
               "Credits, runtime, countries, genres, crowd keywords and ratings (non-commercial key)."),
    Capability("Concept lexicon (atmosphere, themes, form)", "free", "local", True,
               "Documented keyword→concept mapping; labelled 'crowd-derived', never stated as fact."),
    Capability("Rating prediction (ridge, boosting, kNN, ensemble)", "free", "local", True,
               "scikit-learn models with held-out validation against simpler baselines."),
    Capability("Confidence intervals (conformal)", "free", "local", True,
               "Calibrated 80% ranges, coverage measured on held-out ratings."),
    Capability("Negative-preference & contradiction analysis", "free", "local", True,
               "Low-rating profiles, near-identical films rated far apart, crowd divergence, drift."),
    Capability("Review sentiment by aspect", "free", "local", True,
               "Your own review sentences + VADER sentiment lexicon (open source)."),
    Capability("Experiments & hypothesis tracking", "free", "local", True,
               "Recommendations chosen to test uncertain findings about your taste."),
    Capability("On-device learning", "free", "your phone", True,
               "Ratings entered in the app update predictions instantly (Gaussian-process residual update)."),
    Capability("Local sentence embeddings (optional)", "free", "local", False,
               "Could replace TF-IDF topics with a small open model run on your own machine. Not installed."),
    Capability("AI-inferred film traits (dread, dream logic, …)", "paid-external", "external AI", False,
               "Would require a usage-billed AI API. NOT ACTIVE. Will never run without your explicit approval."),
    Capability("AI-written explanations / critic-style analysis", "paid-external", "external AI", False,
               "Would require a usage-billed AI API. NOT ACTIVE."),
]


def describe() -> list[dict]:
    return [c.__dict__ for c in CAPABILITIES]


class FeatureProvider(Protocol):
    """Interface for a future plugin that adds per-film features (tier T3 'inferred')."""
    name: str
    cost: str
    def features(self, films: list[dict]) -> dict[int, dict[str, float]]: ...


_PROVIDERS: dict[str, Callable[[], FeatureProvider]] = {}


def register(name: str, factory: Callable[[], FeatureProvider]) -> None:
    _PROVIDERS[name] = factory


def run_provider(name: str, films: list[dict], approve_paid: bool = False) -> dict:
    if name not in SETTINGS.enabled_plugins:
        raise PermissionError(f"plugin '{name}' is not enabled")
    p = _PROVIDERS[name]()
    if p.cost != "free" and not approve_paid:
        raise PermissionError(f"plugin '{name}' is a paid service; refusing to run without explicit approval")
    return p.features(films)
