"""Configuration loader and validator for capcut-drive-sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib

__all__ = [
    "AppConfig",
    "ConfigError",
    "DriveConfig",
    "PLACEHOLDER_FOLDER_ID",
    "PathsConfig",
    "WatcherConfig",
    "load_config",
]

PLACEHOLDER_FOLDER_ID = "YOUR_GOOGLE_DRIVE_FOLDER_ID"

DEFAULT_VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv")
DEFAULT_IGNORE_PREFIXES = (".", "~", "temp", "tmp")
DEFAULT_IGNORE_SUFFIXES = (
    ".tmp",
    ".part",
    ".partial",
    ".crdownload",
    ".download",
    ".incomplete",
)


class ConfigError(ValueError):
    """Raised when config.toml is missing or contains invalid values."""


@dataclass(frozen=True)
class PathsConfig:
    capcut_export_dir: Path
    credentials_file: Path
    token_file: Path
    state_file: Path


@dataclass(frozen=True)
class DriveConfig:
    target_folder_id: str
    organize_by_month: bool = True
    chunk_size_mb: int = 16

    @property
    def chunk_size_bytes(self) -> int:
        return self.chunk_size_mb * 1024 * 1024


@dataclass(frozen=True)
class WatcherConfig:
    video_extensions: tuple[str, ...] = DEFAULT_VIDEO_EXTENSIONS
    render_settle_seconds: float = 5.0
    poll_interval_seconds: float = 1.0
    ignore_prefixes: tuple[str, ...] = DEFAULT_IGNORE_PREFIXES
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES


@dataclass(frozen=True)
class AppConfig:
    paths: PathsConfig
    drive: DriveConfig
    watcher: WatcherConfig = field(default_factory=WatcherConfig)


def _resolve_path(raw_path: str, base_dir: Path) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def load_config(
    config_path: str | Path = "config.toml",
    *,
    require_folder_id: bool = True,
) -> AppConfig:
    """Load and validate configuration from a TOML file.

    Args:
        config_path: Path to config.toml.
        require_folder_id: If True, reject empty or placeholder Drive folder IDs.
            Pass False for commands like `--auth` that don't upload yet.
    """
    cfg_file = Path(config_path).expanduser().resolve()
    if not cfg_file.exists():
        raise ConfigError(
            f"Config file not found: {cfg_file}. "
            "Copy config.example.toml to config.toml and fill in your settings."
        )

    try:
        with cfg_file.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {cfg_file}: {exc}") from exc

    base_dir = cfg_file.parent

    paths_section = raw.get("paths") or {}
    drive_section = raw.get("drive") or {}
    watcher_section = raw.get("watcher") or {}

    raw_export_dir = paths_section.get("capcut_export_dir")
    if not raw_export_dir or not isinstance(raw_export_dir, str):
        raise ConfigError("[paths].capcut_export_dir must be a non-empty path string.")

    paths_cfg = PathsConfig(
        capcut_export_dir=_resolve_path(raw_export_dir, base_dir),
        credentials_file=_resolve_path(
            str(paths_section.get("credentials_file", "credentials.json")), base_dir
        ),
        token_file=_resolve_path(
            str(paths_section.get("token_file", "token.json")), base_dir
        ),
        state_file=_resolve_path(
            str(paths_section.get("state_file", "state.json")), base_dir
        ),
    )

    folder_id = str(drive_section.get("target_folder_id", "")).strip()
    if require_folder_id and (not folder_id or folder_id == PLACEHOLDER_FOLDER_ID):
        raise ConfigError(
            "[drive].target_folder_id is not configured. "
            "Set it to your Google Drive folder ID in config.toml."
        )

    organize_by_month = bool(drive_section.get("organize_by_month", True))
    chunk_size_mb = int(drive_section.get("chunk_size_mb", 16))
    if chunk_size_mb < 1:
        raise ConfigError("[drive].chunk_size_mb must be at least 1.")

    drive_cfg = DriveConfig(
        target_folder_id=folder_id,
        organize_by_month=organize_by_month,
        chunk_size_mb=chunk_size_mb,
    )

    raw_exts = watcher_section.get("video_extensions", list(DEFAULT_VIDEO_EXTENSIONS))
    if not isinstance(raw_exts, list) or not raw_exts:
        raise ConfigError("[watcher].video_extensions must be a non-empty list.")
    video_extensions = tuple(
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in (str(e).strip() for e in raw_exts)
        if ext
    )

    render_settle_seconds = float(watcher_section.get("render_settle_seconds", 5.0))
    if render_settle_seconds < 0:
        raise ConfigError("[watcher].render_settle_seconds cannot be negative.")

    poll_interval_seconds = float(watcher_section.get("poll_interval_seconds", 1.0))
    if poll_interval_seconds <= 0:
        raise ConfigError("[watcher].poll_interval_seconds must be positive.")

    raw_prefixes = watcher_section.get("ignore_prefixes", list(DEFAULT_IGNORE_PREFIXES))
    ignore_prefixes = tuple(str(p).lower() for p in raw_prefixes)

    raw_suffixes = watcher_section.get("ignore_suffixes", list(DEFAULT_IGNORE_SUFFIXES))
    ignore_suffixes = tuple(str(s).lower() for s in raw_suffixes)

    watcher_cfg = WatcherConfig(
        video_extensions=video_extensions,
        render_settle_seconds=render_settle_seconds,
        poll_interval_seconds=poll_interval_seconds,
        ignore_prefixes=ignore_prefixes,
        ignore_suffixes=ignore_suffixes,
    )

    return AppConfig(paths=paths_cfg, drive=drive_cfg, watcher=watcher_cfg)
