"""Unit tests for render-ready detection, MD5 verification, safe cleanup, and state tracking."""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.config import AppConfig, ConfigError, DriveConfig, PathsConfig, WatcherConfig, load_config
from src.drive_client import (
    DriveClient,
    UploadResult,
    VerificationResult,
    compute_file_md5,
    verify_upload_integrity,
)
from src.file_ready import is_candidate_video, is_ignored_filename, wait_until_ready
from src.main import build_parser
from src.prompts import format_bytes, offer_safe_cleanup
from src.state import StateStore
from src.watcher import list_candidate_exports, process_export


# ---------------------------------------------------------------------------
# 1. Render-ready detection & temp-file filtering
# ---------------------------------------------------------------------------


def test_temp_and_non_video_files_are_filtered_out() -> None:
    cfg = WatcherConfig()

    ignored_cases = [
        ".hidden.mp4",
        "~capcut_export.mp4",
        "temp_1218.mp4",
        "TMP_render.mp4",
        "1218.mp4.tmp",
        "1218.mp4.part",
        "1218.mp4.partial",
        "1218.mp4.crdownload",
        "1218.tmp.mp4",
        "~$1218.mp4",
        "notes.txt",
        "thumbnail.png",
    ]
    for name in ignored_cases:
        assert not is_candidate_video(Path(name), cfg), f"Expected {name} to be ignored"

    assert is_ignored_filename("temp_video.mp4", cfg)
    assert is_candidate_video(Path("1218.mp4"), cfg)
    assert is_candidate_video(Path("Highlight_Reel.MOV"), cfg)
    assert is_candidate_video(Path("clutch_play.mkv"), cfg)


def test_wait_until_ready_waits_for_size_stability_and_lock_release(tmp_path: Path) -> None:
    video = tmp_path / "export.mp4"
    video.write_bytes(b"a" * 100)

    # Simulate a fake monotonic clock advancing 1.0s per poll
    now = {"t": 0.0}
    step = {"i": 0}

    def fake_clock() -> float:
        return now["t"]

    def fake_sleep(seconds: float) -> None:
        now["t"] += seconds
        step["i"] += 1
        # Step 1: file is still growing
        if step["i"] == 1:
            with video.open("ab") as f:
                f.write(b"b" * 200)

    # Locked during steps 0, 1, 2; unlocked starting at step 3
    def fake_lock_checker(_path: Path) -> bool:
        return step["i"] >= 3

    ready = wait_until_ready(
        video,
        settle_seconds=3.0,
        poll_interval=1.0,
        timeout_seconds=15.0,
        lock_checker=fake_lock_checker,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
    )

    assert ready is True
    # Unlocked first observed at t=3.0, must stay stable for 3.0s -> finishes at t=6.0
    assert now["t"] >= 6.0


def test_wait_until_ready_times_out_when_file_stays_locked(tmp_path: Path) -> None:
    video = tmp_path / "still_rendering.mp4"
    video.write_bytes(b"x" * 1024)

    now = {"t": 0.0}

    ready = wait_until_ready(
        video,
        settle_seconds=2.0,
        poll_interval=1.0,
        timeout_seconds=4.0,
        lock_checker=lambda _p: False,
        sleep_fn=lambda s: now.__setitem__("t", now["t"] + s),
        clock_fn=lambda: now["t"],
    )

    assert ready is False


def test_wait_until_ready_returns_false_if_file_vanishes(tmp_path: Path) -> None:
    missing = tmp_path / "gone.mp4"
    assert wait_until_ready(missing, settle_seconds=1.0, poll_interval=0.1) is False


# ---------------------------------------------------------------------------
# 2. MD5 checksum & strict verification
# ---------------------------------------------------------------------------


def test_compute_file_md5_matches_hashlib(tmp_path: Path) -> None:
    payload = b"capcut-highlight-frame-" * 5000
    video = tmp_path / "clip.mp4"
    video.write_bytes(payload)

    digest, size = compute_file_md5(video, chunk_size=1024)

    assert digest == hashlib.md5(payload).hexdigest()
    assert size == len(payload)


