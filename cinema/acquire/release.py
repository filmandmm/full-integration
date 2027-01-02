"""Parse release names and rank them.

A release name like ``Interstellar.2014.2160p.UHD.BluRay.REMUX.HDR.HEVC.Atmos-FraMeSToRe`` is turned into
resolution / format / group / extras, then scored with the weights in config/release_prefs.json.
Every score comes with the reasons behind it, so the app can show *why* a release was picked.

Keys: on a ranked candidate ``source`` is the indexer or provider it came from ("Knaben", "Prowlarr · TorrentLeech")
and ``format`` is the release type ("remux", "bluray", "web-dl", ...). ``parse()`` still returns the release type
under both keys, for callers that read ``parse(name)["source"]``.
"""
from __future__ import annotations

import math
import re
import time
import unicodedata

from .settings import release_prefs

VIDEO_EXT = (".mkv", ".mp4", ".m2ts", ".avi", ".m4v", ".ts", ".mov", ".wmv")
SUB_EXT = (".srt", ".ass", ".ssa", ".sub", ".idx", ".sup")
FORMATS = ("remux", "bluray", "web-dl", "webrip", "hdtv", "dvd", "cam")
# what follows a dash inside a quality tag ("WEB-DL.x264", "BD-Rip") is not a release group
_NOT_GROUP = {"dl", "rip", "ray", "remux", "x264", "x265", "h264", "h265", "hevc", "avc", "hdr", "dv", "sdr",
              "web", "webdl", "webrip", "bluray", "dts", "ma", "hd", "x", "audio", "sub", "subs", "dual"}
# the first resolution / video-source tag: everything before it (and before the year) is the film's title
_QUALITY_TAG = re.compile(r"(?i)(?<![a-z0-9])(2160p|1080[pi]|720p|576p|480p|4k|uhd|blu-?ray|bdrip|brrip|remux|"
                          r"web-?dl|webrip|web|hdtv|dvdrip|dvd)(?![a-z0-9])")
_YEAR = re.compile(r"(?<!\d)(19[0-9]{2}|20[0-9]{2})(?!\d)")


def fmt(c: dict) -> str | None:
    """A candidate's release type. Ranked candidates carry it as ``format``; older saved ones (and hand-built ones)
    carried it in ``source``, which is only trusted when it is one of the known release types."""
    f = c.get("format")
    if f:
        return f
    s = c.get("source")
    return s if s in FORMATS else None


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def parse(name: str) -> dict:
    n = name or ""
    low = n.lower()
    tok = re.sub(r"[\[\]().,_+]", " ", low)
    out: dict = {"name": n}
    m = re.search(r"\b(2160|1080|720|576|480)[pi]\b", tok)
    out["res"] = int(m.group(1)) if m else (2160 if re.search(r"\b(4k|uhd)\b", tok) else None)
    if re.search(r"\b(bd|uhd|bluray|blu ?ray)?remux\b", tok):
        src = "remux"
    elif re.search(r"\b(bluray|blu[ .-]?ray|bdrip|brrip|bd25|bd50|uhd bluray)\b", tok):
        src = "bluray"
    elif re.search(r"\b(web[ .-]?dl|webdl|amzn|nf|dsnp|atvp|hmax|max|itunes)\b", tok) and not re.search(r"\bwebrip\b", tok):
        src = "web-dl"
    elif re.search(r"\b(webrip|web)\b", tok):
        src = "webrip"
    elif re.search(r"\bhdtv\b", tok):
        src = "hdtv"
    elif re.search(r"\b(dvdrip|dvd|dvd5|dvd9)\b", tok):
        src = "dvd"
    elif re.search(r"\b(cam|hdcam|ts|telesync|hdts|tc|telecine|scr|screener)\b", tok):
        src = "cam"
    else:
        src = None
    out["source"] = src
    out["format"] = src
    ex = []
    if re.search(r"\b(hdr|hdr10|hdr10p|hdr10plus|hlg)\b", low):      # "hdr10+" ends at the 0, so it matches too
        ex.append("hdr")
    if re.search(r"\b(dv|dovi|dolby ?vision)\b", tok):
        ex.append("dv")
    if "atmos" in low:
        ex.append("atmos")
    if "truehd" in low:
        ex.append("truehd")
    if re.search(r"dts[ .-]?(hd|x)", low):
        ex.append("dts-hd")
    if re.search(r"\b(l?pcm|flac)(?![a-z])", low):     # lossless audio besides DTS-HD MA and TrueHD (mono/stereo originals)
        ex.append("lossless")
    if re.search(r"\bav1\b", low):
        ex.append("av1")
    if "imax" in low:
        ex.append("imax")
    if re.search(r"\b(repack\d?|proper)\b", tok):      # a corrected release of the same thing
        ex.append("fixed")
    if "criterion" in low:
        ex.append("criterion")
    out["extras"] = ex
    g = re.search(r"-\s*([A-Za-z0-9][A-Za-z0-9._]{1,24})\s*(?:\.(?:mkv|mp4|avi|m2ts))?\s*(?:\[[^\]]*\])?\s*$", n)
    out["group"] = g.group(1) if g and g.group(1).split(".")[0].lower() not in _NOT_GROUP else None
    y = re.findall(r"(?<!\d)(19[0-9]{2}|20[0-9]{2})(?!\d)", n)
    out["year"] = int(y[0]) if y else None
    out["tv"] = bool(re.search(r"\bs\d{1,2}e\d{1,3}\b|\bs\d{1,2}\b.*\bcomplete\b|\bseason\b", tok))
    return out


