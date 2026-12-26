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

    # is_finished persistence & reset_inflight_statuses
    db.update_subscription_fields(
        "7318247498772674083",
        is_finished=True,
        last_update_status="queued",
        last_sync_status="queued",
    )
    updated = db.get_subscription("7318247498772674083")
    assert updated is not None
    assert updated["is_finished"] == 1
    db.reset_inflight_statuses()
    reset = db.get_subscription("7318247498772674083")
    assert reset is not None
    assert reset["last_update_status"] == "idle"
    assert reset["last_sync_status"] == "pending"


def test_parse_finished_from_raw_variants() -> None:
    from app.tomato_client import parse_finished_from_raw

    assert parse_finished_from_raw({"finished": True}) is True
    assert parse_finished_from_raw({"finished": False}) is False
    assert parse_finished_from_raw({"raw": {"creation_status": "0"}}) is True
    assert parse_finished_from_raw({"raw": {"creation_status": 0}}) is True
    assert parse_finished_from_raw({"raw": {"creation_status": "1"}}) is False
    assert parse_finished_from_raw({"raw": {"creation_status": 1}}) is False
    assert parse_finished_from_raw({"raw": {"creation_latest_finish_time": "1700000000"}}) is True
    assert parse_finished_from_raw({"raw": {"book_status": 2}}) is True
    assert parse_finished_from_raw({"raw": {"tags": "悬疑|已完结"}}) is True
    assert parse_finished_from_raw({"raw": {"status": "连载中"}}) is False
    assert parse_finished_from_raw({"raw": {"status": "已完结"}}) is True
    # end=False alone should remain unknown (None), since Tomato defaults end=false when finished is null
    assert parse_finished_from_raw({"end": False, "finished": None}) is None


