"""Native Windows confirmation dialogs, Recycle Bin cleanup, and toast alerts.

Safety guarantees:
- Never calls os.remove() or Path.unlink(); always uses send2trash.
- Confirmation dialog defaults to No (MB_DEFBUTTON2) so accidental Enter never recycles.
- Never offers cleanup unless VerificationResult.verified is True.
"""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
from typing import Callable

from src.drive_client import VerificationResult

__all__ = [
    "confirm_move_to_recycle_bin",
    "format_bytes",
    "move_to_recycle_bin",
    "notify_error",
    "notify_storage_freed",
    "notify_toast",
    "notify_upload_started",
    "notify_verification_failed",
    "offer_safe_cleanup",
]

logger = logging.getLogger(__name__)

APP_ID = "CapCut Drive Sync"

# Win32 MessageBoxW flags
_MB_YESNO = 0x00000004
_MB_ICONQUESTION = 0x00000020
_MB_DEFBUTTON2 = 0x00000100  # Default to "No" for safety
_MB_SETFOREGROUND = 0x00010000
_MB_TOPMOST = 0x00040000
_IDYES = 6


def format_bytes(num_bytes: int) -> str:
    """Format a byte count into a human-readable string (e.g. '1.85 GB', '420.5 MB')."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 ** 2:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 ** 3:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def notify_toast(title: str, message: str) -> None:
    """Display a Windows toast notification via winotify (best-effort)."""
    if os.name != "nt":
        logger.info("[Toast] %s: %s", title, message)
        return

    try:
        from winotify import Notification

        toast = Notification(app_id=APP_ID, title=title, msg=message)
        toast.show()
    except Exception as exc:
        logger.debug("Toast notification skipped (%s): %s - %s", exc, title, message)


def notify_upload_started(filename: str, size_bytes: int) -> None:
    notify_toast(
        "Uploading CapCut Export",
        f"Uploading {filename} ({format_bytes(size_bytes)}) to Google Drive...",
    )


def notify_storage_freed(filename: str, size_bytes: int) -> None:
    notify_toast(
        "Moved to Recycle Bin",
        f"{filename} recycled — freed {format_bytes(size_bytes)} of local storage.",
    )


def notify_verification_failed(filename: str, reason: str) -> None:
    notify_toast(
        "Upload Verification Failed",
        f"{filename} was kept locally. {reason}",
    )


def notify_error(filename: str, error_message: str) -> None:
    notify_toast(
        "CapCut Drive Sync Error",
        f"Failed to sync {filename}: {error_message}",
    )


def confirm_move_to_recycle_bin(filename: str, size_bytes: int) -> bool:
    """Show a native Windows Yes/No dialog asking whether to recycle the local export."""
    size_label = format_bytes(size_bytes)
    prompt_text = (
        f"Uploaded {filename} ({size_label}) to Google Drive (MD5 verified).\n\n"
        "Move local file to the Windows Recycle Bin?"
    )
    title = "CapCut Drive Sync — Safe Cleanup"

    if os.name == "nt":
        flags = (
            _MB_YESNO
            | _MB_ICONQUESTION
            | _MB_DEFBUTTON2
            | _MB_SETFOREGROUND
            | _MB_TOPMOST
        )
        result = ctypes.windll.user32.MessageBoxW(0, prompt_text, title, flags)
        return result == _IDYES

    # Non-Windows fallback (terminal prompt)
    answer = input(f"{prompt_text} [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


def move_to_recycle_bin(path: Path) -> None:
    """Safely send a file to the Windows Recycle Bin via send2trash (never os.remove)."""
    from send2trash import send2trash

    send2trash(str(path))


def offer_safe_cleanup(
    path: Path,
    verification: VerificationResult,
    *,
    confirm_fn: Callable[[str, int], bool] = confirm_move_to_recycle_bin,
    recycle_fn: Callable[[Path], None] = move_to_recycle_bin,
    freed_toast_fn: Callable[[str, int], None] = notify_storage_freed,
    failed_toast_fn: Callable[[str, str], None] = notify_verification_failed,
) -> bool:
    """Offer safe Recycle Bin cleanup ONLY if MD5 + size verification passed 100%.

    Returns:
        True if the file was verified, confirmed by the user, and moved to the
        Recycle Bin; False otherwise.
    """
    if not verification.verified:
        logger.error(
            "Refusing to offer cleanup for %s because verification failed: %s",
            path.name,
            verification.reason,
        )
        failed_toast_fn(path.name, verification.reason)
        return False

    if not confirm_fn(path.name, verification.local_size):
        logger.info("User chose to keep local file: %s", path.name)
        return False

    recycle_fn(path)
    logger.info(
        "Moved %s to Windows Recycle Bin (freed %s).",
        path.name,
        format_bytes(verification.local_size),
    )
    freed_toast_fn(path.name, verification.local_size)
    return True