def title_matches(release: str, title: str, year: int | None, alt_titles: list[str] | None = None) -> bool:
    """Used for sources searched by text (not by IMDb id): the release must start with the film's title
    and carry the right year (±1, release-year disagreements are common)."""
    r = norm(release)
    p = parse(release)
    if year and p["year"] and abs(int(p["year"]) - int(year)) > 1:
        return False
    for t in [title, *(alt_titles or [])]:
        nt = norm(t)
        if nt and (r.startswith(nt + " ") or r == nt):
            return True
    return False


def _title_end(name: str) -> int | None:
    """Where the film's title stops: at the first resolution/source tag, or else after the last year. ``None`` when
    the name has neither, so nothing in it can be told apart from the title."""
    q = _QUALITY_TAG.search(name)
    if q:
        return q.start()
    ys = list(_YEAR.finditer(name))
    return ys[-1].end() if ys else None


def resolve_group(name: str, prefs: dict | None = None) -> str | None:
    """The release group: the part after the last dash, or, when that isn't a group we know (``x264 DTS FGT``,
    ``[FraMeSToR]``), a known group name found after the title. Words in the title itself (The Lord of the Rings,
    Don, Kings, Simple, Prince, Classic, Criterion) never count as a group."""
    P = prefs or release_prefs()
    p = parse(name)
    known = {x.lower(): x for t in ("best", "first", "top", "good", "avoid") for x in P["groups"].get(t, [])}
    g = p["group"]
    if g and g.lower() in known:
        return known[g.lower()]
    end = _title_end(name or "")
    if end is not None:
        hit = next((w for w in re.findall(r"[A-Za-z0-9]+", name[end:]) if w.lower() in known and len(w) >= 3), None)
        if hit:
            return known[hit.lower()]
    return g


# Points for tags a personal data/state/release_prefs.json written before they existed doesn't list. AV1: the Shield
# can't decode it, so Plex converts it while you watch (it buffers); lossless PCM/FLAC counts like DTS-HD MA and TrueHD.
EXTRA_DEFAULTS = {"av1": -45, "lossless": 3}
_AV1 = re.compile(r"(?i)\bav1\b")


