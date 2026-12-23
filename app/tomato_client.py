"""HTTP client & local library helper for official `zhongbai233/tomato-novel-downloader-webui`."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from app.db import sanitize_filename
from app.epub_index import parse_epub_metadata


@dataclass
class TomatoUpdateRow:
    book_id: str
    book_name: str
    folder: str
    local_total: int
    local_failed: int
    remote_total: int
    new_count: int
    has_update: bool
    is_ignored: bool


@dataclass
class LocalBookArtifact:
    path: Path
    size: int
    sha256: str
    mtime_iso: str = ""
    latest_chapter: str = ""
    author: str = ""
    chapter_count: int = 0


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class TomatoClient:
    def __init__(
        self,
        base_url: str,
        *,
        password: str = "",
        data_dir: str = "/data",
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.password = password or ""
        self.data_dir = Path(data_dir)
        self.timeout = timeout
        self._client = httpx.Client(base_url=self.base_url, timeout=self.timeout, follow_redirects=True)
        self._logged_in = False

    def close(self) -> None:
        self._client.close()

    def _ensure_login(self, force: bool = False) -> None:
        if self._logged_in and not force:
            return
        if not self.password:
            self._logged_in = True
            return
        resp = self._client.post("/api/login", json={"password": self.password})
        resp.raise_for_status()
        self._logged_in = True

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._ensure_login()
        resp = self._client.request(method, url, **kwargs)
        if resp.status_code == 401 and self.password:
            self._ensure_login(force=True)
            resp = self._client.request(method, url, **kwargs)
        return resp

    def health_check(self) -> dict[str, Any]:
        try:
            resp = self._request("GET", "/api/status")
            if resp.status_code == 200:
                return {"online": True, "status": resp.json()}
            return {"online": False, "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            return {"online": False, "error": str(exc)}

    def search_books(self, query: str) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []
        resp = self._request("GET", "/api/search", params={"q": q})
        resp.raise_for_status()
        data = resp.json()
        return data.get("items") or []

    def get_config(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/config")
        resp.raise_for_status()
        return resp.json()

    def get_full_config(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/config/full")
        resp.raise_for_status()
        return resp.json()

    def patch_full_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        full = self.get_full_config()
        full.update(patch)
        if full.get("enable_segment_comments") and str(full.get("novel_format", "")).lower() != "epub":
            full["novel_format"] = "epub"
        resp = self._request("POST", "/api/config/full", json=full)
        resp.raise_for_status()
        return self.get_full_config()

    def set_output_format(self, fmt: str) -> None:
        fmt = fmt.lower().strip()
        if fmt not in ("epub", "txt"):
            raise ValueError("Unsupported format")
        resp = self._request(
            "POST",
            "/api/config",
            json={
                "novel_format": fmt,
                "bulk_files": False,
                "ask_format_after_download": False,
            },
        )
        resp.raise_for_status()

    def scan_updates(self, timeout_seconds: float = 180.0) -> list[TomatoUpdateRow]:
        """Trigger `/api/updates?start=true` and poll until scan completes."""
        resp = self._request("GET", "/api/updates", params={"start": "true"})
        resp.raise_for_status()
        snap = resp.json()
        deadline = time.monotonic() + timeout_seconds

        while snap.get("running") and time.monotonic() < deadline:
            time.sleep(1.5)
            resp = self._request("GET", "/api/updates", params={"start": "false"})
            resp.raise_for_status()
            snap = resp.json()

        if snap.get("error"):
            raise RuntimeError(f"Tomato update scan failed: {snap['error']}")

        rows: list[TomatoUpdateRow] = []
        for group_key in ("updates", "no_updates"):
            for item in snap.get(group_key) or []:
                rows.append(
                    TomatoUpdateRow(
                        book_id=str(item.get("book_id", "")),
                        book_name=str(item.get("book_name", "")),
                        folder=str(item.get("folder", "")),
                        local_total=int(item.get("local_total", 0)),
                        local_failed=int(item.get("local_failed", 0)),
                        remote_total=int(item.get("remote_total", 0)),
                        new_count=int(item.get("new_count", 0)),
                        has_update=bool(item.get("has_update", False)),
                        is_ignored=bool(item.get("is_ignored", False)),
                    )
                )
        return rows

    def list_jobs(self, job_id: int | None = None, show_all: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if job_id is not None:
            params["id"] = job_id
        if show_all:
            params["all"] = "true"
        resp = self._request("GET", "/api/jobs", params=params)
        resp.raise_for_status()
        return resp.json().get("items") or []

    def find_active_job(self, book_id: str | None = None) -> dict[str, Any] | None:
        jobs = self.list_jobs(show_all=False)
        for j in jobs:
            if str(j.get("state", "")).lower() in ("queued", "running"):
                if book_id is None or str(j.get("book_id", "")) == str(book_id):
                    return j
        return None

    def wait_until_idle(self, timeout_seconds: float = 3600.0) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self.find_active_job() is None:
                return
            time.sleep(2.5)
        raise TimeoutError("Timed out waiting for active Tomato download job to finish")

    def download_or_update_book(
        self,
        book_id: str,
        *,
        preferred_format: str = "epub",
        preferred_book_name: str = "",
        timeout_seconds: float = 3600.0,
    ) -> dict[str, Any]:
        """Run or attach to a download/update job on official Tomato WebUI, handling interactive choices automatically."""
        existing = self.find_active_job(book_id=str(book_id))
        if existing is not None:
            job_id = int(existing["id"])
        else:
            self.wait_until_idle(timeout_seconds=timeout_seconds)
            self.set_output_format(preferred_format)

            resp = self._request("POST", "/api/jobs", json={"book_id": str(book_id)})
            if resp.status_code == 429:
                self.wait_until_idle(timeout_seconds=timeout_seconds)
                resp = self._request("POST", "/api/jobs", json={"book_id": str(book_id)})
            resp.raise_for_status()
            created = resp.json()
            job_id = int(created["id"])

        deadline = time.monotonic() + timeout_seconds
        submitted_book_name = False
        submitted_format = False

        while time.monotonic() < deadline:
            items = self.list_jobs(job_id=job_id, show_all=True)
            if not items:
                raise RuntimeError(f"Tomato job {job_id} disappeared")
            job = items[0]
            state = str(job.get("state", "")).lower()

            # Auto-handle interactive book name choice if prompted
            name_opts = job.get("book_name_options")
            if name_opts and not submitted_book_name:
                choice = _pick_option(name_opts, preferred_book_name)
                self._request("POST", f"/api/jobs/{job_id}/book_name", json={"value": choice})
                submitted_book_name = True

            # Auto-handle interactive output format choice if prompted
            fmt_opts = job.get("format_options")
            if fmt_opts and not submitted_format:
                choice = _pick_option(fmt_opts, preferred_format)
                self._request("POST", f"/api/jobs/{job_id}/format", json={"value": choice})
                submitted_format = True

            if state == "done":
                return job
            if state in ("failed", "canceled"):
                raise RuntimeError(
                    f"Tomato job {job_id} ended with state={state}: {job.get('message') or 'unknown error'}"
                )
            time.sleep(2.0)

        raise TimeoutError(f"Tomato job {job_id} timed out after {timeout_seconds}s")

    # ---------- Local output file discovery on shared /data volume ----------

    def resolve_save_dir(self) -> Path:
        """Read `save_path` from `/data/config.yml` (fallback to `/data/downloads` or `/data`)."""
        cfg_file = self.data_dir / "config.yml"
        if cfg_file.is_file():
            try:
                parsed = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
                raw_save = str(parsed.get("save_path", "")).strip()
                if raw_save:
                    p = Path(raw_save)
                    if not p.is_absolute():
                        p = (self.data_dir / p).resolve()
                    if p.exists():
                        return p
            except Exception:
                pass
        for candidate in (Path("/books"), self.data_dir / "downloads", self.data_dir / "novels", self.data_dir):
            if candidate.exists():
                return candidate
        return self.data_dir

    def find_local_book_file(
        self, book_id: str, book_name: str, fmt: str
    ) -> LocalBookArtifact | None:
        """Locate the generated `.epub` or `.txt` file in the shared Tomato save directory."""
        save_dir = self.resolve_save_dir()
        if not save_dir.exists():
            return None

        ext = f".{fmt.lower().lstrip('.')}"
        safe_name = sanitize_filename(book_name) if book_name else ""
        candidates: list[Path] = []

        # 1. Exact filename in save_dir root (most common Tomato output layout)
        if safe_name:
            for name in {f"{book_name}{ext}", f"{safe_name}{ext}"}:
                p = save_dir / name
                if p.is_file():
                    candidates.append(p)

        # 2. Inside `<book_id>` or `<book_id>_<book_name>` or `<book_name>` folder
        for folder_pat in (book_id, f"{book_id}_*", safe_name):
            if not folder_pat:
                continue
            for folder in save_dir.glob(folder_pat):
                if folder.is_dir():
                    for f in folder.glob(f"*{ext}"):
                        if f.is_file():
                            candidates.append(f)

        # 3. Fuzzy match anywhere up to depth 2 under save_dir
        if not candidates and safe_name:
            for f in save_dir.rglob(f"*{ext}"):
                if f.is_file() and (safe_name in f.stem or book_id in str(f)):
                    candidates.append(f)

        if not candidates:
            return None

        # Pick most recently modified match
        best = max(set(candidates), key=lambda p: p.stat().st_mtime)
        st = best.stat()
        mtime_iso = (
            datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds")
        )
        status_author, status_chapters = _read_fast_status_meta(save_dir, book_id)
        latest_chapter = _extract_latest_chapter(best)
        return LocalBookArtifact(
            path=best,
            size=st.st_size,
            sha256=compute_sha256(best),
            mtime_iso=mtime_iso,
            latest_chapter=latest_chapter,
            author=status_author,
            chapter_count=status_chapters,
        )


def _read_fast_status_meta(save_dir: Path, book_id: str) -> tuple[str, int]:
    """Read author & chapter_count from the first 4KB of status.json without parsing 30MB+ payloads."""
    if not book_id:
        return "", 0
    candidates = [save_dir / book_id / "status.json"]
    if not candidates[0].is_file():
        candidates = list(save_dir.glob(f"{book_id}_*/status.json"))
    for p in candidates:
        if not p.is_file():
            continue
        try:
            with p.open("rb") as f:
                head = f.read(4096).decode("utf-8", errors="ignore")
            author_m = re.search(r'"author"\s*:\s*"([^"]*)"', head)
            chap_m = re.search(r'"chapter_count"\s*:\s*(\d+)', head)
            return (
                author_m.group(1) if author_m else "",
                int(chap_m.group(1)) if chap_m else 0,
            )
        except Exception:
            pass
    return "", 0


def _extract_latest_chapter(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".epub":
        try:
            meta = parse_epub_metadata(path)
            for title, _ in reversed(meta.toc_entries):
                cleaned = title.strip()
                if cleaned:
                    return cleaned
        except Exception:
            return ""
    elif ext == ".txt":
        try:
            size = path.stat().st_size
            read_len = min(size, 65536)
            with path.open("rb") as f:
                if size > read_len:
                    f.seek(size - read_len)
                tail = f.read(read_len).decode("utf-8", errors="ignore")
            matches = re.findall(r"(?m)^\s*(第[\d零一二三四五六七八九十百千万两]+[章节卷回][^\r\n]{0,60})", tail)
            if matches:
                return matches[-1].strip()
        except Exception:
            return ""
    return ""


def _pick_option(options: list[Any], preferred: str) -> str | None:
    pref = (preferred or "").strip().lower()
    values: list[str] = []
    for opt in options:
        if isinstance(opt, dict):
            val = str(opt.get("value") or opt.get("label") or "").strip()
        else:
            val = str(opt).strip()
        if val:
            values.append(val)
    if not values:
        return None
    if pref:
        for v in values:
            if pref in v.lower():
                return v
    return values[0]
