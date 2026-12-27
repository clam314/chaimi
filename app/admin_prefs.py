"""
在管理后台里保存的自动备份策略与记账/统计规则参数。

存放在 data/preferences.json 中，修改后立即在内存生效，无需重启服务；
不写入账本 SQLite 表，因此从历史备份恢复账单时不会冲掉当前服务器的备份计划与运行参数。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from app.auth import clean_aliases
from app.config import Settings

logger = logging.getLogger("jizhang.prefs")

VALID_INTERVALS = (1, 3, 7, 14)
VALID_KEEP_DAYS = (7, 14, 30, 90, 180)
VALID_EXPIRE_HOURS = (0, 24, 48, 72, 168)


def _as_checked_int(val: Any, label: str, low: int, high: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"{label} 必须是整数")
    if not low <= n <= high:
        raise ValueError(f"{label} 需在 {low} 到 {high} 之间")
    return n


def describe(settings: Settings) -> dict[str, Any]:
    return {
        "backup": {
            "enabled": settings.backup_enabled,
            "interval_days": settings.backup_interval_days,
            "hour": settings.backup_hour,
            "keep_days": settings.backup_keep_days,
        },
        "rules": {
            "large_transfer_yuan": settings.large_transfer_yuan,
            "major_expense_yuan": settings.major_expense_yuan,
            "review_expire_hours": settings.review_expire_hours,
            "couple_aliases": list(settings.couple_aliases),
        },
    }


def _write_disk(settings: Settings) -> None:
    path = settings.prefs_path
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    with partial.open("w", encoding="utf-8") as f:
        json.dump(describe(settings), f, ensure_ascii=False, indent=2)
    os.replace(partial, path)


def load_saved(settings: Settings) -> None:
    """启动时读取 data/preferences.json；文件不存在或损坏时保留默认值并记录日志。"""
    path = settings.prefs_path
    if not path.exists():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        bak = raw.get("backup")
        if isinstance(bak, dict):
            if "enabled" in bak:
                settings.backup_enabled = bool(bak["enabled"])
            if "interval_days" in bak:
                settings.backup_interval_days = _as_checked_int(bak["interval_days"], "备份间隔", 1, 30)
            if "hour" in bak:
                settings.backup_hour = _as_checked_int(bak["hour"], "备份时间", 0, 23)
            if "keep_days" in bak:
                settings.backup_keep_days = _as_checked_int(bak["keep_days"], "保留天数", 7, 365)
        rules = raw.get("rules")
        if isinstance(rules, dict):
            if "large_transfer_yuan" in rules:
                settings.large_transfer_yuan = _as_checked_int(rules["large_transfer_yuan"], "转账核对阈值", 20, 100000)
            if "major_expense_yuan" in rules:
                settings.major_expense_yuan = _as_checked_int(rules["major_expense_yuan"], "大额支出分界线", 20, 100000)
            if "review_expire_hours" in rules:
                settings.review_expire_hours = _as_checked_int(rules["review_expire_hours"], "存疑自动转正时长", 0, 720)
            if "couple_aliases" in rules and isinstance(rules["couple_aliases"], list):
                settings.couple_aliases = clean_aliases(rules["couple_aliases"])
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("读取 preferences.json 失败，使用默认参数：%s", exc)


def save_backup_schedule(settings: Settings, body: dict[str, Any]) -> str:
    enabled = bool(body.get("enabled", True))
    interval_days = _as_checked_int(body.get("interval_days", settings.backup_interval_days), "备份频率", 1, 30)
    if interval_days not in VALID_INTERVALS:
        raise ValueError("备份频率支持每天、每 3 天、每 7 天或每 14 天")
    hour = _as_checked_int(body.get("hour", settings.backup_hour), "执行时间", 0, 23)
    keep_days = _as_checked_int(body.get("keep_days", settings.backup_keep_days), "保留天数", 7, 365)
    if keep_days not in VALID_KEEP_DAYS:
        raise ValueError("保留天数支持 7、14、30、90 或 180 天")

    settings.backup_enabled = enabled
    settings.backup_interval_days = interval_days
    settings.backup_hour = hour
    settings.backup_keep_days = keep_days
    _write_disk(settings)

    if not enabled:
        return "关闭了每日自动备份"
    freq = "每天" if interval_days == 1 else f"每 {interval_days} 天"
    return f"自动备份设为：{freq} {hour:02d}:00 后运行，完整保留最近 {keep_days} 天"


def save_rule_prefs(settings: Settings, body: dict[str, Any]) -> str:
    transfer_yuan = _as_checked_int(
        body.get("large_transfer_yuan", settings.large_transfer_yuan), "个人转账待核对阈值", 20, 100000
    )
    major_yuan = _as_checked_int(
        body.get("major_expense_yuan", settings.major_expense_yuan), "大额支出分界线", 20, 100000
    )
    expire_hours = _as_checked_int(
        body.get("review_expire_hours", settings.review_expire_hours), "存疑自动转正时长", 0, 720
    )
    if expire_hours not in VALID_EXPIRE_HOURS:
        raise ValueError("存疑自动转正时长请选择预设项")

    raw_aliases = body.get("couple_aliases", settings.couple_aliases)
    if not isinstance(raw_aliases, list):
        raise ValueError("家人互转称呼必须是数组")
    aliases = clean_aliases(raw_aliases)

    settings.large_transfer_yuan = transfer_yuan
    settings.major_expense_yuan = major_yuan
    settings.review_expire_hours = expire_hours
    settings.couple_aliases = aliases
    _write_disk(settings)

    exp_txt = "不自动消标" if expire_hours == 0 else f"{expire_hours} 小时自动消标"
    return f"更新记账规则参数：个人转账 ≥¥{transfer_yuan} 核对，统计大额 ≥¥{major_yuan}，存疑 {exp_txt}"
