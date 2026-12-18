"""Tests for the repository AI harness: scripts/hook_guard.py and scripts/preflight.py.

Offline and side-effect free: no .env is read, no pytest is re-run, fake secrets are built by
concatenation so this file itself never trips the preflight diff scan.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "hook_guard.py"
PREFLIGHT = ROOT / "scripts" / "preflight.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


preflight = _load(PREFLIGHT, "harness_preflight")


def _run(script, args, payload):
    return subprocess.run([sys.executable, str(script), *args], input=json.dumps(payload),
                          capture_output=True, text=True, cwd=ROOT, timeout=60)


def _edit(path):
    return {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}


# ------------------------------------------------------------- hook_guard pre-edit

def test_pre_edit_blocks_env():
    r = _run(GUARD, ["--mode", "pre-edit"], _edit(".env"))
    assert r.returncode == 2
    assert "Blocked" in r.stderr and ".env" in r.stderr


def test_pre_edit_blocks_env_given_absolute_path():
    r = _run(GUARD, ["--mode", "pre-edit"], _edit(ROOT / ".env"))
    assert r.returncode == 2


def test_pre_edit_blocks_catalog():
    r = _run(GUARD, ["--mode", "pre-edit"], _edit("catalog/films.json.gz"))
    assert r.returncode == 2
    assert "Blocked: catalog/films.json.gz is a tracked binary data file and must stay untouched." in r.stderr


def test_pre_edit_blocks_graph_and_raw_via_path_key():
    for p in ("catalog/graph.json.gz", "data/raw/diary.csv"):
        r = _run(GUARD, ["--mode", "pre-edit"], {"tool_name": "Write", "tool_input": {"path": p}})
        assert r.returncode == 2, p


def test_pre_edit_allows_source_and_env_example():
    for p in ("cinema/nextup.py", ".env.example", "data/state/notes.json"):
        r = _run(GUARD, ["--mode", "pre-edit"], _edit(p))
        assert r.returncode == 0, (p, r.stderr)


# ------------------------------------------------------------- hook_guard post-edit

def test_post_edit_passes_valid_python(tmp_path):
    f = tmp_path / "ok.py"
    f.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    r = _run(GUARD, ["--mode", "post-edit"], _edit(f))
    assert r.returncode == 0, r.stderr


def test_post_edit_catches_broken_python(tmp_path):
    f = tmp_path / "broken.py"
    f.write_text("def f(:\n    return\n", encoding="utf-8")
    r = _run(GUARD, ["--mode", "post-edit"], _edit(f))
    assert r.returncode == 2
    assert "Syntax error" in r.stderr


def test_post_edit_ignores_missing_and_non_code_files(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("def f(:", encoding="utf-8")
    assert _run(GUARD, ["--mode", "post-edit"], _edit(f)).returncode == 0
    assert _run(GUARD, ["--mode", "post-edit"], _edit(tmp_path / "gone.py")).returncode == 0


# ------------------------------------------------------------- preflight

def test_stop_hook_active_short_circuits():
    r = _run(PREFLIGHT, ["--stop-hook"], {"stop_hook_active": True})
    assert r.returncode == 0
    assert r.stdout == "" and r.stderr == ""


def _diff(added_line, path="cinema/acquire/torbox.py"):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,0 +1 @@\n+{added_line}\n"


def test_scan_flags_env_value_without_echoing_it():
    secret = "zz" + "9f8e7d6c5b4a3210"
    findings = preflight.scan_diff(_diff(f'KEY = "{secret}"'), {"TORBOX_API_KEY": secret})
    assert findings and "TORBOX_API_KEY" in findings[0]
    assert secret not in "\n".join(findings)


def test_scan_flags_secret_patterns():
    tok = "a1b2c3d4" + "e5f6a7b8c9d0"
    lines = [
        "url = base + '?X-Plex-" + "Token=" + tok + "'",
        "headers = {'Authorization': 'Bear" + "er " + tok + tok + "'}",
        "params = 'api_" + "key=" + tok + "'",
        "params = 'api_" + "token=" + tok + "'",
        "TORBOX_" + "API_KEY=" + tok,
    ]
    for line in lines:
        assert preflight.scan_diff(_diff(line), {}), line


def test_scan_ignores_code_that_only_references_secrets():
    lines = [
        'headers = {"Authorization": f"Bearer {key}"}',
        "params = {'api_key': settings.get('TMDB_API_KEY')}",
        "TORBOX_API_KEY=",
    ]
    for line in lines:
        assert preflight.scan_diff(_diff(line), {}) == [], line


def test_scan_ignores_removed_lines():
    tok = "a1b2c3d4" + "e5f6a7b8c9d0"
    diff = "+++ b/x.py\n-TORBOX_" + "API_KEY=" + tok + "\n"
    assert preflight.scan_diff(diff, {}) == []


def test_staged_catalog_is_flagged():
    assert preflight.staged_protected("cinema/a.py\ncatalog/films.json.gz\n")
    assert preflight.staged_protected("catalog/graph.json.gz")
    assert preflight.staged_protected("cinema/a.py\n") == []


def test_env_values_skip_short_and_public_defaults():
    env = {"A": "short", "B": "http://127.0.0.1:32400", "C": "x" * 12}
    example = {"B": "http://127.0.0.1:32400"}
    assert preflight.secret_env_values(env, example) == {"C": "x" * 12}
