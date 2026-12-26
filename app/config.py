from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


@dataclass
class Settings:
    host: str = field(default_factory=lambda: os.getenv("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")).resolve())

    pair_code: str = field(default_factory=lambda: os.getenv("FAMILY_PAIR_CODE", "8888"))
    muse_api_token: str = field(default_factory=lambda: os.getenv("MUSE_API_TOKEN", "jz_muse_secret_change_me"))

    family_members: list[str] = field(
        default_factory=lambda: [
            x.strip() for x in os.getenv("FAMILY_MEMBERS", "成员A,成员B").split(",") if x.strip()
        ]
    )
    couple_aliases: list[str] = field(
        default_factory=lambda: [
            x.strip() for x in os.getenv("COUPLE_PAYMENT_ALIASES", "成员A,成员B,老婆,老公").split(",") if x.strip()
        ]
    )

    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_base_url: str = field(
        default_factory=lambda: os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
    )
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip())
    ai_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("AI_TIMEOUT_SECONDS", "20")))

    fallback_api_key: str = field(default_factory=lambda: os.getenv("FALLBACK_API_KEY", "").strip())
    fallback_base_url: str = field(
        default_factory=lambda: os.getenv(
            "FALLBACK_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).rstrip("/")
    )
    fallback_model: str = field(default_factory=lambda: os.getenv("FALLBACK_MODEL", "qwen-vl-plus").strip())

    inbox_retry_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("INBOX_RETRY_INTERVAL_SECONDS", "600"))
    )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jizhang.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
