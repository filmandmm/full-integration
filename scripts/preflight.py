"""Deterministic self-test and safety gate.

    python scripts/preflight.py                 run everything, print a report, exit 0/1
    python scripts/preflight.py --stop-hook     Claude Code Stop hook: exit 0, or exit 2 with reasons on stderr
    python scripts/preflight.py --base REF      CI: also scan every line a branch adds since REF (merge base)

Checks:
  1. Full pytest suite, with a fresh --basetemp under .pytest_tmp/ (removed afterwards). This avoids the
     teardown PermissionError that plain pytest hits on this Windows machine's %TEMP% symlink.
  2. Added lines of `git diff` and `git diff --cached` (and, with --base, `git diff REF...HEAD`):
     no .env values, no secret-looking literals.
  3. Neither catalog file is staged (or, with --base, changed on the branch).

Stop-hook mode is built for long unattended sessions:
  * It skips the test run when nothing changed since the last passing run (a question-only turn costs
    nothing), keyed on HEAD + the working-tree diff + untracked files. The diff scan always runs.
  * A failure sends Claude back to fix it (exit 2) up to MAX_TRIES times in a row; after that it lets the
    session stop with a visible warning instead of looping on a check that cannot pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP_PARENT = ROOT / ".pytest_tmp"
PROTECTED_STAGED = ("catalog/films.json.gz", "catalog/graph.json.gz")
MIN_ENV_VALUE_LEN = 8
MAX_TRIES = 3
# Set while preflight's own pytest run is going, so a test that runs the Stop hook never recurses.
RUNNING_ENV = "CINEMA_PREFLIGHT_RUNNING"

# Each pattern needs a concrete value after the marker, so code like f"Bearer {key}" or
# api_key=settings.get(...) is fine while a pasted literal token is not.
_HAS_DIGIT = r"(?=[A-Za-z_\-]*\d)"
SECRET_PATTERNS = [
    ("X-Plex-Token literal", re.compile(r"X-Plex-Token[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{8,}")),
    ("Bearer token literal", re.compile(r"Bearer\s+[A-Za-z0-9._~+/\-]{16,}=*")),
    ("api_key literal", re.compile(r"api_key[\"']?\s*[:=]\s*[\"']?" + _HAS_DIGIT + r"[A-Za-z0-9_\-]{16,}", re.I)),
    ("api_token literal", re.compile(r"api_token[\"']?\s*[:=]\s*[\"']?" + _HAS_DIGIT + r"[A-Za-z0-9_\-]{16,}", re.I)),
    ("TORBOX_API_KEY literal", re.compile(r"TORBOX_API_KEY\s*=\s*[\"']?[A-Za-z0-9\-]{8,}")),
]


# ---------------------------------------------------------------- git helpers

def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=ROOT)
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k] = v
    return out


def secret_env_values(env: dict[str, str], example: dict[str, str]) -> dict[str, str]:
    """Values worth guarding: long enough, and not a public default that .env.example also ships."""
    public = {v for v in example.values() if v}
    return {k: v for k, v in env.items() if len(v) >= MIN_ENV_VALUE_LEN and v not in public}


# ---------------------------------------------------------------- scan

def scan_diff(diff_text: str, env_values: dict[str, str]) -> list[str]:
    """Return findings for added lines of a unified diff. Findings never contain the secret itself."""
    findings: list[str] = []
    current = "?"
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[4:].removeprefix("b/").strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for key, value in env_values.items():
            if value in added:
                findings.append(f"{current}: added line contains the value of .env key {key}")
        for label, rx in SECRET_PATTERNS:
            if rx.search(added):
                findings.append(f"{current}: added line matches {label}")
    return findings


def staged_protected(staged_names: str) -> list[str]:
    names = {n.strip().replace("\\", "/") for n in staged_names.splitlines() if n.strip()}
    return [f"{p} is staged; unstage it (git reset -q -- {p})" for p in PROTECTED_STAGED if p in names]


def changed_protected(names: str) -> list[str]:
    """--base mode: a branch must not modify or delete the catalog (the running app regenerates it).
    Adding it (the first import) is fine, which is why run_scan asks git for non-added files only."""
    got = {n.strip().replace("\\", "/") for n in names.splitlines() if n.strip()}
    return [f"{p} changed on this branch; drop that change (the app rewrites it at runtime)"
            for p in PROTECTED_STAGED if p in got]


def run_scan(base: str | None = None) -> list[str]:
    env_values = secret_env_values(parse_env(ROOT / ".env"), parse_env(ROOT / ".env.example"))
    diff = git("diff", "--no-color", "--no-ext-diff", "-U0") + "\n" + \
        git("diff", "--cached", "--no-color", "--no-ext-diff", "-U0")
    findings = staged_protected(git("diff", "--cached", "--name-only"))
    if base:
        diff += "\n" + git("diff", "--no-color", "--no-ext-diff", "-U0", f"{base}...HEAD")
        findings += changed_protected(git("diff", "--name-only", "--diff-filter=a", f"{base}...HEAD"))
    return scan_diff(diff, env_values) + findings


# ---------------------------------------------------------------- stop-hook state (kept inside .git/)

def _git_dir() -> Path:
    try:
        d = Path(git("rev-parse", "--git-dir").strip())
    except (RuntimeError, OSError):
        return TMP_PARENT
    return d if d.is_absolute() else ROOT / d


def _state(name: str) -> Path:
    return _git_dir() / f"cinema-preflight-{name}"


def fingerprint() -> str:
    """What the tests would see: HEAD, the full working-tree diff and every untracked file's bytes."""
    h = hashlib.sha256()
    try:
        h.update(git("rev-parse", "HEAD").encode())
        h.update(git("diff", "HEAD", "--no-color", "--no-ext-diff", "--binary").encode())
        for name in sorted(git("ls-files", "--others", "--exclude-standard", "-z").split("\0")):
            if not name:
                continue
            h.update(name.encode())
            try:
                h.update(hashlib.sha256((ROOT / name).read_bytes()).digest())
            except OSError:
                h.update(b"?")
    except (RuntimeError, OSError):
        return ""
    return h.hexdigest()


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass


def bump_tries() -> int:
    p = _state("tries")
    try:
        n = int(_read(p) or 0) + 1
    except ValueError:
        n = 1
    _write(p, str(n))
    return n


def reset_tries() -> None:
    try:
        _state("tries").unlink()
    except OSError:
        pass


# ---------------------------------------------------------------- tests

def _force_remove(func, path, *_exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _rmtree(path: Path) -> None:
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force_remove)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=_force_remove)


def run_tests() -> tuple[bool, str]:
    TMP_PARENT.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=TMP_PARENT))
    try:
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
               "--basetemp", str(work / "base"), "tests"]
        scrub = {
            "TORBOX_API_KEY", "PLEX_TOKEN", "PLEX_URL", "PLEX_MOVIES_DIR", "PLEX_MOVIES_DIR_ON_PLEX",
            "PLEX_SECTION_ID", "PROWLARR_URL", "PROWLARR_API_KEY", "PROWLARR_INDEXER_IDS",
            "SEEDPOOL_API_KEY", "TMDB_API_KEY", "OPENSUBTITLES_API_KEY", "OPENSUBTITLES_USERNAME",
            "OPENSUBTITLES_PASSWORD", "QBIT_URL", "QBIT_USERNAME", "QBIT_PASSWORD", "HOME_SEED_DIR",
            "CINEMA_DB_PATH", "NTFY_TOPIC", "CINEMA_TOKEN", "LETTERBOXD_USER", "MIN_FREE_GB",
        }
        env = {k: v for k, v in os.environ.items() if k not in scrub}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", RUNNING_ENV: "1", "CINEMA_NO_DOTENV": "1"})
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=ROOT, env=env)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    finally:
        _rmtree(work)
        try:
            TMP_PARENT.rmdir()  # only succeeds when empty
        except OSError:
            pass


# ---------------------------------------------------------------- main

def _tail(text: str, n: int = 40) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-n:])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stop-hook", action="store_true", help="run as a Claude Code Stop hook")
    ap.add_argument("--base", metavar="REF", help="also scan what the branch adds since REF (used by CI)")
    args = ap.parse_args(argv)
    hook = args.stop_hook

    if hook:
        sys.stdin.read()  # the hook payload; nothing in it changes what we check
        if os.environ.get(RUNNING_ENV):
            return 0  # called from inside preflight's own test run: never recurse

    failures: list[str] = []

    fp = fingerprint() if hook else ""
    if hook and fp and fp == _read(_state("passed")):
        ok, out = True, "skipped: nothing changed since the last passing run"
    else:
        ok, out = run_tests()
    if not hook:
        print("== pytest ==")
        print(out)
    if not ok:
        failures.append("pytest failed:\n" + _tail(out))

    try:
        findings = run_scan(args.base)
    except RuntimeError as e:
        findings = [str(e)]
    if not hook:
        print("\n== diff scan ==")
        print("\n".join(findings) if findings else "clean: no .env values, secret literals or staged catalog files")
    if findings:
        failures.append("diff scan failed:\n" + "\n".join(findings))

    if not failures:
        if hook:
            reset_tries()
            if fp:
                _write(_state("passed"), fp)
        else:
            print("\npreflight OK")
        return 0

    msg = "preflight FAILED\n" + "\n\n".join(failures)
    if not hook:
        print("\n" + msg)
        return 1
    if bump_tries() > MAX_TRIES:
        reset_tries()
        print(json.dumps({"systemMessage": f"scripts/preflight.py is still failing after {MAX_TRIES} tries"}))
        return 0
    print(msg + "\n\nFix the cause before stopping (see CLAUDE.md). If a check is wrong or you can't reach "
          "something, don't work around it: say what's blocking you.", file=sys.stderr)
    print("Checks failed")  # keep stdout non-empty so Claude Code doesn't read the hook as missing
    return 2


if __name__ == "__main__":
    sys.exit(main())