def score(c: dict, prefs: dict | None = None, max_res: int = 2160, max_gb: float = 120) -> tuple[float, list[str]]:
    """Return (score, reasons). Score is -inf for releases that must never be picked."""
    P = prefs or release_prefs()
    p = parse(c.get("title", ""))
    why: list[str] = []
    low = norm(c.get("title", ""))
    words = set(low.split())
    for w in P.get("reject_words", []):
        if (" " in w and w in low) or w in words:
            return -math.inf, [f"rejected: '{w}' in name"]
    if p["tv"]:
        return -math.inf, ["rejected: TV episode/season"]
    if p["res"] and p["res"] > max_res:
        return -math.inf, [f"rejected: {p['res']}p is above your {max_res}p limit"]
    size_gb = (c.get("size") or 0) / 1e9
    if size_gb and size_gb > max_gb:
        return -math.inf, [f"rejected: {size_gb:.0f} GB is above your {max_gb:.0f} GB limit"]
    if size_gb and size_gb < 0.3:
        return -math.inf, ["rejected: too small to be a feature film"]
    s = 0.0
    if p["res"]:
        v = P["resolution"].get(str(p["res"]), 0); s += v; why.append(f"{p['res']}p {v:+.0f}")
    if p["source"]:
        v = P["source"].get(p["source"], 0)
        if v <= -500:
            return -math.inf, ["rejected: cam/telesync"]
        s += v; why.append(f"{p['source']} {v:+.0f}")
    if p["source"] == "web-dl" and p["res"] == 2160 and c.get("size"):
        # Among 4K WEB-DLs, reward higher bitrate (e.g., 19-25 GB over 14 GB) without letting bloated rips or WEB-DLs beat Blu-ray
        gb = (c.get("size") or 0) / 1e9
        if 10 <= gb <= 40:
            v = round(min(14.0, max(0.0, (gb - 12.0) * 1.5)), 1)
            if v:
                s += v; why.append(f"4k web-dl bitrate ({gb:.1f} GB) {v:+.1f}")
    for e in p["extras"]:
        v = P["extras"].get(e, EXTRA_DEFAULTS.get(e, 0)); s += v
        if v:
            why.append(f"{e} {v:+.0f}")
    grp = resolve_group(c.get("title", ""), P)
    g = (grp or "").lower()
    p = {**p, "group": grp}
    if g:
        for tier in ("best", "first", "top", "good", "avoid"):
            if g in {x.lower() for x in P["groups"].get(tier, [])}:
                v = P["group_points"][tier]; s += v; why.append(f"group {p['group']} ({tier}) {v:+.0f}")
                break
    seeds = c.get("seeders")
    if seeds is not None:
        v = P.get("seeders_weight", 3.0) * math.log2(1 + max(0, seeds)); s += v; why.append(f"{seeds} seeders {v:+.1f}")
    if c.get("cached"):
        v = P.get("cached_bonus", 25); s += v; why.append(f"instant on TorBox {v:+.0f}")
    # Where a copy comes from earns nothing (2026-12-21: only the quality matters). private_bonus and tracker_points in
    # an older personal release_prefs.json are ignored.
    return s, why


def rank(cands: list[dict], **kw) -> list[dict]:
    """Score and sort. ``source`` (where it was found) is kept; ``format``, ``res`` and ``group`` come from the name."""
    out = []
    P = kw.get("prefs") or release_prefs()
    for c in cands:
        sc, why = score(c, **kw)
        p = parse(c.get("title", ""))
        c = {**c, "score": sc, "why": why, "res": p["res"], "format": p["format"],
             "group": resolve_group(c.get("title", ""), P)}
        out.append(c)
    out.sort(key=lambda c: (c["score"] != -math.inf, c["score"], c.get("seeders") or 0), reverse=True)
    return out


ASK_GB = 50       # Cedric: ask before getting anything bigger than this, unless it's the copy he always wants (best_dv)
COMPACT_GB = 45   # the most a film loading by itself should take, unless it's marked big
_POOR = re.compile(r"(?i)\bupscal|\bai\b|\b4klight\b|\b\d+ ?fps\b|\bdubbed\b|\b(YTS|PSA|Tigole|QxR|RARBG|YIFY)\b")
LEAN_GB = 42      # above this a film counts as a big one


def is_hdr(c: dict) -> bool:
    """HDR or Dolby Vision. 4K discs are HDR unless the name says SDR, and many remux names leave the tag out; a 4K
    web copy without a tag is not HDR."""
    p = parse(c.get("title", ""))
    if re.search(r"\bsdr\b", (c.get("title") or "").lower()):
        return False
    return bool({"hdr", "dv"} & set(p["extras"])) or (p["res"] == 2160 and p["source"] in ("remux", "bluray"))


def best_dv(c: dict) -> bool:
    """Cedric's rule (2026-12-17): a large 4K Dolby Vision file from a reputable source is always the one to get, whatever
    its size. Large = a remux, or an encode of 20 GB and up (not a whole untouched disc, which Plex handles badly). Reputable = a known good group; being on
    TorrentLeech isn't enough. The groups he named go ahead of the rest, CiNEPHiLES (tier "best") ahead of them all."""
    p, gb = parse(c.get("title", "")), (c.get("size") or 0) / 1e9
    p["group"] = c.get("group") or resolve_group(c.get("title", ""))
    encode = p["source"] == "bluray" and gb >= 20 and re.search(r"\b[xh][ .]?265\b", (c.get("title") or "").lower())
    if p["res"] != 2160 or "dv" not in p["extras"] or not (p["source"] == "remux" or encode):
        return False
    G = release_prefs()["groups"]
    has = {w.lower() for w in (c.get("group"), p["group"]) if w}
    if has & {g.lower() for g in G.get("avoid", [])}:
        return False
    return bool(has & {g.lower() for t in ("best", "first", "top", "good") for g in G.get(t, [])})


