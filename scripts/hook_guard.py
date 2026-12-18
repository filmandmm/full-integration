"""Deterministic Claude Code hook helper.

    python scripts/hook_guard.py --mode pre-edit    (PreToolUse,  matcher Edit|Write)
    python scripts/hook_guard.py --mode post-edit   (PostToolUse, matcher Edit|Write)

Reads the hook's JSON payload on stdin. Exit 0 = allow / clean. Exit 2 = block / report,
with the reason on stderr (Claude Code feeds stderr back to the model on exit 2).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Repo-relative paths (forward slashes, lower case) that agents must never write.
PROTECTED_FILES = {
    "catalog/films.json.gz": "is a tracked binary data file and must stay untouched",
    "catalog/graph.json.gz": "is a tracked binary data file and must stay untouched",
}
PROTECTED_DIRS = {
    "data/raw/": "holds the raw personal export; it is read-only for agents",
}


def target_path(payload: dict) -> str:
    ti = payload.get("tool_input") or {}
    return str(ti.get("file_path") or ti.get("path") or ti.get("notebook_path") or payload.get("path") or "")


def rel_to_root(raw: str) -> str | None:
    """Repo-relative, forward-slash, lower-case path; None when outside the repo."""
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = ROOT / p
    try:
        rel = os.path.relpath(os.path.normpath(str(p)), str(ROOT))
    except ValueError:  # different drive on Windows
        return None
    rel = rel.replace("\\", "/")
    if rel == ".." or rel.startswith("../"):
        return None
    return rel.lower()


def block_reason(raw: str) -> str | None:
    rel = rel_to_root(raw)
    if rel is None:
        return None
    name = rel.rsplit("/", 1)[-1]
    if name == ".env":
        return f"Blocked: {rel} holds real secrets; it is git-ignored and agents must never write it. Edit .env.example instead."
    if rel in PROTECTED_FILES:
        return f"Blocked: {rel} {PROTECTED_FILES[rel]}."
    for d, why in PROTECTED_DIRS.items():
        if rel.startswith(d) or rel + "/" == d:
            return f"Blocked: {rel} is under {d.rstrip('/')}, which {why}."
    return None


def pre_edit(payload: dict) -> int:
    reason = block_reason(target_path(payload))
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


def _run(cmd: list[str]) -> tuple[int, str]:
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, timeout=60)
    return r.returncode, (r.stdout + r.stderr).strip()


def post_edit(payload: dict) -> int:
    raw = target_path(payload)
    if not raw:
        return 0
    path = Path(raw) if Path(raw).is_absolute() else ROOT / raw
    if not path.is_file():
        return 0
    rel = rel_to_root(str(path)) or ""
    if path.suffix.lower() == ".py":
        code, out = _run([sys.executable, "-m", "py_compile", str(path)])
        if code:
            print(f"Syntax error in {rel or path} (py_compile):\n{out}", file=sys.stderr)
            return 2
    elif rel == "web/app.js":
        node = shutil.which("node")
        if node:
            code, out = _run([node, "--check", str(path)])
            if code:
                print(f"Syntax error in {rel} (node --check):\n{out}", file=sys.stderr)
                return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", required=True, choices=("pre-edit", "post-edit"))
    args = ap.parse_args(argv)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as e:
        print(f"hook_guard: invalid JSON on stdin ({e}); allowing.", file=sys.stderr)
        return 0
    if not isinstance(payload, dict):
        return 0
    return pre_edit(payload) if args.mode == "pre-edit" else post_edit(payload)


if __name__ == "__main__":
    sys.exit(main())
