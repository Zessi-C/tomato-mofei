from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from app.config import EnvSettings
from app.db import Database
from app.main import app, container
from app.sync_engine import SyncEngine


def test_api_crud_and_index(tmp_path: Path) -> None:
    env = EnvSettings(
        state_db_path=str(tmp_path / "api.db"),
        tomato_data_dir=str(tmp_path / "data"),
        mofei_host="127.0.0.1",
        mofei_auto_discover=False,
        mofei_target_dir="/番茄",
        default_book_format="epub",
    )
    container.env = env
    container.db = Database(env.state_db_path, env)
    container.engine = SyncEngine(container.db, env)

    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "Tomato MoFei" in r.text

    s = client.get("/api/settings").json()
    assert s["mofei_target_dir"] == "/番茄"
    assert s["default_book_format"] == "epub"

    created = client.post(
        "/api/subscriptions",
        json={"book_id": "123456", "book_name": "测试连载书", "author": "测试作者", "is_finished": False},
    )
    assert created.status_code == 200
    assert created.json()["format"] == "epub"
    assert created.json()["remote_filename"] == "测试连载书.epub"
    assert created.json()["is_finished"] == 0

    patched = client.patch("/api/subscriptions/123456", json={"format": "txt", "is_finished": True})
    assert patched.status_code == 200
    assert patched.json()["format"] == "txt"
    assert patched.json()["remote_filename"] == "测试连载书.txt"
    assert patched.json()["is_finished"] == 1

    listing = client.get("/api/subscriptions").json()
    assert len(listing["items"]) == 1

    deleted = client.delete("/api/subscriptions/123456")
    assert deleted.status_code == 200
    assert client.get("/api/subscriptions").json()["items"] == []


def test_api_update_now_queues_second_book(tmp_path: Path) -> None:
    import threading
    import time

    env = EnvSettings(
        state_db_path=str(tmp_path / "api_queue.db"),
        tomato_data_dir=str(tmp_path / "data"),
        mofei_host="127.0.0.1",
        mofei_auto_discover=False,
    )
    container.env = env
    container.db = Database(env.state_db_path, env)
    container.engine = SyncEngine(container.db, env)

    container.db.upsert_subscription(book_id="a1", book_name="小说A", fmt="epub", is_finished=False)
    container.db.upsert_subscription(book_id="a2", book_name="小说B", fmt="epub", is_finished=True)

    started = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def fake_exec(*, book_ids=None, force_download=False, trigger="manual"):
        bid = (book_ids or ["all"])[0]
        order.append(bid)
        if bid == "a1":
            started.set()
            release.wait(timeout=5.0)
        return {"ok": True, "updated": [bid], "skipped": [], "failed": [], "summary": f"done {bid}"}

    container.engine._execute_tomato_update_task = fake_exec  # type: ignore[method-assign]

    client = TestClient(app)
    r1 = client.post("/api/actions/update-now", json={"book_ids": ["a1"], "force": True})
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert started.wait(timeout=5.0)

    r2 = client.post("/api/actions/update-now", json={"book_ids": ["a2"], "force": True})
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["ok"] is True
    assert body2["queued"] is True
    assert body2["queue_size"] == 1

    release.set()
    deadline = time.monotonic() + 5.0
    while container.engine.state.updating and time.monotonic() < deadline:
        time.sleep(0.05)

    assert order == ["a1", "a2"]