def his_group(c: dict) -> int:
    """Groups Cedric named, always ahead of ones he doesn't know: 2 for CiNEPHiLES (they combine the best video and sound
    from every disc, which matters most for older films), 1 for FraMeSToR and EPSiLON, else 0."""
    G, has = release_prefs()["groups"], {w.lower() for w in (c.get("group"), resolve_group(c.get("title", ""))) if w}
    return next((n for n, t in ((2, "best"), (1, "first")) if has & {g.lower() for g in G.get(t, [])}), 0)


def named_remux(c: dict) -> bool:
    """A disc copy from one of the groups the owner named (his_group) that can really be fetched. They go first whatever
    their size, with or without Dolby Vision (2027-01-01): Hardware's CiNEPHiLES remux had the best score by far, but
    at 63 GB and HDR10 only it was put behind a 22 GB re-encode."""
    return (c.get("score") != -math.inf and fmt(c) == "remux" and (c.get("res") or parse(c.get("title", ""))["res"] or 0) >= 1080
            and bool(his_group(c)) and not _POOR.search(c.get("title") or "")
            and (c.get("seeders") is None or c["seeders"] > 0 or bool(c.get("cached"))))


def always(c: dict) -> bool:
    """A copy no size limit holds back, and that the app never stops to ask about."""
    return best_dv(c) or named_remux(c)


def named_first(ranked: list[dict]) -> list[dict]:
    """The named groups' disc copies ahead of every encode and web copy, and of any disc copy that isn't sharper: a 4K
    remux already in front of a 1080p one from a named group stays there. Order is otherwise unchanged."""
    named = [c for c in ranked if named_remux(c)]
    if not named:
        return ranked
    res = lambda c: c.get("res") or 0
    named.sort(key=lambda c: (-res(c), -his_group(c)))
    first = next(i for i, c in enumerate(ranked) if named_remux(c))
    ahead = [c for c in ranked[:first] if fmt(c) == "remux" and res(c) > res(named[0])]
    ids = {id(c) for c in ahead + named}
    return ahead + named + [c for c in ranked if id(c) not in ids]


def hdr_first(ranked: list[dict]) -> list[dict]:
    """Cedric's rule (2026-12-15): never pick a copy without HDR/DV when one with it exists. Copies nobody is sharing,
    from groups on the avoid list, squeezed to under 10 GB, or upscaled/AI/dubbed (_POOR) don't count as existing: an
    upscale tagged HDR beat real Blu-ray remuxes of The Wild Bunch and The Getaway (2026-12-21)."""
    avoid = {g.lower() for g in release_prefs()["groups"].get("avoid", [])}

    def usable(c):
        return (c.get("score") != -math.inf and is_hdr(c) and (c.get("res") or 0) >= 1080
                and not 0 < (c.get("size") or 0) < 10e9 and not _POOR.search(c.get("title") or "") and (c.get("group") or "").lower() not in avoid
                and not _AV1.search(c.get("title") or "")       # an HDR copy the Shield can't play doesn't count either
                and (c.get("seeders") is None or c["seeders"] > 0 or c.get("cached")))
    yes = [c for c in ranked if usable(c)]
    ids = {id(c) for c in yes}
    first = lambda c: best_dv(c) or (c.get("res") == 2160 and named_remux(c))
    top = sorted((c for c in yes if first(c)), key=lambda c: (fmt(c) != "remux", -his_group(c)))
    yes = [c for c in yes if not first(c)]
    rest = named_first(lean(yes) + lean([c for c in ranked if id(c) not in ids]))
    discs = [c for c in top if fmt(c) == "remux"]                  # a 4K encode doesn't pass a named group's 1080p disc copy
    return discs + named_first([c for c in top if fmt(c) != "remux"] + rest)


