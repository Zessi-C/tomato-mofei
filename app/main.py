"""FastAPI entrypoint for tomato-mofei companion service."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.config import load_env_settings
from app.db import Database
from app.mofei_client import MofeiClient, discover_mofei_host
from app.sync_engine import SyncEngine
from app.tomato_client import TomatoClient

STATIC_DIR = Path(__file__).parent / "static"


class SettingsPatch(BaseModel):
    tomato_base_url: str | None = None
    tomato_password: str | None = None
    mofei_host: str | None = None
    mofei_auto_discover: bool | None = None
    mofei_target_dir: str | None = None
    default_book_format: str | None = None
    update_cron: str | None = None
    mofei_poll_seconds: int | None = Field(default=None, ge=2, le=60)
    auto_sync_on_connect: bool | None = None
    auto_update_enabled: bool | None = None


class SubscriptionCreate(BaseModel):
    book_id: str
    book_name: str
    author: str = ""
    format: str | None = None
    remote_filename: str | None = None
    target_dir: str = ""
    enabled: bool = True
    auto_sync: bool = True
    is_finished: bool | None = None


class SubscriptionPatch(BaseModel):
    book_name: str | None = None
    author: str | None = None
    format: str | None = None
    remote_filename: str | None = None
    target_dir: str | None = None
    enabled: bool | None = None
    auto_sync: bool | None = None
    is_finished: bool | None = None


class TriggerActionReq(BaseModel):
    book_ids: list[str] | None = None
    force: bool = False


class TomatoDownloadConfigPatch(BaseModel):
    enable_segment_comments: bool | None = None
    download_comment_images: bool | None = None
    download_comment_avatars: bool | None = None
    segment_comments_top_n: int | None = Field(default=None, ge=1, le=50)
    first_line_indent_em: float | None = Field(default=None, ge=0.0, le=6.0)
    max_workers: int | None = Field(default=None, ge=1, le=16)


class AppContainer:
    def __init__(self) -> None:
        self.env = load_env_settings()
        self.db = Database(self.env.state_db_path, self.env)
        self.engine = SyncEngine(self.db, self.env)
        self.scheduler = BackgroundScheduler()

    def reschedule_update_job(self) -> None:
        if self.scheduler.get_job("daily_tomato_update"):
            self.scheduler.remove_job("daily_tomato_update")
        s = self.db.get_settings()
        if not s.auto_update_enabled:
            return
        try:
            trigger = CronTrigger.from_crontab(s.update_cron)
        except Exception as exc:
            self.db.add_log(
                "system",
                f"无效的 Cron 表达式 '{s.update_cron}'，已回退到 0 3 * * *（原因：{exc}）",
                level="warn",
            )
            trigger = CronTrigger.from_crontab("0 3 * * *")
        self.scheduler.add_job(
            self.engine.enqueue_tomato_update,
            trigger=trigger,
            id="daily_tomato_update",
            kwargs={"trigger": "schedule"},
            replace_existing=True,
        )

    def next_update_run(self) -> str:
        job = self.scheduler.get_job("daily_tomato_update")
        if job and job.next_run_time:
            return job.next_run_time.isoformat(timespec="seconds")
        return ""


container = AppContainer()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    container.db.reset_inflight_statuses()
    try:
        container.engine.refresh_local_artifacts()
    except Exception:
        pass
    container.scheduler.start()
    container.reschedule_update_job()
    container.engine.start_watcher()
    container.db.add_log("system", "tomato-mofei 服务已启动")
    try:
        yield
    finally:
        container.engine.stop_watcher()
        container.scheduler.shutdown(wait=False)


app = FastAPI(title="Tomato-MoFei Sync", version="0.1.0", lifespan=lifespan)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/overview")
def get_overview() -> dict[str, Any]:
    s = container.db.get_settings()
    tomato = TomatoClient(
        s.tomato_base_url,
        password=s.tomato_password,
        data_dir=container.env.tomato_data_dir,
        timeout=3.0,
    )
    try:
        tomato_health = tomato.health_check()
        if tomato_health.get("online"):
            try:
                active = tomato.find_active_job()
                if active:
                    prog = active.get("progress") or {}
                    tomato_health["active_job"] = {
                        "id": active.get("id"),
                        "book_id": active.get("book_id", ""),
                        "title": active.get("title") or active.get("book_id", ""),
                        "state": active.get("state", ""),
                        "saved_chapters": prog.get("saved_chapters", 0),
                        "chapter_total": prog.get("chapter_total", 0),
                        "comment_total": prog.get("comment_total", 0),
                        "save_phase": prog.get("save_phase", ""),
                    }
            except Exception:
                pass
    finally:
        tomato.close()

    subs = container.db.list_subscriptions()
    return {
        "mofei": container.engine.state.to_dict(),
        "tomato": tomato_health,
        "settings": s.model_dump(),
        "next_update_run": container.next_update_run(),
        "counts": {
            "total": len(subs),
            "enabled": sum(1 for x in subs if x["enabled"]),
            "synced": sum(1 for x in subs if x["last_sync_status"] == "synced"),
            "finished": sum(1 for x in subs if x.get("is_finished") == 1),
            "serializing": sum(1 for x in subs if x.get("is_finished") == 0),
        },
    }


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    return container.db.get_settings().model_dump()


@app.post("/api/settings")
def update_settings(patch: SettingsPatch) -> dict[str, Any]:
    data = patch.model_dump(exclude_none=True)
    if "default_book_format" in data and data["default_book_format"].lower() not in ("epub", "txt"):
        raise HTTPException(status_code=400, detail="default_book_format must be epub or txt")
    if "update_cron" in data:
        try:
            CronTrigger.from_crontab(data["update_cron"])
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无效的 Cron 表达式: {exc}") from exc
    saved = container.db.save_settings(data)
    container.reschedule_update_job()
    container.db.add_log("system", "系统配置已更新")
    return saved.model_dump()


# ---------- Subscriptions ----------


@app.get("/api/subscriptions")
def list_subscriptions() -> dict[str, Any]:
    items = container.db.list_subscriptions()
    if any(it.get("local_file_path") and (not it.get("latest_chapter") or not it.get("local_mtime")) for it in items):
        container.engine.refresh_local_artifacts()
        items = container.db.list_subscriptions()
    return {"items": items}


@app.post("/api/subscriptions")
def create_subscription(req: SubscriptionCreate) -> dict[str, Any]:
    s = container.db.get_settings()
    fmt = (req.format or s.default_book_format or "epub").lower()
    try:
        sub = container.db.upsert_subscription(
            book_id=req.book_id.strip(),
            book_name=req.book_name.strip(),
            author=req.author.strip(),
            fmt=fmt,
            remote_filename=req.remote_filename,
            target_dir=req.target_dir,
            enabled=req.enabled,
            auto_sync=req.auto_sync,
            is_finished=req.is_finished,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    container.engine.refresh_local_artifacts()
    latest = container.db.get_subscription(sub["book_id"]) or sub
    if latest.get("is_finished") is None:
        container.engine.refresh_book_meta_async(latest["book_id"])
    container.db.add_log("system", f"添加/更新订阅：《{latest['book_name']}》({latest['format'].upper()})", book_id=latest["book_id"])
    return latest


@app.patch("/api/subscriptions/{book_id}")
def patch_subscription(book_id: str, req: SubscriptionPatch) -> dict[str, Any]:
    existing = container.db.get_subscription(book_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Subscription not found")
    patch = req.model_dump(exclude_none=True)
    if "format" in patch:
        fmt = patch["format"].lower().strip()
        if fmt not in ("epub", "txt"):
            raise HTTPException(status_code=400, detail="format must be epub or txt")
        patch["format"] = fmt
        if "remote_filename" not in patch:
            stem = Path(existing["remote_filename"]).stem
            patch["remote_filename"] = f"{stem}.{fmt}"
    if "enabled" in patch:
        patch["enabled"] = 1 if patch["enabled"] else 0
    if "auto_sync" in patch:
        patch["auto_sync"] = 1 if patch["auto_sync"] else 0
    if "is_finished" in patch:
        patch["is_finished"] = 1 if patch["is_finished"] else 0
    updated = container.db.update_subscription_fields(book_id, **patch)
    assert updated is not None
    return updated


@app.delete("/api/subscriptions/{book_id}")
def delete_subscription(book_id: str) -> dict[str, Any]:
    ok = container.db.delete_subscription(book_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Subscription not found")
    container.db.add_log("system", f"取消订阅：{book_id}", book_id=book_id)
    return {"ok": True}


@app.post("/api/subscriptions/import-from-tomato")
def import_from_tomato() -> dict[str, Any]:
    s = container.db.get_settings()
    tomato = TomatoClient(
        s.tomato_base_url, password=s.tomato_password, data_dir=container.env.tomato_data_dir
    )
    imported = 0
    imported_ids: list[str] = []
    try:
        rows = tomato.scan_updates(timeout_seconds=60.0)
    except Exception as exc:
        tomato.close()
        raise HTTPException(status_code=502, detail=f"连接 Tomato WebUI 失败: {exc}") from exc

    try:
        for row in rows:
            if not row.book_id:
                continue
            if container.db.get_subscription(row.book_id):
                continue
            container.db.upsert_subscription(
                book_id=row.book_id,
                book_name=row.book_name or row.book_id,
                fmt=s.default_book_format,
            )
            container.db.update_subscription_fields(
                row.book_id,
                local_chapters=row.local_total,
                remote_chapters=row.remote_total,
            )
            imported += 1
            imported_ids.append(row.book_id)

        container.engine.refresh_local_artifacts(tomato=tomato)
        for bid in imported_ids:
            sub = container.db.get_subscription(bid)
            if sub and sub.get("is_finished") is None:
                preview = tomato.preview_book(bid, timeout_seconds=10.0)
                if preview:
                    patch: dict[str, Any] = {}
                    if preview.get("finished") is not None:
                        patch["is_finished"] = bool(preview["finished"])
                    if preview.get("author") and not sub.get("author"):
                        patch["author"] = str(preview["author"])
                    if patch:
                        container.db.update_subscription_fields(bid, **patch)
    finally:
        tomato.close()

    container.db.add_log("system", f"从 Tomato 本地库导入 {imported} 本订阅书籍")
    return {"ok": True, "imported": imported, "total_scanned": len(rows)}


# ---------- Tomato Search Proxy ----------


@app.get("/api/tomato/search")
def search_tomato(q: str = Query(..., min_length=1)) -> dict[str, Any]:
    s = container.db.get_settings()
    tomato = TomatoClient(
        s.tomato_base_url, password=s.tomato_password, data_dir=container.env.tomato_data_dir
    )
    try:
        items = tomato.search_books(q)
        return {"items": items}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"搜索失败: {exc}") from exc
    finally:
        tomato.close()


_TOMATO_CFG_KEYS = (
    "enable_segment_comments",
    "download_comment_images",
    "download_comment_avatars",
    "segment_comments_top_n",
    "first_line_indent_em",
    "max_workers",
)


@app.get("/api/tomato/config")
def get_tomato_download_config() -> dict[str, Any]:
    s = container.db.get_settings()
    tomato = TomatoClient(
        s.tomato_base_url, password=s.tomato_password, data_dir=container.env.tomato_data_dir
    )
    try:
        full = tomato.get_full_config()
        return {k: full.get(k) for k in _TOMATO_CFG_KEYS}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 Tomato 配置失败: {exc}") from exc
    finally:
        tomato.close()


@app.post("/api/tomato/config")
def update_tomato_download_config(req: TomatoDownloadConfigPatch) -> dict[str, Any]:
    patch = req.model_dump(exclude_none=True)
    s = container.db.get_settings()
    tomato = TomatoClient(
        s.tomato_base_url, password=s.tomato_password, data_dir=container.env.tomato_data_dir
    )
    try:
        updated = tomato.patch_full_config(patch)
        container.db.add_log("system", "已更新 Tomato 下载选项")
        return {k: updated.get(k) for k in _TOMATO_CFG_KEYS}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"保存 Tomato 配置失败: {exc}") from exc
    finally:
        tomato.close()


# ---------- Actions ----------


@app.post("/api/actions/update-now")
def action_update_now(req: TriggerActionReq | None = None) -> dict[str, Any]:
    payload = req or TriggerActionReq()
    return container.engine.enqueue_tomato_update(
        book_ids=payload.book_ids,
        force_download=payload.force,
        trigger="manual",
    )


@app.post("/api/actions/sync-now")
def action_sync_now(req: TriggerActionReq | None = None) -> dict[str, Any]:
    payload = req or TriggerActionReq()
    return container.engine.enqueue_mofei_sync(
        book_ids=payload.book_ids,
        force=payload.force,
        trigger="manual",
    )


@app.post("/api/actions/probe-mofei")
def action_probe_mofei() -> dict[str, Any]:
    state = container.engine.poll_mofei_once()
    if not state["online"] and container.db.get_settings().mofei_auto_discover:
        discovered = discover_mofei_host(timeout=2.5)
        if discovered:
            container.db.save_settings({"mofei_host": discovered})
            state = container.engine.poll_mofei_once()
    return state


# ---------- Live M4 Browser ----------


@app.get("/api/mofei/files")
def list_mofei_files(path: str = Query(default="/番茄")) -> dict[str, Any]:
    host = container.engine.state.host or container.db.get_settings().mofei_host
    if not host:
        raise HTTPException(status_code=503, detail="未配置或未发现墨菲 M4 IP")
    client = MofeiClient(host)
    try:
        items = client.list_files(path)
        return {
            "host": host,
            "path": path,
            "items": [
                {"name": i.name, "path": i.path, "isDir": i.is_dir, "size": i.size}
                for i in items
            ],
        }
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 M4 目录失败: {exc}") from exc


@app.get("/api/mofei/history")
def get_mofei_history() -> dict[str, Any]:
    host = container.engine.state.host or container.db.get_settings().mofei_host
    if not host:
        raise HTTPException(status_code=503, detail="未配置或未发现墨菲 M4 IP")
    client = MofeiClient(host)
    try:
        return client.read_history()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 M4 阅读记录失败: {exc}") from exc


@app.get("/api/logs")
def list_logs(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"items": container.db.list_logs(limit=limit)}
