"""Google Drive OAuth2 authentication, chunked resumable upload, and MD5 verification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import logging
import mimetypes
from pathlib import Path
from typing import Any

__all__ = [
    "DriveAuthError",
    "DriveClient",
    "DriveError",
    "SCOPES",
    "UploadResult",
    "VerificationResult",
    "authenticate",
    "compute_file_md5",
    "verify_upload_integrity",
]

logger = logging.getLogger(__name__)

# Full Drive scope allows uploading to and creating YYYY-MM subfolders inside
# any existing folder ID the user provides in config.toml.
SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
MD5_STREAM_CHUNK_BYTES = 8 * 1024 * 1024  # 8 MB


class DriveError(RuntimeError):
    """Base error for Google Drive operations."""


class DriveAuthError(DriveError):
    """Raised when OAuth2 credentials are missing or authentication fails."""


@dataclass(frozen=True)
class VerificationResult:
    verified: bool
    local_md5: str
    remote_md5: str | None
    local_size: int
    remote_size: int | None
    reason: str


@dataclass(frozen=True)
class UploadResult:
    drive_file_id: str
    drive_web_link: str
    folder_id: str
    verification: VerificationResult


def compute_file_md5(
    path: Path,
    chunk_size: int = MD5_STREAM_CHUNK_BYTES,
) -> tuple[str, int]:
    """Stream-hash a file to compute its MD5 hex digest and exact byte size."""
    hasher = hashlib.md5()
    total_bytes = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
            total_bytes += len(chunk)
    return hasher.hexdigest().lower(), total_bytes


def verify_upload_integrity(
    *,
    local_md5: str,
    local_size: int,
    remote_md5: str | None,
    remote_size: int | str | None,
) -> VerificationResult:
    """Strictly verify that Google Drive's md5Checksum and size match 100%."""
    normalized_local_md5 = local_md5.strip().lower()
    normalized_remote_md5 = remote_md5.strip().lower() if remote_md5 else None

    parsed_remote_size: int | None = None
    if remote_size is not None and str(remote_size).strip() != "":
        try:
            parsed_remote_size = int(remote_size)
        except (TypeError, ValueError):
            parsed_remote_size = None

    if not normalized_remote_md5:
        return VerificationResult(
            verified=False,
            local_md5=normalized_local_md5,
            remote_md5=None,
            local_size=local_size,
            remote_size=parsed_remote_size,
            reason="Google Drive did not return an md5Checksum for the uploaded file.",
        )

    if parsed_remote_size is None:
        return VerificationResult(
            verified=False,
            local_md5=normalized_local_md5,
            remote_md5=normalized_remote_md5,
            local_size=local_size,
            remote_size=None,
            reason="Google Drive did not return a valid byte size for the uploaded file.",
        )

    if normalized_remote_md5 != normalized_local_md5:
        return VerificationResult(
            verified=False,
            local_md5=normalized_local_md5,
            remote_md5=normalized_remote_md5,
            local_size=local_size,
            remote_size=parsed_remote_size,
            reason=(
                f"MD5 mismatch: local={normalized_local_md5} vs "
                f"remote={normalized_remote_md5}."
            ),
        )

    if parsed_remote_size != local_size:
        return VerificationResult(
            verified=False,
            local_md5=normalized_local_md5,
            remote_md5=normalized_remote_md5,
            local_size=local_size,
            remote_size=parsed_remote_size,
            reason=(
                f"Byte size mismatch: local={local_size} vs "
                f"remote={parsed_remote_size}."
            ),
        )

    return VerificationResult(
        verified=True,
        local_md5=normalized_local_md5,
        remote_md5=normalized_remote_md5,
        local_size=local_size,
        remote_size=parsed_remote_size,
        reason="MD5 checksum and byte size match 100%.",
    )