def lean(ranked: list[dict], limit: float = LEAN_GB) -> list[dict]:
    """Keep very big files rare: when the best release is over ``limit`` GB and a smaller remux or 4K copy exists, the
    smaller one goes first (remuxes, then the rest). The big ones stay behind it as fallbacks. Order is otherwise unchanged."""
    ok = [c for c in ranked if c.get("score") != -math.inf]
    if not ok or (ok[0].get("size") or 0) <= limit * 1e9:
        return ranked
    avoid = {g.lower() for g in release_prefs()["groups"].get("avoid", [])}

    def good(c):
        gb, src = (c.get("size") or 0) / 1e9, fmt(c)
        if not 0 < gb <= limit or not (c.get("seeders") is None or c["seeders"] or c.get("cached")):
            return False
        if src == "remux":
            return (c.get("res") or 0) >= 1080
        # a 4K encode counts too, but not a tiny one: a 4K label on 8 GB looks worse than a big 1080p remux
        return src in ("bluray", "web-dl") and c.get("res") == 2160 and gb >= 10 and (c.get("group") or "").lower() not in avoid

    small = [c for c in ok if good(c)]
    small.sort(key=lambda c: fmt(c) != "remux")
    ids = {id(c) for c in small}
    return small + [c for c in ranked if id(c) not in ids]


_LANGS = {"fr": r"french|truefrench|vff|vof", "de": r"german|ger", "it": r"italian|ita", "es": r"spanish|castellano|esp",
          "pl": r"polish|lektor|pl", "ru": r"rus|russian|dub|mvo|avo"}


def named(release: str, title: str, year: int | None) -> bool:
    """The release is called exactly this: the title, then the year (give or take one). "The Call of the Wild 2020" is not
    The Call (2020), and "On the Rocks 2020" is not Rocks."""
    squash = lambda t: re.sub(r"^(the|an?) ", "", norm(t)).replace(" ", "")
    r, t = squash(release), squash(title)
    if not t or not r.startswith(t):
        return False
    rest = r[len(t):]
    while True:              # "Blade Runner The Final Cut 1982", "Apocalypse Now Redux 1979" are still that film
        m = _EDITION.match(rest)
        if not m:
            break
        rest = rest[m.end():]
    return not year or rest[:4] in {str(int(year) + d) for d in (-1, 0, 1)}


_EDITION = re.compile(r"(the)?(directorscut|directors|finalcut|extended|unrated|remastered|imax|criterion|redux|"
                      r"theatrical|uncut)(edition|version|cut)?")


def compact(ranked: list[dict], titles: list[str] | None = None, year: int | None = None, lang: str | None = None,
            cap_gb: float | None = None, any_size: bool = False) -> list[dict]:
    """Cedric's rules (2026-12-17): "not every single film you pick needs to be a large remux", but the smaller films are
    "still looking for 1080 remuxes", and "always take bluray over webdl if available". So for films not marked big:
    a 1080p remux first, then a Blu-ray encode (HDR/DV ahead), then web copies; trusted groups ahead of unknown ones,
    and above COMPACT_GB a copy is only used when nothing smaller is any good. Copies not named exactly after the film go last, as
    they can be another film. Films marked ``big`` skip this.
    ``cap_gb`` lowers COMPACT_GB for a light copy (tier.LIGHT_GB): a Blu-ray encode then beats a remux that won't fit.
    The named groups' disc copies go first (named_remux): those under the cap, or with ``any_size`` (a film you add
    yourself, not one autopilot picks) every one of them."""
    cap = min(COMPACT_GB, cap_gb) if cap_gb else COMPACT_GB
    foreign = re.compile(r"(?i)\b(" + "|".join(v for k, v in _LANGS.items() if k != lang) + r")\b")
    tiers = {g.lower(): t for t in ("avoid", "good", "top", "first", "best") for g in release_prefs()["groups"].get(t, [])}

    def worth(c):
        name, gb, p = c.get("title") or "", (c.get("size") or 0) / 1e9, parse(c.get("title", ""))
        tier = next((tiers[g] for g in (re.sub(r"\.(mkv|mp4)$", "", (x or "").lower()) for x in (c.get("group"), p["group"])) if g in tiers), None)
        res, src = c.get("res") or 0, fmt(c)
        if c.get("score") == -math.inf or not 2 <= gb or tier == "avoid" or _POOR.search(name):
            return None
        if not (c.get("seeders") is None or c["seeders"] > 0 or c.get("cached")) or res < 1080 or src not in ("remux", "bluray", "web-dl", "webrip"):
            return None
        if gb > cap or gb < (10 if res == 2160 else 4):
            return None
        w = {"best": 24, "first": 24, "top": 20, "good": 14}.get(tier, 0)
        w += 10 if is_hdr(c) else 0
        w += {"remux": 60, "bluray": 30, "web-dl": 0}.get(src, -5) + (6 if "fixed" in p["extras"] else 0)
        w += 1.5 * math.log2(1 + (c.get("seeders") or 0)) + (4 if c.get("cached") else 0)
        w -= max(0.0, gb - min(cap, 35 if src == "remux" else 20)) * 1.5 + max(0.0, 8 - gb) * 4 + max(0.0, 6 - gb) * 8
        w -= 10 if c.get("seeders") is not None and c["seeders"] < 2 and not c.get("cached") else 0      # may never finish
        w -= 30 if foreign.search(name) and not re.search(r"(?i)\b(multi|eng|english|dual|original)\b", name) else 0
        w -= 15 if re.search(r"(?i)\bav1\b", name) else 0       # few players handle it without converting
        return w - (20 if re.search(r"[\u0400-\u04ff\u4e00-\u9fff]", name) else 0)      # mostly dubbed copies

    got = [(worth(c), c) for c in ranked]
    top = [c for w, c in sorted((x for x in got if x[0] is not None), key=lambda x: -x[0])]
    ids = {id(c) for c in top}
    rest = [c for c in ranked if id(c) not in ids]      # nothing sensible? the other small ones, then the smallest big one
    junk = [c for c in rest if _POOR.search(c.get("title") or "") or tiers.get((c.get("group") or "").lower()) == "avoid"]
    big = [c for c in rest if (c.get("size") or 0) > cap * 1e9 and c not in junk]
    gone = {id(c) for c in big + junk}
    # a YIFY or upscaled copy goes after the big good one: a film with only an 80 GB remux worth having gets that
    out = top + [c for c in rest if id(c) not in gone] + sorted(big, key=lambda c: c["size"]) + junk
    lead = [c for c in out if named_remux(c) and (any_size or 0 < (c.get("size") or 0) <= cap * 1e9)]
    lead.sort(key=lambda c: (-(c.get("res") or 0), -his_group(c)))
    ids = {id(c) for c in lead}
    out = lead + [c for c in out if id(c) not in ids]
    return sorted(out, key=lambda c: not any(named(c.get("title") or "", t, year) for t in titles)) if titles else out


