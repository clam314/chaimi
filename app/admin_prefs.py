"""
在管理后台里保存的自动备份策略、每晚复核由谁做，以及记账/统计规则参数。

存放在 data/preferences.json 中，修改后立即在内存生效，无需重启服务；
不写入账本 SQLite 表，因此从历史备份恢复账单时不会冲掉当前服务器的备份计划与运行参数。

文件里只有保存过的那一类：只改过备份计划的，家人称呼仍旧听 .env 的 COUPLE_PAYMENT_ALIASES。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

from starlette.exceptions import HTTPException

from app.auth import clean_aliases
from app.config import Settings, is_passkey_domain

logger = logging.getLogger("jizhang.prefs")

VALID_INTERVALS = (1, 3, 7, 14)
VALID_KEEP_DAYS = (7, 14, 30, 90, 180)
VALID_EXPIRE_HOURS = (0, 24, 48, 72, 168)
REVIEWERS = {"assistant": "由 AI 助理来做", "model": "由识别模型来做", "off": "关闭"}


def _whole(label: str, low: int, high: int) -> Callable[[Any], int]:
    def check(val: Any) -> int:
        try:
            n = int(val)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label}必须是整数")
        if n != val and str(n) != str(val).strip():
            raise ValueError(f"{label}必须是整数")
        if not low <= n <= high:
            raise ValueError(f"{label}需在 {low} 到 {high} 之间")
        return n

    return check


def _one_of(message: str, choices: tuple[int, ...]) -> Callable[[Any], int]:
    def check(val: Any) -> int:
        if isinstance(val, bool) or val not in choices:
            raise ValueError(message)
        return int(val)

    return check


def _switch(val: Any) -> bool:
    if not isinstance(val, bool):
        raise ValueError("开关只能是 true 或 false")
    return val


def _reviewer(val: Any) -> str:
    if not isinstance(val, str) or val not in REVIEWERS:
        raise ValueError("每晚复核只能选 assistant（AI 助理）、model（识别模型）或 off（关闭）")
    return val


def _rp_id(val: Any) -> str:
    if not isinstance(val, str):
        raise ValueError("域名格式不对")
    host = val.strip().lower()
    if host and not is_passkey_domain(host):
        raise ValueError("要填正式域名（如 jz.example.com），IP 和内网短主机名用不了通行密钥")
    return host


# 类别 -> {名称: (Settings 里的字段, 怎么检查)}。检查不通过时抛出 ValueError 或 HTTPException
_FIELDS: dict[str, dict[str, tuple[str, Callable[[Any], Any]]]] = {
    "backup": {
        "enabled": ("backup_enabled", _switch),
        "interval_days": ("backup_interval_days", _one_of("备份频率支持每天、每 3 天、每 7 天或每 14 天", VALID_INTERVALS)),
        "hour": ("backup_hour", _whole("执行时间", 0, 23)),
        "keep_days": ("backup_keep_days", _one_of("保留天数支持 7、14、30、90 或 180 天", VALID_KEEP_DAYS)),
    },
    "rules": {
        "large_transfer_yuan": ("large_transfer_yuan", _whole("个人转账核对阈值", 20, 100000)),
        "major_expense_yuan": ("major_expense_yuan", _whole("大额支出分界线", 20, 100000)),
        "review_expire_hours": ("review_expire_hours", _one_of("存疑自动转正时长请选择预设项", VALID_EXPIRE_HOURS)),
        "couple_aliases": ("couple_aliases", clean_aliases),
    },
    "review": {
        "by": ("review_by", _reviewer),
    },
    "auth": {
        "password_login_enabled": ("password_login_enabled", _switch),
        "rp_id": ("saved_rp_id", _rp_id),
    },
}


def _section(settings: Settings, name: str) -> dict[str, Any]:
    return {key: getattr(settings, field) for key, (field, _) in _FIELDS[name].items()}


def describe(settings: Settings) -> dict[str, Any]:
    return {name: _section(settings, name) for name in _FIELDS}


def _disk_stamp(settings: Settings) -> tuple[int, int, int] | None:
    try:
        st = settings.prefs_path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _read_disk(settings: Settings) -> dict[str, Any]:
    if not settings.prefs_path.exists():
        return {}
    try:
        raw = json.loads(settings.prefs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("读取 preferences.json 失败，使用默认参数：%s", exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def load_saved(settings: Settings) -> None:
    """启动时（或命令行改过文件后）读取 data/preferences.json。哪一项不对就只忽略那一项，不能因此起不来。"""
    settings.prefs_stamp = _disk_stamp(settings)
    saved = _read_disk(settings)
    for name, fields in _FIELDS.items():
        section = saved.get(name)
        for key, val in section.items() if isinstance(section, dict) else ():
            if key not in fields:
                continue
            field, check = fields[key]
            try:
                setattr(settings, field, check(val))
            except (ValueError, HTTPException) as exc:
                logger.warning("preferences.json 里的 %s.%s 不对，已忽略：%s", name, key, getattr(exc, "detail", exc))


def refresh_if_changed(settings: Settings) -> None:
    """在容器外跑 app.manage 改过 preferences.json 时，运行中的服务无需重启即可感知最新配置。"""
    stamp = _disk_stamp(settings)
    if stamp != settings.prefs_stamp:
        if stamp is None:
            settings.prefs_stamp = None
        else:
            load_saved(settings)


def _save(settings: Settings, name: str, body: dict[str, Any]) -> None:
    """body 里没提的保持不变。先写文件再生效：没写成的话，页面上看到的和重启后用的不能是两样。"""
    changed = {key: check(body[key]) for key, (_, check) in _FIELDS[name].items() if key in body}
    saved = {k: v for k, v in _read_disk(settings).items() if k in _FIELDS}
    saved[name] = {**_section(settings, name), **changed}

    path = settings.prefs_path
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(partial, path)
    settings.prefs_stamp = _disk_stamp(settings)
    for key, val in changed.items():
        setattr(settings, _FIELDS[name][key][0], val)


def save_backup_schedule(settings: Settings, body: dict[str, Any]) -> str:
    _save(settings, "backup", body)
    if not settings.backup_enabled:
        return "关闭了自动备份"
    days = settings.backup_interval_days
    freq = "每天" if days == 1 else f"每 {days} 天"
    return f"自动备份设为：{freq} {settings.backup_hour:02d}:00 后运行，完整保留最近 {settings.backup_keep_days} 天"


def save_rule_prefs(settings: Settings, body: dict[str, Any]) -> str:
    _save(settings, "rules", body)
    hours = settings.review_expire_hours
    return (
        f"更新记账规则参数：个人转账 ≥¥{settings.large_transfer_yuan} 核对，统计大额 ≥¥{settings.major_expense_yuan}，"
        f"存疑{f' {hours} 小时自动消标' if hours else '不自动消标'}"
    )


def save_reviewer(settings: Settings, body: dict[str, Any]) -> str:
    _save(settings, "review", body)
    return f"每晚复核设为：{REVIEWERS[settings.review_by]}"


def save_auth_prefs(settings: Settings, body: dict[str, Any]) -> None:
    _save(settings, "auth", body)


def lock_rp_id(settings: Settings, rp_id: str) -> None:
    """第一次绑定通行密钥时把当前域名固化进 preferences.json，防止后续被伪造的请求头带偏。"""
    if settings.effective_rp_id or not rp_id:
        return
    try:
        _save(settings, "auth", {"rp_id": rp_id})
    except OSError as exc:
        logger.warning("保存通行密钥绑定域名 %s 失败：%s", rp_id, exc)
