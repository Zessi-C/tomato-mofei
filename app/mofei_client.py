"""Client for domestic MoFei M4 e-reader (corogoo EPD426 firmware v653.x & legacy v62x).

Verified live endpoints on v653.6:
- Probe / info:   GET  http://<host>/Read_AllConfig
- List directory: GET  http://<host>/api/files?path=<dir>
- Download file:  GET  http://<host>/api/download?path=<full_path>
- Upload raw:     POST http://<host>:81/upload?path=<dir>&filename=<name>&size=<bytes>
- Create folder:  POST http://<host>/api/mkdir   (form: parentPath, folderName)
- Delete item:    POST http://<host>/api/delete  (form: path)
- mDNS service:   _http._tcp.local. (mofei.local)
"""

from __future__ import annotations

import json
import posixpath
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import httpx

from app.epub_index import (
    CHAPTER_I_HEADER_SIZE,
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


@dataclass
class MofeiDeviceInfo:
    host: str
    uid: str = ""
    version: str = ""
    language: str = ""


@dataclass
class MofeiFileItem:
    name: str
    path: str
    is_dir: bool
    size: int


@dataclass
class BookSyncResult:
    book_path: str
    format: str
    uploaded_bytes: int
    progress_preserved: bool
    previous_progress_permille: int | None
    new_progress_permille: int | None
    backup_header: bytes | None = None
    detail: str = ""


def normalize_mofei_path(path: str) -> str:
    cleaned = (path or "/").strip().replace("\\", "/")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    cleaned = posixpath.normpath(cleaned)
    return cleaned if cleaned.startswith("/") else "/" + cleaned


def mofei_cache_key_for_epub(book_path: str) -> str:
    """Convert `/番茄/十日终焉.epub` -> `番茄@十日终焉.epub`."""
    p = normalize_mofei_path(book_path).lstrip("/")
    return p.replace("/", "@")


def mofei_index_filename_for_txt(book_path: str) -> str:
    """Convert `/番茄/规则怪谈.txt` -> `番茄@规则怪谈.i`."""
    p = normalize_mofei_path(book_path).lstrip("/")
    stem = p.rsplit(".", 1)[0] if "." in p else p
    return stem.replace("/", "@") + ".i"


def discover_mofei_host(timeout: float = 2.0) -> str | None:
    """Attempt to discover domestic MoFei M4 on the LAN via mDNS (`mofei.local` or `_http._tcp.local.`)."""
    # Fast path 1: OS mDNS resolver (works on macOS & Linux with avahi/nss-mdns)
    try:
        old_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(min(timeout, 1.5))
        try:
            ip = socket.gethostbyname("mofei.local")
            if ip:
                return ip
        finally:
            socket.setdefaulttimeout(old_timeout)
    except OSError:
        pass

    # Fast path 2: pure-Python zeroconf browse (works inside Linux Docker with host network)
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

        found: list[str] = []

        class _Listener(ServiceListener):
            def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                if "mofei" not in name.lower():
                    return
                info = zc.get_service_info(type_, name, timeout=1000)
                if info and info.addresses:
                    found.append(socket.inet_ntoa(info.addresses[0]))

            def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                self.add_service(zc, type_, name)

            def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                pass

        zc = Zeroconf()
        try:
            ServiceBrowser(zc, "_http._tcp.local.", _Listener())
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not found:
                time.sleep(0.1)
            return found[0] if found else None
        finally:
            zc.close()
    except Exception:
        return None


class MofeiClient:
    def __init__(
        self,
        host: str,
        *,
        http_port: int = 80,
        upload_port: int = 81,
        timeout: float = 15.0,
        upload_timeout: float = 180.0,
    ) -> None:
        self.host = host.strip()
        self.http_port = http_port
        self.upload_port = upload_port
        self.timeout = timeout
        self.upload_timeout = upload_timeout

    @property
    def base_url(self) -> str:
        return f"http://{self.host}" if self.http_port == 80 else f"http://{self.host}:{self.http_port}"

    @property
    def upload_base_url(self) -> str:
        return f"http://{self.host}:{self.upload_port}"

    def probe(self, timeout: float = 2.0) -> MofeiDeviceInfo | None:
        """Check if M4 is online in Web Transfer mode."""
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(f"{self.base_url}/Read_AllConfig")
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if not isinstance(data, dict) or "version" not in data:
                    return None
                return MofeiDeviceInfo(
                    host=self.host,
                    uid=str(data.get("UID", "")),
                    version=str(data.get("version", "")),
                    language=str(data.get("language", "")),
                )
        except Exception:
            return None

    def list_files(self, path: str = "/") -> list[MofeiFileItem]:
        norm = normalize_mofei_path(path)
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.get(f"{self.base_url}/api/files", params={"path": norm})
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("items") or []
            return [
                MofeiFileItem(
                    name=str(it.get("name", "")),
                    path=str(it.get("path", "")),
                    is_dir=bool(it.get("isDir", False)),
                    size=int(it.get("size", 0)),
                )
                for it in items
            ]

    def path_exists(self, path: str) -> MofeiFileItem | None:
        norm = normalize_mofei_path(path)
        if norm == "/":
            return MofeiFileItem(name="/", path="/", is_dir=True, size=0)
        parent = posixpath.dirname(norm) or "/"
        name = posixpath.basename(norm)
        for item in self.list_files(parent):
            if item.name == name:
                return item
        return None

    def mkdir(self, parent_path: str, folder_name: str) -> None:
        parent = normalize_mofei_path(parent_path)
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(
                f"{self.base_url}/api/mkdir",
                data={"parentPath": parent, "folderName": folder_name},
            )
            if resp.status_code not in (200, 409):
                resp.raise_for_status()

    def ensure_dir(self, dir_path: str) -> None:
        norm = normalize_mofei_path(dir_path)
        if norm == "/":
            return
        parts = [p for p in norm.split("/") if p]
        current = "/"
        for part in parts:
            existing = self.list_files(current)
            if not any(it.is_dir and it.name == part for it in existing):
                self.mkdir(current, part)
            current = posixpath.join(current, part)

    def delete(self, path: str) -> bool:
        norm = normalize_mofei_path(path)
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/delete", data={"path": norm})
            if resp.status_code == 404:
                return False
            resp.raise_for_status()
            return True

    def download_bytes(self, path: str, *, max_bytes: int | None = None, timeout: float | None = None) -> bytes | None:
        """Download file (or first `max_bytes` prefix via streaming) from M4."""
        norm = normalize_mofei_path(path)
        read_timeout = timeout or self.timeout
        with httpx.Client(timeout=read_timeout) as client:
            with client.stream("GET", f"{self.base_url}/api/download", params={"path": norm}) as resp:
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=1024):
                    if not chunk:
                        continue
                    if max_bytes is not None and total + len(chunk) >= max_bytes:
                        need = max_bytes - total
                        chunks.append(chunk[:need])
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return b"".join(chunks)

    def upload_bytes(
        self,
        target_dir: str,
        filename: str,
        data: bytes,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> None:
        """Upload raw bytes using v653.6 port-81 streaming endpoint, with legacy multipart fallback."""
        norm_dir = normalize_mofei_path(target_dir)
        size = len(data)
        qs = urlencode({"path": norm_dir, "filename": filename, "size": str(size)})
        url_raw = f"{self.upload_base_url}/upload?{qs}"

        chunk_size = 65536

        def _iter_chunks():
            sent = 0
            if progress_cb:
                progress_cb(0, size)
            for offset in range(0, size, chunk_size):
                chunk = data[offset : offset + chunk_size]
                yield chunk
                sent += len(chunk)
                if progress_cb:
                    progress_cb(sent, size)

        try:
            with httpx.Client(timeout=self.upload_timeout) as client:
                resp = client.post(
                    url_raw,
                    content=_iter_chunks() if progress_cb else data,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                )
                resp.raise_for_status()
                return
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Fallback to older domestic firmware (v621) port-80 hand-rolled multipart parser
            self._upload_legacy_multipart(norm_dir, filename, data)
            if progress_cb:
                progress_cb(size, size)

    def _upload_legacy_multipart(self, norm_dir: str, filename: str, data: bytes) -> None:
        boundary = "----TomatoMofeiBoundary7MA4YWxkTrZu0gW"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="path"\r\n\r\n'
            f"{norm_dir}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="fileSize"\r\n\r\n'
            f"{len(data)}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="firmware"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")

        with httpx.Client(timeout=self.upload_timeout) as client:
            resp = client.post(
                f"{self.base_url}/upload",
                content=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            resp.raise_for_status()

    def upload_file(
        self,
        target_dir: str,
        filename: str,
        local_path: str | Path,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> int:
        p = Path(local_path)
        data = p.read_bytes()
        self.upload_bytes(target_dir, filename, data, progress_cb=progress_cb)
        return len(data)

    # ---------- Reading History & Progress Preservation ----------

    def read_history(self) -> dict[str, Any]:
        raw = self.download_bytes("/.mofei/read_history.json")
        if not raw:
            return {"records": []}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
                return parsed
        except Exception:
            pass
        return {"records": []}

    def write_history(self, history: dict[str, Any]) -> None:
        payload = json.dumps(history, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.ensure_dir("/.mofei")
        self.upload_bytes("/.mofei", "read_history.json", payload)

    def _upsert_history_record(
        self,
        book_path: str,
        progress_permille: int,
        *,
        last_open_time: int = 0,
        total_read_time: int = 0,
    ) -> None:
        norm = normalize_mofei_path(book_path)
        history = self.read_history()
        records = history.setdefault("records", [])
        for rec in records:
            if isinstance(rec, dict) and normalize_mofei_path(str(rec.get("path", ""))) == norm:
                rec["progress"] = int(min(1000, max(0, progress_permille)))
                if last_open_time:
                    rec["lastOpenTime"] = int(last_open_time)
                if total_read_time:
                    rec["totleReadTime"] = int(total_read_time)
                self.write_history(history)
                return
        records.insert(
            0,
            {
                "path": norm,
                "progress": int(min(1000, max(0, progress_permille))),
                "lastOpenTime": int(last_open_time or time.time()),
                "totleReadTime": int(total_read_time),
            },
        )
        self.write_history(history)

    def _clear_resume_if_matching(self, book_path: str) -> None:
        """Clear `reader_resume.meta`/`reader_resume.bin` only if it points to the updated book."""
        norm = normalize_mofei_path(book_path)
        meta = self.download_bytes("/.mofei/reader_resume.meta", max_bytes=256)
        if not meta:
            return
        resumed = parse_reader_resume_book_path(meta)
        if resumed and normalize_mofei_path(resumed) == norm:
            try:
                self.delete("/.mofei/reader_resume.meta")
            except Exception:
                pass
            try:
                self.delete("/.mofei/reader_resume.bin")
            except Exception:
                pass

    def sync_book_preserve_progress(
        self,
        local_path: str | Path,
        target_dir: str,
        remote_filename: str,
        *,
        on_stage: Callable[[str, int, int], None] | None = None,
    ) -> BookSyncResult:
        """Upload/replace a book (EPUB or TXT) on domestic M4 while preserving reading progress."""
        lp = Path(local_path)
        if not lp.is_file():
            raise FileNotFoundError(f"Local book file not found: {lp}")

        norm_dir = normalize_mofei_path(target_dir)
        book_path = posixpath.join(norm_dir, remote_filename)
        ext = remote_filename.rsplit(".", 1)[-1].lower() if "." in remote_filename else ""

        self.ensure_dir(norm_dir)

        if ext == "txt":
            return self._sync_txt(lp, norm_dir, remote_filename, book_path, on_stage=on_stage)
        if ext == "epub":
            return self._sync_epub(lp, norm_dir, remote_filename, book_path, on_stage=on_stage)

        uploaded = self.upload_file(
            norm_dir,
            remote_filename,
            lp,
            progress_cb=(lambda s, t: on_stage("uploading", s, t)) if on_stage else None,
        )
        return BookSyncResult(
            book_path=book_path,
            format=ext or "unknown",
            uploaded_bytes=uploaded,
            progress_preserved=False,
            previous_progress_permille=None,
            new_progress_permille=None,
            detail="已上传（非 EPUB/TXT 格式，未处理阅读进度）",
        )

    def _sync_txt(
        self,
        lp: Path,
        norm_dir: str,
        remote_filename: str,
        book_path: str,
        *,
        on_stage: Callable[[str, int, int], None] | None = None,
    ) -> BookSyncResult:
        idx_name = mofei_index_filename_for_txt(book_path)
        idx_path = f"/.mofei/{idx_name}"
        file_size = lp.stat().st_size

        if on_stage:
            on_stage("backing_up", 0, file_size)
        old_header = self.download_bytes(idx_path, max_bytes=READ_MARK_SIZE)
        prev_progress: int | None = None
        if old_header and len(old_header) >= READ_MARK_SIZE:
            prev_progress = ReadMark.from_bytes(old_header).progress

        uploaded = self.upload_file(
            norm_dir,
            remote_filename,
            lp,
            progress_cb=(lambda s, t: on_stage("uploading", s, t)) if on_stage else None,
        )

        new_progress: int | None = None
        preserved = False
        if old_header and len(old_header) >= READ_MARK_SIZE:
            if on_stage:
                on_stage("restoring_index", uploaded, uploaded)
            updated_mark, new_progress = update_txt_read_mark(old_header, uploaded)
            self.ensure_dir("/.mofei")
            self.upload_bytes("/.mofei", idx_name, updated_mark)
            self._upsert_history_record(book_path, new_progress)
            self._clear_resume_if_matching(book_path)
            preserved = True
            detail = f"TXT 已更新并保留阅读偏移（进度 {prev_progress/10:.1f}% -> {new_progress/10:.1f}%）"
        else:
            # Cross-format migration: check if M4 has reading progress for sibling EPUB
            sibling_epub_path = book_path.rsplit(".", 1)[0] + ".epub"
            sibling_cache_dir = f"/.mofei/epub/{mofei_cache_key_for_epub(sibling_epub_path)}"
            epub_hdr = self.download_bytes(f"{sibling_cache_dir}/chapter.i", max_bytes=READ_MARK_SIZE)
            if epub_hdr and len(epub_hdr) >= READ_MARK_SIZE:
                if on_stage:
                    on_stage("restoring_index", uploaded, uploaded)
                epub_mark = ReadMark.from_bytes(epub_hdr)
                prev_progress = epub_mark.progress
                chap_title = ""
                local_sibling_epub = lp.with_suffix(".epub")
                if local_sibling_epub.is_file():
                    try:
                        emeta = parse_epub_metadata(local_sibling_epub)
                        idx = epub_mark.toc_id if epub_mark.toc_id < len(emeta.toc_entries) else epub_mark.spine_id
                        if 0 <= idx < len(emeta.toc_entries):
                            chap_title = emeta.toc_entries[idx][0]
                    except Exception:
                        pass
                offset, new_progress, match_mode = find_chapter_offset_in_txt(
                    lp, chap_title, epub_mark.progress
                )
                txt_mark, new_progress = build_txt_mark_from_epub_mark(epub_mark, offset, uploaded)
                self.ensure_dir("/.mofei")
                self.upload_bytes("/.mofei", idx_name, txt_mark)
                self._upsert_history_record(
                    book_path,
                    new_progress,
                    last_open_time=epub_mark.last_open_time,
                    total_read_time=epub_mark.total_read_time,
                )
                preserved = True
                old_header = epub_hdr
                detail = (
                    f"TXT 已上传并从 EPUB 迁移阅读进度（{match_mode}，"
                    f"{prev_progress/10:.1f}% -> {new_progress/10:.1f}%）"
                )
            else:
                detail = "TXT 已上传（设备尚无历史阅读记录）"

        return BookSyncResult(
            book_path=book_path,
            format="txt",
            uploaded_bytes=uploaded,
            progress_preserved=preserved,
            previous_progress_permille=prev_progress,
            new_progress_permille=new_progress,
            backup_header=old_header,
            detail=detail,
        )

    def _sync_epub(
        self,
        lp: Path,
        norm_dir: str,
        remote_filename: str,
        book_path: str,
        *,
        on_stage: Callable[[str, int, int], None] | None = None,
    ) -> BookSyncResult:
        cache_key = mofei_cache_key_for_epub(book_path)
        cache_dir = f"/.mofei/epub/{cache_key}"
        chapter_i_path = f"{cache_dir}/chapter.i"
        file_size = lp.stat().st_size

        # Only read the first 1024 bytes of chapter.i (fast even on ESP32 Wi-Fi!)
        if on_stage:
            on_stage("backing_up", 0, file_size)
        old_header = self.download_bytes(chapter_i_path, max_bytes=CHAPTER_I_HEADER_SIZE)
        prev_progress: int | None = None
        if old_header and len(old_header) >= READ_MARK_SIZE:
            prev_progress = ReadMark.from_bytes(old_header).progress

        # Upload updated EPUB file via port 81 streaming
        uploaded = self.upload_file(
            norm_dir,
            remote_filename,
            lp,
            progress_cb=(lambda s, t: on_stage("uploading", s, t)) if on_stage else None,
        )

        new_progress: int | None = None
        preserved = False
        if old_header and len(old_header) >= READ_MARK_SIZE:
            if on_stage:
                on_stage("restoring_index", uploaded, uploaded)
            # Rebuild chapter.i with latest spine/TOC while keeping exact readMark (spine_id, toc_id, pos, read time)
            new_chapter_i, new_progress, meta = build_chapter_i(lp, previous_header=old_header)
            self.ensure_dir(cache_dir)
            self.upload_bytes(cache_dir, "chapter.i", new_chapter_i)
            if meta.cover_xhtml or meta.cover_image:
                pkg_meta = f"{meta.cover_xhtml}\n{meta.cover_image}\n".encode("utf-8")
                self.upload_bytes(cache_dir, "package.meta", pkg_meta)
            self._upsert_history_record(book_path, new_progress)
            self._clear_resume_if_matching(book_path)
            preserved = True
            detail = (
                f"EPUB 已更新并重建章节索引（共 {len(meta.spine_hrefs)} 章），"
                f"已保留原阅读进度（{prev_progress/10:.1f}% -> {new_progress/10:.1f}%）"
            )
        else:
            # Cross-format migration: check if M4 has reading progress for sibling TXT
            sibling_txt_path = book_path.rsplit(".", 1)[0] + ".txt"
            sibling_idx_path = f"/.mofei/{mofei_index_filename_for_txt(sibling_txt_path)}"
            txt_hdr = self.download_bytes(sibling_idx_path, max_bytes=READ_MARK_SIZE)
            if txt_hdr and len(txt_hdr) >= READ_MARK_SIZE:
                if on_stage:
                    on_stage("restoring_index", uploaded, uploaded)
                txt_mark = ReadMark.from_bytes(txt_hdr)
                prev_progress = txt_mark.progress
                new_chapter_i, new_progress, meta = build_chapter_i_from_txt_mark(lp, txt_mark)
                self.ensure_dir(cache_dir)
                self.upload_bytes(cache_dir, "chapter.i", new_chapter_i)
                if meta.cover_xhtml or meta.cover_image:
                    pkg_meta = f"{meta.cover_xhtml}\n{meta.cover_image}\n".encode("utf-8")
                    self.upload_bytes(cache_dir, "package.meta", pkg_meta)
                self._upsert_history_record(
                    book_path,
                    new_progress,
                    last_open_time=txt_mark.last_open_time,
                    total_read_time=txt_mark.total_read_time,
                )
                preserved = True
                old_header = txt_hdr
                detail = (
                    f"EPUB 已上传并从 TXT 迁移阅读进度（共 {len(meta.spine_hrefs)} 章，"
                    f"{prev_progress/10:.1f}% -> {new_progress/10:.1f}%）"
                )
            else:
                detail = "EPUB 已上传（设备尚无历史阅读记录，首次打开将自动建索引）"

        return BookSyncResult(
            book_path=book_path,
            format="epub",
            uploaded_bytes=uploaded,
            progress_preserved=preserved,
            previous_progress_permille=prev_progress,
            new_progress_permille=new_progress,
            backup_header=old_header[:READ_MARK_SIZE] if old_header else None,
            detail=detail,
        )
