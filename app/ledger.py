"""
记账业务规则层：金额/时间规范化、商户识别、熟店记忆、疑似重复与退款匹配、删除/恢复/合并。

本模块只操作传入的 SQLite 连接，不涉及 HTTP 与 AI 调用；main.py（接口）与 pipeline.py（截图入库）共用同一套规则。
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any

from app.db import now_cst_str

# 由人主动录入的来源：手填、语音助理、一句话快记、历史导入。
# 之后再传的账单截图若金额相同，很可能是同一笔，需要与这些来源做撞车检测。
HAND_SOURCES = ("manual", "assistant", "ai_text", "csv_import")
VALID_SOURCES = (*HAND_SOURCES, "ai_image")

# 向个人转账达到此金额需人工确认是否属于家庭支出
LARGE_TRANSFER_CENTS = 20000

REFUND_LOOKBACK_DAYS = 90

EXPENSE_SELECT = """
    SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
    FROM expenses e
    JOIN users u ON u.id = e.user_id
    JOIN categories c ON c.id = e.category_id
"""


class LedgerError(Exception):
    """业务校验失败，由接口层转换为对应的 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# === 金额与时间 ===


def yuan_to_cents(val: Any) -> int:
    try:
        cents = int((Decimal(str(val).strip()) * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        raise LedgerError(f"无效金额: {val}")
    if cents <= 0:
        raise LedgerError("金额必须大于 0")
    return cents


def amount_from_body(body: dict[str, Any]) -> int:
    """接口里的金额统一入口：amount_cents（整数分）或 amount_yuan（元）。"""
    if body.get("amount_cents") is not None:
        raw = body["amount_cents"]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise LedgerError("amount_cents 必须是大于 0 的整数（单位：分）")
        return raw
    return yuan_to_cents(body.get("amount_yuan"))


def normalize_occurred_at(raw: Any, fill_time: str) -> str:
    """
    规范为 YYYY-MM-DD HH:MM:SS；只有日期时补 fill_time（HH:MM:SS）。非法时间抛 LedgerError，
    避免脏时间落库后从所有月份统计里“消失”。
    """
    text = str(raw or "").strip().replace("T", " ")
    if len(text) == 10:
        text = f"{text} {fill_time}"
    elif len(text) == 16:
        text = f"{text}:00"
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise LedgerError(f"无效的消费时间: {raw}（格式应为 YYYY-MM-DD HH:MM:SS）")


def _parse_dt(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


# === 商户识别 ===

_PLATFORMS = (
    "拼多多", "京东", "淘宝", "天猫", "美团", "抖音", "快手", "唯品会", "小红书", "闲鱼", "1688", "支付宝", "微信", "财付通",
)
_PLATFORM_FILLER = re.compile(
    r"平台商户|特约商户|商户|商城|平台|支付|月付|先用后付|免密|超市|到家|闪购|生活服务|电商|官方|自营|app|订单|[-—·_:()\s.]"
)
_PAY_PREFIX = re.compile(
    r"^(?:微信|支付宝)?(?:二维码收款|扫二维码付款|扫码付款|付款|转账|红包)[-—:]*(?:发给|转给|付给|来自|给|向)?[-—:]*"
)
_PAY_WRAP = re.compile(r"^向(.+?)(?:付款|转账)$")
_PAY_SUFFIX = re.compile(r"(?:[-—:]*(?:付款|转账|已全额退款|退款))+$")
_MASKED_PAYEE = re.compile(r"\(\*+[^()]{1,4}\)")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def merchant_core(merchant: str) -> str:
    """
    去掉支付方式外壳与截断省略号，只留收款方本身：
    “二维码收款-向(*强)付款” -> “(*强)”，“转账给王某” -> “王某”，“麦当劳城东广场…” -> “麦当劳城东广场”。
    """
    text = _norm(merchant)
    masked = _MASKED_PAYEE.search(text)
    if masked:
        return masked.group(0)
    wrapped = _PAY_WRAP.match(text)
    if wrapped:
        text = wrapped.group(1)
    text = _PAY_PREFIX.sub("", text)
    text = _PAY_SUFFIX.sub("", text)
    return text.rstrip(".")


def merchants_compatible(m1: str, m2: str) -> bool:
    """两个商户名是否可能是同一家（兼容截断、支付外壳与个别字识别误差）。任一为空视为相容。"""
    a, b = merchant_core(m1), merchant_core(m2)
    if not a or not b or a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.8


def is_generic_merchant(merchant: str) -> bool:
    """是否只是综合平台/支付渠道名（如“拼多多平台商户”），看不出具体在哪家买了什么。空商户同样视为 True。"""
    core = merchant_core(merchant)
    for name in _PLATFORMS:
        core = core.replace(name, "")
    return _PLATFORM_FILLER.sub("", core) == ""


def is_personal_payee(merchant: str) -> bool:
    text = _norm(merchant)
    return bool(_MASKED_PAYEE.search(text)) or text.startswith(("转账", "微信转账", "红包", "微信红包"))


def is_family_transfer(merchant: str, aliases: list[str]) -> bool:
    """收款对象是否为家庭成员。只看收款方不看备注，避免“转给老师，备注：老公的课时费”被当成内部互转丢掉。"""
    payee = merchant_core(merchant)
    if not payee:
        return False
    for alias in aliases:
        al = _norm(alias)
        if al and (al == payee or (len(al) >= 2 and al in payee)):
            return True
    return False


# === 熟店/收款人记忆 ===


def match_merchant_rule(
    conn: sqlite3.Connection, merchant: str, note: str, amount_cents: int
) -> dict[str, Any] | None:
    """
    用户自己教的规则优先于内置规则；精确优先于包含；长关键词优先于短关键词。
    规则针对的是收款方，只有商户为空或仅为平台名时才退而匹配备注。
    """
    target = _norm(merchant)
    core = merchant_core(merchant)
    note_text = _norm(note) if is_generic_merchant(merchant) else ""
    if not target and not note_text:
        return None
    rules = conn.execute(
        """
        SELECT mr.*, c.name AS category_name
        FROM merchant_rules mr
        JOIN categories c ON c.id = mr.category_id
        WHERE c.is_active = 1
        ORDER BY CASE WHEN mr.origin = 'user' THEN 0 ELSE 1 END,
                 CASE WHEN mr.match_type = 'exact' THEN 0 ELSE 1 END,
                 LENGTH(mr.pattern) DESC,
                 mr.id ASC
        """
    ).fetchall()
    for r in rules:
        pat = _norm(r["pattern"])
        if not pat:
            continue
        if r["match_type"] == "exact":
            matched = pat in (target, core, note_text)
        else:
            matched = pat in target or pat in note_text
        if not matched:
            continue
        if r["min_amount_cents"] is not None and amount_cents < r["min_amount_cents"]:
            continue
        if r["max_amount_cents"] is not None and amount_cents > r["max_amount_cents"]:
            continue
        return dict(r)
    return None


def check_rule_pattern(pattern: str) -> str:
    """校验规则关键词，返回去首尾空白后的文本；综合平台与过短关键词会误伤大量账单，直接拒绝。"""
    pat = (pattern or "").strip()
    if len(_norm(pat)) < 2:
        raise LedgerError("关键词至少需要 2 个字，否则会误伤其他商户")
    if is_generic_merchant(pat):
        raise LedgerError(f"「{pat}」是综合平台或支付渠道，不能整体固定到一个分类")
    return pat


def save_merchant_rule(
    conn: sqlite3.Connection,
    pattern: str,
    category_id: int,
    default_note: str = "",
    match_type: str = "contains",
    min_cents: int | None = None,
    max_cents: int | None = None,
) -> int:
    """新增用户规则；同关键词同金额区间已存在则覆盖，避免堆出互相矛盾的重复规则。"""
    pat = check_rule_pattern(pattern)
    if match_type not in ("contains", "exact"):
        raise LedgerError("match_type 只支持 contains 或 exact")
    if min_cents is not None and max_cents is not None and min_cents > max_cents:
        raise LedgerError("最小金额不能大于最大金额")
    existing = conn.execute(
        """
        SELECT id FROM merchant_rules
        WHERE lower(pattern) = lower(?) AND match_type = ?
          AND min_amount_cents IS ? AND max_amount_cents IS ?
        """,
        (pat, match_type, min_cents, max_cents),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE merchant_rules SET category_id = ?, default_note = ?, origin = 'user' WHERE id = ?",
            (category_id, default_note[:80], existing["id"]),
        )
        return existing["id"]
    cur = conn.execute(
        """
        INSERT INTO merchant_rules
            (match_type, pattern, min_amount_cents, max_amount_cents, category_id, default_note, origin, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 'user', ?)
        """,
        (match_type, pat, min_cents, max_cents, category_id, default_note[:80], now_cst_str()),
    )
    return cur.lastrowid


def learn_rule_from_expense(
    conn: sqlite3.Connection,
    merchant: str,
    category_id: int,
    default_note: str,
    amount_cents: int,
    pattern: str = "",
) -> int | None:
    """
    用户核对时勾选“记住该商户”。返回规则 ID；若商户只是综合平台/支付渠道则不记，返回 None。

    个人收款方附带金额上限：从 26 元菜摊学到的规则，不应让以后 5000 元的同名转账跳过人工确认。
    """
    pat = (pattern or "").strip() or merchant_core(merchant)
    try:
        check_rule_pattern(pat)
    except LedgerError:
        return None

    cap: int | None = None
    if is_personal_payee(merchant) or is_personal_payee(pat):
        cap = max(LARGE_TRANSFER_CENTS - 1, amount_cents * 2)
        prior = conn.execute(
            """
            SELECT id, max_amount_cents FROM merchant_rules
            WHERE lower(pattern) = lower(?) AND origin = 'user'
              AND match_type = 'contains' AND min_amount_cents IS NULL
            """,
            (pat,),
        ).fetchone()
        if prior:
            if prior["max_amount_cents"] is None:
                cap = None
            else:
                cap = max(cap, prior["max_amount_cents"])
                conn.execute("UPDATE merchant_rules SET max_amount_cents = ? WHERE id = ?", (cap, prior["id"]))

    rule_id = save_merchant_rule(conn, pat, category_id, default_note, max_cents=cap)

    # 队列里同一商户、同样只是“分类拿不准”的已入账记录一并处理
    now = now_cst_str()
    for row in conn.execute(
        """
        SELECT id, merchant, note, amount_cents FROM expenses
        WHERE status = 'active' AND needs_review = 1 AND review_kind IN ('', 'category')
        """
    ).fetchall():
        hit = match_merchant_rule(conn, row["merchant"], row["note"], row["amount_cents"])
        if hit and hit["id"] == rule_id:
            conn.execute(
                """
                UPDATE expenses
                SET category_id = ?, note = ?, needs_review = 0, review_kind = '', review_reason = '', updated_at = ?
                WHERE id = ?
                """,
                (category_id, row["note"] or default_note[:80], now, row["id"]),
            )
    return rule_id


# === 查询 ===


def get_expense(conn: sqlite3.Connection, expense_id: int) -> sqlite3.Row:
    row = conn.execute(EXPENSE_SELECT + " WHERE e.id = ?", (expense_id,)).fetchone()
    if not row:
        raise LedgerError("账单不存在", 404)
    return row


def find_same_day_same_amount(
    conn: sqlite3.Connection, user_id: int, amount_cents: int, occurred_at: str, exclude_ids: list[int]
) -> list[sqlite3.Row]:
    """同一成员当天是否已有同金额记录。手动记账不拦截，仅供提示“是不是记过了”。"""
    rows = conn.execute(
        EXPENSE_SELECT
        + """
        WHERE e.user_id = ? AND e.amount_cents = ? AND substr(e.occurred_at, 1, 10) = ?
          AND e.status IN ('active', 'pending_confirm')
        ORDER BY e.id DESC LIMIT 5
        """,
        (user_id, amount_cents, occurred_at[:10]),
    ).fetchall()
    return [r for r in rows if r["id"] not in exclude_ids]


# === 删除 / 恢复 / 合并 ===


def delete_expense(conn: sqlite3.Connection, expense_id: int) -> None:
    exp = get_expense(conn, expense_id)
    if exp["status"] == "deleted":
        return
    now = now_cst_str()
    conn.execute(
        "UPDATE expenses SET status = 'deleted', status_before_delete = ?, updated_at = ? WHERE id = ?",
        (exp["status"], now, expense_id),
    )
    # 因“疑似与本条重复”而挂起的账单失去了参照，必须放行计入，否则这笔支出会两头落空
    conn.execute(
        """
        UPDATE expenses
        SET status = 'active', needs_review = 1, review_kind = 'released',
            review_reason = '原先疑似重复的那笔已删除，这笔已改为正式计入', updated_at = ?
        WHERE duplicate_of_id = ? AND status = 'pending_confirm' AND review_kind = 'duplicate'
        """,
        (now, expense_id),
    )


def restore_expense(conn: sqlite3.Connection, expense_id: int) -> None:
    exp = get_expense(conn, expense_id)
    if exp["status"] != "deleted":
        return
    now = now_cst_str()
    # 恢复到删除前的状态：挂起待确认的记录撤销删除后仍应挂起，不能借此混入总额
    conn.execute(
        "UPDATE expenses SET status = ?, status_before_delete = '', updated_at = ? WHERE id = ?",
        (exp["status_before_delete"] or "active", now, expense_id),
    )
    conn.execute(
        """
        UPDATE expenses
        SET status = 'pending_confirm', review_kind = 'duplicate',
            review_reason = '疑似与已记账单重复，暂未重复计入', updated_at = ?
        WHERE duplicate_of_id = ? AND status = 'active' AND needs_review = 1 AND review_kind = 'released'
        """,
        (now, expense_id),
    )


def merge_expense(conn: sqlite3.Connection, expense_id: int, target_id: int) -> None:
    """把 expense_id 并入 target_id：补全保留方缺失的信息，然后软删除被合并方。"""
    if expense_id == target_id:
        raise LedgerError("不能合并到自己")
    exp = get_expense(conn, expense_id)
    target = get_expense(conn, target_id)
    if target["status"] == "deleted":
        raise LedgerError("要合并到的原账单已被删除，请改选“不是重复”将这笔计入", 409)

    now = now_cst_str()
    updates: dict[str, Any] = {
        "merchant": target["merchant"] or exp["merchant"],
        "note": target["note"] or exp["note"],
        "raw_excerpt": target["raw_excerpt"] or exp["raw_excerpt"],
        "image_path": target["image_path"] or exp["image_path"],
    }
    if exp["source"] == "ai_image" and target["source"] in HAND_SOURCES:
        # 金额与时间以平台账单为准（口头记“插排 89”，实付 89.3）
        updates["amount_cents"] = exp["amount_cents"]
        if _bill_key_has_clock(exp["bill_key"]):
            updates["occurred_at"] = exp["occurred_at"]
    if target["needs_review"] and target["review_kind"] in ("", "category"):
        # 保留方原本就分类存疑，而被合并方带有具体商品，改用后者的分类
        if exp["note"] and not target["note"]:
            updates["category_id"] = exp["category_id"]
        updates.update(needs_review=0, review_kind="", review_reason="")

    if target["status"] == "pending_confirm" and exp["status"] == "active":
        # 被合并方原本已计入总额，合并后由保留方接替计入，不能两头落空
        updates.update(status="active", needs_review=0, review_kind="", review_reason="")

    cols = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE expenses SET {cols}, updated_at = ? WHERE id = ?", [*updates.values(), now, target_id]
    )
    conn.execute(
        """
        UPDATE expenses SET status = 'deleted', status_before_delete = ?, duplicate_of_id = ?, updated_at = ?
        WHERE id = ?
        """,
        (exp["status"], target_id, now, expense_id),
    )
    conn.execute(
        "UPDATE expenses SET duplicate_of_id = ? WHERE duplicate_of_id = ? AND id != ?",
        (target_id, expense_id, target_id),
    )


# === 截图账单行的身份标识 ===


def make_bill_key(user_id: int, occurred_at: str, has_clock: bool, amount_cents: int, merchant: str) -> str:
    """
    截图中一行账单的不可变身份。入库后用户可能改金额/时间/商户/成员，
    重叠截图去重必须比对“原始那一行”，否则改过的账单会被再次导入。
    """
    when = occurred_at[:16] if has_clock else occurred_at[:10]
    return f"{user_id}|{when}|{amount_cents}|{merchant}"


def _bill_key_has_clock(bill_key: str) -> bool:
    parts = bill_key.split("|", 3)
    return len(parts) == 4 and len(parts[1]) == 16


def find_overlapping_rows(
    conn: sqlite3.Connection, bill_key: str, max_id: int, claimed: set[int]
) -> int | None:
    """
    在之前的截图里找同一行账单（同成员 + 同分钟 + 同金额 + 商户相容），包含已忽略/已合并的行，避免处理过的账单反复出现。
    claimed 记录本张图已对上号的行：一行旧账只能抵消一行新账，两笔真实的同额消费不会被一起吞掉。
    """
    uid, when, cents, merchant = bill_key.split("|", 3)
    if len(when) != 16:
        return None
    prefix = f"{uid}|{when}|{cents}|"
    for r in conn.execute(
        "SELECT id, bill_key FROM expenses WHERE bill_key >= ? AND bill_key < ? AND id <= ? ORDER BY id",
        (prefix, prefix[:-1] + "}", max_id),
    ).fetchall():
        if r["id"] not in claimed and merchants_compatible(r["bill_key"].split("|", 3)[3], merchant):
            return r["id"]
    return None


def _day_window(occurred_at: str) -> tuple[str, str]:
    day = _parse_dt(occurred_at)
    return ((day - timedelta(days=1)).strftime("%Y-%m-%d"), (day + timedelta(days=1)).strftime("%Y-%m-%d"))


def hand_recorded_candidates(
    conn: sqlite3.Connection, user_id: int, amount_cents: int, occurred_at: str, max_id: int
) -> list[tuple[float, sqlite3.Row]]:
    """
    同成员前后 1 天内同金额、且尚未被其他截图行对上号的人工记录，附带时间差（秒）。
    用户裁定“不是重复”后（duplicate_of_id 指向它的记录为 active），该人工记录重新可被匹配。
    """
    day_min, day_max = _day_window(occurred_at)
    marks = ",".join("?" * len(HAND_SOURCES))
    rows = conn.execute(
        f"""
        SELECT e.id, e.occurred_at FROM expenses e
        WHERE e.user_id = ? AND e.amount_cents = ? AND e.status = 'active' AND e.id <= ?
          AND e.source IN ({marks})
          AND substr(e.occurred_at, 1, 10) BETWEEN ? AND ?
          AND NOT EXISTS (
              SELECT 1 FROM expenses x
              WHERE x.duplicate_of_id = e.id AND x.source = 'ai_image'
                AND x.status IN ('pending_confirm', 'deleted')
          )
        """,
        (user_id, amount_cents, max_id, *HAND_SOURCES, day_min, day_max),
    ).fetchall()
    now_dt = _parse_dt(occurred_at)
    return [(abs((_parse_dt(r["occurred_at"]) - now_dt).total_seconds()), r) for r in rows]


def find_cross_screenshot_duplicate(
    conn: sqlite3.Connection,
    user_id: int,
    amount_cents: int,
    occurred_at: str,
    has_clock: bool,
    merchant: str,
    max_id: int,
    claimed: set[int],
) -> sqlite3.Row | None:
    """
    同一笔消费分别出现在“订单页”和“微信/支付宝账单列表”两种截图里：金额相同，但商户一个是店名、一个是平台名，
    或其中一张没有具体时分。两边都有时分且都是同类名称（如午晚餐同额）则视为两笔独立消费。
    """
    day_min, day_max = _day_window(occurred_at)
    rows = conn.execute(
        """
        SELECT id, occurred_at, merchant, bill_key, status, duplicate_of_id FROM expenses
        WHERE user_id = ? AND amount_cents = ? AND source = 'ai_image' AND id <= ?
          AND substr(occurred_at, 1, 10) BETWEEN ? AND ?
          AND (status IN ('active', 'pending_confirm') OR (status = 'deleted' AND duplicate_of_id IS NOT NULL))
        ORDER BY id DESC
        """,
        (user_id, amount_cents, max_id, day_min, day_max),
    ).fetchall()
    new_generic = is_generic_merchant(merchant)
    for r in rows:
        if r["id"] in claimed:
            continue
        platform_vs_shop = is_generic_merchant(r["merchant"]) != new_generic
        if has_clock and _bill_key_has_clock(r["bill_key"]):
            gap = abs((_parse_dt(r["occurred_at"]) - _parse_dt(occurred_at)).total_seconds())
            same = platform_vs_shop and gap <= 600
        else:
            same = platform_vs_shop or merchants_compatible(r["merchant"], merchant)
        if not same:
            continue
        claimed.add(r["id"])
        if r["status"] != "deleted":
            return r
        # 已被合并掉的截图行：顺着找到最终保留的那笔
        kept = conn.execute(
            "SELECT id, occurred_at, merchant FROM expenses WHERE id = ? AND status = 'active'",
            (r["duplicate_of_id"],),
        ).fetchone()
        if kept:
            return kept
    return None


def apply_refund(
    conn: sqlite3.Connection, user_id: int, amount_cents: int, refund_at: str, merchant: str
) -> int | None:
    """
    截图里出现退款时，找到之前已计入的原消费并请人确认，否则退掉的钱会一直留在总支出里。

    同商户同额：先移出总额等待确认；只有金额对得上（原账单没写商户等）且唯一：仍计入，仅提示核对。
    返回被标记的账单 ID；找不到原消费（可能从未记过）返回 None。
    """
    minute = refund_at[:16]
    if conn.execute(
        "SELECT 1 FROM expenses WHERE user_id = ? AND amount_cents = ? AND refund_at = ?",
        (user_id, amount_cents, minute),
    ).fetchone():
        return None  # 重叠截图里的同一条退款，已处理过

    since = (_parse_dt(refund_at) - timedelta(days=REFUND_LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """
        SELECT id, merchant FROM expenses
        WHERE user_id = ? AND amount_cents = ? AND status = 'active' AND refund_at = ''
          AND occurred_at >= ? AND substr(occurred_at, 1, 16) <= ?
        ORDER BY occurred_at DESC, id DESC
        """,
        (user_id, amount_cents, since, minute),
    ).fetchall()

    core = merchant_core(merchant)
    strong = [r for r in rows if core and merchant_core(r["merchant"]) and merchants_compatible(r["merchant"], merchant)]
    refund_generic = is_generic_merchant(merchant)
    weak = [r for r in rows if refund_generic or is_generic_merchant(r["merchant"])]
    amount_text = f"¥{amount_cents / 100:.2f}"
    if strong:
        target, status = strong[0], "pending_confirm"
        reason = f"{minute} 有同商户 {amount_text} 退款，已暂时移出总支出，请确认是否就是这笔"
    elif len(weak) == 1:
        target, status = weak[0], "active"
        reason = f"{minute} 有一笔同额 {amount_text} 退款，请确认是否就是这笔（目前仍计入）"
    else:
        return None
    conn.execute(
        """
        UPDATE expenses
        SET status = ?, needs_review = 1, review_kind = 'refund', review_reason = ?, refund_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (status, reason, minute, now_cst_str(), target["id"]),
    )
    return target["id"]