def test_verify_upload_integrity_passes_on_exact_match() -> None:
    result = verify_upload_integrity(
        local_md5="d41d8cd98f00b204e9800998ecf8427e",
        local_size=123456,
        remote_md5="D41D8CD98F00B204E9800998ECF8427E",
        remote_size="123456",
    )
    assert result.verified is True
    assert result.remote_size == 123456


@pytest.mark.parametrize(
    "remote_md5,remote_size",
    [
        ("00000000000000000000000000000000", "123456"),  # MD5 mismatch
        ("d41d8cd98f00b204e9800998ecf8427e", "123455"),  # Byte size mismatch
        (None, "123456"),                                 # Missing remote MD5
        ("", "123456"),                                   # Empty remote MD5
        ("d41d8cd98f00b204e9800998ecf8427e", None),       # Missing remote size
        ("d41d8cd98f00b204e9800998ecf8427e", "not-an-int"),
    ],
)
def test_verify_upload_integrity_fails_on_any_mismatch_or_missing_field(
    remote_md5: str | None,
    remote_size: str | None,
) -> None:
    result = verify_upload_integrity(
        local_md5="d41d8cd98f00b204e9800998ecf8427e",
        local_size=123456,
        remote_md5=remote_md5,
        remote_size=remote_size,
    )
    assert result.verified is False


def test_offer_safe_cleanup_never_prompts_or_recycles_when_unverified(tmp_path: Path) -> None:
    video = tmp_path / "corrupt.mp4"
    video.write_bytes(b"data")

    failed_verification = VerificationResult(
        verified=False,
        local_md5="aaa",
        remote_md5="bbb",
        local_size=4,
        remote_size=4,
        reason="MD5 mismatch",
    )

    confirm_mock = MagicMock(return_value=True)
    recycle_mock = MagicMock()
    freed_toast_mock = MagicMock()
    failed_toast_mock = MagicMock()

    recycled = offer_safe_cleanup(
        video,
        failed_verification,
        confirm_fn=confirm_mock,
        recycle_fn=recycle_mock,
        freed_toast_fn=freed_toast_mock,
        failed_toast_fn=failed_toast_mock,
    )

    assert recycled is False
    confirm_mock.assert_not_called()
    recycle_mock.assert_not_called()
    freed_toast_mock.assert_not_called()
    failed_toast_mock.assert_called_once_with("corrupt.mp4", "MD5 mismatch")


def test_offer_safe_cleanup_recycles_only_when_user_clicks_yes(tmp_path: Path) -> None:
    video = tmp_path / "good.mp4"
    video.write_bytes(b"12345678")

    ok_verification = VerificationResult(
        verified=True,
        local_md5="abc",
        remote_md5="abc",
        local_size=8,
        remote_size=8,
        reason="Match",
    )

    # User clicks No -> do not recycle
    recycle_no = MagicMock()
    freed_no = MagicMock()
    assert (
        offer_safe_cleanup(
            video,
            ok_verification,
            confirm_fn=lambda _n, _s: False,
            recycle_fn=recycle_no,
            freed_toast_fn=freed_no,
        )
        is False
    )
    recycle_no.assert_not_called()
    freed_no.assert_not_called()

    # User clicks Yes -> recycle and fire storage-freed toast
    recycle_yes = MagicMock()
    freed_yes = MagicMock()
    assert (
        offer_safe_cleanup(
            video,
            ok_verification,
            confirm_fn=lambda _n, _s: True,
            recycle_fn=recycle_yes,
            freed_toast_fn=freed_yes,
        )
        is True
    )
    recycle_yes.assert_called_once_with(video)
    freed_yes.assert_called_once_with("good.mp4", 8)


def test_format_bytes() -> None:
    assert format_bytes(500) == "500 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(50 * 1024 * 1024) == "50.0 MB"
    assert format_bytes(int(1.85 * 1024**3)) == "1.85 GB"


# ---------------------------------------------------------------------------
# 3. State tracking & duplicate prevention
# ---------------------------------------------------------------------------


