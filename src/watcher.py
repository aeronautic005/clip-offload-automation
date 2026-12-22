"""Export processing pipeline, one-shot sync, and watchdog directory watcher."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import queue
import threading
import time
from typing import Literal

from src.config import AppConfig
from src.drive_client import DriveClient, compute_file_md5
from src.file_ready import is_candidate_video, wait_until_ready
from src.prompts import notify_error, notify_upload_started, offer_safe_cleanup
from src.state import StateStore

__all__ = [
    "ProcessOutcome",
    "list_candidate_exports",
    "process_export",
    "sync_once",
    "watch_exports",
]

logger = logging.getLogger(__name__)

ProcessOutcome = Literal[
    "skipped_ignored",
    "skipped_tracked",
    "not_ready",
    "verification_failed",
    "recycled",
    "kept_local",
    "error",
]


def process_export(
    path: Path,
    *,
    config: AppConfig,
    state: StateStore,
    drive_client: DriveClient,
) -> ProcessOutcome:
    """Run the full detect -> wait -> hash -> upload -> verify -> prompt pipeline."""
    if not path.is_file() or not is_candidate_video(path, config.watcher):
        return "skipped_ignored"

    if state.get_by_file_signature(path) is not None:
        logger.debug("Skipping already-tracked export (signature match): %s", path.name)
        return "skipped_tracked"

    logger.info("Detected candidate export: %s — waiting for render to finish...", path.name)
    ready = wait_until_ready(
        path,
        settle_seconds=config.watcher.render_settle_seconds,
        poll_interval=config.watcher.poll_interval_seconds,
    )
    if not ready:
        return "not_ready"

    if state.get_by_file_signature(path) is not None:
        logger.debug("Skipping already-tracked export after settle: %s", path.name)
        return "skipped_tracked"

    try:
        local_md5, local_size = compute_file_md5(path)
    except OSError as exc:
        logger.error("Failed to read %s for MD5 hashing: %s", path.name, exc)
        notify_error(path.name, str(exc))
        return "error"

    if state.is_already_tracked(path, md5=local_md5):
        logger.info(
            "Skipping %s — identical content (MD5=%s) was already uploaded.",
            path.name,
            local_md5,
        )
        return "skipped_tracked"

    notify_upload_started(path.name, local_size)

    try:
        upload_result = drive_client.upload_and_verify(
            path,
            target_folder_id=config.drive.target_folder_id,
            organize_by_month=config.drive.organize_by_month,
            chunk_size_bytes=config.drive.chunk_size_bytes,
            local_md5=local_md5,
            local_size=local_size,
        )
    except Exception as exc:
        logger.exception("Upload failed for %s: %s", path.name, exc)
        notify_error(path.name, str(exc))
        return "error"

    if not upload_result.verification.verified:
        # offer_safe_cleanup refuses deletion and fires the verification-failed alert.
        offer_safe_cleanup(path, upload_result.verification)
        return "verification_failed"

    state.record_upload(
        path=path,
        md5=local_md5,
        size_bytes=local_size,
        drive_file_id=upload_result.drive_file_id,
        drive_web_link=upload_result.drive_web_link,
        disposition="uploaded",
    )

    recycled = offer_safe_cleanup(path, upload_result.verification)
    disposition = "recycled" if recycled else "kept_local"
    state.update_disposition(local_md5, disposition)
    return disposition


def list_candidate_exports(export_dir: Path, config: AppConfig) -> list[Path]:
    """Return top-level candidate video files in `export_dir`, oldest first.

    Non-recursive by design so sibling subfolders (e.g. NVIDIA, Captures) inside
    C:\\Users\\<user>\\Videos are never touched.
    """
    if not export_dir.exists():
        raise FileNotFoundError(f"CapCut export directory does not exist: {export_dir}")

    candidates = [
        entry
        for entry in export_dir.iterdir()
        if entry.is_file() and is_candidate_video(entry, config.watcher)
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime)
    return candidates


def sync_once(
    config: AppConfig,
    state: StateStore,
    drive_client: DriveClient,
) -> dict[str, int]:
    """Scan the CapCut export directory once and process any new exports."""
    export_dir = config.paths.capcut_export_dir
    logger.info("Scanning %s for new CapCut exports...", export_dir)
    candidates = list_candidate_exports(export_dir, config)

    counts: dict[str, int] = {
        "scanned": len(candidates),
        "recycled": 0,
        "kept_local": 0,
        "skipped_tracked": 0,
        "failed": 0,
    }

    for video_path in candidates:
        outcome = process_export(
            video_path,
            config=config,
            state=state,
            drive_client=drive_client,
        )
        if outcome == "recycled":
            counts["recycled"] += 1
        elif outcome == "kept_local":
            counts["kept_local"] += 1
        elif outcome in ("skipped_tracked", "skipped_ignored"):
            counts["skipped_tracked"] += 1
        else:
            counts["failed"] += 1

    logger.info(
        "Sync complete: scanned=%d, recycled=%d, kept_local=%d, skipped=%d, failed=%d",
        counts["scanned"],
        counts["recycled"],
        counts["kept_local"],
        counts["skipped_tracked"],
        counts["failed"],
    )
    return counts


def watch_exports(
    config: AppConfig,
    state: StateStore,
    drive_client: DriveClient,
) -> None:
    """Continuously watch the CapCut export directory for newly rendered videos."""
    from watchdog.events import FileSystemEvent, FileSystemEventHandler
    from watchdog.observers import Observer

    export_dir = config.paths.capcut_export_dir
    if not export_dir.exists():
        raise FileNotFoundError(f"CapCut export directory does not exist: {export_dir}")

    work_queue: queue.Queue[Path | None] = queue.Queue()
    in_flight: set[str] = set()
    in_flight_lock = threading.Lock()
    stop_event = threading.Event()

    def enqueue_if_candidate(path: Path) -> None:
        if not is_candidate_video(path, config.watcher):
            return
        norm = os.path.normcase(str(path.resolve()))
        with in_flight_lock:
            if norm in in_flight:
                return
            in_flight.add(norm)
        work_queue.put(path)

    class _ExportEventHandler(FileSystemEventHandler):
        def on_created(self, event: FileSystemEvent) -> None:
            if not event.is_directory:
                enqueue_if_candidate(Path(event.src_path))

        def on_modified(self, event: FileSystemEvent) -> None:
            if not event.is_directory:
                enqueue_if_candidate(Path(event.src_path))

        def on_moved(self, event: FileSystemEvent) -> None:
            if not event.is_directory and getattr(event, "dest_path", None):
                enqueue_if_candidate(Path(event.dest_path))

    def worker() -> None:
        while not stop_event.is_set():
            try:
                path = work_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if path is None:
                work_queue.task_done()
                break

            norm = os.path.normcase(str(path.resolve()))
            try:
                process_export(
                    path,
                    config=config,
                    state=state,
                    drive_client=drive_client,
                )
            except Exception as exc:
                logger.exception("Unexpected error processing %s: %s", path, exc)
            finally:
                with in_flight_lock:
                    in_flight.discard(norm)
                work_queue.task_done()

    worker_thread = threading.Thread(target=worker, name="export-worker", daemon=True)
    worker_thread.start()

    # Queue any existing unhandled exports present at startup
    for existing in list_candidate_exports(export_dir, config):
        enqueue_if_candidate(existing)

    observer = Observer()
    observer.schedule(_ExportEventHandler(), str(export_dir), recursive=False)
    observer.start()
    logger.info("Watching %s for new CapCut exports... (Press Ctrl+C to stop)", export_dir)

    try:
        while not stop_event.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        logger.info("Stopping watcher (Ctrl+C received)...")
    finally:
        stop_event.set()
        observer.stop()
        observer.join(timeout=5)
        work_queue.put(None)
        worker_thread.join(timeout=5)
        logger.info("Watcher stopped cleanly.")