def disc_first(ranked: list[dict]) -> list[dict]:
    """Cedric (2026-12-17): "always take bluray over webdl if available". A Blu-ray copy (remux or encode, 1080p or more,
    shared by someone, not from an avoided group) goes ahead of every web copy; the order is otherwise unchanged."""
    avoid = {g.lower() for g in release_prefs()["groups"].get("avoid", [])}

    def disc(c):
        return (c.get("score") != -math.inf and fmt(c) in ("remux", "bluray") and (c.get("res") or 0) >= 1080
                and (c.get("group") or "").lower() not in avoid and (c.get("seeders") is None or c["seeders"] > 0 or c.get("cached")))
    if not any(disc(c) for c in ranked):
        return ranked
    return sorted(ranked, key=lambda c: fmt(c) in ("web-dl", "webrip"))


_CUT = re.compile(r"(?i)\bdirector'?s?[ ._-]*cut\b")
_DUB_PACK = re.compile(r"(?i)\b(dub|dubbed|mvo|dvo|avo|lektor)\b")    # carries dubbed or voiced-over tracks


def cut_first(ranked: list[dict]) -> list[dict]:
    """Cedric (2026-12-21): "will always want directors cut in all cases". A director's cut that can really be had
    (shared or instant, 1080p or more, not an upscale/AI/dub) goes ahead of every other copy; the order is otherwise kept.
    A dub pack ("Dub + MVO + Original Fra") doesn't jump the line: The Wages of Fear (2026-12-23) has no director's cut,
    yet a 1080p re-encode labelled one on a Russian tracker went ahead of the BFI 4K remux of the same full version.
    It stays in the list at its own score."""
    def cut(c):
        return (c.get("score") != -math.inf and _CUT.search(c.get("title") or "") and (c.get("res") or 0) >= 1080
                and not _POOR.search(c.get("title") or "") and not _DUB_PACK.search(c.get("title") or "")
                and (c.get("seeders") is None or c["seeders"] > 0 or c.get("cached")))
    if not any(cut(c) for c in ranked):
        return ranked
    return sorted(ranked, key=lambda c: not cut(c))


def _twin(a: dict, b: dict) -> bool:
    """The same release from two places: the name matches and so does the size (within 2%) when both are known."""
    if norm(a.get("title") or "") != norm(b.get("title") or "") or not norm(a.get("title") or ""):
        return False
    sa, sb = a.get("size") or 0, b.get("size") or 0
    return not (sa and sb) or abs(sa - sb) <= 0.02 * max(sa, sb)


