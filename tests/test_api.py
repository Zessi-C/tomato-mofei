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
        json={"book_id": "123456", "book_name": "测试连载书", "author": "测试作者"},
    )
    assert created.status_code == 200
    assert created.json()["format"] == "epub"
    assert created.json()["remote_filename"] == "测试连载书.epub"

    patched = client.patch("/api/subscriptions/123456", json={"format": "txt"})
    assert patched.status_code == 200
    assert patched.json()["format"] == "txt"
    assert patched.json()["remote_filename"] == "测试连载书.txt"

    listing = client.get("/api/subscriptions").json()
    assert len(listing["items"]) == 1

    deleted = client.delete("/api/subscriptions/123456")
    assert deleted.status_code == 200
    assert client.get("/api/subscriptions").json()["items"] == []
