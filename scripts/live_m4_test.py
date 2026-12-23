"""Safe live integration test against a real domestic MoFei M4 (v653.x).

Tests in `/番茄` using temporary files ONLY (`_tomato_mofei_test.*`) and cleans them up afterwards.
Never modifies any existing user books or reading history entries.
"""

from __future__ import annotations

import argparse
import struct
import tempfile
from pathlib import Path

from app.epub_index import CHAPTER_I_HEADER_SIZE, READ_MARK_SIZE, ReadMark, build_chapter_i
from app.mofei_client import (
    MofeiClient,
    discover_mofei_host,
    mofei_cache_key_for_epub,
    mofei_index_filename_for_txt,
)
from tests.test_epub_index import make_test_epub


def run_live_test(host: str | None, target_dir: str, keep_files: bool = False) -> None:
    print("1) Checking mDNS auto-discovery...")
    discovered = discover_mofei_host(timeout=2.5)
    print(f"   mDNS discovered: {discovered}")

    use_host = host or discovered
    if not use_host:
        raise RuntimeError("No M4 host specified and mDNS discovery found nothing")

    client = MofeiClient(use_host)
    info = client.probe(timeout=3.0)
    assert info is not None, f"Failed to probe M4 at {use_host}"
    print(f"2) Connected to M4: host={info.host}, version={info.version}, uid={info.uid}")

    history_before = client.read_history()
    print(f"   Existing read_history records: {len(history_before.get('records', []))}")

    print(f"3) Ensuring target directory {target_dir}...")
    client.ensure_dir(target_dir)
    root_items = client.list_files("/")
    dir_name = target_dir.strip("/")
    assert any(it.is_dir and it.name == dir_name for it in root_items), f"{target_dir} not created"
    print(f"   Directory {target_dir} verified.")

    epub_name = "_tomato_mofei_test.epub"
    txt_name = "_tomato_mofei_test.txt"
    epub_remote_path = f"{target_dir}/{epub_name}"
    txt_remote_path = f"{target_dir}/{txt_name}"
    epub_cache_dir = f"/.mofei/epub/{mofei_cache_key_for_epub(epub_remote_path)}"
    txt_idx_name = mofei_index_filename_for_txt(txt_remote_path)
    txt_idx_path = f"/.mofei/{txt_idx_name}"

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        try:
            # --- EPUB Test ---
            print("4) Testing EPUB v1 upload + simulated progress + v2 progress-preserving update...")
            epub_v1 = make_test_epub(
                td / "v1.epub",
                [(f"第{i}章 测试", f"这是测试小说第 {i} 章的正文内容。" * 20) for i in range(1, 5)],
            )
            res1 = client.sync_book_preserve_progress(epub_v1, target_dir, epub_name)
            assert res1.uploaded_bytes == epub_v1.stat().st_size
            assert not res1.progress_preserved
            print(f"   EPUB v1 uploaded ({res1.uploaded_bytes} B).")

            # Simulate user having read to chapter 2 (spine_id=2, pos=340, read_time=123s)
            fake_hdr = bytearray(CHAPTER_I_HEADER_SIZE)
            struct.pack_into("<I", fake_hdr, 0x00, 340)
            struct.pack_into("<H", fake_hdr, 0x08, 4)
            struct.pack_into("<H", fake_hdr, 0x20, 2)
            struct.pack_into("<I", fake_hdr, 0x28, 4)
            struct.pack_into("<H", fake_hdr, 0x30, 2)
            struct.pack_into("<I", fake_hdr, 0x40, 1798000000)
            struct.pack_into("<I", fake_hdr, 0x44, 1798000000)
            struct.pack_into("<I", fake_hdr, 0x48, 123)
            struct.pack_into("<H", fake_hdr, 0x50, 500)
            v1_chapter_i, _, _ = build_chapter_i(epub_v1, previous_header=bytes(fake_hdr))
            client.ensure_dir(epub_cache_dir)
            client.upload_bytes(epub_cache_dir, "chapter.i", v1_chapter_i)

            # Now update to v2 (10 chapters!)
            epub_v2 = make_test_epub(
                td / "v2.epub",
                [(f"第{i}章 测试", f"这是测试小说第 {i} 章的正文内容。" * 20) for i in range(1, 11)],
            )
            res2 = client.sync_book_preserve_progress(epub_v2, target_dir, epub_name)
            assert res2.uploaded_bytes == epub_v2.stat().st_size
            assert res2.progress_preserved is True
            assert res2.previous_progress_permille == 500
            assert res2.new_progress_permille == 200
            print(f"   EPUB v2 synced ({res2.uploaded_bytes} B): {res2.detail}")

            # Verify on-device file size and chapter.i header
            files_now = {it.name: it.size for it in client.list_files(target_dir)}
            assert files_now.get(epub_name) == epub_v2.stat().st_size
            readback_hdr = client.download_bytes(f"{epub_cache_dir}/chapter.i", max_bytes=READ_MARK_SIZE)
            assert readback_hdr is not None and len(readback_hdr) == READ_MARK_SIZE
            mark = ReadMark.from_bytes(readback_hdr)
            assert mark.pos == 340
            assert mark.spine_id == 2
            assert mark.spine_count == 10
            assert mark.toc_count == 10
            assert mark.total_read_time == 123
            assert mark.progress == 200
            print("   EPUB readback verified on live M4: pos=340, spine=2/10, readTime=123s, progress=20.0%!")

            # --- TXT Test ---
            print("5) Testing TXT v1 upload + simulated progress + v2 progress-preserving update...")
            txt_v1 = td / "v1.txt"
            txt_v1.write_text("第一章 开始\n" + ("这是一段测试文本。\n" * 40), encoding="utf-8")
            t_res1 = client.sync_book_preserve_progress(txt_v1, target_dir, txt_name)
            assert t_res1.uploaded_bytes == txt_v1.stat().st_size

            # Simulate TXT readMark at byte offset 400
            fake_txt_mark = bytearray(READ_MARK_SIZE)
            struct.pack_into("<I", fake_txt_mark, 0x00, 400)
            struct.pack_into("<I", fake_txt_mark, 0x40, 1798000100)
            struct.pack_into("<I", fake_txt_mark, 0x48, 88)
            struct.pack_into("<H", fake_txt_mark, 0x50, int(400 * 1000 / t_res1.uploaded_bytes))
            client.upload_bytes("/.mofei", txt_idx_name, bytes(fake_txt_mark))

            txt_v2 = td / "v2.txt"
            txt_v2.write_text(
                txt_v1.read_text(encoding="utf-8") + "第二章 新更章节\n" + ("新增连载正文。\n" * 80),
                encoding="utf-8",
            )
            t_res2 = client.sync_book_preserve_progress(txt_v2, target_dir, txt_name)
            assert t_res2.uploaded_bytes == txt_v2.stat().st_size
            assert t_res2.progress_preserved is True
            print(f"   TXT v2 synced ({t_res2.uploaded_bytes} B): {t_res2.detail}")

            txt_readback = client.download_bytes(txt_idx_path, max_bytes=READ_MARK_SIZE)
            assert txt_readback is not None and len(txt_readback) == READ_MARK_SIZE
            t_mark = ReadMark.from_bytes(txt_readback)
            assert t_mark.pos == 400
            assert t_mark.total_read_time == 88
            assert t_mark.progress == int(400 * 1000 / txt_v2.stat().st_size)
            print(f"   TXT readback verified on live M4: pos=400, readTime=88s, progress={t_mark.progress/10:.1f}%!")

        finally:
            if not keep_files:
                print("6) Cleaning up temporary test files on M4...")
                for p in (
                    epub_remote_path,
                    txt_remote_path,
                    txt_idx_path,
                    f"{epub_cache_dir}/chapter.i",
                    f"{epub_cache_dir}/package.meta",
                    epub_cache_dir,
                ):
                    try:
                        client.delete(p)
                    except Exception:
                        pass
                history_after = client.read_history()
                assert history_after == history_before, "read_history.json unexpectedly changed!"
                print("   Cleanup complete. Existing read_history.json untouched!")

    print("ALL LIVE M4 TESTS PASSED!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="192.168.1.50")
    parser.add_argument("--dir", default="/番茄")
    parser.add_argument("--keep", action="store_true", help="Keep test books on M4 for manual inspection")
    args = parser.parse_args()
    run_live_test(args.host, args.dir, keep_files=args.keep)
