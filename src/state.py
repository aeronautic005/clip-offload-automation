"""Persistent state tracking for uploaded and kept-local video exports.

Stores verified upload metadata in a local gitignored `state.json` so files
that were uploaded (and especially files the user chose to keep locally) are
never uploaded a second time.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Literal

__all__ = [
    "Disposition",
    "StateStore",
    "UploadRecord",
]

logger = logging.getLogger(__name__)

Disposition = Literal["uploaded", "recycled", "kept_local"]


@dataclass
class UploadRecord:
    md5: str
    filename: str
    local_path: str
    size_bytes: int
    mtime_ns: int
    drive_file_id: str
    drive_web_link: str
    uploaded_at: str
    disposition: Disposition = "uploaded"


def _normalize_path(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


class StateStore:
    """JSON-backed store of verified uploads and kept-local decisions."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._records_by_md5: dict[str, UploadRecord] = {}
        self.load()

    def load(self) -> None:
        """Load existing state from disk, or initialize empty state."""
        self._records_by_md5.clear()
        if not self.state_file.exists():
            return

        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Could not read state file %s (%s); starting with empty state.",
                self.state_file,
                exc,
            )
            return

        files_dict = raw.get("files", {}) if isinstance(raw, dict) else {}
        for md5_key, entry in files_dict.items():
            if not isinstance(entry, dict):
                continue
            try:
                record = UploadRecord(
                    md5=str(entry.get("md5", md5_key)).lower(),
                    filename=str(entry["filename"]),
                    local_path=str(entry["local_path"]),
                    size_bytes=int(entry["size_bytes"]),
                    mtime_ns=int(entry.get("mtime_ns", 0)),
                    drive_file_id=str(entry["drive_file_id"]),
                    drive_web_link=str(entry.get("drive_web_link", "")),
                    uploaded_at=str(entry.get("uploaded_at", "")),
                    disposition=entry.get("disposition", "uploaded"),
                )
                self._records_by_md5[record.md5] = record
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Skipping malformed state entry %s: %s", md5_key, exc)

    def save(self) -> None:
        """Atomically persist state to disk."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "files": {
                md5: asdict(record)
                for md5, record in sorted(self._records_by_md5.items())
            },
        }
        tmp_path = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.state_file)

    def get_by_md5(self, md5: str) -> UploadRecord | None:
        return self._records_by_md5.get(md5.lower())

    def get_by_file_signature(self, path: Path) -> UploadRecord | None:
        """Fast check matching normalized path, byte size, and mtime_ns.

        Avoids re-hashing multi-GB kept-local videos on every scan.
        """
        if not path.exists():
            return None
        try:
            stat = path.stat()
        except OSError:
            return None

        norm_path = _normalize_path(path)
        for record in self._records_by_md5.values():
            if (
                record.local_path == norm_path
                and record.size_bytes == stat.st_size
                and record.mtime_ns == stat.st_mtime_ns
            ):
                return record
        return None

    def is_already_tracked(self, path: Path, *, md5: str | None = None) -> bool:
        """Return True if this file was already uploaded (whether recycled or kept local)."""
        if md5 is not None and self.get_by_md5(md5) is not None:
            return True
        return self.get_by_file_signature(path) is not None

    def record_upload(
        self,
        *,
        path: Path,
        md5: str,
        size_bytes: int,
        drive_file_id: str,
        drive_web_link: str = "",
        disposition: Disposition = "uploaded",
    ) -> UploadRecord:
        """Record a verified upload and persist immediately."""
        mtime_ns = 0
        if path.exists():
            try:
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0

        record = UploadRecord(
            md5=md5.lower(),
            filename=path.name,
            local_path=_normalize_path(path),
            size_bytes=size_bytes,
            mtime_ns=mtime_ns,
            drive_file_id=drive_file_id,
            drive_web_link=drive_web_link,
            uploaded_at=datetime.now(timezone.utc).isoformat(),
            disposition=disposition,
        )
        self._records_by_md5[record.md5] = record
        self.save()
        return record

    def update_disposition(self, md5: str, disposition: Disposition) -> None:
        """Update whether the user recycled or kept a verified upload."""
        record = self._records_by_md5.get(md5.lower())
        if record is None:
            return
        record.disposition = disposition
        self.save()

    @property
    def records(self) -> list[UploadRecord]:
        return list(self._records_by_md5.values())
