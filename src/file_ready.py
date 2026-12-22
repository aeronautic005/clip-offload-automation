"""Render-complete detection for CapCut video exports.

Ensures partially rendered or still-locked video files are never uploaded:
1. Filters out temporary, hidden, and non-video filenames.
2. Verifies file size is non-zero and stops changing for `render_settle_seconds`.
3. Verifies Windows has released exclusive file locks before returning ready.
"""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import time
from typing import Callable

from src.config import WatcherConfig

__all__ = [
    "is_candidate_video",
    "is_file_unlocked",
    "is_ignored_filename",
    "wait_until_ready",
]

logger = logging.getLogger(__name__)

# Win32 CreateFileW constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def is_ignored_filename(filename: str, watcher_cfg: WatcherConfig) -> bool:
    """Return True if a filename matches temporary/partial file patterns."""
    lower = filename.lower()
    if any(lower.startswith(prefix) for prefix in watcher_cfg.ignore_prefixes):
        return True
    if any(lower.endswith(suffix) for suffix in watcher_cfg.ignore_suffixes):
        return True
    if ".tmp." in lower or "~$" in lower:
        return True
    return False


def is_candidate_video(path: Path, watcher_cfg: WatcherConfig) -> bool:
    """Return True if `path` looks like a real exported video file to track."""
    name = path.name
    if not name or is_ignored_filename(name, watcher_cfg):
        return False
    return path.suffix.lower() in watcher_cfg.video_extensions


def is_file_unlocked(path: Path) -> bool:
    """Return True if no other process holds an open handle/lock on `path`.

    On Windows, opens the file with dwShareMode=0 (exclusive access) via
    kernel32.CreateFileW. If CapCut or any encoder still has the file open for
    writing/muxing, CreateFileW fails with ERROR_SHARING_VIOLATION and we return False.
    """
    if not path.exists() or not path.is_file():
        return False

    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateFileW(
            str(path),
            _GENERIC_READ | _GENERIC_WRITE,
            0,  # Exclusive access: fails if any other process has it open
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE_VALUE:
            return False
        kernel32.CloseHandle(handle)
        return True

    # Non-Windows fallback
    try:
        with path.open("r+b"):
            return True
    except OSError:
        return False


def wait_until_ready(
    path: Path,
    *,
    settle_seconds: float = 5.0,
    poll_interval: float = 1.0,
    timeout_seconds: float | None = None,
    lock_checker: Callable[[Path], bool] = is_file_unlocked,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Block until `path` is non-empty, size-stable, and unlocked.

    Args:
        path: Path to the exported video file.
        settle_seconds: Seconds the file must remain unchanged and unlocked.
        poll_interval: Seconds between checks.
        timeout_seconds: Optional max wait duration; returns False on timeout.
        lock_checker: Callable returning True when file has no exclusive lock.
        sleep_fn: Sleep function (injectable for fast unit tests).
        clock_fn: Monotonic clock function (injectable for deterministic tests).

    Returns:
        True when the file is completely rendered and ready for upload,
        False if the file vanished or timed out.
    """
    start_time = clock_fn()
    last_sig: tuple[int, int] | None = None
    stable_since: float | None = None

    while True:
        if not path.exists() or not path.is_file():
            logger.debug("File disappeared while waiting for render: %s", path)
            return False

        try:
            stat = path.stat()
        except OSError:
            logger.debug("Unable to stat file while waiting: %s", path)
            return False

        sig = (stat.st_size, stat.st_mtime_ns)
        now = clock_fn()
        unlocked = stat.st_size > 0 and lock_checker(path)

        if stat.st_size > 0 and unlocked and sig == last_sig:
            if stable_since is None:
                stable_since = now
            elapsed_stable = now - stable_since
            if elapsed_stable >= settle_seconds:
                logger.info(
                    "Export ready: %s (%.2f MB, stable %.1fs)",
                    path.name,
                    stat.st_size / (1024 * 1024),
                    elapsed_stable,
                )
                return True
        else:
            if stat.st_size > 0 and unlocked:
                # First observation of this size/mtime while unlocked: start stability timer.
                last_sig = sig
                stable_since = now
                if settle_seconds == 0:
                    return True
            else:
                last_sig = sig
                stable_since = None

        if timeout_seconds is not None and (now - start_time) >= timeout_seconds:
            logger.warning(
                "Timed out waiting for export to finish: %s (after %.1fs)",
                path.name,
                now - start_time,
            )
            return False

        sleep_fn(poll_interval)
