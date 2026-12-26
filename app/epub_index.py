"""Domestic MoFei M4 (corogoo EPD426 v653.x) reading progress & EPUB chapter.i codec.

Verified against live domestic M4 firmware v653.6:
1. TXT progress file: `/.mofei/<dir>@<stem>.i` (82 bytes `ReadMark`)
2. EPUB index + progress file: `/.mofei/epub/<dir>@<filename>/chapter.i`
   - Bytes 0x0000..0x0051 (82 bytes): `ReadMark` struct
       * 0x00 (u32): byte offset within chapter text (EPUB) or file (TXT)
       * 0x08 (u16): toc_count (EPUB)
       * 0x20 (u16): epub_spine_id (0-based current spine index)
       * 0x28 (u32): spine_count (EPUB)
       * 0x30 (u16): epub_toc_id (current TOC index)
       * 0x40 (u32): last_open_time (unix timestamp)
       * 0x44 (u32): last_read_time (unix timestamp)
       * 0x48 (u32): total_read_time (seconds)
       * 0x4c (u32): extra field (preserved verbatim)
       * 0x50 (u16): progress in permille (0..1000)
   - Bytes 0x0000..0x03ff (1024 bytes): header block
   - Bytes 0x0400..(0x0400 + spine_count*128): spine href table (128B null-padded UTF-8 each)
   - Next 128 bytes: separator slot
   - Remaining bytes: toc_count * 256B entries (128B title + 128B href, null-padded UTF-8)
"""

from __future__ import annotations

import posixpath
import re
import struct
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

READ_MARK_SIZE = 82
CHAPTER_I_HEADER_SIZE = 1024
ENTRY_STR_SIZE = 128


@dataclass
class ReadMark:
    raw: bytes
    pos: int
    toc_count: int
    spine_id: int
    spine_count: int
    toc_id: int
    last_open_time: int
    last_read_time: int
    total_read_time: int
    extra_4c: int
    progress: int

    @classmethod
    def from_bytes(cls, data: bytes) -> "ReadMark":
        if len(data) < READ_MARK_SIZE:
            raise ValueError(f"ReadMark requires at least {READ_MARK_SIZE} bytes, got {len(data)}")
        raw = bytes(data[:READ_MARK_SIZE])
        pos = struct.unpack_from("<I", raw, 0x00)[0]
        toc_count = struct.unpack_from("<H", raw, 0x08)[0]
        spine_id = struct.unpack_from("<H", raw, 0x20)[0]
        spine_count = struct.unpack_from("<I", raw, 0x28)[0]
        toc_id = struct.unpack_from("<H", raw, 0x30)[0]
        last_open_time = struct.unpack_from("<I", raw, 0x40)[0]
        last_read_time = struct.unpack_from("<I", raw, 0x44)[0]
        total_read_time = struct.unpack_from("<I", raw, 0x48)[0]
        extra_4c = struct.unpack_from("<I", raw, 0x4C)[0]
        progress = struct.unpack_from("<H", raw, 0x50)[0]
        return cls(
            raw=raw,
            pos=pos,
            toc_count=toc_count,
            spine_id=spine_id,
            spine_count=spine_count,
            toc_id=toc_id,
            last_open_time=last_open_time,
            last_read_time=last_read_time,
            total_read_time=total_read_time,
            extra_4c=extra_4c,
            progress=progress,
        )

    def to_bytes(
        self,
        *,
        pos: int | None = None,
        toc_count: int | None = None,
        spine_id: int | None = None,
        spine_count: int | None = None,
        toc_id: int | None = None,
        progress: int | None = None,
    ) -> bytes:
        buf = bytearray(self.raw)
        if pos is not None:
            struct.pack_into("<I", buf, 0x00, max(0, pos))
        if toc_count is not None:
            struct.pack_into("<H", buf, 0x08, min(0xFFFF, max(0, toc_count)))
        if spine_id is not None:
            struct.pack_into("<H", buf, 0x20, min(0xFFFF, max(0, spine_id)))
        if spine_count is not None:
            struct.pack_into("<I", buf, 0x28, max(0, spine_count))
        if toc_id is not None:
            struct.pack_into("<H", buf, 0x30, min(0xFFFF, max(0, toc_id)))
        if progress is not None:
            struct.pack_into("<H", buf, 0x50, min(1000, max(0, progress)))
        return bytes(buf)


