"""Documented mapping from TMDB crowd keywords (tier T2) to interpretable concept scores.

This is the free replacement for AI-inferred characteristics. A concept score is *derived from
crowd tags*, so it is labelled "Crowd-derived" in the UI — never presented as fact.

Each concept is a list of regular expressions matched against lower-cased TMDB keyword names
(whole keyword). A film's concept score = 1 - exp(-hits) where hits = number of matching keywords
(so one hit = 0.63, two = 0.86). Genres can contribute via ``GENRE_HINTS`` with weight 0.5.
Edit freely; every change is versioned through ``LEXICON_VERSION``.
"""
from __future__ import annotations

import math
import re

LEXICON_VERSION = "2026-11-07.1"

# lens -> concept -> keyword regexes
CONCEPTS: dict[str, dict[str, list[str]]] = {
    "formal": {
        "long_take": [r"long take", r"one take", r"single take", r"oner", r"real ?time", r"one shot"],
        "nonlinear": [r"nonlinear.*", r"non-linear.*", r"flashback", r"time loop", r"multiple perspectives",
                      r"story within.*story", r"reverse chronology", r"fragmented.*", r"told in flashback"],
        "black_and_white": [r"black and white", r"b&w", r"monochrome"],
        "experimental_form": [r"experimental.*", r"avant-?garde", r"art house", r"arthouse", r"essay film",
                              r"meta ?film", r"metafiction", r"breaking the fourth wall", r"fourth wall",
                              r"anti-?narrative", r"video art", r"structural film"],
        "minimalism": [r"minimalis.*", r"slow cinema", r"contemplative", r"austere", r"one location",
                       r"single location", r"chamber (piece|drama)"],
        "found_footage": [r"found footage", r"mockumentary", r"faux documentary", r"pseudo-?documentary",
                          r"screenlife", r"camcorder"],
        "voice_over": [r"voice ?over", r"narration", r"narrated"],
        "stylized_visuals": [r"neon.*", r"stylized.*", r"visually striking", r"colou?r symbolism",
                             r"expressionis.*", r"split screen", r"stop motion", r"rotoscop.*", r"hand-drawn"],
        "music_driven": [r"musician", r"jazz", r"rock band", r"concert", r"musical", r"synthesizer",
                         r"soundtrack", r"electronic music", r"classical music", r"music"],
    },
    "atmosphere": {
        "dread": [r"dread", r"ominous", r"menac.*", r"foreboding", r"suspenseful", r"tense", r"slow burn",
                  r"psychological horror", r"cosmic horror", r"folk horror", r"atmospheric"],
        "isolation": [r"isolation", r"isolated", r"loneliness", r"lonely", r"solitude", r"recluse", r"hermit",
                      r"stranded", r"remote location", r"cabin in the woods", r"outer space", r"desert"],
        "surreal_dream": [r"surreal.*", r"dream", r"dreams?", r"dreamlike", r"nightmare", r"hallucination.*",
                          r"lucid dream.*", r"absurd.*", r"magic(al)? realism", r"alternate reality",
                          r"parallel (world|universe)", r"reality vs\.? fantasy", r"fever dream"],
        "psychological_unease": [r"paranoia", r"psychological.*", r"mental (illness|breakdown|health)",
                                 r"madness", r"insanity", r"psychosis", r"schizophreni.*", r"identity crisis",
                                 r"split personality", r"gaslighting", r"unreliable narrator", r"disturbing",
                                 r"uncanny", r"claustrophobi.*", r"doppelg.nger", r"double life"],
        "immersion": [r"hypnotic", r"mesmeriz.*", r"sensory", r"trance", r"spiritual", r"transcenden.*",
                      r"cosmic", r"epic", r"visual spectacle", r"journey"],
        "melancholy": [r"melanchol.*", r"somber", r"bleak", r"sad", r"depressing", r"wistful", r"nostalgi.*"],
    },
    "thematic": {
        "tragedy": [r"tragedy", r"tragic.*", r"death of .*", r"dying", r"terminal illness", r"suicide",
                    r"downfall", r"self-destruction"],
        "grief_loss": [r"grief", r"griev.*", r"mourning", r"loss of .*", r"bereavement", r"death of a child",
                       r"widow.*", r"funeral"],
        "obsession": [r"obsession", r"obsessive.*", r"compulsion", r"fixation", r"stalker", r"stalking",
                      r"addiction", r"perfectionis.*", r"ambition"],
        "alienation": [r"alienation", r"outsider", r"misfit", r"existential.*", r"ennui", r"anomie",
                       r"disaffected youth", r"urban (decay|alienation)", r"social isolation"],
        "moral_ambiguity": [r"moral (dilemma|ambiguity|decay|corruption)", r"ambiguous.*", r"antihero",
                            r"anti-hero", r"corruption", r"guilt", r"betrayal", r"redemption", r"sin",
                            r"vigilant.*", r"crime boss", r"double cross"],
        "existential": [r"existential.*", r"meaning of life", r"nihilism", r"mortality", r"faith", r"god",
                        r"afterlife", r"philosophy", r"philosophical", r"religion", r"human condition"],
        "violence_brutality": [r"violence", r"brutal.*", r"gore", r"graphic violence", r"massacre",
                               r"torture", r"revenge", r"serial killer", r"murder", r"extreme violence"],
        "love_romance": [r"love", r"romance", r"romantic.*", r"falling in love", r"love affair",
                         r"unrequited love", r"lovers"],
        "family": [r"family", r"father son relationship", r"mother daughter relationship",
                   r"parent child relationship", r"siblings", r"dysfunctional family", r"coming of age"],
        "humor_warmth": [r"comedy", r"feel-?good", r"heartwarming", r"satire", r"parody", r"dark comedy",
                         r"black comedy", r"absurdist comedy", r"lighthearted", r"whimsical", r"hilarious"],
        "society_power": [r"class (differences|struggle|warfare)", r"capitalism", r"social commentary",
                          r"politics", r"political.*", r"dystopia", r"totalitarian.*", r"wealth", r"poverty",
                          r"racism", r"satire"],
    },
    "intensity": {
        "emotional_intensity": [r"intense", r"harrowing", r"devastat.*", r"emotional.*", r"heartbreaking",
                                r"powerful", r"tearjerker", r"dramatic", r"gut-?wrenching", r"cathartic"],
        "spectacle_action": [r"action hero", r"explosion", r"car chase", r"shootout", r"martial arts",
                             r"heist", r"superhero", r"based on comic", r"blockbuster", r"sequel", r"franchise"],
    },
}

GENRE_HINTS = {
    ("atmosphere", "dread"): ["Horror", "Thriller"],
    ("thematic", "humor_warmth"): ["Comedy", "Family", "Animation"],
    ("intensity", "spectacle_action"): ["Action", "Adventure"],
    ("thematic", "love_romance"): ["Romance"],
    ("formal", "music_driven"): ["Music"],
}

_COMPILED = {(lens, c): re.compile(r"^(?:%s)$" % "|".join(p), re.I)
             for lens, cs in CONCEPTS.items() for c, p in cs.items()}


def concept_names() -> list[tuple[str, str]]:
    return list(_COMPILED)


def score(keywords: list[str], genres: list[str]) -> dict[tuple[str, str], float]:
    kws = [k.lower() for k in keywords]
    out = {}
    for (lens, c), rx in _COMPILED.items():
        hits = sum(1 for k in kws if rx.match(k))
        hits += 0.5 * sum(1 for g in GENRE_HINTS.get((lens, c), []) if g in genres)
        out[(lens, c)] = 1 - math.exp(-hits)
    return out


def evidence(keywords: list[str], lens: str, concept: str) -> list[str]:
    rx = _COMPILED[(lens, concept)]
    return [k for k in keywords if rx.match(k.lower())]
