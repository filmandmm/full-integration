"""Watchdog: keeps the app server and Plex running, with no one at the PC and nothing else open.

Windows Task Scheduler runs it every 5 minutes (scripts/windows-schedule.bat sets that up). One pass:
  1. App server not answering -> start it. Running but not answering for 3 passes -> stop that copy, start a new one.
  2. Plex not answering       -> start it. Running but not answering for 6 passes -> restart it. A Plex update that is
     being installed is left alone.
  3. The autopilot thread hasn't run for an hour while the server still answers -> restart the server (films resume).
  4. A drive is nearly full   -> a line in the log.

It uses only the standard library and imports nothing from the app, so a broken app can't break it.
Log: data/watchdog.log.  To switch it off for a while, create an empty file data/state/watchdog.off.

    python scripts/watchdog.py            one pass
    python scripts/watchdog.py --check    say what it would do, change nothing
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = "http://127.0.0.1:8765"
PLEX = "http://127.0.0.1:32400/identity"
STATE = ROOT / "data" / "state" / "watchdog.json"
OFF = ROOT / "data" / "state" / "watchdog.off"
LOG = ROOT / "data" / "watchdog.log"
APP_HUNG, PLEX_HUNG = 3, 6            # passes (5 minutes each) before a running but silent program is restarted
AUTOPILOT_STALE = 3600
LOW_GB = 20
NO_WINDOW = 0x08000000
NEW_CONSOLE = 0x00000010
DETACHED = 0x00000008
NORMAL_PRIORITY = 0x00000020


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            os.replace(LOG, LOG.with_suffix(".old.log"))
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass
    if sys.stdout:
        print(msg)


def answers(url: str, timeout: float = 15, tries: int = 3) -> bool:
    """Any HTTP answer counts, also an error page: Plex says 503 while it is still starting."""
    for n in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=timeout):
                return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            if n < tries - 1:
                time.sleep(3)
    return False


def run(*args: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=60,
                              creationflags=NO_WINDOW).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def pids(image: str) -> list[int]:
    rows = csv.reader(io.StringIO(run("tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH")))
    return [int(r[1]) for r in rows if len(r) > 1 and r[0].lower() == image.lower() and r[1].isdigit()]


def server_pid() -> int | None:
    """The process listening on 127.0.0.1:8765, only if it really is this app."""
    for ln in run("netstat", "-ano", "-p", "TCP").splitlines():
        p = ln.split()
        if len(p) == 5 and p[1] == "127.0.0.1:8765" and p[2].endswith(":0") and p[4].isdigit():
            cmd = run("powershell", "-NoProfile", "-Command",
                      f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(p[4])}').CommandLine")
            return int(p[4]) if "-m cinema" in cmd else None
    return None


def plex_exe() -> Path | None:
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMW6432"), os.environ.get("PROGRAMFILES(X86)")):
        if base and (p := Path(base) / "Plex" / "Plex Media Server" / "Plex Media Server.exe").exists():
            return p
    return None


def plex_updating() -> bool:
    return bool(pids("Plex Update Service Launcher.exe")) or "PlexMediaServer-" in run("tasklist", "/FO", "CSV", "/NH")


def start_app() -> None:
    si = subprocess.STARTUPINFO()
    si.dwFlags, si.wShowWindow = subprocess.STARTF_USESHOWWINDOW, 7        # minimised, without taking the focus
    subprocess.Popen(["cmd", "/c", str(ROOT / "scripts" / "windows-serve.bat")], cwd=ROOT, startupinfo=si,
                     creationflags=NEW_CONSOLE | NORMAL_PRIORITY, close_fds=True)


def qbit_exe() -> Path | None:
    """qBittorrent, which downloads and seeds the private-tracker films. QBITTORRENT_EXE overrides the usual place."""
    if (o := os.environ.get("QBITTORRENT_EXE")) and Path(o).exists():
        return Path(o)
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMW6432"), os.environ.get("PROGRAMFILES(X86)")):
        if base and (p := Path(base) / "qBittorrent" / "qbittorrent.exe").exists():
            return p
    return None


def start_qbit() -> None:
    subprocess.Popen([str(qbit_exe())], creationflags=DETACHED | NORMAL_PRIORITY, close_fds=True)


def start_plex() -> None:
    subprocess.Popen([str(plex_exe())], creationflags=DETACHED | NORMAL_PRIORITY, close_fds=True)


def kill(pid: int) -> None:
    run("taskkill", "/F", "/PID", str(pid))


def stop_app(pid: int) -> None:
    """Try localhost graceful shutdown first when the server still answers (up to 5 s); else fall back to taskkill /F."""
    if answers(APP + "/api/status", timeout=1, tries=1):
        headers = {"Content-Type": "application/json", "Origin": APP}
        tok = os.environ.get("CINEMA_TOKEN")
        if tok:
            headers["X-Cinema-Token"] = tok
        try:
            req = urllib.request.Request(APP + "/api/shutdown", data=b"{}", headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=3):
                pass
            end = time.time() + 5.0
            while time.time() < end:
                if not answers(APP + "/api/status", timeout=1, tries=1):
                    return
                time.sleep(0.25)
        except Exception:
            pass
    kill(pid)


def wait_up(url: str, seconds: int) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if answers(url, 5, 1):
            return True
        time.sleep(2)
    return False


def autopilot_stale(now: float) -> bool:
    try:
        with urllib.request.urlopen(APP + "/api/plex/autopilot", timeout=90) as r:
            d = json.load(r)
        return bool(d["settings"]["enabled"] and d.get("last_run") and now - d["last_run"] > AUTOPILOT_STALE)
    except Exception:
        return False                  # can't tell: never restart on a guess


def load_state() -> dict:
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def check_app(st: dict, act: bool) -> None:
    if answers(APP + "/api/status"):
        st["app_bad"] = 0
        if autopilot_stale(time.time()) and (pid := server_pid()):
            log("app: the server answers but its download loop has stopped; restarting it")
            if act:
                stop_app(pid)
                start_app()
                log("app: " + ("back up" if wait_up(APP + "/api/status", 60) else "not answering yet"))
        return
    pid = server_pid()
    st["app_bad"] = st.get("app_bad", 0) + 1
    if pid and st["app_bad"] < APP_HUNG:
        return log(f"app: running (process {pid}) but not answering, {st['app_bad']} of {APP_HUNG}")
    log(f"app: not answering, restarting it (process {pid})" if pid else "app: not running, starting it")
    if not act:
        return
    if pid:
        stop_app(pid)
    start_app()
    if wait_up(APP + "/api/status", 60):
        st["app_bad"] = 0
        log("app: back up; unfinished films carry on")
    else:
        log("app: not answering yet, will check again in 5 minutes")


def check_plex(st: dict, act: bool) -> None:
    if answers(PLEX):
        st["plex_bad"] = 0
        return
    if plex_updating():
        return log("plex: an update is being installed, leaving it alone")
    if not plex_exe():
        return log("plex: not answering, and Plex Media Server isn't installed where expected")
    running = pids("Plex Media Server.exe")
    st["plex_bad"] = st.get("plex_bad", 0) + 1
    if running and st["plex_bad"] < PLEX_HUNG:
        return log(f"plex: running but not answering, {st['plex_bad']} of {PLEX_HUNG}")
    log("plex: not answering for 30 minutes, restarting it" if running else "plex: not running, starting it")
    if not act:
        return
    for p in running:
        kill(p)
    start_plex()
    if wait_up(PLEX, 90):
        st["plex_bad"] = 0
        log("plex: back up")
    else:
        log("plex: not answering yet, will check again in 5 minutes")


def check_qbit(st: dict, act: bool) -> None:
    """Start qBittorrent when it isn't running (after a restart nothing else opens it). A running one is never killed:
    a forced stop can lose its resume data and the private torrents it seeds."""
    if pids("qbittorrent.exe"):
        return
    if not qbit_exe():
        if not st.get("qbit_missing"):
            st["qbit_missing"] = True
            log("qbittorrent: not running, and it isn't installed where expected (set QBITTORRENT_EXE)")
        return
    log("qbittorrent: not running, starting it")
    if act:
        start_qbit()


def check_drives(st: dict) -> None:
    """One line a day per drive that is nearly full."""
    for d in {Path(os.environ.get("SYSTEMDRIVE", "C:") + "\\"), Path(ROOT.anchor)}:
        try:
            free = shutil.disk_usage(d).free / 1e9
        except OSError:
            continue
        if free < LOW_GB and st.get(f"low:{d}") != time.strftime("%Y-%m-%d"):
            st[f"low:{d}"] = time.strftime("%Y-%m-%d")
            log(f"drive {d} is nearly full: {free:.0f} GB free")


def main(argv: list[str]) -> int:
    act = "--check" not in argv
    if OFF.exists():
        return 0
    st = load_state()
    for step in (lambda: check_plex(st, act), lambda: check_qbit(st, act), lambda: check_app(st, act),
                 lambda: check_drives(st)):
        try:
            step()
        except Exception as e:        # one check failing must not stop the others
            log(f"check failed: {type(e).__name__}: {e}")
    if act:
        st["t"] = time.time()
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(st), encoding="utf-8")
            os.replace(tmp, STATE)
        except OSError as e:
            log(f"couldn't save the watchdog state: {e}")
    else:
        print("app answers:", answers(APP + "/api/status", tries=1), "| plex answers:", answers(PLEX, tries=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
