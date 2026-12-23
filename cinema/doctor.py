"""`python -m cinema doctor`: checks the setup and prints exactly what to fix."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

from pathlib import Path

from .config import PATHS, ROOT, SETTINGS

OK, BAD, WARN = "[ok]  ", "[FIX] ", "[note]"

TASKS = {"Cinema nightly retrain": "windows-nightly.bat", "Cinema Letterboxd sync": "windows-sync.bat",
         "Cinema watchdog": "windows-hidden.vbs"}
LAUNCHER = "Cinema app server.bat"


def _task_command(name: str) -> str | None:
    """What Task Scheduler runs for this task, or None when there is no such task."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", name, "/XML"], capture_output=True, text=True,
                           errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    return " ".join(re.findall(r"<(?:Command|Arguments)>(.*?)</", r.stdout, re.S)).replace("&quot;", '"').replace("&amp;", "&")


def _path_problem(command: str | None, script: str, root: Path) -> str | None:
    """Why this command would not start ``script`` from this folder, or None when it's fine."""
    if command is None:
        return "is not set up"
    want = root / "scripts" / script
    if str(want).lower() not in command.lower():
        return f"points somewhere else: {command.strip()}"
    return None if want.is_file() else f"points to a file that doesn't exist: {want}"


def autostart_problems(root: Path = ROOT) -> list[str]:
    """Windows only: scheduled tasks or the logon launcher that are missing or point at another folder, as they do
    after the app's folder moves (they then fail without anyone noticing)."""
    out = [f'Scheduled task "{n}" {p}' for n, s in TASKS.items() if (p := _path_problem(_task_command(n), s, root))]
    f = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup" / LAUNCHER
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = None
    if p := _path_problem(text, "windows-serve.bat", root):
        out.append(f"The logon launcher {p}")
    return out


def media_type(path: str | Path) -> str:
    """NVMe, SSD, HDD or unknown, for the drive ``path`` is on (Windows only; asks PowerShell, never on a hot path)."""
    drive = Path(path).drive.rstrip(":")
    if os.name != "nt" or len(drive) != 1 or not drive.isalpha():
        return "unknown"
    cmd = (f"$d = Get-Partition -DriveLetter {drive} | Get-Disk | Get-PhysicalDisk | Select-Object -First 1; "
           "if ($d.BusType -eq 'NVMe') { 'NVMe' } else { $d.MediaType }")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                             timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out if out in ("NVMe", "SSD", "HDD", "SCM") else "unknown"


def database_lines() -> list[str]:
    """Where the app's state database is, its journal mode, and the physical media types of local drives."""
    from .acquire import jobs, store
    from .acquire.settings import load
    lines: list[str] = []
    try:
        i = store.info(jobs._db())
        lines.append(f"state database: {i['path']} (journal {i['journal_mode']}, busy timeout {i['busy_timeout_ms']} ms, "
                     f"drive {media_type(i['path'])})")
    except Exception as e:
        lines.append(f"state database couldn't be opened: {e}")
    if os.name == "nt":
        seen_drives: list[str] = []
        s = load()
        for candidate in ("C:\\", "D:\\", s.movies_dir or ""):
            drv = Path(candidate).drive.upper()
            if len(drv) == 2 and drv[1] == ":" and drv not in seen_drives and Path(drv + "\\").exists():
                seen_drives.append(drv)
        if seen_drives:
            parts = [f"{drv} {media_type(drv + '\\')}" for drv in seen_drives]
            lines.append("drive media types: " + ", ".join(parts))
    return lines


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
        print(BAD, 'No Letterboxd export yet. Run:  python -m cinema import "C:\\path\\to\\letterboxd-export.zip"')

    print(OK if (PATHS.catalog / "films.json.gz").exists() else WARN, "film catalogue",
          "present" if (PATHS.catalog / "films.json.gz").exists() else "missing (will be fetched; slower first run)")
    print(OK if (PATHS.out / "validation.json").exists() else WARN, "trained model",
          "present" if (PATHS.out / "validation.json").exists() else "not yet: run `python -m cinema full` once the above is fixed")
    if os.name == "nt":                      # optional extras, so a note and not something that must be fixed
        late = autostart_problems()
        for p in late:
            print(WARN, p)
        print(*((WARN, "Run scripts\\windows-schedule.bat once from this folder to set these up again.") if late
                else (OK, "scheduled tasks and logon launcher point to this folder")))
    for line in database_lines():
        print(OK, line)
    print()
    print("All good." if not problems else f"{problems} thing(s) to fix above.")
    return 1 if problems else 0
