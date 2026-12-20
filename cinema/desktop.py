"""Desktop app: the same app as on the phone, in its own window, with the server (and Add to Plex jobs)
running inside it. ``python -m cinema app``

Window, in order of preference:
  1. pywebview (``pip install pywebview``): a native window (Edge WebView2 on Windows, WebKit on macOS).
  2. Microsoft Edge or Google Chrome in app mode (no tabs or address bar), with its own profile.
  3. Your default browser.
If a server is already running on the port (e.g. the one that starts at logon), the window just connects to it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import urllib.request
import webbrowser
from pathlib import Path

from .config import PATHS

TITLE = "Cinematic Intelligence"


def _running(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "api/status", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _browser() -> str | None:
    cands = [shutil.which(n) for n in ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser")]
    pf = [os.environ.get(k, "") for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
    for base in pf:
        if base:
            cands += [str(Path(base) / "Microsoft/Edge/Application/msedge.exe"), str(Path(base) / "Google/Chrome/Application/chrome.exe")]
    cands += ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    return next((c for c in cands if c and Path(c).exists()), None)


def run(port: int = 8765, host: str = "127.0.0.1") -> int:
    url = f"http://127.0.0.1:{port}/"
    srv = None
    if not _running(url):
        from .server import make_server
        srv = make_server(host, port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"App server on {url}" + (f" (also {host})" if host != "127.0.0.1" else ""))
    try:
        import webview  # type: ignore
        webview.create_window(TITLE, url, width=1280, height=900, min_size=(420, 600))
        webview.start()
        return 0
    except ImportError:
        pass
    exe = _browser()
    if exe:
        prof = PATHS.state / "desktop-profile"
        p = subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1280,900", "--no-first-run"])
        p.wait()
        return 0
    webbrowser.open(url)
    if srv:
        print("Opened in your browser. Leave this window open while you use the app (Ctrl+C to quit).")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    return 0
