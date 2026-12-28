"""Your own corrections to the model: rules you set in Profile, plus "bad suggestion" feedback.

The trained model learns from ratings; this layer is the part you steer directly, and it applies at once
(no retrain). A rule names a feature in the same vocabulary the model's traits use:

    genre:Horror · country:IR · decade:197 · lang:ja · kw:prison · concept:atmosphere.melancholy
    person:Béla Tarr · runtime:<120 · runtime:>150

and a weight from -3 to +2. Each step is ``STEP`` stars on the predicted rating; -3 means "never show me this".
Several rules on one film add up, capped at ``CAP`` stars either way. Rules are stored in
``data/state/taste_overrides.json`` and used by the app's lists, the Next picks and Plex autopilot.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid

from .config import PATHS
from .io_utils import backup_path, write_json_atomic

STATE = PATHS.state / "taste_overrides.json"
STEP, CAP = 0.3, 1.2
_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)
_C: dict = {"feat": {}, "adjc": {}}

COUNTRIES = {
    "US": ["american", "united states", "usa", "hollywood"], "GB": ["british", "uk", "english", "united kingdom", "britain"],
    "FR": ["french", "france"], "IT": ["italian", "italy"], "DE": ["german", "germany"], "ES": ["spanish", "spain"],
    "PT": ["portuguese", "portugal"], "JP": ["japanese", "japan"], "KR": ["korean", "south korea", "korea"],
    "CN": ["chinese", "china"], "HK": ["hong kong"], "TW": ["taiwanese", "taiwan"], "IN": ["indian", "india", "bollywood"],
    "IR": ["iranian", "iran", "persian"], "TR": ["turkish", "turkey"], "RU": ["russian", "russia"], "SU": ["soviet", "ussr"],
    "PL": ["polish", "poland"], "HU": ["hungarian", "hungary"], "CZ": ["czech", "czechia"], "RO": ["romanian", "romania"],
    "GR": ["greek", "greece"], "SE": ["swedish", "sweden"], "DK": ["danish", "denmark"], "NO": ["norwegian", "norway"],
    "FI": ["finnish", "finland"], "IS": ["icelandic", "iceland"], "BE": ["belgian", "belgium"], "NL": ["dutch", "netherlands"],
    "AT": ["austrian", "austria"], "CH": ["swiss", "switzerland"], "IE": ["irish", "ireland"], "CA": ["canadian", "canada"],
    "MX": ["mexican", "mexico"], "AR": ["argentine", "argentinian", "argentina"], "BR": ["brazilian", "brazil"],
    "CL": ["chilean", "chile"], "CO": ["colombian", "colombia"], "CU": ["cuban", "cuba"], "AU": ["australian", "australia"],
    "NZ": ["new zealand", "kiwi"], "TH": ["thai", "thailand"], "PH": ["filipino", "philippines"], "SN": ["senegalese", "senegal"],
    "EG": ["egyptian", "egypt"], "IL": ["israeli", "israel"], "PS": ["palestinian", "palestine"], "LB": ["lebanese", "lebanon"],
    "GE": ["georgian", "georgia"], "UA": ["ukrainian", "ukraine"], "RS": ["serbian", "serbia"], "YU": ["yugoslav", "yugoslavia"],
    "ZA": ["south african", "south africa"], "NG": ["nigerian", "nigeria", "nollywood"], "VN": ["vietnamese", "vietnam"],
    "ID": ["indonesian", "indonesia"], "MY": ["malaysian", "malaysia"], "SG": ["singaporean", "singapore"],
}
CNAME = {k: (v[1] if len(v) > 1 else v[0]).title() for k, v in COUNTRIES.items()}
CNAME.update(US="United States", GB="United Kingdom", KR="South Korea", SU="Soviet Union", NZ="New Zealand", CZ="Czechia")
LANGS = {"ja": "Japanese", "ko": "Korean", "fr": "French", "it": "Italian", "de": "German", "es": "Spanish", "pt": "Portuguese",
         "zh": "Chinese", "cn": "Cantonese", "fa": "Persian", "ru": "Russian", "en": "English", "sv": "Swedish", "pl": "Polish",
         "hu": "Hungarian", "tr": "Turkish", "ar": "Arabic", "hi": "Hindi", "th": "Thai", "el": "Greek", "da": "Danish"}
GENRES = ["Action", "Adventure", "Animation", "Comedy", "Crime", "Documentary", "Drama", "Family", "Fantasy", "History",
          "Horror", "Music", "Mystery", "Romance", "Science Fiction", "Thriller", "War", "Western", "TV Movie"]
GENRE_ALIASES = {"sci-fi": "Science Fiction", "scifi": "Science Fiction", "science fiction": "Science Fiction", "doc": "Documentary",
                 "docs": "Documentary", "documentaries": "Documentary", "animated": "Animation", "anime": "Animation",
                 "romcom": "Romance", "musical": "Music", "musicals": "Music", "comedies": "Comedy", "thrillers": "Thriller",
                 "westerns": "Western", "war films": "War", "horror": "Horror", "action": "Action", "crime": "Crime"}

NEG = re.compile(r"\b(less|fewer|no more|stop|avoid|don'?t|do not|not|hate|dislike|tired of|enough|skip|without|never|nothing)\b")
NEVER = re.compile(r"\b(never|no more|ban|block|zero)\b")
POS = re.compile(r"\b(more|love|like|want|prefer|boost|give me|into|lean|favour|favor|obsessed)\b")
STRONG = re.compile(r"\b(love|hate|way more|much more|a lot|lots|really|obsessed|always|so much)\b")


def _now() -> float:
    return time.time()


def _read(p) -> dict:
    """One file's rules. A file that's in use (Windows locks it briefly while it's swapped in) is asked again rather
    than read as empty, because empty rules saved back would wipe every rule you set."""
    for wait in (0.05, 0.2, 0.5, 1.0, None):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                raise ValueError("not a JSON object")
            return d
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def load() -> dict:
    """Your rules. A file damaged by a crash mid-write falls back to its backup; if neither parses, the damaged one is
    copied aside to ``taste_overrides.json.corrupt`` (once) before you start again from no rules, and it's logged."""
    d = {}
    if STATE.exists():
        try:
            d = _read(STATE)
        except FileNotFoundError:
            d = {}
        except OSError as e:          # still locked or unreadable: lists go on without the rules this once, but
            LOG.warning("couldn't read taste rules %s: %s", STATE.name, e)     # nothing may save over them
            d = {"_unreadable": str(e)[:200]}
        except ValueError as e:
            bak = backup_path(STATE)
            try:
                d = _read(bak)
                LOG.warning("taste rules %s are damaged (%s); using the backup %s", STATE.name, e, bak.name)
            except (OSError, ValueError):
                aside = STATE.with_name(STATE.name + ".corrupt")
                if not aside.exists():
                    try:
                        aside.write_bytes(STATE.read_bytes())
                    except OSError:
                        pass
                LOG.warning("taste rules %s are damaged (%s) and no usable backup exists; kept as %s, starting with "
                            "no rules", STATE.name, e, aside.name)
                d = {"_damaged": True}        # autopilot adds nothing on its own until rules are saved again
    d.setdefault("rules", [])
    d.setdefault("notes", [])
    d.setdefault("bad", [])
    d.setdefault("updated", 0)
    return d


def save(d: dict) -> dict:
    if d.get("_unreadable"):
        raise RuntimeError(f"couldn't read your saved taste rules ({d['_unreadable']}); not saving over them, try again")
    d.pop("_damaged", None)
    d["updated"] = _now()
    write_json_atomic(STATE, d, indent=1, ensure_ascii=False, backup=True)   # your rules must survive a crash mid-write
    _C.get("adjc", {}).clear()
    return d


def label_for(key: str) -> str:
    kind, _, v = key.partition(":")
    if kind == "country":
        return CNAME.get(v, v)
    if kind == "lang":
        return LANGS.get(v, v) + " language"
    if kind == "decade":
        return f"{v}0s"
    if kind == "concept":
        return v.split(".", 1)[-1].replace("_", " ").capitalize()
    if kind == "combo":
        return v
    if kind == "lead":
        return f"{v} in a lead role"
    if kind == "runtime":
        return ("under " if v.startswith("<") else "over ") + v[1:] + " min"
    return v


# ---------------------------------------------------------------------------------------------- features
ECC_KW = {"surrealism", "surreal", "absurdism", "absurd humor", "anachronism", "cult film",
          "postmodern", "deadpan", "offbeat", "eccentric", "bizarre", "weird", "psychotronic",
          "acid western", "punk", "punk rock", "magic realism", "grotesque"}
ECC_DIRS = {"Alex Cox", "Alejandro Jodorowsky", "David Lynch", "David Cronenberg", "Terry Gilliam", "Ken Russell", "Guy Maddin",
            "Jim Jarmusch", "Joel Coen", "Lars von Trier", "Sion Sono", "Takashi Miike", "Harmony Korine", "Gregg Araki",
            "Abel Ferrara", "Monte Hellman", "Paul Bartel", "Nicolas Roeg", "Werner Herzog", "Dušan Makavejev",
            "Luis Buñuel", "Shinya Tsukamoto", "Nobuhiko Obayashi", "Quentin Dupieux", "Yorgos Lanthimos", "Ari Aster",
            "Panos Cosmatos", "Jean-Pierre Jeunet", "Richard Kelly", "Spike Jonze", "Michel Gondry", "Wes Anderson",
            "Paul Thomas Anderson", "Robert Altman", "Hal Ashby", "Sam Fuller", "Samuel Fuller", "Seijun Suzuki",
            "Gaspar Noé", "Leos Carax", "Bertrand Blier", "Peter Greenaway", "Derek Jarman", "John Waters", "Frank Henenlotter",
            "Stuart Gordon", "Brian Yuzna", "Bob Rafelson", "Walter Hill", "Sam Raimi", "Robert Downey Sr.", "Mike Judge"}


SCORE_COMPOSERS = {"Michael Small", "Ennio Morricone", "Goblin", "Claudio Simonetti", "Mica Levi", "Jonny Greenwood", "Joe Strummer",
                   "Angelo Badalamenti", "Cliff Martinez", "Tangerine Dream", "Hildur Guðnadóttir", "Colin Stetson",
                   "Daniel Lopatin", "Clint Mansell", "Ryuichi Sakamoto", "Jóhann Jóhannsson", "Bernard Herrmann",
                   "Lalo Schifrin", "Disasterpeace", "Trent Reznor", "Atticus Ross", "Bobby Krlic", "Mark Korven",
                   "Howard Shore", "Vangelis", "John Carpenter", "Fabio Frizzi", "Krzysztof Komeda", "Popol Vuh",
                   "Brian Eno", "Ry Cooder", "Neil Young", "Isaac Hayes", "Curtis Mayfield", "Herbie Hancock", "Quincy Jones",
                   "Giorgio Moroder", "Stelvio Cipriani", "Bruno Nicolai", "Piero Umiliani", "Johnny Jewel", "Ben Salisbury",
                   "Geoff Barrow", "Oneohtrix Point Never", "Hans Zimmer", "Akira Yamaoka", "Yoko Kanno", "Shigeru Umebayashi"}


def features(tmdb_id: int) -> set[str]:
    """Every rule key a film carries (cached until the catalogue changes)."""
    from .nextup import _C as shared, _cat, _lit, details
    cat = _cat()
    if _C.get("feat_t") != shared.get("cat_t"):      # the nightly update rewrote the catalogue: genres and keywords may differ
        _C["feat"], _C["feat_t"] = {}, shared.get("cat_t")
    f = _C["feat"].get(tmdb_id)
    if f is not None:
        return f
    out: set[str] = set()
    c = cat.get(f"m{tmdb_id}")
    if c:
        g, cs, kw = _lit(c.get("genres"), []), _lit(c.get("countries"), []), _lit(c.get("keywords"), [])
        crew, cast = _lit(c.get("crew"), {}), _lit(c.get("cast"), [])
        y = int(str(c.get("year") or c.get("release_date") or 0)[:4] or 0)
        lang, rt = c.get("lang"), c.get("runtime")
        names = [p[1] for role in ("director", "composer", "dop", "editor", "writer") for p in crew.get(role, [])[:3]]
        names += [p[1] for p in cast[:8]]
    else:
        d = details(tmdb_id)
        g, cs, kw, y, lang, rt, names = d.get("g") or [], d.get("c") or [], d.get("kw") or [], d.get("y") or 0, d.get("l"), d.get("rt"), d.get("dir") or []
    out |= {f"genre:{x}" for x in g} | {f"country:{x}" for x in cs} | {f"kw:{x}" for x in kw} | {f"person:{n}" for n in names}
    if "Horror" in g and "Comedy" in g:
        out.add("combo:horror-comedy")
    kl = {str(k).lower() for k in kw}
    # eccentric, genre-bending filmmaking (Walker, Repo Man, Santa Sangre): odd tone, anachronism, satire, cult,
    # or an eccentric auteur behind it
    dirs = {p[1] for p in (crew.get("director") or [])[:2]} if c else set(names[:1])
    if (kl & ECC_KW) or (dirs & ECC_DIRS):
        out.add("combo:eccentric")
    comps = {p[1] for p in (crew.get("composer") or [])[:2]} if c else set()
    if comps & SCORE_COMPOSERS:
        out.add("combo:distinctive-score")
    if set(g) & {"Mystery", "Thriller"} and kl & {"investigation", "private detective", "detective", "conspiracy", "paranoia",
                                                 "missing person", "murder investigation", "mystery", "puzzle", "surveillance",
                                                 "whodunit", "cover-up", "unraveling"}:
        out.add("combo:layered-mystery")
    if ("biography" in kl or "biopic" in kl) and "combo:eccentric" not in out and not set(g) & {"Crime", "Comedy", "Music", "Thriller"}:
        out.add("combo:conventional-biopic")
    if y >= 2000 and (kl & {"superhero", "superhero team", "marvel cinematic universe (mcu)", "dc extended universe (dceu)",
                             "based on comic", "dc universe (dcu)", "superhero teamup"}) and ("superhero" in " ".join(kl) or
                                                                                         kl & {"marvel cinematic universe (mcu)", "dc extended universe (dceu)", "dc universe (dcu)"}):
        out.add("combo:modern-superhero")
    if c:
        out |= {f"lead:{p[1]}" for p in cast[:2] if isinstance(p, (list, tuple))}
    if y:
        out.add(f"decade:{y // 10}")
        if y < 1968:
            out.add("era:pre1968")
    if lang:
        out.add(f"lang:{lang}")
    try:
        rt = int(float(rt)) if rt not in (None, "", "None") else 0
    except (TypeError, ValueError):
        rt = 0
    if rt:
        out.add(f"_rt:{rt}")
    try:
        from . import lexicon
        out |= {f"concept:{k[0]}.{k[1]}" for k, v in lexicon.score(kw, g).items() if v > 0.25}
    except Exception:
        pass
    _C["feat"][tmdb_id] = out
    return out


def _matches(rule_key: str, feats: set[str]) -> bool:
    if rule_key == "concept:intensity.spectacle_action":
        # Keep the training vocabulary intact. Only concrete action tags count for a request.
        from .lexicon import evidence
        tags = [x[3:] for x in feats if x.startswith("kw:")]
        return any(k.lower() not in {"sequel", "franchise", "blockbuster", "based on comic"}
                   for k in evidence(tags, "intensity", "spectacle_action"))
    if rule_key.startswith("runtime:"):
        rt = next((int(x[4:]) for x in feats if x.startswith("_rt:")), None)
        if rt is None:
            return False
        v = rule_key[8:]
        return rt < int(v[1:]) if v[0] == "<" else rt > int(v[1:])
    if rule_key.startswith("person:"):
        return rule_key.lower() in {x.lower() for x in feats if x.startswith("person:")}
    return rule_key in feats


def adjust(tmdb_id: int, d: dict | None = None) -> tuple[float | None, list[str]]:
    """Ordering preference and reasons. None means blocked or reported as bad."""
    d = d or load()
    if any(b.get("id") == tmdb_id for b in d["bad"]):
        return None, ["you said this was a bad suggestion"]
    if not d["rules"]:
        return 0.0, []
    feats = features(tmdb_id)
    matches = [r for r in d["rules"] if _matches(r["key"], feats)]
    for r in matches:
        if r["w"] <= -3:
            return None, [f"you never want {r['label']}"]

    # The layered tag requires Mystery or Thriller. Pair it with the strongest overlapping
    # request in the same direction. Preserve independent genre choices and opposing requests.
    layered = next((r for r in matches if r["key"] == "combo:layered-mystery"), None)
    if layered:
        genre = max((r for r in matches if r["key"] in {"genre:Mystery", "genre:Thriller"}
                     and r["w"] * layered["w"] > 0), key=lambda r: abs(r["w"]), default=None)
        if genre:
            matches.remove(genre if abs(layered["w"]) >= abs(genre["w"]) else layered)
    delta = STEP * sum(r["w"] for r in matches)
    why = [f"You asked for {'more' if r['w'] > 0 else 'less'} {r['label']}." for r in matches]
    return max(-CAP, min(CAP, delta)), why


def pool_adjustments(ids: list[int]) -> dict:
    """{id: [delta, why]} for every pool film a rule touches, and the ids that are blocked (cached per rule set)."""
    d = load()
    from .nextup import _C as shared, _cat
    _cat()                                # notices a rewritten catalogue
    # every id counts: lists that share a length and a first film used to get each other's blocked films
    sig = (d["updated"], hash(tuple(ids)), shared.get("cat_t"))
    cache = _C.setdefault("adjc", {})
    if sig in cache:
        return cache[sig]
    adj, blocked, hits = {}, [], {r["id"]: 0 for r in d["rules"]}
    if d["rules"] or d["bad"]:
        for i in ids:
            if d["rules"]:
                fs = features(int(i))
                for r in d["rules"]:
                    if _matches(r["key"], fs):
                        hits[r["id"]] += 1
            dv, why = adjust(int(i), d)
            if dv is None:
                blocked.append(int(i))
            elif dv:
                adj[int(i)] = [round(dv, 2), why[:3]]
    try:                                  # your discovery guide: ranked picks get a lift and their rationale, its avoid list a drop
        from . import guide
        G, bl = guide.load(), set(blocked)
        for i in ids:
            i = int(i)
            b = guide.bonus(i)
            if b and i not in bl:
                dv, why = adj.get(i, [0.0, []])
                note = ("Discovery guide: " + G["recs"][i]["why"]) if b > 0 else ("Guide says skip: " + G["avoid"][i]["why"])
                adj[i] = [round(dv + b, 2), [note] + list(why)[:2]]
    except Exception:
        pass
    if len(cache) > 8:
        cache.clear()
    cache[sig] = {"adj": adj, "blocked": blocked, "hits": hits}
    return cache[sig]


def blame_options(tmdb_id: int) -> list[dict]:
    """What you can blame for a bad suggestion: its director and leads, genres, country, decade, length, moods."""
    from .nextup import _cat, _lit
    c = _cat().get(f"m{tmdb_id}") or {}
    crew, cast = _lit(c.get("crew"), {}), _lit(c.get("cast"), [])
    out = [{"key": f"person:{p[1]}", "label": p[1], "kind": "director"} for p in crew.get("director", [])[:2]]
    out += [{"key": f"person:{p[1]}", "label": p[1], "kind": "composer"} for p in crew.get("composer", [])[:1]]
    out += [{"key": f"person:{p[1]}", "label": p[1], "kind": "actor"} for p in cast[:2]]
    f = features(tmdb_id)
    for pre, kind in (("genre:", "genre"), ("country:", "country"), ("lang:", "language"), ("decade:", "era"), ("concept:", "mood/theme")):
        out += [{"key": k, "label": label_for(k), "kind": kind} for k in sorted(f) if k.startswith(pre) and k != "lang:en"]
    rt = next((int(x[4:]) for x in f if x.startswith("_rt:")), 0)
    if rt >= 130:
        out.append({"key": f"runtime:>{(rt - 10) // 10 * 10}", "label": f"over {(rt - 10) // 10 * 10} min", "kind": "length"})
    return out


# ---------------------------------------------------------------------------------------------- editing
def rule_of(key: str) -> dict | None:
    return next((r for r in load()["rules"] if r["key"].lower() == key.lower()), None)


def add_rule(key: str, w: int, label: str = "", why: str = "", src: str = "you") -> dict:
    w = max(-3, min(2, int(w)))
    with _LOCK:
        d = load()
        d["rules"] = [r for r in d["rules"] if r["key"].lower() != key.lower()]
        if w:
            d["rules"].insert(0, {"id": uuid.uuid4().hex[:8], "key": key, "label": label or label_for(key), "w": w,
                                  "why": why[:300], "src": src, "t": _now()})
        return save(d)


def remove_rule(rid: str) -> dict:
    with _LOCK:
        d = load()
        d["rules"] = [r for r in d["rules"] if r["id"] != rid]
        return save(d)


def report_bad(tmdb_id: int, title: str, why: str, keys: list[dict]) -> dict:
    """A bad suggestion: the film leaves your lists, and each feature you blamed becomes a "less" rule."""
    with _LOCK:
        d = load()
        d["bad"] = [b for b in d["bad"] if b.get("id") != tmdb_id]
        d["bad"].insert(0, {"id": int(tmdb_id), "t": title, "why": (why or "")[:400], "blamed": [k.get("label") for k in keys], "at": _now()})
        save(d)
    for k in keys:
        cur = next((r for r in load()["rules"] if r["key"].lower() == k["key"].lower()), None)
        w = max(-2, (cur["w"] if cur else 0) - 1)
        add_rule(k["key"], w, k.get("label", ""), why or f"bad suggestion: {title}", "bad suggestion")
    return load()


def unbad(tmdb_id: int) -> dict:
    with _LOCK:
        d = load()
        d["bad"] = [b for b in d["bad"] if b.get("id") != tmdb_id]
        return save(d)


def reset() -> dict:
    with _LOCK:
        return save({"rules": [], "notes": [], "bad": []})


# ---------------------------------------------------------------------------------------------- plain words
def _people_names() -> list[str]:
    if _C.get("names"):
        return _C["names"]
    names: set[str] = set()
    try:
        b = json.loads(PATHS.bundle.read_text(encoding="utf-8"))
        names |= {r["name"] for rows in (b.get("people") or {}).values() for r in rows}
        names |= {m["name"] for m in (b.get("pantheon") or {}).get("members", [])}
    except Exception:
        pass
    try:
        from .nextup import _cat, _lit
        for c in _cat().values():
            crew = _lit(c.get("crew"), {})
            for role in ("director", "composer", "dop"):
                names |= {p[1] for p in crew.get(role, [])[:2]}
    except Exception:
        pass
    _C["names"] = sorted((n for n in names if len(n) >= 6 and " " in n), key=len, reverse=True)
    return _C["names"]


def _concepts() -> dict[str, str]:
    try:
        from . import lexicon
        keys = lexicon.score([], []).keys()
        return {k[1].replace("_", " "): f"concept:{k[0]}.{k[1]}" for k in keys}
    except Exception:
        return {}


def parse(text: str) -> list[dict]:
    """Turn sentences like "more Iranian cinema, less horror, never anything over 3 hours" into rules."""
    out: list[dict] = []
    people = None
    for clause in re.split(r"[.;\n]|,|\bbut\b|\band\b(?= (?:less|more|no|never|not|avoid|fewer))", text.lower()):
        cl = clause.strip()
        if len(cl) < 3:
            continue
        neg, pos = bool(NEG.search(cl)), bool(POS.search(cl))
        if not neg and not pos:
            continue
        w = -3 if NEVER.search(cl) else (-2 if STRONG.search(cl) else -1) if neg else (2 if STRONG.search(cl) else 1)
        found: list[tuple[str, str]] = []
        m = re.search(r"(under|less than|shorter than|below|over|more than|longer than|above)\s+(\d+(?:\.\d+)?)\s*(h|hour|hours|min|mins|minutes)?", cl)
        if m:
            n = float(m.group(2)) * (60 if (m.group(3) or "").startswith("h") or float(m.group(2)) < 5 else 1)
            under = m.group(1) in ("under", "less than", "shorter than", "below")
            # "less of films over 3 hours" -> penalise >180; "more films under 2 hours" -> boost <120
            found.append((f"runtime:{'<' if under else '>'}{int(n)}", f"{'under' if under else 'over'} {int(n)} min"))
        elif re.search(r"\b(long|slow|epic)\s+(films|movies|ones)\b", cl):
            found.append(("runtime:>150", "over 150 min"))
        elif re.search(r"\b(short|shorter)\s+(films|movies|ones)\b", cl):
            found.append(("runtime:<100", "under 100 min"))
        for code, words in COUNTRIES.items():
            if any(re.search(rf"\b{re.escape(wd)}\b", cl) for wd in words):
                found.append((f"country:{code}", CNAME.get(code, code)))
        for dm in re.finditer(r"\b(?:(19|20)?(\d)0)'?s\b", cl):
            cent = dm.group(1) or ("20" if dm.group(2) in "012" else "19")
            found.append((f"decade:{cent}{dm.group(2)}", f"{cent}{dm.group(2)}0s"))
        for g in GENRES:
            if re.search(rf"\b{re.escape(g.lower())}s?\b", cl):
                found.append((f"genre:{g}", g))
        for a, g in GENRE_ALIASES.items():
            if re.search(rf"\b{re.escape(a)}\b", cl) and (f"genre:{g}", g) not in found:
                found.append((f"genre:{g}", g))
        for lab, key in _concepts().items():
            if len(lab) > 3 and re.search(rf"\b{re.escape(lab)}\b", cl):
                found.append((key, lab.capitalize()))
        if people is None:
            people = _people_names()
        for nm in people:
            if nm.lower() in cl and re.search(rf"(?<!\w){re.escape(nm.lower())}(?!\w)", cl):
                found.append((f"person:{nm}", nm))
                cl = cl.replace(nm.lower(), " ")
        seen = set()
        for key, lab in found:
            if key not in seen:
                seen.add(key)
                out.append({"key": key, "label": lab, "w": w, "why": clause.strip()})
    return out


def add_text(text: str) -> tuple[dict, list[dict]]:
    rules = parse(text)
    for r in rules:
        add_rule(r["key"], r["w"], r["label"], r["why"], "your words")
    with _LOCK:
        d = load()
        d["notes"].insert(0, {"text": text[:600], "at": _now(), "rules": [r["label"] for r in rules]})
        d["notes"] = d["notes"][:50]
        save(d)
    return load(), rules
