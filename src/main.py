"""CLI entry point for capcut-drive-sync (--auth, --sync-once, --watch)."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys

# Allow running both `python -m src.main` and `python src/main.py`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import ConfigError, load_config
from src.drive_client import DriveAuthError, DriveClient, authenticate
from src.state import StateStore
from src.watcher import sync_once, watch_exports


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="[%(asctime)s] %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Keep noisy HTTP client libraries quiet unless verbose mode is enabled
    if not verbose:
        logging.getLogger("googleapiclient.discovery").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="capcut-drive-sync",
        description=(
            "Watch CapCut exports, upload finished videos to Google Drive with "
            "MD5 verification, and safely move verified exports to the Recycle Bin."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--auth",
        action="store_true",
        help="Run one-time Google Drive OAuth2 browser login and save token.json.",
    )
    mode.add_argument(
        "--sync-once",
        action="store_true",
        help="Scan CapCut export folder once, upload new exports, verify, and prompt.",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Continuously watch CapCut export folder for new finished exports.",
    )
    parser.add_argument(
        "--config",
        default="config.toml",
        help="Path to config.toml (default: config.toml).",
    )
    parser.add_argument(
        "--reauth",
        action="store_true",
        help="With --auth, force a fresh OAuth2 login even if token.json exists.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=args.verbose)
    logger = logging.getLogger("capcut_drive_sync")

    try:
        config = load_config(args.config, require_folder_id=not args.auth)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.auth:
        try:
            authenticate(
                config.paths.credentials_file,
                config.paths.token_file,
                force_reauth=args.reauth,
            )
            logger.info("Google Drive authentication succeeded! Ready to sync.")
            return 0
        except DriveAuthError as exc:
            logger.error("%s", exc)
            return 1
        except Exception as exc:
            logger.exception("Authentication failed: %s", exc)
            return 1

    try:
        drive_client = DriveClient.from_oauth(
            config.paths.credentials_file,
            config.paths.token_file,
        )
    except DriveAuthError as exc:
        logger.error("%s", exc)
        return 1

    state = StateStore(config.paths.state_file)

    try:
        if args.sync_once:
            counts = sync_once(config, state, drive_client)
            return 1 if counts["failed"] > 0 else 0
        if args.watch:
            watch_exports(config, state, drive_client)
            return 0
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
