"""English subtitles for foreign-language films.

After a film lands in the Plex folder, Plex itself is asked what the file holds (it reads embedded subtitle
tracks when it scans). If the film's original language isn't English and there is no English subtitle, embedded
or beside the file, one is fetched from OpenSubtitles.com and saved as ``<video name>.en.srt`` next to the
video, where Plex picks it up on the next scan.

OpenSubtitles needs a free API key (OPENSUBTITLES_API_KEY). A username and password raise the daily download
limit (anonymous keys get a handful a day). Matching prefers, in order: the file's own hash (an exact match for
that release), the release name, then the most-downloaded subtitle; hearing-impaired versions come last.
"""
from __future__ import annotations

import logging
import os
import re
import struct
import time
from pathlib import Path

from .http import request
from .settings import AcquireSettings

LOG = logging.getLogger(__name__)

API = "https://api.opensubtitles.com/api/v1"
UA = "cinema-intelligence v0.2"
VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv", ".mpg", ".mpeg"}
EN_SUB = re.compile(r"\.(en|eng|english)(\.(sdh|hi|forced|cc))?\.(srt|ass|ssa|vtt|sub)$", re.I)


def movie_hash(path: str | Path) -> str:
    """OpenSubtitles hash: file size + the 64-bit sums of the first and last 64 KiB."""
    p = Path(path)
    size = p.stat().st_size
    if size < 131072:
        raise ValueError("file too small to hash")
    h = size
    with p.open("rb") as f:
        for off in (0, max(0, size - 65536)):
            f.seek(off)
            for (v,) in struct.iter_unpack("<Q", f.read(65536)):
                h = (h + v) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def original_language(tmdb_id: int) -> str | None:
    """From the committed film catalog when it has the film (no network), else from TMDB."""
    try:
        from .jobs import _catalog
        lang = (_catalog().get(f"m{tmdb_id}") or {}).get("lang")
        if lang:
            return lang
    except Exception as e:
        LOG.debug("catalog language lookup for %s failed: %s", tmdb_id, e)
    try:
        from ..tmdb import TMDB
        return (TMDB().get(f"/movie/{tmdb_id}") or {}).get("original_language")
    except Exception:
        return None


def has_english_file(video: Path) -> bool:
    stem = video.stem.lower()
    for f in video.parent.iterdir():
        n = f.name.lower()
        if n.startswith(stem) and EN_SUB.search(n):
            return True
    return False


class OpenSubtitles:
    def __init__(self, key: str, user: str = "", password: str = ""):
        self.h = {"Api-Key": key, "User-Agent": UA}
        self.base = API
        if user and password:
            try:
                r = request("POST", f"{API}/login", headers=self.h, json_body={"username": user, "password": password})
                if r and r.get("token"):
                    self.h["Authorization"] = f"Bearer {r['token']}"
                    if r.get("base_url"):
                        self.base = f"https://{r['base_url']}/api/v1"
            except Exception as e:   # anonymous still works, with a lower daily limit
                LOG.warning("OpenSubtitles login failed, searching anonymously (lower daily limit): %s", e)

    def search(self, imdb: str | None, tmdb: int | None, mhash: str | None) -> list[dict]:
        p = {"languages": "en", "type": "movie", "order_by": "download_count"}
        if imdb:
            p["imdb_id"] = int(re.sub(r"\D", "", imdb))
        elif tmdb:
            p["tmdb_id"] = tmdb
        if mhash:
            p["moviehash"] = mhash
        return ((request("GET", f"{self.base}/subtitles", params=p, headers=self.h) or {}).get("data")) or []

    def download(self, file_id: int) -> bytes:
        r = request("POST", f"{self.base}/download", headers=self.h, json_body={"file_id": file_id}) or {}
        if not r.get("link"):
            raise RuntimeError(f"OpenSubtitles gave no download link: {r}")
        return request("GET", r["link"], raw=True, timeout=60)


def _tokens(s: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if len(t) > 1}


