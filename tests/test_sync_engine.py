from __future__ import annotations

from pathlib import Path

from app.config import EnvSettings
from app.db import Database
from app.sync_engine import should_sync_book


def test_should_sync_book_diff_cases() -> None:
    # Missing on M4
    ok, _ = should_sync_book(
        local_sha="aaa", local_size=100, last_synced_sha="", remote_size=None
    )
    assert ok is True

    # Exact match -> skip
    ok, _ = should_sync_book(
        local_sha="aaa", local_size=100, last_synced_sha="aaa", remote_size=100
    )
    assert ok is False

    # NAS updated content (new sha) -> sync
    ok, _ = should_sync_book(
        local_sha="bbb", local_size=120, last_synced_sha="aaa", remote_size=100
    )
    assert ok is True

    # Remote file size differs (e.g. user deleted/replaced manually on M4) -> sync
    ok, _ = should_sync_book(
        local_sha="aaa", local_size=100, last_synced_sha="aaa", remote_size=90
    )
    assert ok is True

    # Force sync overrides exact match
    ok, _ = should_sync_book(
        local_sha="aaa", local_size=100, last_synced_sha="aaa", remote_size=100, force=True
    )
    assert ok is True


def test_db_subscriptions_and_settings(tmp_path: Path) -> None:
    env = EnvSettings(
        state_db_path=str(tmp_path / "test.db"),
        mofei_host="192.168.1.50",
        mofei_target_dir="/番茄",
        default_book_format="epub",
    )
    db = Database(env.state_db_path, env)

    s = db.get_settings()
    assert s.mofei_target_dir == "/番茄"
    assert s.default_book_format == "epub"

    saved = db.save_settings({"mofei_host": "192.168.1.99", "update_cron": "30 4 * * *"})
    assert saved.mofei_host == "192.168.1.99"
    assert saved.update_cron == "30 4 * * *"

    sub = db.upsert_subscription(book_id="7318247498772674083", book_name="十日终焉", fmt="epub")
    assert sub["remote_filename"] == "十日终焉.epub"
    assert sub["format"] == "epub"

    db.save_progress_backup("/番茄/十日终焉.epub", "epub", 516, b"\x01" * 82)
    bkp = db.get_latest_progress_backup("/番茄/十日终焉.epub")
    assert bkp is not None
    assert bkp["progress_permille"] == 516
    assert len(bytes.fromhex(bkp["raw_header_hex"])) == 82