def authenticate(
    credentials_file: Path,
    token_file: Path,
    *,
    force_reauth: bool = False,
) -> Any:
    """Authenticate via OAuth2 Desktop flow and persist/refresh token.json."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if not force_reauth and token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not force_reauth:
            logger.info("Refreshing expired Google Drive OAuth token...")
            creds.refresh(Request())
        else:
            if not credentials_file.exists():
                raise DriveAuthError(
                    f"OAuth credentials file not found: {credentials_file}. "
                    "Download your Desktop OAuth client JSON from Google Cloud Console "
                    "and save it as credentials.json."
                )
            logger.info("Opening browser for Google Drive OAuth2 login...")
            flow = InstalledAppFlow.from_client_secrets_file(
                str(credentials_file), SCOPES
            )
            creds = flow.run_local_server(port=0)

        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(creds.to_json(), encoding="utf-8")
        logger.info("Saved Google Drive OAuth token to %s", token_file)

    return creds


class DriveClient:
    """Wrapper around the official Google Drive v3 API for resumable uploads."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._month_folder_cache: dict[tuple[str, str], str] = {}

    @classmethod
    def from_oauth(
        cls,
        credentials_file: Path,
        token_file: Path,
        *,
        force_reauth: bool = False,
    ) -> DriveClient:
        from googleapiclient.discovery import build

        creds = authenticate(
            credentials_file, token_file, force_reauth=force_reauth
        )
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return cls(service)

    def get_or_create_month_folder(
        self,
        parent_folder_id: str,
        *,
        dt: datetime | None = None,
    ) -> str:
        """Find or create a YYYY-MM subfolder inside `parent_folder_id`."""
        month_name = (dt or datetime.now()).strftime("%Y-%m")
        cache_key = (parent_folder_id, month_name)
        if cache_key in self._month_folder_cache:
            return self._month_folder_cache[cache_key]

        escaped_name = month_name.replace("'", "\\'")
        query = (
            f"'{parent_folder_id}' in parents "
            f"and name = '{escaped_name}' "
            f"and mimeType = '{FOLDER_MIME_TYPE}' "
            "and trashed = false"
        )
        response = (
            self._service.files()
            .list(
                q=query,
                spaces="drive",
                fields="files(id, name)",
                pageSize=1,
            )
            .execute()
        )
        existing = response.get("files", [])
        if existing:
            folder_id = existing[0]["id"]
            logger.debug("Using existing Drive folder %s (%s)", month_name, folder_id)
        else:
            created = (
                self._service.files()
                .create(
                    body={
                        "name": month_name,
                        "mimeType": FOLDER_MIME_TYPE,
                        "parents": [parent_folder_id],
                    },
                    fields="id",
                )
                .execute()
            )
            folder_id = created["id"]
            logger.info("Created Drive month subfolder %s (%s)", month_name, folder_id)

        self._month_folder_cache[cache_key] = folder_id
        return folder_id

    def upload_and_verify(
        self,
        path: Path,
        *,
        target_folder_id: str,
        organize_by_month: bool = True,
        chunk_size_bytes: int = 16 * 1024 * 1024,
        local_md5: str | None = None,
        local_size: int | None = None,
    ) -> UploadResult:
        """Perform a chunked resumable upload and strictly verify MD5 + byte size."""
        from googleapiclient.http import MediaFileUpload

        if local_md5 is None or local_size is None:
            logger.info("Computing local MD5 checksum for %s...", path.name)
            local_md5, local_size = compute_file_md5(path)

        destination_folder_id = target_folder_id
        if organize_by_month:
            file_dt = datetime.fromtimestamp(path.stat().st_mtime)
            destination_folder_id = self.get_or_create_month_folder(
                target_folder_id, dt=file_dt
            )

        mime_type, _ = mimetypes.guess_type(str(path))
        mime_type = mime_type or "video/mp4"

        media = MediaFileUpload(
            str(path),
            mimetype=mime_type,
            chunksize=chunk_size_bytes,
            resumable=True,
        )
        metadata = {
            "name": path.name,
            "parents": [destination_folder_id],
        }

        request = self._service.files().create(
            body=metadata,
            media_body=media,
            fields="id, name, size, md5Checksum, webViewLink",
        )

        logger.info(
            "Starting resumable upload: %s (%.2f MB, chunk=%d MB)",
            path.name,
            local_size / (1024 * 1024),
            chunk_size_bytes // (1024 * 1024),
        )

        response = None
        last_logged_bucket = -1
        while response is None:
            status, response = request.next_chunk(num_retries=5)
            if status:
                pct = int(status.progress() * 100)
                bucket = pct // 10
                if bucket > last_logged_bucket:
                    logger.info("Upload progress [%s]: %d%%", path.name, pct)
                    last_logged_bucket = bucket

        logger.info("Upload transfer finished [%s]: 100%%", path.name)

        verification = verify_upload_integrity(
            local_md5=local_md5,
            local_size=local_size,
            remote_md5=response.get("md5Checksum"),
            remote_size=response.get("size"),
        )

        if verification.verified:
            logger.info(
                "Integrity verified [%s]: MD5=%s, size=%d bytes",
                path.name,
                verification.local_md5,
                verification.local_size,
            )
        else:
            logger.error(
                "Integrity verification FAILED [%s]: %s",
                path.name,
                verification.reason,
            )

        return UploadResult(
            drive_file_id=str(response.get("id", "")),
            drive_web_link=str(response.get("webViewLink", "")),
            folder_id=destination_folder_id,
            verification=verification,
        )
