"""Core orchestration: Tomato scheduled updates + MoFei M4 online watcher & diff sync."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.config import EnvSettings
from app.db import Database, utc_now_iso
from app.mofei_client import (
    MofeiClient,
    MofeiDeviceInfo,
    discover_mofei_host,
    normalize_mofei_path,
)
from app.tomato_client import TomatoClient


@dataclass
class UpdateTask:
    book_ids: tuple[str, ...] | None
    force_download: bool
    trigger: str


@dataclass
class SyncTask:
    book_ids: tuple[str, ...] | None
    force: bool
    trigger: str


@dataclass
class DeviceMonitorState:
    online: bool = False
    host: str = ""
    uid: str = ""
    version: str = ""
    language: str = ""
    last_seen_at: str = ""
    last_checked_at: str = ""
    syncing: bool = False
    updating: bool = False
    synced_this_session: bool = False
    consecutive_misses: int = 0
    last_sync_at: str = ""
    last_sync_summary: str = ""
    last_update_at: str = ""
    last_update_summary: str = ""
    sync_progress: dict[str, Any] | None = None
    current_update_book_id: str = ""
    current_update_book_name: str = ""
    update_queue: list[dict[str, Any]] = field(default_factory=list)
    update_queue_count: int = 0
    sync_queue: list[dict[str, Any]] = field(default_factory=list)
    sync_queue_count: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "online": self.online,
            "host": self.host,
            "uid": self.uid,
            "version": self.version,
            "language": self.language,
            "last_seen_at": self.last_seen_at,
            "last_checked_at": self.last_checked_at,
            "syncing": self.syncing,
            "updating": self.updating,
            "synced_this_session": self.synced_this_session,
            "last_sync_at": self.last_sync_at,
            "last_sync_summary": self.last_sync_summary,
            "last_update_at": self.last_update_at,
            "last_update_summary": self.last_update_summary,
            "sync_progress": self.sync_progress,
            "current_update_book_id": self.current_update_book_id,
            "current_update_book_name": self.current_update_book_name,
            "update_queue": list(self.update_queue),
            "update_queue_count": self.update_queue_count,
            "sync_queue": list(self.sync_queue),
            "sync_queue_count": self.sync_queue_count,
        }


def _db_finished_to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _normalize_book_ids(book_ids: list[str] | tuple[str, ...] | None) -> tuple[str, ...] | None:
    if not book_ids:
        return None
    seen: set[str] = set()
    ordered: list[str] = []
    for bid in book_ids:
        cleaned = str(bid).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return tuple(ordered) if ordered else None


class SyncEngine:
    def __init__(self, db: Database, env_settings: EnvSettings) -> None:
        self.db = db
        self.env_settings = env_settings
        self.state = DeviceMonitorState()
        self._state_lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._last_mdns_try = 0.0

        # Serial FIFO task queues so consecutive manual/scheduled clicks never get dropped
        self._update_queue_lock = threading.Lock()
        self._update_queue: deque[UpdateTask] = deque()
        self._active_update_task: UpdateTask | None = None
        self._update_worker: threading.Thread | None = None

        self._sync_queue_lock = threading.Lock()
        self._sync_queue: deque[SyncTask] = deque()
        self._active_sync_task: SyncTask | None = None
        self._sync_worker: threading.Thread | None = None

    # ---------- Clients ----------

    def _make_tomato_client(self) -> TomatoClient:
        s = self.db.get_settings()
        return TomatoClient(
            s.tomato_base_url,
            password=s.tomato_password,
            data_dir=self.env_settings.tomato_data_dir,
        )

    def _resolve_mofei_client(
        self, *, allow_mdns: bool = True
    ) -> tuple[MofeiClient | None, MofeiDeviceInfo | None]:
        s = self.db.get_settings()
        candidates: list[str] = []
        if s.mofei_host.strip():
            candidates.append(s.mofei_host.strip())
        if self.state.host and self.state.host not in candidates:
            candidates.append(self.state.host)

        for host in candidates:
            client = MofeiClient(host)
            info = client.probe(timeout=2.0)
            if info:
                return client, info

        if allow_mdns and s.mofei_auto_discover:
            now = time.monotonic()
            # Avoid hammering mDNS more than once every 15s when offline
            if now - self._last_mdns_try >= 15.0:
                self._last_mdns_try = now
                discovered = discover_mofei_host(timeout=2.0)
                if discovered and discovered not in candidates:
                    client = MofeiClient(discovered)
                    info = client.probe(timeout=2.0)
                    if info:
                        return client, info
        return None, None

    # ---------- Background M4 Watcher ----------

    def start_watcher(self) -> None:
        if self._watcher_thread and self._watcher_thread.is_alive():
            return
        self._stop_event.clear()
        self._watcher_thread = threading.Thread(
            target=self._watch_loop, name="mofei-watcher", daemon=True
        )
        self._watcher_thread.start()

    def stop_watcher(self) -> None:
        self._stop_event.set()
        if self._watcher_thread and self._watcher_thread.is_alive():
            self._watcher_thread.join(timeout=5.0)

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_mofei_once()
            except Exception as exc:
                self.db.add_log("device", f"M4 监控轮询异常: {exc}", level="error")
            poll_interval = max(2, self.db.get_settings().mofei_poll_seconds)
            self._stop_event.wait(poll_interval)

    def poll_mofei_once(self) -> dict[str, Any]:
        now_iso = utc_now_iso()
        client, info = self._resolve_mofei_client(allow_mdns=True)
        should_trigger_sync = False

        with self._state_lock:
            self.state.last_checked_at = now_iso
            if info and client:
                was_offline = not self.state.online
                self.state.online = True
                self.state.consecutive_misses = 0
                self.state.host = info.host
                self.state.uid = info.uid
                self.state.version = info.version
                self.state.language = info.language
                self.state.last_seen_at = now_iso

                if was_offline:
                    self.db.add_log(
                        "device",
                        f"检测到墨菲 M4 上线（{info.host}，固件 v{info.version}，UID {info.uid}）",
                    )

                settings = self.db.get_settings()
                if (
                    settings.auto_sync_on_connect
                    and not self.state.synced_this_session
                    and not self.state.syncing
                ):
                    should_trigger_sync = True
            else:
                self.state.consecutive_misses += 1
                if self.state.online and self.state.consecutive_misses >= 2:
                    self.state.online = False
                    self.state.synced_this_session = False
                    self.db.add_log("device", "墨菲 M4 已退出网页传输模式（离线）")

        if should_trigger_sync and client:
            self.enqueue_mofei_sync(trigger="auto", force=False)

        with self._state_lock:
            return self.state.to_dict()

    # ---------- Book Metadata Helpers ----------

    def _book_label(self, book_ids: tuple[str, ...] | None) -> str:
        if not book_ids:
            return "全部订阅"
        names: list[str] = []
        for bid in book_ids:
            sub = self.db.get_subscription(bid)
            names.append(f"《{sub['book_name']}》" if sub else bid)
        if len(names) <= 2:
            return "、".join(names)
        return f"{names[0]} 等 {len(names)} 本"

    def _serialize_queue_tasks(self, tasks: deque[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for task in tasks:
            book_ids = list(task.book_ids) if task.book_ids else []
            names: list[str] = []
            for bid in book_ids:
                sub = self.db.get_subscription(bid)
                names.append(sub["book_name"] if sub else bid)
            out.append(
                {
                    "book_ids": book_ids,
                    "book_names": names,
                    "all": task.book_ids is None,
                    "force": getattr(task, "force_download", getattr(task, "force", False)),
                    "trigger": task.trigger,
                }
            )
        return out

    def _sync_update_queue_state_locked(self) -> None:
        serialized = self._serialize_queue_tasks(self._update_queue)
        with self._state_lock:
            self.state.update_queue = serialized
            self.state.update_queue_count = len(serialized)

    def _sync_mofei_queue_state_locked(self) -> None:
        serialized = self._serialize_queue_tasks(self._sync_queue)
        with self._state_lock:
            self.state.sync_queue = serialized
            self.state.sync_queue_count = len(serialized)

    def refresh_book_meta_async(self, book_id: str) -> None:
        """Best-effort background lookup of book metadata (incl. finished status) via Tomato preview API."""

        def _worker() -> None:
            tomato = self._make_tomato_client()
            try:
                preview = tomato.preview_book(book_id, timeout_seconds=12.0)
                if not preview:
                    return
                sub = self.db.get_subscription(book_id)
                if not sub:
                    return
                patch: dict[str, Any] = {}
                if preview.get("finished") is not None:
                    patch["is_finished"] = bool(preview["finished"])
                if preview.get("author") and not sub.get("author"):
                    patch["author"] = str(preview["author"])
                if preview.get("chapter_count"):
                    patch["remote_chapters"] = int(preview["chapter_count"])
                if preview.get("last_chapter_title") and not sub.get("latest_chapter"):
                    patch["latest_chapter"] = str(preview["last_chapter_title"])
                if patch:
                    self.db.update_subscription_fields(book_id, **patch)
            except Exception:
                pass
            finally:
                tomato.close()

        threading.Thread(target=_worker, name=f"meta-{book_id}", daemon=True).start()

    def refresh_local_artifacts(self, tomato: TomatoClient | None = None) -> int:
        """Scan shared `/data` folder to match existing local `.epub`/`.txt` files for all subscriptions."""
        owns_client = tomato is None
        client = tomato or self._make_tomato_client()
        found = 0
        try:
            for sub in self.db.list_subscriptions():
                artifact = client.find_local_book_file(
                    sub["book_id"], sub["book_name"], sub["format"]
                )
                if artifact:
                    found += 1
                    patch: dict[str, Any] = {
                        "local_file_path": str(artifact.path),
                        "local_size": artifact.size,
                        "local_sha256": artifact.sha256,
                        "local_mtime": artifact.mtime_iso,
                    }
                    if artifact.latest_chapter:
                        patch["latest_chapter"] = artifact.latest_chapter
                    if artifact.author and not sub.get("author"):
                        patch["author"] = artifact.author
                    if artifact.chapter_count and not sub.get("local_chapters"):
                        patch["local_chapters"] = artifact.chapter_count
                    if artifact.is_finished is not None:
                        existing_finished = _db_finished_to_bool(sub.get("is_finished"))
                        if existing_finished is None or artifact.is_finished is True:
                            patch["is_finished"] = artifact.is_finished
                    if not sub.get("last_updated_at") and artifact.mtime_iso:
                        patch["last_updated_at"] = artifact.mtime_iso
                    self.db.update_subscription_fields(sub["book_id"], **patch)
            return found
        finally:
            if owns_client:
                client.close()

    # ---------- Tomato Update Queue & Execution ----------

    def enqueue_tomato_update(
        self,
        *,
        book_ids: list[str] | None = None,
        force_download: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """Enqueue a Tomato update task onto the FIFO worker queue instead of dropping concurrent clicks."""
        norm_ids = _normalize_book_ids(book_ids)

        with self._update_queue_lock:
            is_busy = self._active_update_task is not None or self._update_worker is not None or self.state.updating

            # Deduplicate against currently running / queued tasks
            if norm_ids is not None:
                with self._state_lock:
                    running_bid = self.state.current_update_book_id
                running_ids: set[str] = (
                    {running_bid}
                    if running_bid
                    else (
                        set(self._active_update_task.book_ids)
                        if (self._active_update_task and self._active_update_task.book_ids)
                        else set()
                    )
                )

                queued_ids: set[str] = set()
                for queued_task in self._update_queue:
                    if queued_task.book_ids is not None:
                        if queued_task.force_download or not force_download:
                            queued_ids.update(queued_task.book_ids)
                        else:
                            # Upgrade queued non-forced task to forced if it matches
                            if set(queued_task.book_ids) == set(norm_ids):
                                queued_task.force_download = True
                                queued_ids.update(queued_task.book_ids)

                # Filter out book_ids already running or already queued
                remaining = tuple(
                    bid for bid in norm_ids if bid not in running_ids and bid not in queued_ids
                )
                if not remaining:
                    label = self._book_label(norm_ids)
                    if all(bid in running_ids for bid in norm_ids):
                        return {
                            "ok": True,
                            "queued": False,
                            "already_running": True,
                            "queue_size": len(self._update_queue),
                            "message": f"{label} 正在更新中",
                        }
                    return {
                        "ok": True,
                        "queued": True,
                        "already_queued": True,
                        "queue_size": len(self._update_queue),
                        "message": f"{label} 已在更新队列中",
                    }
                norm_ids = remaining
            else:
                # Full-check deduplication
                for queued_task in self._update_queue:
                    if queued_task.book_ids is None:
                        if force_download and not queued_task.force_download:
                            queued_task.force_download = True
                        return {
                            "ok": True,
                            "queued": True,
                            "already_queued": True,
                            "queue_size": len(self._update_queue),
                            "message": "全量追更任务已在队列中",
                        }
                if (
                    self._active_update_task is not None
                    and self._active_update_task.book_ids is None
                    and (self._active_update_task.force_download or not force_download)
                    and not self._update_queue
                ):
                    return {
                        "ok": True,
                        "queued": False,
                        "already_running": True,
                        "queue_size": 0,
                        "message": "番茄追更任务正在运行中",
                    }

            task = UpdateTask(
                book_ids=norm_ids,
                force_download=force_download,
                trigger=trigger,
            )
            ahead_count = (1 if is_busy else 0) + len(self._update_queue)
            self._update_queue.append(task)
            self._sync_update_queue_state_locked()

            if is_busy and norm_ids:
                for bid in norm_ids:
                    sub = self.db.get_subscription(bid)
                    if sub and sub.get("last_update_status") != "running":
                        self.db.update_subscription_fields(
                            bid,
                            last_update_status="queued",
                            last_update_message="排队等待更新",
                        )

            with self._state_lock:
                self.state.updating = True

            if self._update_worker is None or not self._update_worker.is_alive():
                self._update_worker = threading.Thread(
                    target=self._update_worker_loop,
                    name="tomato-update-worker",
                    daemon=True,
                )
                self._update_worker.start()

            label = self._book_label(norm_ids)
            queue_size = len(self._update_queue)

        if is_busy:
            msg = f"{label} 已加入更新队列（前方还有 {ahead_count} 个任务）"
            self.db.add_log("update", msg, book_id=norm_ids[0] if norm_ids and len(norm_ids) == 1 else "")
            return {"ok": True, "queued": True, "queue_size": queue_size, "message": msg}

        msg = f"已启动 {label} 更新任务" if norm_ids else "已启动番茄更新任务"
        return {"ok": True, "queued": False, "queue_size": 0, "message": msg}

    def _update_worker_loop(self) -> None:
        while True:
            with self._update_queue_lock:
                if not self._update_queue:
                    self._active_update_task = None
                    self._update_worker = None
                    with self._state_lock:
                        self.state.updating = False
                        self.state.current_update_book_id = ""
                        self.state.current_update_book_name = ""
                        self.state.update_queue = []
                        self.state.update_queue_count = 0
                    return
                task = self._update_queue.popleft()
                self._active_update_task = task
                self._sync_update_queue_state_locked()
                with self._state_lock:
                    self.state.updating = True

            with self._update_lock:
                try:
                    self._execute_tomato_update_task(
                        book_ids=list(task.book_ids) if task.book_ids else None,
                        force_download=task.force_download,
                        trigger=task.trigger,
                    )
                except Exception as exc:
                    self.db.add_log("update", f"番茄追更队列任务异常：{exc}", level="error")
                finally:
                    with self._state_lock:
                        self.state.current_update_book_id = ""
                        self.state.current_update_book_name = ""

    def run_tomato_update_cycle(
        self,
        *,
        book_ids: list[str] | None = None,
        force_download: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """Synchronously execute one Tomato update cycle (kept for direct callers and tests)."""
        if not self._update_lock.acquire(blocking=False):
            return {"ok": False, "message": "已有更新任务正在执行中"}

        with self._state_lock:
            self.state.updating = True

        try:
            return self._execute_tomato_update_task(
                book_ids=book_ids,
                force_download=force_download,
                trigger=trigger,
            )
        finally:
            with self._state_lock:
                self.state.updating = False
                self.state.current_update_book_id = ""
                self.state.current_update_book_name = ""
            self._update_lock.release()

    def _execute_tomato_update_task(
        self,
        *,
        book_ids: list[str] | None = None,
        force_download: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """Check updates via official Tomato WebUI and serially update subscribed books."""
        updated_books: list[str] = []
        skipped_books: list[str] = []
        finished_skipped_books: list[str] = []
        failed_books: list[dict[str, str]] = []
        tomato = self._make_tomato_client()

        try:
            subs = self.db.list_subscriptions()
            if book_ids:
                target_set = set(book_ids)
                # Preserve requested order when book_ids are explicitly provided
                sub_by_id = {s["book_id"]: s for s in subs if s["book_id"] in target_set}
                subs = [sub_by_id[bid] for bid in book_ids if bid in sub_by_id]
            else:
                subs = [s for s in subs if s["enabled"]]

            if not subs:
                summary = "当前没有启用的订阅书籍"
                self._record_update_summary(summary)
                return {"ok": True, "updated": [], "skipped": [], "failed": [], "summary": summary}

            target_desc = self._book_label(tuple(book_ids)) if book_ids else "全部订阅"
            self.db.add_log("update", f"开始执行番茄追更检查（{target_desc}，触发方式：{trigger}）")

            # Scan remote updates for full/non-forced runs; skip slow full-library scan for targeted forced single-book clicks
            update_map: dict[str, Any] = {}
            should_scan_all = not (force_download and book_ids)
            if should_scan_all:
                try:
                    rows = tomato.scan_updates()
                    update_map = {r.book_id: r for r in rows}
                except Exception as exc:
                    self.db.add_log(
                        "update",
                        f"扫描远端章节更新失败（将对缺失本地文件或强制更新的书籍继续尝试）：{exc}",
                        level="warn",
                    )

            now_iso = utc_now_iso()
            for sub in subs:
                bid = sub["book_id"]
                bname = sub["book_name"]
                fmt = sub["format"]
                with self._state_lock:
                    self.state.current_update_book_id = bid
                    self.state.current_update_book_name = bname

                row = update_map.get(bid)
                artifact = tomato.find_local_book_file(bid, bname, fmt)

                known_finished = _db_finished_to_bool(sub.get("is_finished"))
                if artifact and artifact.is_finished is not None:
                    if known_finished is None or artifact.is_finished is True:
                        known_finished = artifact.is_finished

                check_patch: dict[str, Any] = {"last_checked_at": now_iso}
                if row:
                    check_patch["local_chapters"] = row.local_total
                    check_patch["remote_chapters"] = row.remote_total
                if known_finished is not None:
                    check_patch["is_finished"] = known_finished
                self.db.update_subscription_fields(bid, **check_patch)

                # Already known finished + has local file + no new chapters on non-forced check -> skip cleanly
                if (
                    not force_download
                    and known_finished is True
                    and artifact is not None
                    and not (row is not None and row.has_update)
                ):
                    finished_skipped_books.append(bname)
                    skipped_books.append(bname)
                    self.db.update_subscription_fields(
                        bid,
                        local_file_path=str(artifact.path),
                        local_size=artifact.size,
                        local_sha256=artifact.sha256,
                        is_finished=True,
                        last_update_status="finished",
                        last_update_message="已完结，无需追更",
                    )
                    continue

                # Query authoritative preview metadata (including Fanqie completion status) when unknown/serializing or missing scan row
                preview: dict[str, Any] | None = None
                if known_finished is not True or row is None:
                    preview = tomato.preview_book(bid)
                    if preview:
                        if preview.get("finished") is not None:
                            known_finished = bool(preview["finished"])
                        meta_patch: dict[str, Any] = {}
                        if known_finished is not None:
                            meta_patch["is_finished"] = known_finished
                        if preview.get("chapter_count") and not row:
                            meta_patch["remote_chapters"] = int(preview["chapter_count"])
                        if preview.get("author") and not sub.get("author"):
                            meta_patch["author"] = str(preview["author"])
                        if preview.get("last_chapter_title") and not sub.get("latest_chapter"):
                            meta_patch["latest_chapter"] = str(preview["last_chapter_title"])
                        if meta_patch:
                            self.db.update_subscription_fields(bid, **meta_patch)

                preview_chapters = int(preview.get("chapter_count") or 0) if preview else 0
                local_chapters_known = (
                    row.local_total
                    if row
                    else (artifact.chapter_count if artifact and artifact.chapter_count else int(sub.get("local_chapters") or 0))
                )
                has_remote_update = (row is not None and row.has_update) or (
                    row is None
                    and preview_chapters > 0
                    and local_chapters_known > 0
                    and preview_chapters > local_chapters_known
                )
                needs_update = force_download or (artifact is None) or has_remote_update

                if not needs_update:
                    skipped_books.append(bname)
                    if known_finished is True:
                        finished_skipped_books.append(bname)
                    self.db.update_subscription_fields(
                        bid,
                        local_file_path=str(artifact.path) if artifact else sub["local_file_path"],
                        local_size=artifact.size if artifact else sub["local_size"],
                        local_sha256=artifact.sha256 if artifact else sub["local_sha256"],
                        is_finished=known_finished,
                        last_update_status="finished" if known_finished is True else "up_to_date",
                        last_update_message="已完结，无需追更" if known_finished is True else "已是最新章节",
                    )
                    continue

                try:
                    if force_download:
                        reason = "强制更新"
                    elif artifact is None:
                        reason = "本地尚未下载"
                    elif row is not None and row.new_count:
                        reason = f"发现 {row.new_count} 个新章节"
                    elif preview_chapters > local_chapters_known:
                        reason = f"发现 {preview_chapters - local_chapters_known} 个新章节"
                    else:
                        reason = "检测到更新"
                    self.db.add_log("update", f"开始更新《{bname}》({fmt.upper()})：{reason}", book_id=bid)
                    self.db.update_subscription_fields(
                        bid, last_update_status="running", last_update_message=f"正在下载：{reason}"
                    )

                    job = tomato.download_or_update_book(
                        bid, preferred_format=fmt, preferred_book_name=bname
                    )
                    resolved_title = str(job.get("title") or bname)
                    resolved_author = str(job.get("author") or sub["author"])
                    new_artifact = tomato.find_local_book_file(bid, resolved_title, fmt) or tomato.find_local_book_file(
                        bid, bname, fmt
                    )
                    if not new_artifact:
                        raise RuntimeError(
                            f"下载任务已完成，但未在 {tomato.resolve_save_dir()} 找到对应的 .{fmt} 文件"
                        )

                    # Re-evaluate completion status after download (status.json / epub / txt may now have it)
                    finished_after = known_finished
                    if new_artifact.is_finished is True:
                        finished_after = True
                    elif finished_after is None and new_artifact.is_finished is not None:
                        finished_after = new_artifact.is_finished
                    if finished_after is None:
                        post_preview = tomato.preview_book(bid)
                        if post_preview and post_preview.get("finished") is not None:
                            finished_after = bool(post_preview["finished"])

                    final_chapters = (
                        row.remote_total
                        if row and row.remote_total
                        else (
                            new_artifact.chapter_count
                            or preview_chapters
                            or sub["local_chapters"]
                        )
                    )

                    self.db.update_subscription_fields(
                        bid,
                        book_name=resolved_title,
                        author=resolved_author or new_artifact.author,
                        local_file_path=str(new_artifact.path),
                        local_size=new_artifact.size,
                        local_sha256=new_artifact.sha256,
                        local_mtime=new_artifact.mtime_iso,
                        latest_chapter=new_artifact.latest_chapter or sub.get("latest_chapter", ""),
                        is_finished=finished_after,
                        local_chapters=final_chapters,
                        remote_chapters=max(final_chapters, preview_chapters, row.remote_total if row else 0),
                        last_updated_at=utc_now_iso(),
                        last_update_status="finished" if finished_after is True else "done",
                        last_update_message="已完结（已更新）" if finished_after is True else "已更新",
                    )
                    updated_books.append(resolved_title)
                    status_suffix = "，已完结" if finished_after is True else ""
                    self.db.add_log(
                        "update",
                        f"《{resolved_title}》更新完成（{new_artifact.path.name}，{new_artifact.size / 1024:.1f} KB{status_suffix}）",
                        book_id=bid,
                    )
                except Exception as exc:
                    failed_books.append({"book_id": bid, "book_name": bname, "error": str(exc)})
                    self.db.update_subscription_fields(
                        bid, last_update_status="failed", last_update_message=str(exc)
                    )
                    self.db.add_log("update", f"《{bname}》更新失败：{exc}", level="error", book_id=bid)

            fin_hint = f"（含已完结 {len(finished_skipped_books)} 本）" if finished_skipped_books else ""
            summary = (
                f"更新 {len(updated_books)} 本，已是最新 {len(skipped_books)} 本{fin_hint}，失败 {len(failed_books)} 本"
            )
            self._record_update_summary(summary)
            self.db.add_log("update", f"番茄追更结束：{summary}")

            # If M4 happens to be online right now and books changed, allow syncing again
            if updated_books:
                with self._state_lock:
                    self.state.synced_this_session = False

            return {
                "ok": len(failed_books) == 0,
                "updated": updated_books,
                "skipped": skipped_books,
                "failed": failed_books,
                "summary": summary,
            }
        finally:
            tomato.close()

    def _record_update_summary(self, summary: str) -> None:
        with self._state_lock:
            self.state.last_update_at = utc_now_iso()
            self.state.last_update_summary = summary

    # ---------- MoFei M4 Diff & Sync Queue ----------

    def enqueue_mofei_sync(
        self,
        *,
        book_ids: list[str] | None = None,
        force: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """Enqueue a MoFei M4 sync task onto the FIFO worker queue instead of dropping concurrent clicks."""
        norm_ids = _normalize_book_ids(book_ids)

        with self._sync_queue_lock:
            is_busy = self._active_sync_task is not None or self._sync_worker is not None or self.state.syncing

            if trigger == "auto" and is_busy:
                return {
                    "ok": True,
                    "queued": False,
                    "already_running": True,
                    "queue_size": len(self._sync_queue),
                    "message": "M4 同步任务正在运行中",
                }

            if norm_ids is not None:
                with self._state_lock:
                    running_bid = (
                        str(self.state.sync_progress.get("book_id") or "")
                        if self.state.sync_progress
                        else ""
                    )
                running_ids: set[str] = (
                    {running_bid}
                    if running_bid
                    else (
                        set(self._active_sync_task.book_ids)
                        if (self._active_sync_task and self._active_sync_task.book_ids)
                        else set()
                    )
                )

                queued_ids: set[str] = set()
                for queued_task in self._sync_queue:
                    if queued_task.book_ids is not None:
                        if queued_task.force or not force:
                            queued_ids.update(queued_task.book_ids)
                        elif set(queued_task.book_ids) == set(norm_ids):
                            queued_task.force = True
                            queued_ids.update(queued_task.book_ids)

                remaining = tuple(
                    bid for bid in norm_ids if bid not in running_ids and bid not in queued_ids
                )
                if not remaining:
                    label = self._book_label(norm_ids)
                    if all(bid in running_ids for bid in norm_ids):
                        return {
                            "ok": True,
                            "queued": False,
                            "already_running": True,
                            "queue_size": len(self._sync_queue),
                            "message": f"{label} 正在同步中",
                        }
                    return {
                        "ok": True,
                        "queued": True,
                        "already_queued": True,
                        "queue_size": len(self._sync_queue),
                        "message": f"{label} 已在同步队列中",
                    }
                norm_ids = remaining
            else:
                for queued_task in self._sync_queue:
                    if queued_task.book_ids is None:
                        if force and not queued_task.force:
                            queued_task.force = True
                        return {
                            "ok": True,
                            "queued": True,
                            "already_queued": True,
                            "queue_size": len(self._sync_queue),
                            "message": "全量同步任务已在队列中",
                        }
                if (
                    self._active_sync_task is not None
                    and self._active_sync_task.book_ids is None
                    and (self._active_sync_task.force or not force)
                    and not self._sync_queue
                ):
                    return {
                        "ok": True,
                        "queued": False,
                        "already_running": True,
                        "queue_size": 0,
                        "message": "M4 正在同步中，请稍候",
                    }

            task = SyncTask(book_ids=norm_ids, force=force, trigger=trigger)
            ahead_count = (1 if is_busy else 0) + len(self._sync_queue)
            self._sync_queue.append(task)
            self._sync_mofei_queue_state_locked()

            if is_busy and norm_ids:
                for bid in norm_ids:
                    sub = self.db.get_subscription(bid)
                    if sub and sub.get("last_sync_status") != "running":
                        self.db.update_subscription_fields(
                            bid,
                            last_sync_status="queued",
                            last_sync_message="排队等待同步",
                        )

            with self._state_lock:
                self.state.syncing = True

            if self._sync_worker is None or not self._sync_worker.is_alive():
                self._sync_worker = threading.Thread(
                    target=self._sync_worker_loop,
                    name="mofei-sync-worker",
                    daemon=True,
                )
                self._sync_worker.start()

            label = self._book_label(norm_ids)
            queue_size = len(self._sync_queue)

        if is_busy:
            msg = f"{label} 已加入同步队列（前方还有 {ahead_count} 个任务）"
            self.db.add_log("sync", msg, book_id=norm_ids[0] if norm_ids and len(norm_ids) == 1 else "")
            return {"ok": True, "queued": True, "queue_size": queue_size, "message": msg}

        msg = f"已启动 {label} 同步任务" if norm_ids else "已启动墨菲 M4 同步任务"
        return {"ok": True, "queued": False, "queue_size": 0, "message": msg}

    def _sync_worker_loop(self) -> None:
        while True:
            with self._sync_queue_lock:
                if not self._sync_queue:
                    self._active_sync_task = None
                    self._sync_worker = None
                    with self._state_lock:
                        self.state.syncing = False
                        self.state.sync_progress = None
                        self.state.sync_queue = []
                        self.state.sync_queue_count = 0
                    return
                task = self._sync_queue.popleft()
                self._active_sync_task = task
                self._sync_mofei_queue_state_locked()
                with self._state_lock:
                    self.state.syncing = True

            with self._sync_lock:
                try:
                    self._execute_mofei_sync_task(
                        book_ids=list(task.book_ids) if task.book_ids else None,
                        force=task.force,
                        trigger=task.trigger,
                    )
                except Exception as exc:
                    self.db.add_log("sync", f"墨菲 M4 同步队列任务异常：{exc}", level="error")
                finally:
                    with self._state_lock:
                        self.state.sync_progress = None

    def run_mofei_sync(
        self,
        *,
        book_ids: list[str] | None = None,
        force: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """Synchronously compare NAS local novels with MoFei M4 and transfer updated books."""
        if not self._sync_lock.acquire(blocking=False):
            return {"ok": False, "message": "M4 正在同步中，请稍候"}

        with self._state_lock:
            self.state.syncing = True

        try:
            return self._execute_mofei_sync_task(
                book_ids=book_ids,
                force=force,
                trigger=trigger,
            )
        finally:
            with self._state_lock:
                self.state.syncing = False
                self.state.sync_progress = None
            self._sync_lock.release()

    def _execute_mofei_sync_task(
        self,
        *,
        book_ids: list[str] | None = None,
        force: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        synced: list[dict[str, Any]] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []

        client, info = self._resolve_mofei_client(allow_mdns=True)
        if not client or not info:
            msg = "未检测到在线的墨菲 M4，请先在 M4 上打开「传输 - 网页」"
            self.db.add_log("sync", msg, level="warn")
            if book_ids:
                for bid in book_ids:
                    self.db.update_subscription_fields(
                        bid, last_sync_status="failed", last_sync_message=msg
                    )
            return {"ok": False, "message": msg}

        with self._state_lock:
            self.state.online = True
            self.state.host = info.host
            self.state.uid = info.uid
            self.state.version = info.version
            self.state.language = info.language
            self.state.last_seen_at = utc_now_iso()

        self.refresh_local_artifacts()
        settings = self.db.get_settings()
        default_dir = settings.normalized_target_dir()

        subs = self.db.list_subscriptions()
        if book_ids:
            target_set = set(book_ids)
            sub_by_id = {s["book_id"]: s for s in subs if s["book_id"] in target_set}
            subs = [sub_by_id[bid] for bid in book_ids if bid in sub_by_id]
        else:
            subs = [s for s in subs if s["enabled"] and s["auto_sync"]]

        if not subs:
            summary = "没有需要同步的订阅书籍"
            self._record_sync_summary(summary, mark_session_done=True)
            return {"ok": True, "synced": [], "skipped": [], "failed": [], "summary": summary}

        self.db.add_log("sync", f"开始向墨菲 M4（{info.host}）比对同步（触发：{trigger}）")

        # Pre-plan which books need syncing so we can report accurate (i / total) progress
        dir_cache: dict[str, dict[str, int]] = {}
        pending_tasks: list[tuple[dict[str, Any], str, str]] = []

        for sub in subs:
            bid = sub["book_id"]
            bname = sub["book_name"]
            local_path = sub["local_file_path"]
            local_size = int(sub["local_size"] or 0)
            local_sha = str(sub["local_sha256"] or "")
            target_dir = normalize_mofei_path(sub["target_dir"] or default_dir)
            remote_name = sub["remote_filename"]

            if not local_path:
                skipped.append(bname)
                self.db.update_subscription_fields(
                    bid, last_sync_status="no_local", last_sync_message="NAS 上暂无本地文件"
                )
                continue

            if target_dir not in dir_cache:
                client.ensure_dir(target_dir)
                items = client.list_files(target_dir)
                dir_cache[target_dir] = {it.name: it.size for it in items if not it.is_dir}

            remote_files = dir_cache[target_dir]
            remote_size = remote_files.get(remote_name)

            needs_sync, reason = should_sync_book(
                local_sha=local_sha,
                local_size=local_size,
                last_synced_sha=str(sub["last_synced_sha256"] or ""),
                remote_size=remote_size,
                force=force,
            )

            if not needs_sync:
                skipped.append(bname)
                self.db.update_subscription_fields(
                    bid, last_sync_status="up_to_date", last_sync_message="与 M4 一致，无需传输"
                )
                continue

            pending_tasks.append((sub, target_dir, reason))

        stage_labels = {
            "backing_up": "备份进度",
            "uploading": "上传中",
            "restoring_index": "写回索引与进度",
        }
        total_tasks = len(pending_tasks)

        for idx, (sub, target_dir, reason) in enumerate(pending_tasks, start=1):
            bid = sub["book_id"]
            bname = sub["book_name"]
            local_path = sub["local_file_path"]
            local_sha = str(sub["local_sha256"] or "")
            remote_name = sub["remote_filename"]

            def _on_stage(stage: str, sent: int, total: int, _bid=bid, _bname=bname, _idx=idx) -> None:
                pct = int(min(100, max(0, round(sent * 100 / total)))) if total > 0 else 0
                with self._state_lock:
                    self.state.sync_progress = {
                        "book_id": _bid,
                        "book_name": _bname,
                        "stage": stage,
                        "stage_label": stage_labels.get(stage, stage),
                        "book_index": _idx,
                        "book_total": total_tasks,
                        "bytes_sent": sent,
                        "bytes_total": total,
                        "percent": pct,
                    }

            try:
                self.db.add_log(
                    "sync",
                    f"同步《{bname}》-> {target_dir}/{remote_name}（原因：{reason}）",
                    book_id=bid,
                )
                result = client.sync_book_preserve_progress(
                    local_path=local_path,
                    target_dir=target_dir,
                    remote_filename=remote_name,
                    on_stage=_on_stage,
                )
                if result.backup_header:
                    self.db.save_progress_backup(
                        result.book_path,
                        result.format,
                        result.previous_progress_permille or 0,
                        result.backup_header,
                    )
                dir_cache[target_dir][remote_name] = result.uploaded_bytes
                self.db.update_subscription_fields(
                    bid,
                    last_synced_sha256=local_sha,
                    last_synced_size=result.uploaded_bytes,
                    last_synced_at=utc_now_iso(),
                    last_sync_status="synced",
                    last_sync_message=result.detail,
                )
                synced.append(
                    {
                        "book_id": bid,
                        "book_name": bname,
                        "book_path": result.book_path,
                        "bytes": result.uploaded_bytes,
                        "progress_preserved": result.progress_preserved,
                        "detail": result.detail,
                    }
                )
                self.db.add_log("sync", f"《{bname}》同步完成：{result.detail}", book_id=bid)
            except Exception as exc:
                failed.append({"book_id": bid, "book_name": bname, "error": str(exc)})
                self.db.update_subscription_fields(
                    bid, last_sync_status="failed", last_sync_message=str(exc)
                )
                self.db.add_log("sync", f"《{bname}》同步失败：{exc}", level="error", book_id=bid)

        summary = f"已传输 {len(synced)} 本，无需更新 {len(skipped)} 本，失败 {len(failed)} 本"
        self._record_sync_summary(summary, mark_session_done=(len(failed) == 0))
        self.db.add_log("sync", f"墨菲 M4 同步完成：{summary}")
        return {
            "ok": len(failed) == 0,
            "synced": synced,
            "skipped": skipped,
            "failed": failed,
            "summary": summary,
        }

    def _record_sync_summary(self, summary: str, *, mark_session_done: bool) -> None:
        with self._state_lock:
            self.state.last_sync_at = utc_now_iso()
            self.state.last_sync_summary = summary
            if mark_session_done:
                self.state.synced_this_session = True


def should_sync_book(
    *,
    local_sha: str,
    local_size: int,
    last_synced_sha: str,
    remote_size: int | None,
    force: bool = False,
) -> tuple[bool, str]:
    if force:
        return True, "手动强制同步"
    if remote_size is None:
        return True, "M4 尚未存在该书"
    if local_sha and last_synced_sha != local_sha:
        return True, "NAS 本地书籍内容已更新"
    if local_size > 0 and remote_size != local_size:
        return True, f"文件大小不一致（NAS {local_size}B vs M4 {remote_size}B）"
    return False, "已是最新"