def best(results: list[dict], release_name: str) -> dict | None:
    rel = _tokens(release_name)

    def key(r):
        a = r.get("attributes") or {}
        overlap = len(rel & _tokens(a.get("release") or "")) / (len(rel) or 1)
        return (bool(a.get("moviehash_match")), not a.get("hearing_impaired"), round(overlap, 1),
                a.get("download_count") or 0)
    ok = [r for r in results if ((r.get("attributes") or {}).get("files") or [])]
    return max(ok, key=key) if ok else None


def _same_film(r: dict, imdb: str | None, tmdb: int | None) -> bool:
    """OpenSubtitles sometimes returns subtitles filed under the wrong film: keep only ones for this film."""
    fd = (r.get("attributes") or {}).get("feature_details") or {}
    if imdb and fd.get("imdb_id"):
        return int(fd["imdb_id"]) == int(re.sub(r"\D", "", imdb))
    if tmdb and fd.get("tmdb_id"):
        return int(fd["tmdb_id"]) == int(tmdb)
    return False


# languages to translate from when no English exists, best machine-translation quality first
PIVOT = ["it", "es", "fr", "pt-BR", "pt-PT", "de", "nl", "sv", "da", "no", "ro", "pl", "cs", "ru"]


MYMEMORY = "https://api.mymemory.translated.net/get"
BATCH_BYTES = 450                   # MyMemory refuses a query over 500 bytes (UTF-8)
_SEP = "\n"


def _cues(text: str) -> list[list[str]]:
    return [b.splitlines() for b in re.split(r"\r?\n\r?\n", text.strip())]


def _argos(lang: str):
    """A local, offline translator (argostranslate, optional) from ``lang`` to English, or None."""
    try:
        import argostranslate.translate as at        # noqa: PLC0415  (optional dependency)
    except Exception:
        return None
    try:
        langs = {x.code: x for x in at.get_installed_languages()}
        if lang in langs and "en" in langs:
            tr = langs[lang].get_translation(langs["en"])
            if tr:
                return tr.translate
    except Exception:
        return None
    return None


def _mymemory(q: str, lang: str, log) -> str | None:
    r = request("GET", MYMEMORY, params={"q": q, "langpair": f"{lang}|en"}, timeout=30) or {}
    tr = (r.get("responseData") or {}).get("translatedText")
    if r.get("responseStatus") not in (200, "200") or not tr or "MYMEMORY WARNING" in tr.upper():
        log(f"translation stopped: {(tr or r.get('responseDetails') or 'no answer')[:120]}")
        return None
    return tr


def _batches(bodies: list[str], limit: int = BATCH_BYTES) -> list[list[str]]:
    """Group cue texts into queries under ``limit`` bytes, one cue per line."""
    out, cur, size = [], [], 0
    for b in bodies:
        n = len(b.encode("utf-8")) + 1
        if cur and size + n > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(b)
        size += n
    if cur:
        out.append(cur)
    return out


