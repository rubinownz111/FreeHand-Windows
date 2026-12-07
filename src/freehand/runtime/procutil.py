"""Shell discovery and process-group handling for the standalone runtime and CLI."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any


if os.name == "nt":
    import ctypes
    import weakref
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.TerminateJobObject.restype = wintypes.BOOL
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

SIGKILL = getattr(signal, "SIGKILL", 9)
SIGTERM = signal.SIGTERM


def find_bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash") or shutil.which("sh")
    # Windows also ships a bash.exe that launches WSL. Resolve Bash from Git for Windows itself.
    candidates = []
    for name in ("git.exe", "bash.exe"):
        if executable := shutil.which(name):
            candidates.extend(Path(executable).parents[:4])
    candidates.extend(Path(os.environ[name]) / subdir for name, subdir in (
        ("ProgramFiles", "Git"), ("ProgramFiles(x86)", "Git"), ("LOCALAPPDATA", "Programs/Git"),
    ) if os.environ.get(name))
    for root in candidates:
        bash = root / "usr" / "bin" / "bash.exe"
        if bash.is_file() and (root / "cmd" / "git.exe").is_file():
            return str(bash)
    return None


def git_executable() -> str:
    if os.name == "nt" and (bash := find_bash()):
        root = Path(bash).parents[2]
        for name in ("mingw64", "mingw32", "clangarm64"):
            git = root / name / "bin" / "git.exe"
            if git.is_file():
                return str(git)
    return "git"


def process_group() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def assign_job(proc: Any) -> None:
    """Keep a Windows job handle until the caller releases the process."""
    if os.name != "nt":
        return
    handle = _kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, proc.pid)
    if not handle:
        return
    try:
        job = _kernel.CreateJobObjectW(None, None)
        if job:
            if _kernel.AssignProcessToJobObject(job, handle):
                proc._freehand_job = job
                proc._freehand_job_close = weakref.finalize(proc, _kernel.CloseHandle, job)
            else:
                _kernel.CloseHandle(job)
    finally:
        _kernel.CloseHandle(handle)


def start_grouped_process(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
    proc = subprocess.Popen(*args, **process_group(), **kwargs)
    assign_job(proc)
    return proc


def release_job(proc: Any) -> None:
    close = getattr(proc, "_freehand_job_close", None)
    if close:
        close()
        proc._freehand_job = None


def kill_process_tree(proc: Any, sig: int = SIGKILL) -> None:
    """Stop a command and its descendants without signalling the caller's console."""
    if os.name == "nt":
        job = getattr(proc, "_freehand_job", None)
        if job and _kernel.TerminateJobObject(job, 1):
            return
        if proc.poll() is not None:
            return
        try:
            result = subprocess.run(
                [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"),
                 "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
    else:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
