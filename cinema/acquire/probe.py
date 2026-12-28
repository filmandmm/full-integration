"""Look inside a downloaded film with ffprobe (part of FFmpeg, free) before it is renamed into place or swapped in.

What it answers:
  * embedded English subtitles: the subtitle step can skip its wait for Plex's scan when the file already has them;
  * Dolby Vision profile: Profile 5 has no HDR10 base layer, so any player or TV without Dolby Vision shows it with
    purple and green colours. Profiles 7 and 8 carry an HDR10 (or SDR) base and play everywhere;
  * the real running time, so an upgrade only replaces your copy when the new file really is the film.

ffprobe is found on PATH (or FFPROBE_PATH). Without it every check is skipped and the pipeline carries on as before.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

EN = {"en", "eng", "english"}
TOLERANCE = 0.20                           # an upgrade's length must be within 20% of the film's runtime
DV5_WARNING = ("Dolby Vision Profile 5 (no HDR10 fallback): it plays correctly only on a Dolby Vision TV through a "
               "player that supports Profile 5; anything else shows purple and green colours")


def ffprobe_path() -> str | None:
    p = (os.environ.get("FFPROBE_PATH") or "").strip()
    if p and Path(p).is_file():
        return p
    return shutil.which("ffprobe")


def ffmpeg_path() -> str | None:
    p = (os.environ.get("FFMPEG_PATH") or "").strip()
    if p and Path(p).is_file():
        return p
    return shutil.which("ffmpeg")


def probe(path: str | Path, timeout: float = 90) -> dict | None:
    """ffprobe's JSON for the file (streams and format), or None when ffprobe is missing or can't read it."""
    exe = ffprobe_path()
    p = Path(path)
    if not exe or not p.is_file():
        return None
    try:
        r = subprocess.run([exe, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(p)],
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not r.stdout:
            return None
        return json.loads(r.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _lang(st: dict) -> str:
    t = st.get("tags") or {}
    return str(t.get("language") or t.get("LANGUAGE") or "").strip().lower()


def _commentary(st: dict) -> bool:
    return "comment" in str((st.get("tags") or {}).get("title") or "").lower() or bool((st.get("disposition") or {}).get("comment"))


def _dv_profile(st: dict) -> int | None:
    for sd in st.get("side_data_list") or []:
        if "dovi" in str(sd.get("side_data_type", "")).lower() or "dv_profile" in sd:
            try:
                return int(sd.get("dv_profile"))
            except (TypeError, ValueError):
                return None
    tag = str(st.get("codec_tag_string") or "").lower()
    if tag in ("dvhe", "dvh1"):            # MP4 Dolby Vision without a configuration record: a single-layer profile 5
        return 5
    return None


def parse(data: dict | None) -> dict | None:
    """The facts the pipeline needs from ffprobe's JSON."""
    if not data:
        return None
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    full_subs = [s for s in subs if not (s.get("disposition") or {}).get("forced")]       # forced-only = signs, not dialogue
    english = any(_lang(s) in EN or "english" in str((s.get("tags") or {}).get("title") or "").lower() for s in full_subs)
    v = video[0] if video else {}
    dv = next((p for p in (_dv_profile(s) for s in video) if p is not None), None)
    compat = None
    for sd in v.get("side_data_list") or []:
        if "dv_bl_signal_compatibility_id" in sd:
            compat = sd.get("dv_bl_signal_compatibility_id")
    try:
        dur = float((data.get("format") or {}).get("duration") or v.get("duration") or 0) or None
    except (TypeError, ValueError):
        dur = None
    transfer = str(v.get("color_transfer") or "").lower()
    hdr = "dv" if dv else "hdr10" if transfer == "smpte2084" else "hlg" if transfer == "arib-std-b67" else None
    warn = DV5_WARNING if dv == 5 or (dv is not None and compat == 0) else None
    return {"duration_s": dur, "duration_min": round(dur / 60, 1) if dur else None, "english_subs": english,
            "sub_langs": sorted({_lang(s) for s in subs if _lang(s)}), "dv_profile": dv, "dv_compat": compat,
            "audio_langs": [_lang(s) or "und" for s in streams if s.get("codec_type") == "audio" and not _commentary(s)],
            "hdr": hdr, "video_codec": v.get("codec_name"), "height": v.get("height"), "dv_warning": warn}


def inspect(path: str | Path) -> dict | None:
    """parse(probe(path)): None when ffprobe isn't installed or the file can't be read."""
    return parse(probe(path))


TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}


def _num(v) -> float | None:
    try:
        return float(v) or None
    except (TypeError, ValueError):
        return None


def _rate(v) -> float | None:
    a, _, b = str(v or "").partition("/")
    n, d = _num(a), _num(b or 1)
    return round(n / d, 3) if n and d else None


def _bitrate(s: dict) -> float | None:
    """A stream's bits per second: its own field, or the statistics mkvmerge writes as tags."""
    t = s.get("tags") or {}
    return _num(s.get("bit_rate")) or next((_num(t[k]) for k in t if k.upper().split("-")[0] == "BPS"), None)


def details(data: dict | None) -> dict | None:
    """parse(), plus what Craft Studio grades: picture size and bitrate, every audio track, every subtitle track."""
    base = parse(data)
    if base is None:
        return None
    streams, fmt = data.get("streams") or [], data.get("format") or {}
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), {})
    audio = [{"codec": s.get("codec_name"), "profile": s.get("profile"), "channels": s.get("channels"), "lang": _lang(s),
              "bps": _bitrate(s), "commentary": _commentary(s)} for s in streams if s.get("codec_type") == "audio"]
    subs = [{"index": s.get("index"), "lang": _lang(s), "codec": s.get("codec_name"), "text": s.get("codec_name") in TEXT_SUBS,
             "forced": bool((s.get("disposition") or {}).get("forced"))} for s in streams if s.get("codec_type") == "subtitle"]
    total, vbps, exact = _num(fmt.get("bit_rate")), _bitrate(v), True
    if not vbps and total:                     # no per-stream figure: the whole file less its known audio
        vbps, exact = max(0.0, total - sum(a["bps"] or 0 for a in audio)) or None, False
    return {**base, "width": v.get("width"), "fps": _rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")),
            "video_bps": vbps, "video_bps_exact": exact, "total_bps": total, "audio": audio, "subs": subs,
            "pix_fmt": v.get("pix_fmt")}