def test_state_store_persists_and_prevents_reupload_of_kept_local_files(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    video = tmp_path / "1218.mp4"
    video.write_bytes(b"highlight video bytes")
    md5, size = compute_file_md5(video)

    store = StateStore(state_file)
    assert not store.is_already_tracked(video, md5=md5)

    store.record_upload(
        path=video,
        md5=md5,
        size_bytes=size,
        drive_file_id="drive_123",
        drive_web_link="https://drive.google.com/file/d/drive_123/view",
        disposition="kept_local",
    )

    # Reload from disk in a brand-new StateStore instance
    reloaded = StateStore(state_file)
    assert reloaded.is_already_tracked(video)
    assert reloaded.is_already_tracked(video, md5=md5)
    record = reloaded.get_by_md5(md5)
    assert record is not None
    assert record.disposition == "kept_local"
    assert record.drive_file_id == "drive_123"


def test_process_export_skips_kept_local_file_on_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export_dir = tmp_path / "Videos"
    export_dir.mkdir()
    video = export_dir / "1222.mp4"
    video.write_bytes(b"finished capcut export content")
    md5, size = compute_file_md5(video)

    cfg = AppConfig(
        paths=PathsConfig(
            capcut_export_dir=export_dir,
            credentials_file=tmp_path / "credentials.json",
            token_file=tmp_path / "token.json",
            state_file=tmp_path / "state.json",
        ),
        drive=DriveConfig(target_folder_id="folder_abc", organize_by_month=True),
        watcher=WatcherConfig(render_settle_seconds=0.0, poll_interval_seconds=0.01),
    )
    state = StateStore(cfg.paths.state_file)

    fake_drive = MagicMock()
    fake_drive.upload_and_verify.return_value = UploadResult(
        drive_file_id="file_999",
        drive_web_link="https://drive.google.com/file/d/file_999/view",
        folder_id="month_folder_1",
        verification=VerificationResult(
            verified=True,
            local_md5=md5,
            remote_md5=md5,
            local_size=size,
            remote_size=size,
            reason="Match",
        ),
    )

    # User chooses "No" (keep local) and suppress Windows toasts
    monkeypatch.setattr("src.watcher.notify_upload_started", lambda *_a, **_k: None)
    monkeypatch.setattr("src.watcher.offer_safe_cleanup", lambda *_a, **_k: False)

    first = process_export(video, config=cfg, state=state, drive_client=fake_drive)
    second = process_export(video, config=cfg, state=state, drive_client=fake_drive)

    assert first == "kept_local"
    assert second == "skipped_tracked"
    assert fake_drive.upload_and_verify.call_count == 1


# ---------------------------------------------------------------------------
# 4. Config validation
# ---------------------------------------------------------------------------


def test_load_config_enforces_folder_id_except_for_auth(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[paths]\ncapcut_export_dir = "C:/Videos"\n\n'
        '[drive]\ntarget_folder_id = "YOUR_GOOGLE_DRIVE_FOLDER_ID"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError):
        load_config(cfg_file, require_folder_id=True)

    cfg = load_config(cfg_file, require_folder_id=False)
    assert cfg.drive.organize_by_month is True
    assert cfg.drive.chunk_size_mb == 16


# ---------------------------------------------------------------------------
# 5. Additional edge cases (0-byte files, corrupt state, subfolder isolation,
#    failed verification pipeline, Drive YYYY-MM folder lookup, CLI parser)
# ---------------------------------------------------------------------------


def test_wait_until_ready_never_accepts_zero_byte_file(tmp_path: Path) -> None:
    empty_video = tmp_path / "placeholder.mp4"
    empty_video.write_bytes(b"")

    now = {"t": 0.0}
    ready = wait_until_ready(
        empty_video,
        settle_seconds=1.0,
        poll_interval=1.0,
        timeout_seconds=3.0,
        lock_checker=lambda _p: True,
        sleep_fn=lambda s: now.__setitem__("t", now["t"] + s),
        clock_fn=lambda: now["t"],
    )
    assert ready is False


def test_state_store_recovers_gracefully_from_corrupt_json(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text("{not valid json!!!", encoding="utf-8")

    store = StateStore(state_file)
    assert store.records == []


def test_process_export_does_not_record_or_recycle_on_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export_dir = tmp_path / "Videos"
    export_dir.mkdir()
    video = export_dir / "bad_upload.mp4"
    video.write_bytes(b"original local bytes")
    md5, size = compute_file_md5(video)

    cfg = AppConfig(
        paths=PathsConfig(
            capcut_export_dir=export_dir,
            credentials_file=tmp_path / "credentials.json",
            token_file=tmp_path / "token.json",
            state_file=tmp_path / "state.json",
        ),
        drive=DriveConfig(target_folder_id="folder_abc"),
        watcher=WatcherConfig(render_settle_seconds=0.0, poll_interval_seconds=0.01),
    )
    state = StateStore(cfg.paths.state_file)

    fake_drive = MagicMock()
    fake_drive.upload_and_verify.return_value = UploadResult(
        drive_file_id="file_bad",
        drive_web_link="",
        folder_id="folder_abc",
        verification=VerificationResult(
            verified=False,
            local_md5=md5,
            remote_md5="00000000000000000000000000000000",
            local_size=size,
            remote_size=size,
            reason="MD5 mismatch",
        ),
    )

    monkeypatch.setattr("src.watcher.notify_upload_started", lambda *_a, **_k: None)
    monkeypatch.setattr("src.prompts.notify_verification_failed", lambda *_a, **_k: None)
    confirm_spy = MagicMock(return_value=True)
    monkeypatch.setattr("src.prompts.confirm_move_to_recycle_bin", confirm_spy)

    outcome = process_export(video, config=cfg, state=state, drive_client=fake_drive)

    assert outcome == "verification_failed"
    assert video.exists()
    assert not state.is_already_tracked(video, md5=md5)
    confirm_spy.assert_not_called()


def test_list_candidate_exports_ignores_subfolders_and_sorts_oldest_first(tmp_path: Path) -> None:
    # Sibling subfolder (e.g. NVIDIA raw clips) must never be scanned
    nvidia_dir = tmp_path / "NVIDIA"
    nvidia_dir.mkdir()
    (nvidia_dir / "raw_clip.mp4").write_bytes(b"raw")

    newer = tmp_path / "1222.mp4"
    older = tmp_path / "1218.mp4"
    older.write_bytes(b"older")
    newer.write_bytes(b"newer")
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_700_001_000, 1_700_001_000))

    cfg = AppConfig(
        paths=PathsConfig(
            capcut_export_dir=tmp_path,
            credentials_file=tmp_path / "credentials.json",
            token_file=tmp_path / "token.json",
            state_file=tmp_path / "state.json",
        ),
        drive=DriveConfig(target_folder_id="folder_abc"),
    )

    candidates = list_candidate_exports(tmp_path, cfg)
    assert [p.name for p in candidates] == ["1218.mp4", "1222.mp4"]


def test_drive_client_month_folder_reuses_and_caches_existing_folder() -> None:
    service = MagicMock()
    service.files.return_value.list.return_value.execute.return_value = {
        "files": [{"id": "month_id_2026_12", "name": "2026-12"}]
    }

    client = DriveClient(service)
    dt = datetime(2026, 12, 22)

    first_id = client.get_or_create_month_folder("root_folder", dt=dt)
    second_id = client.get_or_create_month_folder("root_folder", dt=dt)

    assert first_id == "month_id_2026_12"
    assert second_id == "month_id_2026_12"
    # Second call hits in-memory cache without another API query
    assert service.files.return_value.list.call_count == 1
    service.files.return_value.create.assert_not_called()


def test_drive_client_month_folder_creates_when_missing() -> None:
    service = MagicMock()
    service.files.return_value.list.return_value.execute.return_value = {"files": []}
    service.files.return_value.create.return_value.execute.return_value = {
        "id": "created_month_id"
    }

    client = DriveClient(service)
    folder_id = client.get_or_create_month_folder("root_folder", dt=datetime(2026, 12, 22))

    assert folder_id == "created_month_id"
    service.files.return_value.create.assert_called_once()


def test_cli_parser_modes_are_mutually_exclusive() -> None:
    parser = build_parser()

    assert parser.parse_args(["--auth"]).auth is True
    assert parser.parse_args(["--sync-once"]).sync_once is True
    assert parser.parse_args(["--watch", "-v"]).watch is True

    with pytest.raises(SystemExit):
        parser.parse_args(["--auth", "--watch"])

    with pytest.raises(SystemExit):
        parser.parse_args([])

