from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()

# 曾写在公开仓库 .env.example 里的示例密钥，等同于没有密码，必须拒绝
PUBLIC_EXAMPLE_TOKENS = {"jz_muse_secret_change_me"}

GEMINI_OFFICIAL_URL = "https://generativelanguage.googleapis.com"


def _env(name: str, default: str = "") -> str:
    # docker compose 的 env_file 会把“留空”传成空字符串，与没写同等对待
    return os.getenv(name, "").strip() or default


@dataclass(frozen=True)
class AIModel:
    """一个可用的识别模型。换服务商只需要换这四项配置，代码里不出现任何厂商特判。"""

    role: str  # 主模型 | 备用模型
    protocol: str  # gemini | openai（任何兼容 OpenAI chat/completions 的服务）
    model: str
    base_url: str
    api_key: str = field(default="", repr=False)

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""


def _load_model_slot(role: str, prefix: str) -> tuple[AIModel | None, str]:
    """读取一组模型配置，返回 (模型, 配置问题)。整组留空表示不用这个模型，不算问题。"""
    protocol = _env(f"{prefix}_PROTOCOL").lower()
    api_key, base_url, model = (_env(f"{prefix}_{k}") for k in ("API_KEY", "BASE_URL", "MODEL"))
    if not (protocol or api_key or base_url or model):
        return None, ""

    protocol = protocol or "openai"
    if protocol not in ("gemini", "openai"):
        return None, f"{role}：{prefix}_PROTOCOL 只能填 gemini 或 openai"
    if protocol == "gemini":
        base_url = base_url or GEMINI_OFFICIAL_URL
    missing = [f"{prefix}_{k}" for k, v in (("BASE_URL", base_url), ("MODEL", model)) if not v]
    if protocol == "gemini" and not api_key:
        missing.append(f"{prefix}_API_KEY")  # openai 格式允许不填，本机部署的模型通常没有密钥
    if missing:
        return None, f"{role}：缺少 {'、'.join(missing)}"
    if not base_url.startswith(("http://", "https://")):
        return None, f"{role}：{prefix}_BASE_URL 要以 http:// 或 https:// 开头"
    # 服务商文档里常给出完整接口地址，照抄进来也能用
    base_url = base_url.rstrip("/").removesuffix("/chat/completions").rstrip("/")
    return AIModel(role, protocol, model, base_url, api_key), ""


def _load_legacy_model(role: str) -> AIModel | None:
    """旧版 .env 只有 GEMINI_* 与 FALLBACK_*，继续认，升级时不用改配置。"""
    if role == "主模型" and (key := _env("GEMINI_API_KEY")):
        return AIModel(
            role, "gemini", _env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            _env("GEMINI_BASE_URL", GEMINI_OFFICIAL_URL).rstrip("/"), key,
        )
    if role == "备用模型" and (key := _env("FALLBACK_API_KEY")):
        return AIModel(
            role, "openai", _env("FALLBACK_MODEL", "qwen-vl-plus"),
            _env("FALLBACK_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/"), key,
        )
    return None


def load_ai_models() -> tuple[list[AIModel], list[str]]:
    """按调用顺序返回可用模型与配置问题。两个都没配是正常用法，返回空列表。"""
    models: list[AIModel] = []
    problems: list[str] = []
    for role, prefix in (("主模型", "AI"), ("备用模型", "AI_FALLBACK")):
        model, problem = _load_model_slot(role, prefix)
        if problem:
            problems.append(problem)
        elif model is None:
            model = _load_legacy_model(role)
        if model:
            models.append(model)
    return models, problems


@dataclass
class Settings:
    host: str = field(default_factory=lambda: os.getenv("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")).resolve())

    pair_code: str = field(default_factory=lambda: os.getenv("FAMILY_PAIR_CODE", "8888"))

    # 外部 AI 助理（语音终端 / 聊天机器人等，可随时换成另一个）；MUSE_API_TOKEN 是旧变量名
    assistant_api_token: str = field(
        default_factory=lambda: _env("ASSISTANT_API_TOKEN") or _env("MUSE_API_TOKEN")
    )
    assistant_name: str = field(default_factory=lambda: _env("ASSISTANT_NAME", "AI 助理")[:20])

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

    # 按顺序尝试，前一个失败才用后一个；可以为空
    ai_models: list[AIModel] = field(default_factory=lambda: load_ai_models()[0])
    ai_problems: list[str] = field(default_factory=lambda: load_ai_models()[1])
    ai_timeout_seconds: float = field(default_factory=lambda: float(_env("AI_TIMEOUT_SECONDS", "45")))

    inbox_retry_interval_seconds: int = field(
        default_factory=lambda: int(_env("INBOX_RETRY_INTERVAL_SECONDS", "600"))
    )

    @property
    def assistant_enabled(self) -> bool:
        return bool(self.assistant_api_token) and self.assistant_api_token not in PUBLIC_EXAMPLE_TOKENS

    @property
    def recognizer(self) -> str:
        """
        截图和一句话由谁识别：
        model（服务端模型，失败时助理可接管）/ assistant（没配模型，全部交给助理）/ none（都没有，入口收起）
        """
        if self.ai_models:
            return "model"
        return "assistant" if self.assistant_enabled else "none"

    def config_warnings(self) -> list[str]:
        warnings = [f"AI 模型配置有误，已忽略。{p}" for p in self.ai_problems]
        if self.pair_code == "8888" or len(self.pair_code) < 6:
            warnings.append("FAMILY_PAIR_CODE 过于简单，部署在公网时请改为 6 位以上且不是默认值的口令")
        if self.assistant_api_token and not self.assistant_enabled:
            warnings.append("ASSISTANT_API_TOKEN 仍是公开的示例值，已停用外部助理接口，请换成随机长字符串")
        return warnings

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