def hdr10plus(path: str | Path, timeout: float = 60) -> bool | None:
    """Does the first frame carry HDR10+ metadata? None when it can't be told."""
    exe = ffprobe_path()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-v", "error", "-print_format", "json", "-select_streams", "v:0", "-read_intervals", "%+#1",
                            "-show_frames", str(path)], capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        frames = json.loads(r.stdout.decode("utf-8", "replace") or "{}").get("frames") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not frames:
        return None
    return any("2094-40" in str(sd.get("side_data_type")) or "hdr10+" in str(sd.get("side_data_type")).lower()
               for f in frames for sd in f.get("side_data_list") or [])


# The languages films from these countries are made in. The catalogue's "original language" alone isn't enough: it has a
# Moroccan-shot film in Arabic down as English, and a Persian one as French, after the country that paid for it.
SPOKEN = {"en": "US GB AU NZ IE CA ZA PH IN", "fr": "FR BE CA CH LU MA DZ TN SN", "de": "DE AT CH LU", "it": "IT CH", "es": "ES MX AR CL CO PE UY CU VE",
          "ca": "ES", "pt": "BR PT", "ja": "JP", "ko": "KR KP", "zh": "CN TW HK SG", "ar": "EG MA DZ TN LB SY IQ JO PS SA AE QA KW LY", "fa": "IR AF", "hi": "IN",
          "ta": "IN", "te": "IN", "ml": "IN", "bn": "IN BD", "ur": "PK", "sv": "SE FI", "da": "DK", "no": "NO", "fi": "FI", "is": "IS", "nl": "NL BE", "pl": "PL",
          "ru": "RU SU KZ UA", "uk": "UA", "cs": "CZ XC", "sk": "SK XC", "hu": "HU", "ro": "RO", "bg": "BG", "el": "GR", "tr": "TR", "he": "IL", "id": "ID",
          "tl": "PH", "th": "TH", "vi": "VN", "ka": "GE", "sr": "RS YU", "hr": "HR YU", "bs": "BA YU"}
CODES = {"en": "eng english", "fr": "fre fra", "de": "ger deu", "it": "ita", "es": "spa", "ca": "cat", "pt": "por", "ja": "jpn", "ko": "kor",
         "zh": "chi zho cmn yue cn", "ar": "ara", "fa": "per fas", "hi": "hin", "ta": "tam", "te": "tel", "ml": "mal", "bn": "ben", "ur": "urd", "sv": "swe",
         "da": "dan", "no": "nor nob nno nb", "fi": "fin", "is": "ice isl", "nl": "dut nld", "pl": "pol", "ru": "rus", "uk": "ukr", "cs": "cze ces",
         "sk": "slo slk", "hu": "hun", "ro": "rum ron", "bg": "bul", "el": "gre ell", "tr": "tur", "he": "heb", "id": "ind", "tl": "tgl fil", "th": "tha",
         "vi": "vie", "ka": "geo kat", "sr": "srp", "hr": "hrv", "bs": "bos"}
LANGUAGE = {"en": "English", "fr": "French", "de": "German", "it": "Italian", "es": "Spanish", "pt": "Portuguese", "ja": "Japanese", "ko": "Korean",
            "zh": "Chinese", "ar": "Arabic", "fa": "Persian", "hi": "Hindi", "ru": "Russian", "id": "Indonesian", "pl": "Polish", "tr": "Turkish", "uk": "Ukrainian"}
_TWO = {c: k for k, v in CODES.items() for c in (k, *v.split())}


def dubbed(audio_langs: list[str] | None, film: dict | None) -> tuple[str, str]:
    """Does the file lack the language the film was made in? ``film``: the catalogue's lang and countries.
    ("dub", why): neither that nor English. ("english", why): English only, which is right for some films made abroad.
    ("", ""): fine, or it can't be told (an unlabelled track, or a language or country not listed here)."""
    have = {_TWO.get(str(x or "").lower().split("-")[0]) for x in audio_langs or []}
    lang = _TWO.get(str((film or {}).get("lang") or "").lower())
    countries = (film or {}).get("countries") or []
    known = {c for v in SPOKEN.values() for c in v.split()}
    if not have or None in have or not lang or any(c not in known for c in countries):
        return "", ""
    if have & ({lang} | {k for k, v in SPOKEN.items() if set(v.split()) & set(countries)}):
        return "", ""
    names = " and ".join(sorted(LANGUAGE.get(x, x) for x in have))
    return "english" if "en" in have else "dub", f"the only sound is {names}, but the film was made in {LANGUAGE.get(lang, lang)}"


def runtime_ok(info: dict | None, runtime_min: float | None, tolerance: float = TOLERANCE) -> tuple[bool, str]:
    """Is the file's length within ``tolerance`` of the film's runtime? Unknown on either side passes."""
    if not info or not info.get("duration_s") or not runtime_min:
        return True, "length not checked"
    got = info["duration_s"] / 60
    if abs(got - runtime_min) <= tolerance * runtime_min:
        return True, f"runs {got:.0f} min (film: {runtime_min:.0f} min)"
    return False, f"the new file runs {got:.0f} min but the film runs {runtime_min:.0f} min"