_FORMAT_RANK = {"remux": 5, "bluray": 4, "web-dl": 3, "webrip": 2, "hdtv": 1, "dvd": 1}
_LOSSLESS = {"truehd", "dts-hd", "lossless"}
_OTHER_CUT = re.compile(r"(?i)\b(extended|unrated|uncut|final[ ._-]*cut|redux|imax|theatrical)\b")
_FOREIGN = re.compile(r"(?i)\b(" + "|".join(_LANGS.values()) + r")\b")
_HAS_ENGLISH = re.compile(r"(?i)\b(multi|eng|english|dual|original)\b")
SHARED_WELL = 5   # a public copy needs this many people sharing it before it replaces one that must seed for days


def _tier(c: dict) -> int:
    """4 CiNEPHiLES, 3 FraMeSToR/EPSiLON, 2 top, 1 good, 0 a group we don't know, -1 avoid."""
    has = {w.lower() for w in (c.get("group"), resolve_group(c.get("title", ""))) if w}
    G = release_prefs()["groups"]
    if has & {g.lower() for g in G.get("avoid", [])}:
        return -1
    return next((n for n, t in ((4, "best"), (3, "first"), (2, "top"), (1, "good")) if has & {g.lower() for g in G.get(t, [])}), 0)


def _film(name: str) -> tuple[str, int | None]:
    """The film a release name says it is: its title, squashed, and its year ("Blade Runner 2049 2017 2160p" is blade
    runner 2049, 2017)."""
    q = _QUALITY_TAG.search(name)
    head = name[:q.start()] if q else name
    ys = [m for m in _YEAR.finditer(head) if m.start()]
    title = re.split(r"(?i)\baka\b", head[:ys[-1].start()] if ys else head)[0]
    t = re.sub(r"^(the|an?) ", "", norm(title)).replace(" ", "")
    return re.sub(rf"(?:{_EDITION.pattern})+$", "", t) or t, int(ys[-1].group(1)) if ys else None


def as_good(b: dict, a: dict) -> bool:
    """Is ``b`` at least as good to watch as ``a``? The owner (2026-12-21): where a film comes from doesn't matter, "i want the
    highest quality always". So a copy that is easier to get only replaces another when it gives nothing up: the same
    cut, no lower resolution, HDR and Dolby Vision kept, never a lesser type (remux > Blu-ray > web), no less trusted a
    group, lossless sound kept, and no much smaller file. When a name leaves one of these out, the answer is no."""
    if _twin(a, b):
        return b.get("score") != -math.inf
    ta, tb = a.get("title") or "", b.get("title") or ""
    (fa, ya), (fb, yb) = _film(ta), _film(tb)
    if fa != fb or (ya and yb and abs(ya - yb) > 1):        # "The Call of the Wild" is not The Call
        return False
    pa, pb = parse(ta), parse(tb)
    ea, eb = set(pa["extras"]), set(pb["extras"])
    sa, sb = a.get("size") or 0, b.get("size") or 0
    ma, mb = fmt(a) or pa["format"], fmt(b) or pb["format"]
    if b.get("score") == -math.inf or _POOR.search(tb) or _tier(b) < 0 or ("av1" in eb and "av1" not in ea):
        return False
    cuts = lambda t: {re.sub(r"[ ._-]", "", x.lower()) for x in _OTHER_CUT.findall(t)}
    if bool(_CUT.search(ta)) != bool(_CUT.search(tb)) or cuts(ta) != cuts(tb):
        return False
    if _FOREIGN.search(tb) and not _HAS_ENGLISH.search(tb) and not _FOREIGN.search(ta):      # mostly dubbed copies
        return False
    if (pb["res"] or 0) < (pa["res"] or 0) or _FORMAT_RANK.get(mb, 0) < _FORMAT_RANK.get(ma, 0):
        return False
    if (is_hdr(a) and not is_hdr(b)) or ("dv" in ea and "dv" not in eb):
        return False
    ga, gb = _tier(a), _tier(b)
    if ma == mb == "remux":     # both are the untouched disc: any group we trust will do, bar the ones he named
        ga, gb = (x if x > 2 else min(x, 1) for x in (ga, gb))
    elif ea & _LOSSLESS and not eb & _LOSSLESS and mb != "remux":
        return False
    if gb < ga or not sb or sb < 0.8 * sa:
        return False
    return sb <= max(sa, LEAN_GB * 1e9) or best_dv(b)         # nor does it bring in one of the big files he keeps rare


