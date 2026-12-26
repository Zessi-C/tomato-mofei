from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import EnvSettings, RuntimeSettings, ensure_parent_dir


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Database:
    def __init__(self, db_path: str, env_defaults: EnvSettings | None = None) -> None:
        self.path: Path = ensure_parent_dir(db_path)
        self._lock = threading.RLock()
        self._env_defaults = env_defaults or EnvSettings()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subscriptions (
                    book_id TEXT PRIMARY KEY,
                    book_name TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    format TEXT NOT NULL DEFAULT 'epub',
                    remote_filename TEXT NOT NULL,
                    target_dir TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auto_sync INTEGER NOT NULL DEFAULT 1,
                    local_file_path TEXT NOT NULL DEFAULT '',
                    local_size INTEGER NOT NULL DEFAULT 0,
                    local_sha256 TEXT NOT NULL DEFAULT '',
                    local_mtime TEXT NOT NULL DEFAULT '',
                    latest_chapter TEXT NOT NULL DEFAULT '',
                    is_finished INTEGER DEFAULT NULL,
                    local_chapters INTEGER NOT NULL DEFAULT 0,
                    remote_chapters INTEGER NOT NULL DEFAULT 0,
                    last_checked_at TEXT NOT NULL DEFAULT '',
                    last_updated_at TEXT NOT NULL DEFAULT '',
                    last_update_status TEXT NOT NULL DEFAULT 'idle',
                    last_update_message TEXT NOT NULL DEFAULT '',
                    last_synced_sha256 TEXT NOT NULL DEFAULT '',
                    last_synced_size INTEGER NOT NULL DEFAULT 0,
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    last_sync_status TEXT NOT NULL DEFAULT 'pending',
                    last_sync_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    category TEXT NOT NULL,
                    level TEXT NOT NULL,
                    book_id TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS progress_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    book_path TEXT NOT NULL,
                    format TEXT NOT NULL,
                    progress_permille INTEGER NOT NULL DEFAULT 0,
                    raw_header_hex TEXT NOT NULL
                );
                """
            )
            # Lightweight schema migration for existing DBs
            cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(subscriptions)").fetchall()
            }
            if "local_mtime" not in cols:
                conn.execute(
                    "ALTER TABLE subscriptions ADD COLUMN local_mtime TEXT NOT NULL DEFAULT ''"
                )
            if "latest_chapter" not in cols:
                conn.execute(
                    "ALTER TABLE subscriptions ADD COLUMN latest_chapter TEXT NOT NULL DEFAULT ''"
                )
            if "is_finished" not in cols:
                conn.execute(
                    "ALTER TABLE subscriptions ADD COLUMN is_finished INTEGER DEFAULT NULL"
                )

    # ---------- Settings ----------

    def get_settings(self) -> RuntimeSettings:
        base = {
            "tomato_base_url": self._env_defaults.tomato_base_url,
            "tomato_password": self._env_defaults.tomato_password,
            "mofei_host": self._env_defaults.mofei_host,
            "mofei_auto_discover": self._env_defaults.mofei_auto_discover,
            "mofei_target_dir": self._env_defaults.mofei_target_dir,
            "default_book_format": self._env_defaults.default_book_format,
            "update_cron": self._env_defaults.update_cron,
            "mofei_poll_seconds": self._env_defaults.mofei_poll_seconds,
            "auto_sync_on_connect": self._env_defaults.auto_sync_on_connect,
            "auto_update_enabled": self._env_defaults.auto_update_enabled,
        }
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            for r in rows:
                if r["key"] in base:
                    try:
                        base[r["key"]] = json.loads(r["value"])
                    except json.JSONDecodeError:
                        base[r["key"]] = r["value"]
        return RuntimeSettings(**base)

    def save_settings(self, patch: dict[str, Any]) -> RuntimeSettings:
        current = self.get_settings().model_dump()
        for k, v in patch.items():
            if k in current and v is not None:
                current[k] = v
        validated = RuntimeSettings(**current)
        with self._lock, self._connect() as conn:
            for k, v in validated.model_dump().items():
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
        return validated

    # ---------- Subscriptions ----------

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subscriptions ORDER BY created_at DESC, book_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_subscription(self, book_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE book_id = ?", (book_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_subscription(
        self,
        *,
        book_id: str,
        book_name: str,
        author: str = "",
        fmt: str = "epub",
        remote_filename: str | None = None,
        target_dir: str = "",
        enabled: bool = True,
        auto_sync: bool = True,
        is_finished: bool | int | None = None,
    ) -> dict[str, Any]:
        fmt = fmt.lower().strip()
        if fmt not in ("epub", "txt"):
            raise ValueError("format must be 'epub' or 'txt'")
        safe_name = sanitize_filename(book_name or book_id)
        final_filename = (remote_filename or "").strip() or f"{safe_name}.{fmt}"
        if not final_filename.lower().endswith(f".{fmt}"):
            final_filename = f"{Path(final_filename).stem}.{fmt}"
        norm_finished = None if is_finished is None else (1 if bool(is_finished) else 0)

        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT book_id FROM subscriptions WHERE book_id = ?", (book_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET book_name = ?, author = ?, format = ?, remote_filename = ?,
                        target_dir = ?, enabled = ?, auto_sync = ?,
                        is_finished = COALESCE(?, is_finished)
                    WHERE book_id = ?
                    """,
                    (
                        book_name,
                        author,
                        fmt,
                        final_filename,
                        target_dir.strip(),
                        1 if enabled else 0,
                        1 if auto_sync else 0,
                        norm_finished,
                        book_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO subscriptions(
                        book_id, book_name, author, format, remote_filename, target_dir,
                        enabled, auto_sync, is_finished, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        book_name,
                        author,
                        fmt,
                        final_filename,
                        target_dir.strip(),
                        1 if enabled else 0,
                        1 if auto_sync else 0,
                        norm_finished,
                        now,
                    ),
                )
        result = self.get_subscription(book_id)
        assert result is not None
        return result

    def update_subscription_fields(self, book_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_subscription(book_id)
        allowed = {
            "book_name",
            "author",
            "format",
            "remote_filename",
            "target_dir",
            "enabled",
            "auto_sync",
            "local_file_path",
            "local_size",
            "local_sha256",
            "local_mtime",
            "latest_chapter",
            "is_finished",
            "local_chapters",
            "remote_chapters",
            "last_checked_at",
            "last_updated_at",
            "last_update_status",
            "last_update_message",
            "last_synced_sha256",
            "last_synced_size",
            "last_synced_at",
            "last_sync_status",
            "last_sync_message",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if "is_finished" in filtered:
            val = filtered["is_finished"]
            filtered["is_finished"] = None if val is None else (1 if bool(val) else 0)
        if not filtered:
            return self.get_subscription(book_id)
        cols = ", ".join(f"{k} = ?" for k in filtered)
        vals = list(filtered.values()) + [book_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE subscriptions SET {cols} WHERE book_id = ?", vals)
        return self.get_subscription(book_id)

    def delete_subscription(self, book_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE book_id = ?", (book_id,))
            return cur.rowcount > 0

    def reset_inflight_statuses(self) -> None:
        """Reset stale in-flight statuses left behind if the process restarted mid-task."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE subscriptions SET last_update_status = 'idle', last_update_message = '' "
                "WHERE last_update_status IN ('running', 'queued')"
            )
            conn.execute(
                "UPDATE subscriptions SET last_sync_status = 'pending', last_sync_message = '' "
                "WHERE last_sync_status IN ('running', 'queued')"
            )

    # ---------- Logs & Progress Backups ----------

    def add_log(
        self, category: str, message: str, *, level: str = "info", book_id: str = ""
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_logs(created_at, category, level, book_id, message) VALUES(?, ?, ?, ?, ?)",
                (utc_now_iso(), category, level, book_id, message),
            )
            # Keep most recent 500 log rows
            conn.execute(
                "DELETE FROM sync_logs WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT 500)"
            )

    def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def save_progress_backup(
        self, book_path: str, fmt: str, progress_permille: int, raw_header: bytes
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO progress_backups(created_at, book_path, format, progress_permille, raw_header_hex) "
                "VALUES(?, ?, ?, ?, ?)",
                (utc_now_iso(), book_path, fmt, progress_permille, raw_header.hex()),
            )
            conn.execute(
                "DELETE FROM progress_backups WHERE id NOT IN "
                "(SELECT id FROM progress_backups ORDER BY id DESC LIMIT 200)"
            )

    def get_latest_progress_backup(self, book_path: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM progress_backups WHERE book_path = ? ORDER BY id DESC LIMIT 1",
                (book_path,),
            ).fetchone()
            return dict(row) if row else None


def sanitize_filename(name: str) -> str:
    invalid = '\\/:*?"<>|'
    out = "".join("_" if ch in invalid else ch for ch in name.strip())
    out = out.strip(". ")
    return out or "book"
