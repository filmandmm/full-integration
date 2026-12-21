"""The pipeline lock across real processes, and the check that Windows still starts the app from this folder."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cinema import doctor, lock

ROOT = Path(__file__).resolve().parent.parent
HOLD = """
import sys, time
from pathlib import Path
from cinema import lock
lock.LOCK = Path(sys.argv[1])
while time.time() < float(sys.argv[2]):
    pass
with lock.pipeline_lock() as got:
    print("got" if got else "busy", flush=True)
    if got:
        time.sleep(float(sys.argv[3]))
"""


def _run(path, at, hold):
    return subprocess.Popen([sys.executable, "-c", HOLD, str(path), str(at), str(hold)], cwd=ROOT,
                            stdout=subprocess.PIPE, text=True)


@pytest.fixture
def path(monkeypatch, tmp_path):
    monkeypatch.setattr(lock, "LOCK", tmp_path / ".pipeline.lock")
    return lock.LOCK


def _free():
    with lock.pipeline_lock() as got:
        return got


def test_one_holder_at_a_time_then_free_again(path):
    with lock.pipeline_lock() as a:
        assert a is True and _free() is False
    assert _free() is True


def test_an_old_lock_file_blocks_nobody(path):
    path.write_text(str(os.getppid()))                     # left by the earlier version, holder still alive
    os.utime(path, (1, 1))
    assert _free() is True


def test_a_killed_run_frees_the_lock_at_once(path):
    p = _run(path, 0, 60)
    try:
        assert p.stdout.readline().strip() == "got" and _free() is False
    finally:
        p.kill()
        p.communicate()
    end = time.time() + 5
    while not (ok := _free()) and time.time() < end:
        time.sleep(0.05)
    assert ok


def test_processes_racing_for_an_old_lock_never_both_win(path):
    path.write_text("999999")
    os.utime(path, (1, 1))
    ps = [_run(path, time.time() + 3, 3) for _ in range(6)]
    assert sorted(p.communicate(timeout=60)[0].strip() for p in ps) == ["busy"] * 5 + ["got"]


def test_retrain_waits_for_no_one_else(path, monkeypatch, capsys):
    from cinema import cli, pipeline
    ran = []
    monkeypatch.setattr(pipeline, "run", lambda **k: ran.append(k))
    with lock.pipeline_lock():
        assert cli.main(["train", "--no-validate"]) == 0
    assert ran == [] and "in progress; skipping" in capsys.readouterr().out
    cli.main(["train", "--no-validate"])
    assert ran == [{"validate_model": False}]


# ------------------------------------------------------------------------------------------ autostart paths
def test_autostart_check_names_what_is_wrong(monkeypatch, tmp_path):
    root = tmp_path / "app"
    (root / "scripts").mkdir(parents=True)
    for n in ("windows-nightly.bat", "windows-sync.bat", "windows-hidden.vbs", "windows-serve.bat"):
        (root / "scripts" / n).write_text("")
    start = tmp_path / "Microsoft/Windows/Start Menu/Programs/Startup"
    start.mkdir(parents=True)
    (start / doctor.LAUNCHER).write_text(f'@start "" "{root / "scripts" / "windows-serve.bat"}"')
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(doctor, "_task_command", lambda n: f'"{root / "scripts" / doctor.TASKS[n]}"')
    assert doctor.autostart_problems(root) == []
    (root / "scripts" / "windows-sync.bat").unlink()
    assert [p for p in doctor.autostart_problems(root) if "doesn't exist" in p and "sync" in p]
    assert len(doctor.autostart_problems(tmp_path / "moved")) == 4
    monkeypatch.setattr(doctor, "_task_command", lambda n: None)
    (start / doctor.LAUNCHER).unlink()
    assert all("not set up" in p for p in doctor.autostart_problems(root))


def test_windows_scripts_find_python_through_the_helper():
    """Only windows-python.bat may name an interpreter, and nothing may hold a path to one PC's folders."""
    for f in (ROOT / "scripts").glob("windows-*.bat"):
        s = f.read_text(encoding="utf-8")
        assert ":\\users\\" not in s.lower() and "full-integration" not in s, f.name
        if f.name != "windows-python.bat":
            assert "py -3" not in s and "python.exe" not in s, f.name
            assert "%PY%" not in s or "windows-python.bat" in s, f.name
