"""Deterministic self-test and safety gate.

    python scripts/preflight.py              run everything, print a report, exit 0/1
    python scripts/preflight.py --stop-hook  Claude Code Stop hook: exit 0 or exit 2 with reasons on stderr

Checks:
  1. Full pytest suite, with a fresh --basetemp under .pytest_tmp/ (removed afterwards). This avoids the
     teardown PermissionError that plain pytest hits on this Windows machine's %TEMP% symlink.
  2. Added lines of `git diff` and `git diff --cached`: no .env values, no secret-looking literals.
  3. Neither catalog file is staged.
"""
from __future__ import annotations

import argparse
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
    return [f"{p} is staged; unstage it (git restore --staged {p})" for p in PROTECTED_STAGED if p in names]


def run_scan() -> list[str]:
    env_values = secret_env_values(parse_env(ROOT / ".env"), parse_env(ROOT / ".env.example"))
    diff = git("diff", "--no-color", "--no-ext-diff", "-U0") + "\n" + \
        git("diff", "--cached", "--no-color", "--no-ext-diff", "-U0")
    return scan_diff(diff, env_values) + staged_protected(git("diff", "--cached", "--name-only"))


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
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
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
    args = ap.parse_args(argv)

    if args.stop_hook:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict) and payload.get("stop_hook_active") is True:
            return 0  # already continuing because of this hook: never trap the agent in a loop

    failures: list[str] = []

    ok, out = run_tests()
    if not args.stop_hook:
        print("== pytest ==")
        print(out)
    if not ok:
        failures.append("pytest failed:\n" + _tail(out))

    try:
        findings = run_scan()
    except RuntimeError as e:
        findings = [str(e)]
    if not args.stop_hook:
        print("\n== diff scan ==")
        print("\n".join(findings) if findings else "clean: no .env values, secret literals or staged catalog files")
    if findings:
        failures.append("diff scan failed:\n" + "\n".join(findings))

    if failures:
        msg = "preflight FAILED\n" + "\n\n".join(failures)
        if args.stop_hook:
            print(msg + "\n\nFix these before stopping (see CLAUDE.md).", file=sys.stderr)
            return 2
        print("\n" + msg)
        return 1
    if not args.stop_hook:
        print("\npreflight OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
