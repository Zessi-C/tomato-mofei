from __future__ import annotations

import httpx

from app.mofei_client import (
    MofeiClient,
    mofei_cache_key_for_epub,
    mofei_index_filename_for_txt,
    normalize_mofei_path,
)


def test_path_helpers() -> None:
    assert normalize_mofei_path("番茄/") == "/番茄"
    assert normalize_mofei_path("/番茄//诡秘之主.epub") == "/番茄/诡秘之主.epub"
    assert mofei_cache_key_for_epub("/番茄/十日终焉.epub") == "番茄@十日终焉.epub"
    assert mofei_cache_key_for_epub("/书架/十日终焉.epub") == "书架@十日终焉.epub"
    assert (
        mofei_index_filename_for_txt("/书架/我在规则怪谈里开农场_橘喵子.txt")
        == "书架@我在规则怪谈里开农场_橘喵子.i"
    )
    assert mofei_index_filename_for_txt("/番茄/测试.txt") == "番茄@测试.i"


def test_upload_bytes_streaming_progress(monkeypatch) -> None:
    payload = b"A" * 200_000  # > 3 chunks of 64KB
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content_length"] = request.headers.get("content-length")
        captured["body"] = request.read()
        return httpx.Response(200, text="OK")

    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: orig_client(transport=transport))

    events: list[tuple[int, int]] = []
    client = MofeiClient("192.168.1.50")
    client.upload_bytes("/番茄", "test.epub", payload, progress_cb=lambda s, t: events.append((s, t)))

    assert captured["content_length"] == str(len(payload))
    assert captured["body"] == payload
    assert events[0] == (0, len(payload))
    assert events[-1] == (len(payload), len(payload))
    assert len(events) >= 4