def _ease(c: dict) -> int:
    """How soon a copy can be here, lowest first: ready on TorBox and owing nobody, ready but private, a public one
    that's well shared (holds one of TorBox's 3 places only while it downloads), then the rest."""
    if c.get("cached"):
        return 1 if c.get("private") and c.get("torrent_url") else 0
    return 2 if not c.get("private") and (c.get("seeders") or 0) >= SHARED_WELL else 3


def easier(ranked: list[dict], best: dict) -> dict | None:
    """The easiest copy to get that is as good as ``best``, or None when nothing easier is."""
    got = [(_ease(c), i) for i, c in enumerate(ranked) if c is not best and _ease(c) < _ease(best) and as_good(c, best)]
    return ranked[min(got)[1]] if got else None


def prefer_instant(ranked: list[dict]) -> list[dict]:
    """When the release picked has to download, or would hold one of TorBox's 3 places while it seeds to a private
    tracker, take a copy that is just as good (as_good) and easier to get, if there is one. The copy it passes stays
    right behind it. Further down the list only the very same release moves up."""
    out = list(ranked)
    if out and out[0].get("score") != -math.inf:
        c = easier(out, out[0])
        if c is not None:
            out.remove(c)
            out.insert(0, c)
    i = 0
    while i < len(out):
        c = out[i]
        if not c.get("cached"):
            j = next((k for k in range(i + 1, len(out)) if out[k].get("cached") and _twin(c, out[k])), None)
            if j is not None:
                out.insert(i, out.pop(j))
        i += 1
    return out


def pick_files(files: list[dict], subtitles: bool = True) -> list[dict]:
    """From a finished torrent's file list choose the main video (largest non-sample) and its subtitles."""
    vids = [f for f in files if str(f.get("name", "")).lower().endswith(VIDEO_EXT) and "sample" not in str(f.get("name", "")).lower()]
    if not vids:
        return []
    main = max(vids, key=lambda f: f.get("size") or 0)
    out = [main]
    if subtitles:
        out += [f for f in files if str(f.get("name", "")).lower().endswith(SUB_EXT)][:20]
    return out


# ------------------------------------------------------------------ the release types Cedric ranked (2026-12-24)
# "1-7 are the main priority, I'd love to avoid 8-10 unless they are brand new 2026/27 release, never anything that says
# AI enhanced or whatever." His list: 1 4K Dolby Vision remux, 2 4K HDR remux, 3 4K Dolby Vision encode, 4 4K HDR encode,
# 5 1080p remux, 6 1080p Blu-ray encode, 7 4K web copy; then 8 1080p web copy, 9 1080p webrip, 10 tiny encodes (YIFY...).
_NEVER = re.compile(r"(?i)\bai[ ._-]*(enhanc|upscal|remaster|restor|generat)\w*|\bupscal\w*|\btopaz\b|\b4klight\b|"
                    r"\bai[ ._-]?(4k|uhd|hd)\b|\benhanced[ ._-]?(by[ ._-]?)?ai\b")


def never(c: dict) -> bool:
    """AI-enhanced or upscaled: never fetched, whatever else is on offer."""
    return bool(_NEVER.search(c.get("title") or ""))


def main_type(c: dict) -> bool:
    """One of types 1-7: a disc copy (remux or Blu-ray encode) at 1080p or 4K, or a 4K web copy. A squeezed encode
    (_POOR groups, or under 4 GB at 1080p / 8 GB at 4K) is type 10, whatever its label."""
    name, src = c.get("title") or "", fmt(c)
    res = c.get("res") or parse(name)["res"] or 0
    gb = (c.get("size") or 0) / 1e9
    if _POOR.search(name) or res < 1080:
        return False
    if src == "remux":
        return True
    if src == "bluray":
        return not 0 < gb < (8 if res >= 2160 else 4)
    return src in ("web-dl", "webrip") and res >= 2160


def brand_new(year) -> bool:
    """Released this year (or, in the first half of a year, last year too): often no disc exists yet, so a web copy
    is the best there is."""
    try:
        y = int(str(year)[:4])
    except (TypeError, ValueError):
        return False
    now = time.localtime()
    return y >= now.tm_year - (1 if now.tm_mon <= 6 else 0)


def main_first(ranked: list[dict], year=None) -> list[dict]:
    """The last word on the order: AI-enhanced copies go, and for a film that isn't brand new, every type 1-7 copy goes
    ahead of every type 8-10 one, which stay only as the very last resort. Order within each part is kept."""
    ranked = [c for c in ranked if not never(c)]
    if brand_new(year):
        return ranked
    return [c for c in ranked if main_type(c)] + [c for c in ranked if not main_type(c)]