@dataclass
class EpubMetadata:
    spine_hrefs: list[str]
    toc_entries: list[tuple[str, str]]  # (title, href)
    cover_xhtml: str = ""
    cover_image: str = ""
    subjects: list[str] = field(default_factory=list)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _norm_zip_path(base_dir: str, href: str) -> str:
    href_clean = href.split("#", 1)[0].strip()
    if not href_clean:
        return ""
    joined = posixpath.normpath(posixpath.join(base_dir, href_clean)) if base_dir else posixpath.normpath(href_clean)
    return joined.lstrip("/")


def _encode_fixed_utf8(text: str, size: int = ENTRY_STR_SIZE) -> bytes:
    """Encode UTF-8 string into fixed-size NUL-terminated buffer without splitting a multi-byte char."""
    encoded = text.encode("utf-8")
    max_payload = size - 1
    if len(encoded) > max_payload:
        encoded = encoded[:max_payload]
        while encoded and (encoded[-1] & 0xC0) == 0x80:
            encoded = encoded[:-1]
        if encoded:
            # Drop potentially incomplete leading multi-byte sequence at the end
            while encoded:
                try:
                    encoded.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    encoded = encoded[:-1]
    return encoded + b"\x00" * (size - len(encoded))


def parse_epub_metadata(epub_path: str | Path) -> EpubMetadata:
    with zipfile.ZipFile(epub_path, "r") as zf:
        container_xml = zf.read("META-INF/container.xml")
        container_root = ET.fromstring(container_xml)
        opf_path = ""
        for elem in container_root.iter():
            if _local_tag(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                opf_path = elem.attrib["full-path"].strip()
                break
        if not opf_path:
            raise ValueError("EPUB missing rootfile in META-INF/container.xml")

        opf_dir = posixpath.dirname(opf_path)
        opf_root = ET.fromstring(zf.read(opf_path))

        manifest: dict[str, tuple[str, str, str]] = {}  # id -> (href, media_type, properties)
        cover_meta_id = ""
        subjects: list[str] = []
        for elem in opf_root.iter():
            tag = _local_tag(elem.tag)
            if tag == "meta" and elem.attrib.get("name") == "cover" and elem.attrib.get("content"):
                cover_meta_id = elem.attrib["content"].strip()
            elif tag == "subject" and elem.text and elem.text.strip():
                subjects.append(elem.text.strip())
            elif tag == "item":
                item_id = elem.attrib.get("id", "").strip()
                href = elem.attrib.get("href", "").strip()
                media_type = elem.attrib.get("media-type", "").strip()
                props = elem.attrib.get("properties", "").strip()
                if item_id and href:
                    manifest[item_id] = (_norm_zip_path(opf_dir, href), media_type, props)

        spine_hrefs: list[str] = []
        toc_ncx_id = ""
        for elem in opf_root.iter():
            tag = _local_tag(elem.tag)
            if tag == "spine":
                toc_ncx_id = elem.attrib.get("toc", "").strip()
                for itemref in elem:
                    if _local_tag(itemref.tag) == "itemref":
                        idref = itemref.attrib.get("idref", "").strip()
                        if idref in manifest:
                            spine_hrefs.append(manifest[idref][0])

        # Determine cover image & cover xhtml for package.meta
        cover_image = ""
        if cover_meta_id and cover_meta_id in manifest:
            cover_image = manifest[cover_meta_id][0]
        if not cover_image:
            for _, (href, media_type, props) in manifest.items():
                if "cover-image" in props.split() or (
                    media_type.startswith("image/") and "cover" in posixpath.basename(href).lower()
                ):
                    cover_image = href
                    break
        cover_xhtml = spine_hrefs[0] if spine_hrefs else ""

        # Parse TOC: prefer EPUB 3 nav document, fall back to EPUB 2 NCX, then spine
        toc_entries: list[tuple[str, str]] = []
        nav_href = ""
        for _, (href, _, props) in manifest.items():
            if "nav" in props.split():
                nav_href = href
                break
        if nav_href and nav_href in zf.namelist():
            toc_entries = _parse_epub3_nav(zf.read(nav_href), posixpath.dirname(nav_href))

        if not toc_entries:
            ncx_href = manifest[toc_ncx_id][0] if toc_ncx_id in manifest else ""
            if not ncx_href:
                for _, (href, media_type, _) in manifest.items():
                    if media_type == "application/x-dtbncx+xml" or href.lower().endswith(".ncx"):
                        ncx_href = href
                        break
            if ncx_href and ncx_href in zf.namelist():
                toc_entries = _parse_ncx(zf.read(ncx_href), posixpath.dirname(ncx_href))

        if not toc_entries:
            toc_entries = [(posixpath.basename(h), h) for h in spine_hrefs]

        return EpubMetadata(
            spine_hrefs=spine_hrefs,
            toc_entries=toc_entries,
            cover_xhtml=cover_xhtml,
            cover_image=cover_image,
            subjects=subjects,
        )


def _parse_ncx(xml_bytes: bytes, ncx_dir: str) -> list[tuple[str, str]]:
    root = ET.fromstring(xml_bytes)
    out: list[tuple[str, str]] = []

    def walk(node: ET.Element, depth: int) -> None:
        for child in node:
            if _local_tag(child.tag) == "navPoint":
                title = ""
                href = ""
                for sub in child:
                    sub_tag = _local_tag(sub.tag)
                    if sub_tag == "navLabel":
                        for t in sub.iter():
                            if _local_tag(t.tag) == "text" and t.text:
                                title = t.text.strip()
                                break
                    elif sub_tag == "content" and sub.attrib.get("src"):
                        href = _norm_zip_path(ncx_dir, sub.attrib["src"])
                if href:
                    indent = "    " * depth
                    out.append((f"{indent}{title or posixpath.basename(href)}", href))
                walk(child, depth + 1)

    for elem in root.iter():
        if _local_tag(elem.tag) == "navMap":
            walk(elem, 0)
            break
    return out


def _parse_epub3_nav(xml_bytes: bytes, nav_dir: str) -> list[tuple[str, str]]:
    root = ET.fromstring(xml_bytes)
    out: list[tuple[str, str]] = []

    def walk_ol(ol: ET.Element, depth: int) -> None:
        for li in ol:
            if _local_tag(li.tag) != "li":
                continue
            for child in li:
                tag = _local_tag(child.tag)
                if tag == "a" and child.attrib.get("href"):
                    href = _norm_zip_path(nav_dir, child.attrib["href"])
                    title = "".join(child.itertext()).strip()
                    if href:
                        indent = "    " * depth
                        out.append((f"{indent}{title or posixpath.basename(href)}", href))
                elif tag == "ol":
                    walk_ol(child, depth + 1)

    for elem in root.iter():
        if _local_tag(elem.tag) == "nav":
            is_toc = any(
                k.endswith("type") and v.strip().lower() == "toc" for k, v in elem.attrib.items()
            )
            if is_toc:
                for child in elem:
                    if _local_tag(child.tag) == "ol":
                        walk_ol(child, 0)
                        return out
    return out


def build_chapter_i(
    epub_path: str | Path,
    previous_header: bytes | None = None,
) -> tuple[bytes, int, EpubMetadata]:
    """Build domestic M4 `chapter.i` for `epub_path`, preserving prior reading progress if provided.

    Returns: (chapter_i_bytes, new_progress_permille, epub_metadata)
    """
    meta = parse_epub_metadata(epub_path)
    spine_count = len(meta.spine_hrefs)
    toc_count = len(meta.toc_entries)

    header = bytearray(CHAPTER_I_HEADER_SIZE)
    new_progress = 0

    if previous_header and len(previous_header) >= READ_MARK_SIZE:
        # Preserve original header bytes (including 0x52..0x3ff metadata fields if present)
        copy_len = min(CHAPTER_I_HEADER_SIZE, len(previous_header))
        header[:copy_len] = previous_header[:copy_len]
        old_mark = ReadMark.from_bytes(previous_header)

        # Clamp spine_id and toc_id to new bounds (serialized novels append new chapters at the end)
        clamped_spine = min(old_mark.spine_id, max(0, spine_count - 1)) if spine_count > 0 else 0
        clamped_toc = min(old_mark.toc_id, max(0, toc_count - 1)) if toc_count > 0 else 0
        if spine_count > 0 and clamped_spine > 0:
            new_progress = min(1000, max(0, round(clamped_spine * 1000 / spine_count)))
        else:
            new_progress = old_mark.progress if spine_count > 0 else 0

        updated_mark = old_mark.to_bytes(
            toc_count=toc_count,
            spine_id=clamped_spine,
            spine_count=spine_count,
            toc_id=clamped_toc,
            progress=new_progress,
        )
        header[:READ_MARK_SIZE] = updated_mark
    else:
        # Fresh header with zero progress
        struct.pack_into("<H", header, 0x08, min(0xFFFF, toc_count))
        struct.pack_into("<I", header, 0x28, spine_count)

    out = bytearray(header)
    for href in meta.spine_hrefs:
        out.extend(_encode_fixed_utf8(href, ENTRY_STR_SIZE))

    # 128-byte separator slot between spine table and TOC table (verified on v653.6)
    out.extend(b"\x00" * ENTRY_STR_SIZE)

    for title, href in meta.toc_entries:
        out.extend(_encode_fixed_utf8(title, ENTRY_STR_SIZE))
        out.extend(_encode_fixed_utf8(href, ENTRY_STR_SIZE))

    return bytes(out), new_progress, meta


def update_txt_read_mark(old_mark_bytes: bytes, new_file_size: int) -> tuple[bytes, int]:
    """Keep TXT reading byte offset (`pos`) intact and recalculate permille progress for new size."""
    mark = ReadMark.from_bytes(old_mark_bytes)
    clamped_pos = min(mark.pos, max(0, new_file_size))
    new_progress = (
        min(1000, max(0, int(clamped_pos * 1000 / new_file_size))) if new_file_size > 0 else 0
    )
    updated = mark.to_bytes(pos=clamped_pos, progress=new_progress)
    return updated, new_progress


def parse_reader_resume_book_path(meta_bytes: bytes) -> str:
    """Extract the currently resumed book path from `/.mofei/reader_resume.meta` (offset 0x2c)."""
    if len(meta_bytes) < 0x30 or not meta_bytes.startswith(b"RSR1"):
        return ""
    raw = meta_bytes[0x2C:].split(b"\x00", 1)[0]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def find_chapter_offset_in_txt(
    txt_path: str | Path, chapter_title: str, fallback_permille: int
) -> tuple[int, int, str]:
    """Locate a chapter heading byte offset inside a UTF-8 TXT file, falling back to proportional offset."""
    raw = Path(txt_path).read_bytes()
    total = len(raw)
    if total == 0:
        return 0, 0, "空文件"

    cleaned = (chapter_title or "").strip()
    if cleaned:
        # 1. Exact UTF-8 match of full chapter title
        needle = cleaned.encode("utf-8")
        pos = raw.find(needle)
        if pos != -1:
            line_start = raw.rfind(b"\n", 0, pos)
            offset = line_start + 1 if line_start != -1 else pos
            return offset, min(1000, max(0, int(offset * 1000 / total))), f"章节匹配({cleaned})"

        # 2. Match chapter number prefix like "第123章"
        m = re.search(r"第[\d零一二三四五六七八九十百千万两]+[章节卷回]", cleaned)
        if m:
            prefix = m.group(0).encode("utf-8")
            pos = raw.find(prefix)
            if pos != -1:
                line_start = raw.rfind(b"\n", 0, pos)
                offset = line_start + 1 if line_start != -1 else pos
                return offset, min(1000, max(0, int(offset * 1000 / total))), f"章号匹配({m.group(0)})"

    # 3. Fallback: proportional byte position snapped to next newline (safe UTF-8 boundary)
    permille = min(1000, max(0, int(fallback_permille)))
    approx = int(total * permille / 1000)
    if 0 < approx < total:
        nl = raw.find(b"\n", approx)
        if nl != -1 and nl - approx < 4096:
            approx = nl + 1
        else:
            prev_nl = raw.rfind(b"\n", 0, approx)
            if prev_nl != -1:
                approx = prev_nl + 1
    return approx, min(1000, max(0, int(approx * 1000 / total))), "比例换算"


def build_txt_mark_from_epub_mark(
    epub_mark: ReadMark, new_pos: int, new_file_size: int
) -> tuple[bytes, int]:
    """Build a fresh 82-byte TXT ReadMark migrated from an EPUB ReadMark."""
    clamped_pos = min(max(0, new_pos), max(0, new_file_size))
    new_prog = (
        min(1000, max(0, int(clamped_pos * 1000 / new_file_size))) if new_file_size > 0 else 0
    )
    buf = bytearray(READ_MARK_SIZE)
    struct.pack_into("<I", buf, 0x00, clamped_pos)
    struct.pack_into("<I", buf, 0x40, epub_mark.last_open_time)
    struct.pack_into("<I", buf, 0x44, epub_mark.last_read_time)
    struct.pack_into("<I", buf, 0x48, epub_mark.total_read_time)
    struct.pack_into("<H", buf, 0x50, new_prog)
    return bytes(buf), new_prog


def build_chapter_i_from_txt_mark(
    epub_path: str | Path, txt_mark: ReadMark
) -> tuple[bytes, int, EpubMetadata]:
    """Build an EPUB `chapter.i` migrating reading progress from an existing TXT ReadMark."""
    meta = parse_epub_metadata(epub_path)
    spine_count = len(meta.spine_hrefs)
    toc_count = len(meta.toc_entries)

    permille = min(1000, max(0, txt_mark.progress))
    spine_id = min(max(0, round(spine_count * permille / 1000)), max(0, spine_count - 1)) if spine_count else 0
    toc_id = min(max(0, round(toc_count * permille / 1000)), max(0, toc_count - 1)) if toc_count else 0

    synth_hdr = bytearray(CHAPTER_I_HEADER_SIZE)
    struct.pack_into("<I", synth_hdr, 0x00, 0)
    struct.pack_into("<H", synth_hdr, 0x08, min(0xFFFF, toc_count))
    struct.pack_into("<H", synth_hdr, 0x20, min(0xFFFF, spine_id))
    struct.pack_into("<I", synth_hdr, 0x28, spine_count)
    struct.pack_into("<H", synth_hdr, 0x30, min(0xFFFF, toc_id))
    struct.pack_into("<I", synth_hdr, 0x40, txt_mark.last_open_time)
    struct.pack_into("<I", synth_hdr, 0x44, txt_mark.last_read_time)
    struct.pack_into("<I", synth_hdr, 0x48, txt_mark.total_read_time)
    struct.pack_into("<H", synth_hdr, 0x50, permille)

    return build_chapter_i(epub_path, previous_header=bytes(synth_hdr))