def translate_srt(text: str, src: str, log=print) -> str | None:
    """Machine-translate an .srt to English. Uses argostranslate when it is installed with this language (offline,
    unlimited); otherwise MyMemory (free, no key, a few thousand characters a day), sending many cues per request in
    batches under its size limit instead of one request per cue. A batch that comes back with the wrong number of
    lines is retried cue by cue, so timing never drifts."""
    lang = src.split("-")[0]
    blocks = _cues(text)
    bodies = []
    for lines in blocks:
        if len(lines) >= 3 and "-->" in lines[1]:
            body = " / ".join(l.strip() for l in lines[2:] if l.strip())
            if body and body not in bodies:
                bodies.append(body)
    tr: dict[str, str] = {}
    local = _argos(lang)
    if local:
        log(f"translating {len(bodies)} lines offline with argostranslate ({lang} to en)")
        for b in bodies:
            try:
                tr[b] = local(b)
            except Exception as e:
                log(f"offline translation failed ({e}); using MyMemory")
                tr.clear()
                break
    if len(tr) < len(bodies):
        todo = [b for b in bodies if b not in tr]
        for batch in _batches([b[:BATCH_BYTES // 2] if len(b.encode("utf-8")) > BATCH_BYTES else b for b in todo]):
            got = _mymemory(_SEP.join(batch), lang, log)
            if got is None:
                return None
            parts = got.split(_SEP)
            if len(parts) != len(batch):              # the translator merged or split lines: do this batch one by one
                parts = []
                for b in batch:
                    one = _mymemory(b, lang, log)
                    if one is None:
                        return None
                    parts.append(one)
                    time.sleep(0.3)
            for b, t in zip(batch, parts):
                tr[b] = t.strip()
            time.sleep(0.3)
        for b in todo:                                # long cues were trimmed to fit: map them back by prefix
            if b not in tr:
                tr[b] = tr.get(b[:BATCH_BYTES // 2], b)
    out = []
    for lines in blocks:
        if len(lines) >= 3 and "-->" in lines[1]:
            body = " / ".join(l.strip() for l in lines[2:] if l.strip())
            lines = lines[:2] + [x.strip() for x in tr.get(body, body).split(" / ")]
        out.append("\n".join(lines))
    return "\n\n".join(out) + "\n"


def fetch_english(s: AcquireSettings, video: Path, imdb: str | None, tmdb: int | None,
                  release_name: str = "", log=print) -> Path | None:
    """Fetch an English .srt for ``video`` and save it beside it. Returns the path, or None.

    1. an English subtitle from OpenSubtitles (exact file match > release name > most downloaded);
    2. if no English one exists, a subtitle in another language, machine-translated to English and saved as
       ``<video>.en.srt`` (the log says so); the one made for the same release is chosen, so the timing fits."""
    if not s.opensubtitles_key:
        log("English subtitles needed, but OPENSUBTITLES_API_KEY isn't set in .env")
        return None
    os_ = OpenSubtitles(s.opensubtitles_key, s.opensubtitles_user, s.opensubtitles_password)
    try:
        mh = movie_hash(video)
    except Exception:
        mh = None
    res = [r for r in os_.search(imdb, tmdb, mh) if _same_film(r, imdb, tmdb)]
    if not res and mh:
        res = [r for r in os_.search(imdb, tmdb, None) if _same_film(r, imdb, tmdb)]
    dest = video.with_name(video.stem + ".en.srt")
    b = best(res, release_name or video.stem)
    if b:
        a = b["attributes"]
        dest.write_bytes(os_.download(a["files"][0]["file_id"]))
        how = "exact match for this file" if a.get("moviehash_match") else f"release '{a.get('release') or '?'}'"
        log(f"English subtitles saved ({how}): {dest.name}")
        return dest
    # no English subtitle exists anywhere: translate the best other-language one
    allp = {"type": "movie", "order_by": "download_count"}
    if imdb:
        allp["imdb_id"] = int(re.sub(r"\D", "", imdb))
    elif tmdb:
        allp["tmdb_id"] = tmdb
    other = [r for r in ((request("GET", f"{os_.base}/subtitles", params=allp, headers=os_.h) or {}).get("data") or [])
             if _same_film(r, imdb, tmdb) and (r["attributes"].get("language") in PIVOT) and r["attributes"].get("files")]
    if not other:
        log("no English subtitles exist for this film, and none in a language that can be translated")
        return None
    rel = _tokens(release_name or video.stem)
    other.sort(key=lambda r: (bool(r["attributes"].get("moviehash_match")),
                              round(len(rel & _tokens(r["attributes"].get("release") or "")) / (len(rel) or 1), 1),
                              -PIVOT.index(r["attributes"]["language"]), r["attributes"].get("download_count") or 0),
               reverse=True)
    a = other[0]["attributes"]
    raw = os_.download(a["files"][0]["file_id"])
    text = None
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    log(f"no English subtitles exist; translating the {a['language']} ones ('{a.get('release')}') to English")
    en = translate_srt(text or "", a["language"], log=log)
    if not en:
        return None
    dest.write_text(en, encoding="utf-8")
    log(f"English subtitles saved (machine-translated from {a['language']}): {dest.name}")
    return dest


def plex_has_english(plex, rating_key: str) -> bool | None:
    """Does Plex see an English subtitle (embedded or sidecar) on this item? None if it can't tell yet."""
    try:
        d = plex._get(f"/library/metadata/{rating_key}") or {}
        m = ((d.get("MediaContainer") or {}).get("Metadata") or [{}])[0]
        streams = [st for md in m.get("Media", []) for pt in md.get("Part", []) for st in pt.get("Stream", [])]
        if not streams:
            return None
        return any(st.get("streamType") == 3 and (st.get("languageCode") in ("eng", "en")
                   or (st.get("language") or "").lower() == "english") for st in streams)
    except Exception:
        return None


def ensure_english(s: AcquireSettings, plex, section: str, film: dict, video: Path, release_name: str = "",
                   log=print, wait: float = 180) -> str:
    """The whole check for one film after it has been saved. Returns a short status for the job log."""
    lang = film.get("original_language") or original_language(film["tmdb"])
    if lang in (None, "en"):
        return "English-language film: no subtitles needed" if lang == "en" else "language unknown: skipped subtitles"
    if has_english_file(video):
        return "English subtitles came with the release"
    emb = film.get("embedded_english")
    if emb is None:            # look inside the file first: no need to wait for Plex's scan to say so
        from . import probe
        info = probe.inspect(video)
        emb = bool(info and info.get("english_subs"))
    if emb:
        return "English subtitles are embedded in the file"
    # ask Plex (it reads embedded tracks while scanning); give the scan a moment to finish
    t0, verdict = time.time(), None
    from .plex import plex_path
    fpath = plex_path(str(video.parent), getattr(s, "movies_dir", "") or str(video.parent),
                      getattr(s, "plex_path_as_seen_by_plex", "")) + "/" + video.name
    while time.time() - t0 < wait:
        hit = None
        if section:            # by the file itself first: a title Plex spells differently mustn't cost the full wait
            try:
                hit = plex.by_file(section, fpath)
            except Exception:
                hit = None
            hit = hit or plex.find(section, film["tmdb"], film.get("imdb"), film["title"], film.get("year"))
        if hit:
            verdict = plex_has_english(plex, hit["key"])
            if verdict is not None:
                break
        time.sleep(10)
    if verdict:
        return "English subtitles are embedded in the file"
    got = fetch_english(s, video, film.get("imdb"), film["tmdb"], release_name, log=log)
    return f"English subtitles added: {got.name}" if got else "no English subtitles found"


def sweep(s: AcquireSettings, only: str = "", dry_run: bool = False, log=print) -> dict:
    """Go through the Plex movie libraries; for every foreign-language film without English subtitles, fetch
    them. ``only`` limits it to titles containing that text."""
    from .plex import Plex
    plex = Plex(s.plex_url, s.plex_token)
    out = {"checked": 0, "needed": 0, "added": 0, "missing": []}
    for sec in [x for x in plex.sections() if x["type"] == "movie"]:
        d = plex._get(f"/library/sections/{sec['id']}/all", type=1, includeGuids=1) or {}
        for m in (d.get("MediaContainer") or {}).get("Metadata", []):
            if only and only.lower() not in (m.get("title") or "").lower() and only.lower() not in (m.get("originalTitle") or "").lower():
                continue
            out["checked"] += 1
            guids = {g.get("id", "").split("://")[0]: g.get("id", "").split("://")[-1] for g in m.get("Guid", [])}
            tmdb = int(guids["tmdb"]) if guids.get("tmdb", "").isdigit() else None
            lang = original_language(tmdb) if tmdb else None
            if lang in (None, "en") or plex_has_english(plex, m["ratingKey"]):
                continue
            parts = [pt for md in m.get("Media", []) for pt in md.get("Part", [])]
            video = Path(parts[0]["file"]) if parts and parts[0].get("file") else None
            if not video or not video.exists() or has_english_file(video):
                continue
            out["needed"] += 1
            log(f"{m.get('title')} ({m.get('year')}) [{lang}]: no English subtitles")
            if dry_run:
                continue
            try:
                got = fetch_english(s, video, guids.get("imdb"), tmdb, video.stem, log=lambda x: log("  " + x))
            except Exception as e:
                got = None
                log(f"  failed: {e}")
            if got:
                out["added"] += 1
                plex.scan(sec["id"], str(video.parent))
            else:
                out["missing"].append(m.get("title"))
            time.sleep(1)
    return out


def main_video(folder: Path) -> Path | None:
    vids = [f for f in folder.iterdir() if f.suffix.lower() in VIDEO] if folder.is_dir() else []
    return max(vids, key=lambda f: f.stat().st_size) if vids else None
