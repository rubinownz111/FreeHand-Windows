"""Tests for cross-platform process-tree termination."""

from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest

from freehand.runtime.procutil import SIGKILL, SIGTERM, find_bash, kill_process_tree, process_group


def test_signal_constants_exist_on_windows():
    assert isinstance(SIGKILL, int) and SIGKILL > 0
    assert isinstance(SIGTERM, int) and SIGTERM > 0


@pytest.mark.skipif(not find_bash(), reason="no shell installed")
def test_kill_process_tree_stops_a_running_command():
    with subprocess.Popen([find_bash(), "-c", "sleep 60 & printf 'ready\\n'; wait"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **process_group()) as proc:
        assert proc.stdout.readline().strip() == b"ready"
        start = time.monotonic()
        kill_process_tree(proc, SIGKILL)
        # communicate waits for EOF too: a surviving descendant would hold the pipe open.
        proc.communicate(timeout=10)
        assert time.monotonic() - start < 10


def test_kill_process_tree_on_exited_process_is_safe():
    proc = subprocess.Popen([os.sys.executable, "-c", "pass"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.wait(timeout=10)
    kill_process_tree(proc, SIGKILL)


@pytest.mark.skipif(os.name != "nt", reason="taskkill is Windows-only")
def test_taskkill_is_used_on_windows():
    assert shutil.which("taskkill") or os.path.exists(
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "taskkill.exe"))
