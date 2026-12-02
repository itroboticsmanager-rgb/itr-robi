"""Довгоживучий PowerShell для яскравості (02.12.2026).

Окремий powershell.exe на кожен виклик на планшеті стартував до 15 с і
впирався в тайм-аут — яскравість лишалась на нулі в години роботи. Тут
замість PowerShell — маленький Python-«оболонка», що розуміє той самий
протокол рядків, тож тест працює на будь-якій ОС.
"""

from __future__ import annotations

import sys
import textwrap

import pytest

from robi.hardware.system import PowerShellWorker, WindowsSystemControls

# Розбирає рядок `try { $__r = $(<script>); ...'<<ok T>>' ... } catch {...'<<err T>>'...}`
# і відповідає так, як відповів би PowerShell.
FAKE_SHELL = textwrap.dedent(r"""
    import re, sys, time
    state = {"brightness": 40}
    for line in sys.stdin:
        m = re.search(r"\$__r = \$\((.*)\); \[Console\]::Out.WriteLine\('<<ok ([^>]+)>>'", line)
        if not m:
            continue
        script, token = m.group(1), m.group(2)
        if script.startswith("HANG"):
            time.sleep(30)
        if script.startswith("DIE"):
            sys.exit(3)
        if script.startswith("NOISE"):
            print("<<ok stale-1>>junk", flush=True)
        if "WmiSetBrightness" in script:
            state["brightness"] = int(re.search(r"\[byte\](\d+)", script).group(1))
            print(f"<<ok {token}>>", flush=True)
        elif "CurrentBrightness" in script:
            print(f"<<ok {token}>>{state['brightness']}", flush=True)
        elif script.startswith("FAIL"):
            print(f"<<err {token}>>boom", flush=True)
        else:
            print(f"<<ok {token}>>{script}", flush=True)
""")


@pytest.fixture
def worker():
    w = PowerShellWorker([sys.executable, "-u", "-c", FAKE_SHELL], start_timeout=10, timeout=2)
    yield w
    w.close()


def test_brightness_round_trip_through_one_process(worker):
    controls = WindowsSystemControls(worker)
    assert controls.get_brightness() == 40
    assert controls.set_brightness(100) is True
    assert controls.get_brightness() == 100
    first = worker._proc
    assert controls.set_brightness(0) is True
    assert worker._proc is first  # процес той самий, не новий на кожен виклик


def test_error_is_false_not_exception(worker):
    assert worker.run("FAIL") == (False, "boom")
    assert worker.run("ping") == (True, "ping")


def test_hang_kills_and_next_call_restarts(worker):
    assert worker.run("ping") == (True, "ping")
    assert worker.run("HANG") == (False, "")
    assert worker._proc is None
    assert worker.run("again") == (True, "again")


def test_dead_process_is_restarted(worker):
    assert worker.run("DIE") == (False, "")
    assert worker.run("alive") == (True, "alive")


def test_foreign_marker_lines_are_skipped(worker):
    assert worker.run("NOISE") == (True, "NOISE")


def test_missing_executable_is_false():
    w = PowerShellWorker(["definitely-not-a-shell-robi"], start_timeout=1, timeout=1)
    assert w.run("x") == (False, "")
    assert WindowsSystemControls(w).get_brightness() is None