def test_local_status_json_tail_epub_and_txt_finished_detection(tmp_path: Path) -> None:
    import json
    import zipfile
    from app.tomato_client import TomatoClient

    save_dir = tmp_path / "books"
    save_dir.mkdir()
    (tmp_path / "config.yml").write_text(f"save_path: {save_dir}\n", encoding="utf-8")

    # 1. Large status.json (> 8KB) where sorted keys place "end"/"finished" in the tail
    b1_dir = save_dir / "1001"
    b1_dir.mkdir()
    big_downloaded = {str(i): [f"第{i}章", "x" * 120] for i in range(100)}
    status_payload = {
        "author": "作者甲",
        "book_id": "1001",
        "book_name": "大书",
        "chapter_count": 100,
        "downloaded": big_downloaded,
        "end": True,
        "finished": True,
    }
    (b1_dir / "status.json").write_text(
        json.dumps(status_payload, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    (save_dir / "大书.txt").write_text("书名：大书\n作者：作者甲\n第100章 终章\n正文\n", encoding="utf-8")

    # 2. EPUB with 已完结 in dc:subject (and no status.json, simulating auto_clear_dump)
    epub_path = save_dir / "完结书.epub"
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<metadata><dc:title>完结书</dc:title><dc:subject>玄幻|已完结</dc:subject></metadata>"
            '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr("OEBPS/c1.xhtml", "<html><body><p>end</p></body></html>")

    # 3. TXT with 状态：连载 in header (no status.json)
    (save_dir / "连载书.txt").write_text(
        "书名：连载书\n作者：作者丙\n状态：连载\n\n第12章 新的开始\n内容...\n",
        encoding="utf-8",
    )

    client = TomatoClient("http://127.0.0.1:18423", data_dir=str(tmp_path))
    try:
        art1 = client.find_local_book_file("1001", "大书", "txt")
        assert art1 is not None
        assert art1.is_finished is True
        assert art1.author == "作者甲"
        assert art1.chapter_count == 100

        art2 = client.find_local_book_file("1002", "完结书", "epub")
        assert art2 is not None
        assert art2.is_finished is True

        art3 = client.find_local_book_file("1003", "连载书", "txt")
        assert art3 is not None
        assert art3.is_finished is False
        assert art3.latest_chapter == "第12章 新的开始"
    finally:
        client.close()


def test_update_queue_serializes_consecutive_clicks(tmp_path: Path) -> None:
    import threading
    import time
    from app.sync_engine import SyncEngine
    from app.tomato_client import LocalBookArtifact

    env = EnvSettings(state_db_path=str(tmp_path / "queue.db"), tomato_data_dir=str(tmp_path / "data"))
    db = Database(env.state_db_path, env)
    db.upsert_subscription(book_id="b1", book_name="第一部小说", fmt="epub")
    db.upsert_subscription(book_id="b2", book_name="第二部小说", fmt="epub")
    db.upsert_subscription(book_id="b3", book_name="第三部小说", fmt="epub")

    engine = SyncEngine(db, env)

    b1_started = threading.Event()
    b1_release = threading.Event()
    executed: list[str] = []

    class FakeTomato:
        def close(self) -> None:
            pass

        def scan_updates(self):
            return []

        def find_local_book_file(self, book_id: str, book_name: str, fmt: str):
            p = tmp_path / f"{book_name}.{fmt}"
            if not p.exists():
                return None
            return LocalBookArtifact(
                path=p,
                size=p.stat().st_size,
                sha256=f"sha-{book_id}",
                mtime_iso="2026-12-26T18:00:00+08:00",
                latest_chapter="第10章",
                chapter_count=10,
                is_finished=(book_id == "b2"),
            )

        def preview_book(self, book_id: str, timeout_seconds: float = 20.0):
            return {"book_id": book_id, "finished": book_id == "b2", "chapter_count": 10}

        def download_or_update_book(self, book_id: str, **kwargs):
            executed.append(book_id)
            if book_id == "b1":
                b1_started.set()
                assert b1_release.wait(timeout=5.0)
            bname = kwargs.get("preferred_book_name") or book_id
            fmt = kwargs.get("preferred_format") or "epub"
            (tmp_path / f"{bname}.{fmt}").write_bytes(b"fake-epub-content")
            return {"title": bname, "author": "作者"}

    engine._make_tomato_client = lambda: FakeTomato()  # type: ignore[method-assign]

    # Step 1: Click update on novel 1
    r1 = engine.enqueue_tomato_update(book_ids=["b1"], force_download=True, trigger="manual")
    assert r1["ok"] is True
    assert r1["queued"] is False
    assert b1_started.wait(timeout=5.0)

    # Step 2: While novel 1 is still downloading, click update on novel 2 & novel 3
    r2 = engine.enqueue_tomato_update(book_ids=["b2"], force_download=True, trigger="manual")
    assert r2["ok"] is True
    assert r2["queued"] is True
    assert r2["queue_size"] == 1
    assert db.get_subscription("b2")["last_update_status"] == "queued"

    r3 = engine.enqueue_tomato_update(book_ids=["b3"], force_download=True, trigger="manual")
    assert r3["ok"] is True
    assert r3["queued"] is True
    assert r3["queue_size"] == 2
    assert engine.state.update_queue_count == 2

    # Deduplicating already-queued book 2 and already-running book 1
    r2_dup = engine.enqueue_tomato_update(book_ids=["b2"], force_download=True, trigger="manual")
    assert r2_dup["ok"] is True
    assert r2_dup.get("already_queued") is True
    assert engine.state.update_queue_count == 2

    r1_dup = engine.enqueue_tomato_update(book_ids=["b1"], force_download=True, trigger="manual")
    assert r1_dup["ok"] is True
    assert r1_dup.get("already_running") is True

    # Release novel 1 -> novel 2 and novel 3 must automatically execute in FIFO order
    b1_release.set()
    deadline = time.monotonic() + 5.0
    while engine.state.updating and time.monotonic() < deadline:
        time.sleep(0.05)

    assert engine.state.updating is False
    assert engine.state.update_queue_count == 0
    assert executed == ["b1", "b2", "b3"]

    sub1 = db.get_subscription("b1")
    sub2 = db.get_subscription("b2")
    sub3 = db.get_subscription("b3")
    assert sub1["is_finished"] == 0 and sub1["last_update_status"] == "done"
    assert sub2["is_finished"] == 1 and sub2["last_update_status"] == "finished"
    assert sub3["is_finished"] == 0 and sub3["last_update_status"] == "done"


def test_finished_book_skipped_on_non_forced_update(tmp_path: Path) -> None:
    from app.sync_engine import SyncEngine
    from app.tomato_client import LocalBookArtifact

    env = EnvSettings(state_db_path=str(tmp_path / "fin.db"), tomato_data_dir=str(tmp_path / "data"))
    db = Database(env.state_db_path, env)
    db.upsert_subscription(book_id="fin1", book_name="已完结名著", fmt="epub", is_finished=True)
    local_file = tmp_path / "已完结名著.epub"
    local_file.write_bytes(b"complete-book")

    engine = SyncEngine(db, env)
    preview_calls: list[str] = []
    download_calls: list[str] = []

    class FakeTomato:
        def close(self) -> None:
            pass

        def scan_updates(self):
            return []

        def find_local_book_file(self, book_id: str, book_name: str, fmt: str):
            return LocalBookArtifact(
                path=local_file,
                size=local_file.stat().st_size,
                sha256="sha-fin",
                chapter_count=200,
                is_finished=True,
            )

        def preview_book(self, book_id: str, timeout_seconds: float = 20.0):
            preview_calls.append(book_id)
            return {"book_id": book_id, "finished": True, "chapter_count": 200}

        def download_or_update_book(self, book_id: str, **kwargs):
            download_calls.append(book_id)
            return {"title": "已完结名著", "author": "作者"}

    engine._make_tomato_client = lambda: FakeTomato()  # type: ignore[method-assign]

    res = engine.run_tomato_update_cycle(force_download=False, trigger="schedule")
    assert res["ok"] is True
    assert res["updated"] == []
    assert "已完结名著" in res["skipped"]
    assert preview_calls == []
    assert download_calls == []
    sub = db.get_subscription("fin1")
    assert sub["last_update_status"] == "finished"
    assert sub["is_finished"] == 1

    # Forced manual update still works on finished book
    res_force = engine.run_tomato_update_cycle(book_ids=["fin1"], force_download=True, trigger="manual")
    assert res_force["ok"] is True
    assert download_calls == ["fin1"]


def test_sync_queue_serializes_consecutive_clicks(tmp_path: Path) -> None:
    import threading
    import time
    from app.mofei_client import BookSyncResult, MofeiDeviceInfo
    from app.sync_engine import SyncEngine

    env = EnvSettings(state_db_path=str(tmp_path / "syncq.db"), tomato_data_dir=str(tmp_path / "data"))
    db = Database(env.state_db_path, env)
    for bid, name in (("s1", "书一"), ("s2", "书二")):
        f = tmp_path / f"{name}.epub"
        f.write_bytes(b"epub-bytes")
        db.upsert_subscription(book_id=bid, book_name=name, fmt="epub")
        db.update_subscription_fields(
            bid, local_file_path=str(f), local_size=f.stat().st_size, local_sha256=f"sha-{bid}"
        )

    engine = SyncEngine(db, env)
    engine.refresh_local_artifacts = lambda tomato=None: 2  # type: ignore[method-assign]

    s1_started = threading.Event()
    s1_release = threading.Event()
    synced_files: list[str] = []

    class FakeMofei:
        def ensure_dir(self, path: str) -> None:
            pass

        def list_files(self, path: str):
            return []

        def sync_book_preserve_progress(self, *, local_path, target_dir, remote_filename, on_stage=None):
            synced_files.append(remote_filename)
            if remote_filename == "书一.epub":
                s1_started.set()
                assert s1_release.wait(timeout=5.0)
            return BookSyncResult(
                book_path=f"{target_dir}/{remote_filename}",
                format="epub",
                uploaded_bytes=10,
                progress_preserved=False,
                previous_progress_permille=None,
                new_progress_permille=0,
                detail="已上传",
            )

    info = MofeiDeviceInfo(host="192.168.1.50", uid="u1", version="653.6", language="zh")
    engine._resolve_mofei_client = lambda allow_mdns=True: (FakeMofei(), info)  # type: ignore[method-assign]

    r1 = engine.enqueue_mofei_sync(book_ids=["s1"], force=True, trigger="manual")
    assert r1["ok"] is True and r1["queued"] is False
    assert s1_started.wait(timeout=5.0)

    r2 = engine.enqueue_mofei_sync(book_ids=["s2"], force=True, trigger="manual")
    assert r2["ok"] is True and r2["queued"] is True
    assert db.get_subscription("s2")["last_sync_status"] == "queued"

    s1_release.set()
    deadline = time.monotonic() + 5.0
    while engine.state.syncing and time.monotonic() < deadline:
        time.sleep(0.05)

    assert engine.state.syncing is False
    assert engine.state.sync_queue_count == 0
    assert synced_files == ["书一.epub", "书二.epub"]
