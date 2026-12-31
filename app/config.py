from __future__ import annotations

import ipaddress
import os
import re
import secrets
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


def _env_list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in _env(name, default).split(",") if x.strip()]


def _new_setup_code() -> str:
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # 去掉了容易看错的 0/O、1/I
    return "".join(secrets.choice(alphabet) for _ in range(8))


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


_FIELD_NAMES = {"protocol": "接口格式", "base_url": "服务地址", "model": "模型名", "api_key": "密钥"}


def _is_web_address(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0 and not re.search(r"\s", url)
    except ValueError:  # 端口不是数字之类
        return False


def host_only(text: str) -> str:
    """从网址、域名加端口或纯域名里取出域名。填的人多半是从地址栏整个复制过来的。取不出来返回空字符串。"""
    text = text.strip()
    try:
        return (urlsplit(text if "://" in text else f"//{text}").hostname or "").lower()
    except ValueError:
        return ""


def is_passkey_domain(host: str) -> bool:
    """浏览器只允许在正式域名或 localhost 上使用通行密钥，IP 和内网短主机名都不行。"""
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        return "." in host.strip(".") and len(host) <= 253 and not re.search(r"[\s/:@]", host)


def make_model(
    role: str, protocol: str, base_url: str, model: str, api_key: str, names: dict[str, str] | None = None
) -> AIModel:
    """检查并规范一组模型配置，不合格抛 ValueError。names 是报错时对各项的叫法：后台里用中文，.env 里用变量名。"""
    names = names or _FIELD_NAMES
    protocol = protocol.lower() or "openai"
    if protocol not in ("gemini", "openai"):
        raise ValueError(f"{names['protocol']} 只能填 gemini 或 openai")
    if protocol == "gemini":
        base_url = base_url or GEMINI_OFFICIAL_URL
    missing = [names[k] for k, v in (("base_url", base_url), ("model", model)) if not v]
    if protocol == "gemini" and not api_key:
        missing.append(names["api_key"])  # openai 格式允许不填，本机部署的模型通常没有密钥
    if missing:
        raise ValueError(f"缺少 {'、'.join(missing)}")
    if not _is_web_address(base_url):
        raise ValueError(f"{names['base_url']} 不是完整的网址，要以 http:// 或 https:// 开头")
    if not api_key.isascii() or any(c.isspace() for c in api_key):
        raise ValueError(f"{names['api_key']} 里有中文或空格，可能多复制了内容")
    # 服务商文档里常给出完整接口地址，照抄进来也能用
    base_url = base_url.rstrip("/").removesuffix("/v1beta" if protocol == "gemini" else "/chat/completions")
    return AIModel(role, protocol, model, base_url.rstrip("/"), api_key)


def _load_model_slot(role: str, prefix: str) -> tuple[AIModel | None, str]:
    """读取一组模型配置，返回 (模型, 配置问题)。整组留空表示不用这个模型，不算问题。"""
    names = {field_name: f"{prefix}_{field_name.upper()}" for field_name in _FIELD_NAMES}
    values = {field_name: _env(variable) for field_name, variable in names.items()}
    if not any(values.values()):
        return None, ""
    try:
        return make_model(role, **values, names=names), ""
    except ValueError as exc:
        return None, f"{role}：{exc}"


def _load_legacy_model(role: str) -> tuple[AIModel | None, str]:
    """旧版 .env 只有 GEMINI_* 与 FALLBACK_*，继续认，升级时不用改配置。返回 (模型, 配置问题)。"""
    if role == "主模型" and (key := _env("GEMINI_API_KEY")):
        return AIModel(
            role, "gemini", _env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            _env("GEMINI_BASE_URL", GEMINI_OFFICIAL_URL).rstrip("/"), key,
        ), ""
    if role == "备用模型" and (key := _env("FALLBACK_API_KEY")):
        if not (name := _env("FALLBACK_MODEL")):  # 照旧用它的话，要等主模型也断了才会发现备用的早就不能用
            return None, "备用模型：没写 FALLBACK_MODEL，原来默认的 qwen-vl-plus 已在 2026-10-10 下线，请换一个能看图的"
        return AIModel(
            role, "openai", name,
            _env("FALLBACK_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/"), key,
        ), ""
    return None, ""


def load_ai_models() -> tuple[list[AIModel], list[str]]:
    """按调用顺序返回可用模型与配置问题。两个都没配是正常用法，返回空列表。"""
    models: list[AIModel] = []
    problems: list[str] = []
    for role, prefix in (("主模型", "AI"), ("备用模型", "AI_FALLBACK")):
        model, problem = _load_model_slot(role, prefix)
        if model is None and not problem:
            model, problem = _load_legacy_model(role)
        if problem:
            problems.append(problem)
        if model:
            models.append(model)
    return models, problems


@dataclass
class Settings:
    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("PORT", "8000")))
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "./data")).resolve())

    # 首次设置口令，每次启动随机生成并打印在日志里，用来证明“我能管这台服务器”。有了能登录的管理员后就不再有任何作用
    setup_code: str = field(default_factory=_new_setup_code)

    # 写在 .env 里的外部助理密钥，启动时导入密钥表；更推荐在管理后台里生成。MUSE_API_TOKEN 是旧变量名
    assistant_api_token: str = field(
        default_factory=lambda: _env("ASSISTANT_API_TOKEN") or _env("MUSE_API_TOKEN")
    )
    assistant_name: str = field(default_factory=lambda: _env("ASSISTANT_NAME", "AI 助理")[:20])

    # 只在账本还没有任何成员时使用，之后在管理后台里邀请
    family_members: list[str] = field(default_factory=lambda: _env_list("FAMILY_MEMBERS"))
    couple_aliases: list[str] = field(default_factory=lambda: _env_list("COUPLE_PAYMENT_ALIASES", "老婆,老公"))

    # 按顺序尝试，前一个失败才用后一个；可以为空
    ai_models: list[AIModel] = field(default_factory=lambda: load_ai_models()[0])
    ai_problems: list[str] = field(default_factory=lambda: load_ai_models()[1])
    ai_saved: bool = False  # 上面两项来自管理后台里保存的配置（ai_settings.py），而不是 .env
    ai_timeout_seconds: float = field(default_factory=lambda: float(_env("AI_TIMEOUT_SECONDS", "45")))

    inbox_retry_interval_seconds: int = field(
        default_factory=lambda: int(_env("INBOX_RETRY_INTERVAL_SECONDS", "600"))
    )

    # 可在管理后台动态调整并保存到 data/preferences.json 的策略与规则参数
    backup_enabled: bool = True
    backup_interval_days: int = 1
    backup_hour: int = 3
    backup_keep_days: int = 30
    large_transfer_yuan: int = 200
    major_expense_yuan: int = 300
    review_expire_hours: int = 72
    review_by: str = "assistant"  # 每晚复核由谁来做：assistant | model | off，见 review.py
    password_login_enabled: bool = field(
        default_factory=lambda: _env("PASSWORD_LOGIN_ENABLED", "true").lower() not in ("0", "false", "no", "off")
    )
    env_rp_id: str = field(default_factory=lambda: host_only(_env("WEBAUTHN_RP_ID")))
    webauthn_origin: str = field(default_factory=lambda: _env("WEBAUTHN_ORIGIN").rstrip("/"))
    saved_rp_id: str = ""
    prefs_stamp: tuple[int, int, int] | None = None

    @property
    def effective_rp_id(self) -> str:
        return self.env_rp_id or self.saved_rp_id

    @property
    def large_transfer_cents(self) -> int:
        return self.large_transfer_yuan * 100

    @property
    def major_expense_cents(self) -> int:
        return self.major_expense_yuan * 100

    @property
    def usable_assistant_token(self) -> str:
        """.env 里的助理密钥；公开过的示例值等于没填。"""
        return "" if self.assistant_api_token in PUBLIC_EXAMPLE_TOKENS else self.assistant_api_token

    def config_warnings(self) -> list[str]:
        warnings = [f"AI 模型配置有误，已忽略。{p}" for p in self.ai_problems]
        if self.ai_saved and any(load_ai_models()):
            warnings.append("AI 模型以管理后台里保存的为准，.env 里的 AI_* 没有生效")
        if self.assistant_api_token and not self.usable_assistant_token:
            warnings.append("ASSISTANT_API_TOKEN 仍是公开的示例值，已忽略，请改在管理后台里生成密钥")
        if _env("FAMILY_PAIR_CODE"):
            warnings.append("FAMILY_PAIR_CODE 已作废，可以从 .env 里删掉：现在每人用自己的账号登录")
        return warnings + self._passkey_warnings()

    def _passkey_warnings(self) -> list[str]:
        """填错了通行密钥就整个用不了，网页上又看不出是哪里填错，所以启动时说清楚。"""
        warnings, rp_id, origin = [], self.env_rp_id, self.webauthn_origin
        if rp_id and not is_passkey_domain(rp_id):
            warnings.append("WEBAUTHN_RP_ID 要填域名（如 jz.example.com），IP 和内网短主机名用不了通行密钥")
        if origin:
            host = host_only(origin)
            secure = host == "localhost" or origin.lower().startswith("https://")
            if not _is_web_address(origin) or not secure or not is_passkey_domain(host) or urlsplit(origin).path:
                warnings.append("WEBAUTHN_ORIGIN 要填 https:// 开头的完整地址，后面不带路径（如 https://jz.example.com:8443）")
            elif self.effective_rp_id and host != self.effective_rp_id and not (rp_id and host.endswith(f".{rp_id}")):
                warnings.append(f"WEBAUTHN_ORIGIN 不在通行密钥绑定的域名 {self.effective_rp_id} 下，通行密钥用不了")
        if rp_id and self.saved_rp_id and rp_id != self.saved_rp_id:
            warnings.append(f"WEBAUTHN_RP_ID 和之前绑定时的域名 {self.saved_rp_id} 不一样，那时绑的通行密钥都用不了，要重新绑定")
        return warnings

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jizhang.db"

    @property
    def ai_config_path(self) -> Path:
        return self.data_dir / "ai.json"

    @property
    def prefs_path(self) -> Path:
        return self.data_dir / "preferences.json"

    @property
    def review_state_path(self) -> Path:
        return self.data_dir / "review.json"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
