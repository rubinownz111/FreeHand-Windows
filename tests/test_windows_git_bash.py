"""Exercise the installed Windows CLI with Git for Windows and a scripted local model."""
from __future__ import annotations

import contextlib
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fakes import FakeResponses, call, say
from freehand import mcp, session
from freehand.runtime.filelock import file_lock, is_file_locked, session_lock_path
from freehand.runtime.procutil import find_bash

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows and Git for Windows integration")


def run_cli(cwd, *args):
    return subprocess.run([sys.executable, "-m", "freehand", *args], cwd=cwd, capture_output=True,
                          encoding="utf-8", timeout=25)


def test_headless_file_with_spaces_unicode_and_session_lifecycle(tmp_path, monkeypatch):
    work = tmp_path / "project with spaces"
    work.mkdir()
    monkeypatch.setenv("FREEHAND_WINDOWS_TEST_KEY", "offline-test")
    command = "printf '%s' 'café' > 'notes 文件.txt'"
    replies = [[call("bash", 1, command=command)], [say("first ✓")], [say("resumed ✓")]]
    with contextlib.closing(FakeResponses(replies)) as provider:
        session.write_settings({"api_base": provider.url, "api_key_env": "FREEHAND_WINDOWS_TEST_KEY",
                                "model": "offline", "session_titles": "off"})
        first = run_cli(work, "-p", "create a file")
        assert first.returncode == 0 and "first ✓" in first.stdout, first.stderr
        assert (work / "notes 文件.txt").read_text(encoding="utf-8") == "café"
        resumed = run_cli(work, "-c", "-p", "continue")
        assert resumed.returncode == 0 and "resumed ✓" in resumed.stdout, resumed.stderr
    directory, = list(session.sessions_dir().iterdir())
    lock = session_lock_path(directory)
    with file_lock(lock):
        assert is_file_locked(lock)
        removal = run_cli(work, "sessions", "rm", directory.name, "-y")
        assert removal.returncode != 0 and directory.exists()
    assert not is_file_locked(lock)
    export = run_cli(work, "sessions", "export", directory.name)
    assert export.returncode == 0 and "resumed ✓" in export.stdout
    removal = run_cli(work, "sessions", "rm", directory.name, "-y")
    assert removal.returncode == 0 and not directory.exists(), removal.stderr


def test_interactive_console_runs_and_quits(tmp_path, monkeypatch):
    from freehand.winpty import ConPtyProcess

    monkeypatch.setenv("FREEHAND_WINDOWS_TEST_KEY", "offline-test")
    work = tmp_path / "interactive project"
    work.mkdir()
    replies = [[call("bash", 1, command="printf ok > interactive.txt")], [say("WIN_INTERACTIVE_OK")]]
    with contextlib.closing(FakeResponses(replies)) as provider:
        session.write_settings({"api_base": provider.url, "api_key_env": "FREEHAND_WINDOWS_TEST_KEY",
                                "model": "offline", "session_titles": "off"})
        session.set_trust(work, True)
        terminal = ConPtyProcess([sys.executable, "-m", "freehand"], cwd=work, env=os.environ)
        chunks: queue.Queue[bytes] = queue.Queue()

        def read():
            while data := terminal.read():
                chunks.put(data)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        output = b""

        def wait_for(needle):
            nonlocal output
            deadline = time.monotonic() + 15
            while needle not in output and time.monotonic() < deadline:
                try:
                    output += chunks.get(timeout=.1)
                except queue.Empty:
                    if terminal.poll() is not None:
                        break
            assert needle in output, output[-5000:]

        try:
            wait_for(b"Ask anything")
            terminal.write(b"create a file\r")
            wait_for(b"WIN_INTERACTIVE_OK")
            assert (work / "interactive.txt").read_text() == "ok"
            terminal.write(b"/quit\r")
            assert terminal.wait(10) == 0
        finally:
            terminal.close()
            reader.join(3)


def test_web_terminal_uses_git_bash_and_shuts_down(tmp_path):
    from freehand.terminals import Terminal

    assert find_bash() and Path(find_bash()).name.lower() == "bash.exe"
    terminal = Terminal(tmp_path, "test")
    try:
        terminal.resize(31, 101)
        terminal.write("printf 'GIT_%s\\n' BASH_OK\r")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and "GIT_BASH_OK" not in terminal.read()["output"]:
            time.sleep(.05)
        assert "GIT_BASH_OK" in terminal.read()["output"]
    finally:
        terminal.close()
    assert terminal.process.poll() is not None


def test_persistent_mcp_reuses_and_stops_its_worker(tmp_path):
    python = shutil.which("python.exe") or sys.executable
    script = tmp_path / "test server.py"
    script.write_text('''import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        result = {"protocolVersion": "2025-03-26", "capabilities": {}} if msg["method"] == "initialize" else {
            "tools": [{"name": str(os.getpid()), "inputSchema": {"type": "object"}}]}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
''', encoding="utf-8")
    spec = {"command": python, "args": [str(script)], "persistent": True}
    session.write_settings({"mcp_servers": {"offline": spec}})
    client = mcp.PersistentClient("offline", spec, timeout=10)
    try:
        with client:
            first = client.tools()
        with mcp.PersistentClient("offline", spec, timeout=10) as again:
            assert first == again.tools() and first[0]["name"].isdigit()
    finally:
        if client.sock.exists():
            mcp._persistent_call(client.sock, {"op": "stop"}, timeout=5)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and client.sock.exists():
        time.sleep(.05)
    assert not client.sock.exists()
