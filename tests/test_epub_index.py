from __future__ import annotations

import struct
import zipfile
from pathlib import Path

from app.epub_index import (
    CHAPTER_I_HEADER_SIZE,
    ENTRY_STR_SIZE,
    READ_MARK_SIZE,
    ReadMark,
    build_chapter_i,
    build_chapter_i_from_txt_mark,
    build_txt_mark_from_epub_mark,
    find_chapter_offset_in_txt,
    parse_epub_metadata,
    parse_reader_resume_book_path,
    update_txt_read_mark,
)


def make_test_epub(path: Path, chapters: list[tuple[str, str]]) -> Path:
    """Create a valid minimal EPUB 2 with given [(title, body_text), ...]."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            "<rootfiles>"
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )

        manifest_items = [
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        ]
        spine_items = []
        nav_points = []
        for idx, (title, body) in enumerate(chapters, start=1):
            fname = f"Text/ch{idx:04d}.xhtml"
            item_id = f"ch{idx:04d}"
            manifest_items.append(
                f'<item id="{item_id}" href="{fname}" media-type="application/xhtml+xml"/>'
            )
            spine_items.append(f'<itemref idref="{item_id}"/>')
            nav_points.append(
                f'<navPoint id="np{idx}" playOrder="{idx}">'
                f"<navLabel><text>{title}</text></navLabel>"
                f'<content src="{fname}"/></navPoint>'
            )
            zf.writestr(
                f"OEBPS/{fname}",
                f'<?xml version="1.0" encoding="utf-8"?>'
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{title}</title></head>'
                f"<body><h1>{title}</h1><p>{body}</p></body></html>",
            )

        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>测试小说</dc:title><dc:language>zh</dc:language></metadata>"
            f"<manifest>{''.join(manifest_items)}</manifest>"
            f'<spine toc="ncx">{"".join(spine_items)}</spine></package>',
        )
        zf.writestr(
            "OEBPS/toc.ncx",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            f"<navMap>{''.join(nav_points)}</navMap></ncx>",
        )
    return path


def test_parse_and_build_chapter_i_preserves_read_mark(tmp_path: Path) -> None:
    epub_v1 = make_test_epub(
        tmp_path / "book_v1.epub",
        [(f"第{i}章", f"正文内容 {i}") for i in range(1, 5)],
    )
    meta1 = parse_epub_metadata(epub_v1)
    assert len(meta1.spine_hrefs) == 4
    assert len(meta1.toc_entries) == 4
    assert meta1.spine_hrefs[0] == "OEBPS/Text/ch0001.xhtml"

    # Build a synthetic old header with reading progress at chapter 2 (spine_id=2, pos=340)
    old_header = bytearray(CHAPTER_I_HEADER_SIZE)
    struct.pack_into("<I", old_header, 0x00, 340)
    struct.pack_into("<H", old_header, 0x08, 4)
    struct.pack_into("<H", old_header, 0x20, 2)
    struct.pack_into("<I", old_header, 0x28, 4)
    struct.pack_into("<H", old_header, 0x30, 2)
    struct.pack_into("<I", old_header, 0x40, 1797980617)
    struct.pack_into("<I", old_header, 0x44, 1797980617)
    struct.pack_into("<I", old_header, 0x48, 272)
    struct.pack_into("<I", old_header, 0x4C, 0x7B657612)
    struct.pack_into("<H", old_header, 0x50, 500)

    # New EPUB appends 6 more chapters -> total 10 chapters
    epub_v2 = make_test_epub(
        tmp_path / "book_v2.epub",
        [(f"第{i}章", f"正文内容 {i}") for i in range(1, 11)],
    )
    chapter_i, new_progress, meta2 = build_chapter_i(epub_v2, previous_header=bytes(old_header))

    expected_len = CHAPTER_I_HEADER_SIZE + (10 + 1) * ENTRY_STR_SIZE + 10 * (ENTRY_STR_SIZE * 2)
    assert len(chapter_i) == expected_len
    assert len(meta2.spine_hrefs) == 10
    assert new_progress == 200  # 2 / 10 = 20.0%

    mark = ReadMark.from_bytes(chapter_i[:READ_MARK_SIZE])
    assert mark.pos == 340
    assert mark.spine_id == 2
    assert mark.toc_id == 2
    assert mark.spine_count == 10
    assert mark.toc_count == 10
    assert mark.last_open_time == 1797980617
    assert mark.total_read_time == 272
    assert mark.extra_4c == 0x7B657612
    assert mark.progress == 200

    # Verify spine entry 0 and TOC entry 9
    spine0 = chapter_i[0x400 : 0x400 + 128].split(b"\x00", 1)[0].decode("utf-8")
    assert spine0 == "OEBPS/Text/ch0001.xhtml"
    toc_base = 0x400 + (10 + 1) * 128
    toc9_title = chapter_i[toc_base + 9 * 256 : toc_base + 9 * 256 + 128].split(b"\x00", 1)[0].decode("utf-8")
    toc9_href = chapter_i[toc_base + 9 * 256 + 128 : toc_base + 10 * 256].split(b"\x00", 1)[0].decode("utf-8")
    assert toc9_title == "第10章"
    assert toc9_href == "OEBPS/Text/ch0010.xhtml"


def test_update_txt_read_mark() -> None:
    buf = bytearray(READ_MARK_SIZE)
    struct.pack_into("<I", buf, 0x00, 1000)
    struct.pack_into("<I", buf, 0x40, 1798022495)
    struct.pack_into("<I", buf, 0x48, 509)
    struct.pack_into("<H", buf, 0x50, 500)

    updated, prog = update_txt_read_mark(bytes(buf), new_file_size=4000)
    assert prog == 250
    mark = ReadMark.from_bytes(updated)
    assert mark.pos == 1000
    assert mark.last_open_time == 1798022495
    assert mark.total_read_time == 509
    assert mark.progress == 250


def test_parse_reader_resume_book_path() -> None:
    meta = bytearray(128)
    meta[0:4] = b"RSR1"
    encoded = "/番茄/测试.epub".encode("utf-8")
    meta[0x2C : 0x2C + len(encoded)] = encoded
    assert parse_reader_resume_book_path(bytes(meta)) == "/番茄/测试.epub"


def test_cross_format_migration_epub_and_txt(tmp_path: Path) -> None:
    # 1. EPUB -> TXT chapter title match
    txt_file = tmp_path / "book.txt"
    txt_file.write_text(
        "第1章 开端\n内容一\n\n第2章 转折\n内容二\n\n第3章 结局\n内容三\n",
        encoding="utf-8",
    )
    offset, prog, mode = find_chapter_offset_in_txt(txt_file, "第2章 转折", 500)
    assert "章节匹配" in mode
    assert txt_file.read_bytes()[offset:].startswith("第2章 转折".encode("utf-8"))

    epub_hdr = bytearray(READ_MARK_SIZE)
    struct.pack_into("<I", epub_hdr, 0x40, 1798000000)
    struct.pack_into("<I", epub_hdr, 0x48, 321)
    struct.pack_into("<H", epub_hdr, 0x50, 500)
    epub_mark = ReadMark.from_bytes(bytes(epub_hdr))

    txt_mark_bytes, txt_prog = build_txt_mark_from_epub_mark(epub_mark, offset, txt_file.stat().st_size)
    txt_mark = ReadMark.from_bytes(txt_mark_bytes)
    assert txt_mark.pos == offset
    assert txt_mark.total_read_time == 321
    assert txt_mark.progress == txt_prog

    # 2. TXT -> EPUB proportional mapping
    epub_file = make_test_epub(
        tmp_path / "book.epub",
        [(f"第{i}章", f"正文 {i}") for i in range(1, 11)],
    )
    chapter_i, epub_prog, meta = build_chapter_i_from_txt_mark(epub_file, txt_mark)
    assert len(meta.spine_hrefs) == 10
    migrated = ReadMark.from_bytes(chapter_i[:READ_MARK_SIZE])
    assert migrated.total_read_time == 321
    assert migrated.spine_count == 10
    assert migrated.spine_id > 0
    assert epub_prog == migrated.progress
