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
    if c.get("private"):
        v = P.get("private_bonus", 0); s += v
    on = " ".join(str(x) for x in (c.get("tracker"), c.get("source"), *(c.get("also") or []))).lower()
    for name, v in (P.get("tracker_points") or {}).items():       # Cedric: TorrentLeech first for the top releases
        if name.lower() in on:
            s += v; why.append(f"on {name} {v:+.0f}")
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
    top = sorted((c for c in yes if best_dv(c)), key=lambda c: (fmt(c) != "remux", -his_group(c)))
    yes = [c for c in yes if not best_dv(c)]
    return top + lean(yes) + lean([c for c in ranked if id(c) not in ids])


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


def compact(ranked: list[dict], titles: list[str] | None = None, year: int | None = None, lang: str | None = None) -> list[dict]:
    """Cedric's rules (2026-12-17): "not every single film you pick needs to be a large remux", but the smaller films are
    "still looking for 1080 remuxes", and "always take bluray over webdl if available". So for films not marked big:
    a 1080p remux first, then a Blu-ray encode (HDR/DV ahead), then web copies; trusted groups ahead of unknown ones,
    and above COMPACT_GB a copy is only used when nothing smaller is any good. Copies not named exactly after the film go last, as
    they can be another film. Films marked ``big`` skip this."""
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
        if gb > COMPACT_GB or gb < (10 if res == 2160 else 4):
            return None
        w = {"best": 24, "first": 24, "top": 20, "good": 14}.get(tier, 0)
        w += 10 if is_hdr(c) else 0
        w += {"remux": 60, "bluray": 30, "web-dl": 0}.get(src, -5) + (6 if "fixed" in p["extras"] else 0)
        w += 1.5 * math.log2(1 + (c.get("seeders") or 0)) + (4 if c.get("cached") else 0)
        w -= max(0.0, gb - (35 if src == "remux" else 20)) * 1.5 + max(0.0, 8 - gb) * 4 + max(0.0, 6 - gb) * 8
        w -= 10 if c.get("seeders") is not None and c["seeders"] < 2 and not c.get("cached") else 0      # may never finish
        w -= 30 if foreign.search(name) and not re.search(r"(?i)\b(multi|eng|english|dual|original)\b", name) else 0
        w -= 15 if re.search(r"(?i)\bav1\b", name) else 0       # few players handle it without converting
        return w - (20 if re.search(r"[\u0400-\u04ff\u4e00-\u9fff]", name) else 0)      # mostly dubbed copies

    got = [(worth(c), c) for c in ranked]
    top = [c for w, c in sorted((x for x in got if x[0] is not None), key=lambda x: -x[0])]
    ids = {id(c) for c in top}
    rest = [c for c in ranked if id(c) not in ids]      # nothing sensible? the other small ones, then the smallest big one
    big = [c for c in rest if (c.get("size") or 0) > COMPACT_GB * 1e9]
    gone = {id(c) for c in big}
    out = top + [c for c in rest if id(c) not in gone] + sorted(big, key=lambda c: c["size"])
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


def cut_first(ranked: list[dict]) -> list[dict]:
    """Cedric (2026-12-21): "will always want directors cut in all cases". A director's cut that can really be had
    (shared or instant, 1080p or more, not an upscale/AI/dub) goes ahead of every other copy; the order is otherwise kept."""
    def cut(c):
        return (c.get("score") != -math.inf and _CUT.search(c.get("title") or "") and (c.get("res") or 0) >= 1080
                and not _POOR.search(c.get("title") or "")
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


def prefer_instant(ranked: list[dict]) -> list[dict]:
    """When the release picked has to download (say from TorrentLeech) but TorBox already holds the very same release
    under another hash, take the copy TorBox has: it's ready at once, needs none of TorBox's 3 download slots and owes
    no tracker any seeding. Nothing else moves."""
    out = list(ranked)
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
