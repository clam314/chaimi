"""
在管理后台里保存的 AI 模型配置。

放在 data/ai.json 里，不进账本：备份只包含账本和截图，密钥就不会跟着备份流到别处。
在后台保存过一次之后，完全以这里为准，.env 里的 AI_* 不再生效；删掉这个文件就改回用 .env。
"""
from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urlsplit

from app.config import AIModel, Settings, load_ai_models, make_model

SLOTS = {"main": "主模型", "fallback": "备用模型"}
_FIELDS = ("protocol", "base_url", "model", "api_key")


def current(settings: Settings) -> dict[str, AIModel | None]:
    return {slot: next((m for m in settings.ai_models if m.role == role), None) for slot, role in SLOTS.items()}


def load_saved(settings: Settings) -> None:
    """启动时调用：在后台保存过配置就换上。"""
    path = settings.ai_config_path
    if not path.exists():
        return
    settings.ai_saved, settings.ai_models, settings.ai_problems = True, [], []
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        settings.ai_models = [make_model(role, **saved[slot]) for slot, role in SLOTS.items() if saved.get(slot)]
    except (OSError, ValueError, TypeError, AttributeError):
        settings.ai_problems = [f"保存的配置读不出来（{path.name}），请在管理后台里重新填写"]


def save_slot(settings: Settings, slot: str, model: AIModel | None) -> None:
    """保存并立即生效；model 为空表示不用这一个。"""
    models = {**current(settings), slot: model}
    data = {s: {f: getattr(m, f) for f in _FIELDS} if m else None for s, m in models.items()}
    path = settings.ai_config_path
    partial = path.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    # 里面有密钥，只给运行服务的账号读
    with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(partial, path)
    settings.ai_saved, settings.ai_problems = True, []
    settings.ai_models = [m for m in models.values() if m]


def use_env(settings: Settings) -> None:
    settings.ai_config_path.unlink(missing_ok=True)
    settings.ai_saved = False
    settings.ai_models, settings.ai_problems = load_ai_models()


def _server(model: AIModel) -> tuple[Any, ...]:
    parts = urlsplit(model.base_url)
    return parts.scheme, parts.hostname, parts.port


def model_from_form(settings: Settings, slot: str, form: dict[str, Any]) -> AIModel:
    """
    form 里没有 api_key 这一项，表示沿用已保存的密钥，不合格抛 ValueError。

    换了服务器就必须重新填：不能把这家的密钥发给另一家；万一登录被人冒用，也没法靠改地址把密钥骗出来。
    """
    old = current(settings)[slot]
    keep = form.get("api_key") is None and old is not None and old.api_key != ""
    values = {f: str(form.get(f) or "").strip() for f in _FIELDS}
    model = make_model(SLOTS[slot], **{**values, "api_key": old.api_key if keep else values["api_key"]})
    if keep and _server(model) != _server(old):
        raise ValueError("换了服务地址，请重新填写密钥")
    return model


def describe(settings: Settings) -> dict[str, Any]:
    """给后台页面看的样子，密钥只露末 4 位。"""

    def public(m: AIModel | None) -> dict[str, Any] | None:
        if m is None:
            return None
        hint = m.api_key[-4:] if len(m.api_key) >= 12 else ""
        return {
            "protocol": m.protocol, "base_url": m.base_url, "model": m.model, "host": m.host,
            "has_key": m.api_key != "", "key_hint": hint,
        }

    return {
        "slots": {slot: public(m) for slot, m in current(settings).items()},
        "problems": settings.ai_problems,
        "saved": settings.ai_saved,
        "env_available": any(load_ai_models()),
    }
