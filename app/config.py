from __future__ import annotations

from pathlib import Path
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    tomato_base_url: str = "http://tomato-downloader:18423"
    tomato_password: str = ""
    tomato_data_dir: str = "/data"
    state_db_path: str = "./state/tomato_mofei.db"

    mofei_host: str = ""
    mofei_auto_discover: bool = True
    mofei_target_dir: str = "/番茄"
    default_book_format: str = "epub"

    update_cron: str = "0 3 * * *"
    mofei_poll_seconds: int = 4
    auto_sync_on_connect: bool = True
    auto_update_enabled: bool = True


class RuntimeSettings(BaseModel):
    tomato_base_url: str = "http://tomato-downloader:18423"
    tomato_password: str = ""
    mofei_host: str = ""
    mofei_auto_discover: bool = True
    mofei_target_dir: str = "/番茄"
    default_book_format: str = "epub"
    update_cron: str = "0 3 * * *"
    mofei_poll_seconds: int = Field(default=4, ge=2, le=60)
    auto_sync_on_connect: bool = True
    auto_update_enabled: bool = True

    def normalized_target_dir(self) -> str:
        raw = (self.mofei_target_dir or "/番茄").strip().replace("\\", "/")
        if not raw.startswith("/"):
            raw = "/" + raw
        if len(raw) > 1:
            raw = raw.rstrip("/")
        return raw


def load_env_settings() -> EnvSettings:
    return EnvSettings()


def ensure_parent_dir(path_str: str) -> Path:
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p
