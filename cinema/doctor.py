"""`python -m cinema doctor`: checks the setup and prints exactly what to fix."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

from .config import PATHS, ROOT, SETTINGS

OK, BAD, WARN = "[ok]  ", "[FIX] ", "[note]"


def run() -> int:
    problems = 0
    print(f"Repository folder: {ROOT}")
    print(f"Python {sys.version.split()[0]}")
    if sys.version_info < (3, 10):
        print(BAD, "Python 3.10 or newer is needed."); problems += 1

    env = ROOT / ".env"
    near = sorted(p.name for p in ROOT.iterdir() if p.name.lower().startswith(".env") or p.name.lower() == "env.txt")
    if not env.exists():
        problems += 1
        print(BAD, f".env not found in {ROOT}.")
        if near:
            print("       Found instead:", ", ".join(near), "- rename it to exactly .env "
                  "(in Notepad: Save As, 'Save as type: All files', name .env).")
    else:
        print(OK, ".env found")
        if any(n != ".env" for n in near):
            print(WARN, "Other similar files exist:", ", ".join(n for n in near if n != ".env"), "(ignored)")

    key = SETTINGS.tmdb_key or ""
    if not key:
        problems += 1
        print(BAD, "TMDB_API_KEY is not set. .env needs a line: TMDB_API_KEY=<your 32-character key>")
    elif "PASTE" in key.upper():
        problems += 1
        print(BAD, "TMDB_API_KEY is still the placeholder text. Replace PASTE_YOUR_KEY_HERE with your key.")
    elif len(key) != 32:
        problems += 1
        print(BAD, f"TMDB_API_KEY is {len(key)} characters; the v3 'API Key' is 32. "
                   "(The long 'API Read Access Token' does not work here.)")
    else:
        try:
            with urllib.request.urlopen(f"https://api.themoviedb.org/3/configuration?api_key={key}", timeout=20) as r:
                json.load(r)
            print(OK, f"TMDB accepted the key (…{key[-4:]})")
        except urllib.error.HTTPError as e:
            problems += 1
            print(BAD, f"TMDB rejected the key (HTTP {e.code}). Copy the 'API Key' again from "
                       "themoviedb.org > Settings > API, or generate a new one.")
        except Exception as e:
            problems += 1
            print(BAD, f"Could not reach TMDB: {e}. Check the internet connection / firewall.")

    if not SETTINGS.letterboxd_user:
        print(WARN, "LETTERBOXD_USER isn't set in .env, so new diary entries aren't picked up between exports. "
                    "Add LETTERBOXD_USER=<your Letterboxd username>. Training still works without it.")
    else:
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    f"https://letterboxd.com/{SETTINGS.letterboxd_user}/rss/",
                    headers={"User-Agent": "cinema-intelligence-personal/0.1"}), timeout=20) as r:
                r.read(200)
            print(OK, f"Letterboxd RSS feed for '{SETTINGS.letterboxd_user}' reachable")
        except Exception as e:
            print(WARN, f"Letterboxd RSS for '{SETTINGS.letterboxd_user}' failed ({e}). "
                        "Check LETTERBOXD_USER in .env (your Letterboxd username). Training still works without it.")

    if (PATHS.export / "ratings.csv").exists():
        print(OK, "Letterboxd export imported")
    else:
        problems += 1
        print(BAD, 'No Letterboxd export yet. Run:  py -m cinema import "C:\\path\\to\\letterboxd-export.zip"')

    print(OK if (PATHS.catalog / "films.json.gz").exists() else WARN, "film catalogue",
          "present" if (PATHS.catalog / "films.json.gz").exists() else "missing (will be fetched; slower first run)")
    print(OK if (PATHS.out / "validation.json").exists() else WARN, "trained model",
          "present" if (PATHS.out / "validation.json").exists() else "not yet: run `py -m cinema full` once the above is fixed")
    print()
    print("All good." if not problems else f"{problems} thing(s) to fix above.")
    return 1 if problems else 0
