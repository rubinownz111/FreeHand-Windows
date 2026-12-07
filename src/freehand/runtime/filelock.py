"""Advisory file locking shared by the client and the standalone runner."""
from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
from typing import Iterator

IS_WINDOWS = os.name == "nt"

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_IO_PENDING = 997

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED)
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL


def session_lock_path(session_dir: Path, home_dir: Path | None = None) -> Path:
    """Where a session's advisory lock lives. On Windows it sits outside *session_dir* so trashing the folder can
    hold the lock across shutil.move without WinError 32."""
    if not IS_WINDOWS:
        return session_dir / ".state" / "session.lock"
    root = home_dir or Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))
    key = hashlib.sha256(os.path.normcase(str(session_dir.resolve())).encode("utf-8")).hexdigest()[:20]
    return root / "locks" / f"session-{key}.lock"


def _lock_handle(fd: int, *, exclusive: bool, blocking: bool) -> None:
    if IS_WINDOWS:
        handle = msvcrt.get_osfhandle(fd)
        flags = (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0) | (0 if blocking else _LOCKFILE_FAIL_IMMEDIATELY)
        ov = _OVERLAPPED()
        if not _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if not blocking and err in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
                raise BlockingIOError(err, "lock is held by another process")
            raise ctypes.WinError(err)
        return
    if fcntl is not None:
        flags = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)


def _unlock_handle(fd: int) -> None:
    if IS_WINDOWS:
        handle = msvcrt.get_osfhandle(fd)
        ov = _OVERLAPPED()
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
        return
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Cross-process advisory file lock (flock on POSIX, LockFileEx on Windows). Raises BlockingIOError when
    *blocking* is False and the lock is held."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a+") as f:
        _lock_handle(f.fileno(), exclusive=True, blocking=blocking)
        try:
            yield
        finally:
            try:
                _unlock_handle(f.fileno())
            except OSError:
                pass


def is_file_locked(path: Path) -> bool:
    """True when another handle currently holds an exclusive lock on *path*."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            _lock_handle(fd, exclusive=False, blocking=False)
        except BlockingIOError:
            return True
        except OSError:
            return False
        try:
            _unlock_handle(fd)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)
