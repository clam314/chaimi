"""
记账业务规则层：金额/时间规范化、商户识别、熟店记忆、疑似重复与退款匹配、删除/恢复/合并。

本模块只操作传入的 SQLite 连接，不涉及 HTTP 与 AI 调用；main.py（接口）与 pipeline.py（截图入库）共用同一套规则。
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

from app.db import CST, now_cst_str

if TYPE_CHECKING:
    from app.ai import ParsedBillItem

# 由人主动录入的来源：手填、语音助理、一句话快记、语音记账、历史导入。
# 之后再传的账单截图若金额相同，很可能是同一笔，需要与这些来源做撞车检测。
HAND_SOURCES = ("manual", "assistant", "ai_text", "ai_voice", "csv_import")
VALID_SOURCES = (*HAND_SOURCES, "ai_image")

# 向个人转账达到此金额需人工确认是否属于家庭支出
LARGE_TRANSFER_CENTS = 20000

REFUND_LOOKBACK_DAYS = 90

# 单笔最多记多少。家里的一笔开销到不了这个数，超过的多半是多按了几个 0，或者把订单号、手机号认成了金额
MAX_BILL_CENTS = 10_000_000_00

EARLIEST_YEAR = 2000

EXPENSE_SELECT = """
    SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon,
        CASE WHEN e.split_of_id IS NOT NULL THEN (
            SELECT SUM(p.amount_cents + p.refunded_cents) FROM expenses p
            WHERE p.split_of_id = e.split_of_id AND p.status != 'deleted'
        ) END AS order_cents,
        CASE WHEN e.source = 'ai_voice' AND e.inbox_job_id IS NOT NULL THEN (
            SELECT json_extract(j.files_json, '$[0].rel_path') FROM inbox_jobs j WHERE j.id = e.inbox_job_id
        ) END AS audio_path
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


def _within_limit(cents: int) -> int:
    if cents > MAX_BILL_CENTS:
        raise LedgerError(f"单笔最多记 {MAX_BILL_CENTS // 1_000_000} 万元，看看金额是不是多了几位")
    return cents


def yuan_to_cents(val: Any) -> int:
    try:
        cents = int((Decimal(str(val).strip()) * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        raise LedgerError(f"无效金额: {val}")
    if cents <= 0:
        raise LedgerError("金额必须大于 0")
    return _within_limit(cents)


def rule_limits(body: dict[str, Any], old: Any = None) -> tuple[int | None, int | None]:
    """商户规则的金额条件 (最低, 最高)，None 是不限。body 里没提的沿用 old；空着是不限，最低填 0 也是不限。"""

    def given(name: str) -> int | None:
        if f"{name}_amount_yuan" not in body:
            return old[f"{name}_amount_cents"] if old else None
        raw = body[f"{name}_amount_yuan"]
        if raw is None or str(raw).strip() == "":
            return None
        if name == "min" and str(raw).strip().strip("0") in ("", "."):
            return None
        return yuan_to_cents(raw)

    low, high = given("min"), given("max")
    if low is not None and high is not None and low > high:
        raise LedgerError("最小金额不能大于最大金额")
    return low, high


def amount_from_body(body: dict[str, Any], name: str = "amount") -> int:
    """接口里的金额统一入口：amount_cents（整数分）或 amount_yuan（元）。"""
    if body.get(f"{name}_cents") is not None:
        raw = body[f"{name}_cents"]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise LedgerError(f"{name}_cents 必须是大于 0 的整数（单位：分）")
        return _within_limit(raw)
    return yuan_to_cents(body.get(f"{name}_yuan"))


def amounts_from_body(body: dict[str, Any], old: Any = None) -> tuple[int, int]:
    """
    返回 (实际计入的, 其中退掉的)。amount 是实际计入的，paid 是当初付的，refunded 是退掉的，没传的按传了的推出来。

    old 是修改前的账单：只传 refunded 就是“付的没变，退了这么多”，传 0 是去掉退款。
    """
    def given(name: str) -> int | None:
        value = next((body[k] for k in (f"{name}_cents", f"{name}_yuan") if body.get(k) is not None), None)
        if value is None:
            return None
        return 0 if name == "refunded" and value in (0, "0", "0.00") else amount_from_body(body, name)

    amount, paid, refunded = given("amount"), given("paid"), given("refunded")
    if amount is None and paid is None:
        if old is None:
            raise LedgerError("缺少金额 amount_yuan")
        paid = paid_cents(old)
    if refunded is None:
        refunded = old["refunded_cents"] if old and None in (amount, paid) else (paid or amount) - (amount or paid)
    if amount is None:
        amount = paid - refunded
        if amount <= 0:
            raise LedgerError("退款要小于付款金额；整笔都退了的，直接删除这笔账就行")
    if refunded < 0 or (paid is not None and paid != amount + refunded):
        raise LedgerError("金额对不上：付的减去退的，要等于实际计入的。只传要改的那一项就行")
    return amount, refunded


def normalize_occurred_at(raw: Any, fill_time: str) -> str:
    """
    规范为 YYYY-MM-DD HH:MM:SS；只有日期时补 fill_time（HH:MM:SS）。非法时间抛 LedgerError，
    避免脏时间落库后从所有月份统计里“消失”。电脑上的日期框里年份只敲 26，传来的就是公元 26 年。
    写明了时区的（云端的助理常用 UTC，结尾是 Z）换算成北京时间，不然会差 8 小时，凌晨的账还会记到前一天。
    """
    text = str(raw or "").strip()
    if re.search(r":\d\d(\.\d+)?(Z|[+-]\d\d:?\d\d)$", text, re.I):
        try:
            text = datetime.fromisoformat(text).astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OverflowError):
            raise LedgerError(f"无效的消费时间: {raw}（格式应为 YYYY-MM-DD HH:MM:SS）")
    text = text.replace("T", " ")
    if len(text) == 10:
        text = f"{text} {fill_time}"
    elif len(text) == 16:
        text = f"{text}:00"
    try:
        when = _parse_dt(text[:19])
    except ValueError:
        raise LedgerError(f"无效的消费时间: {raw}（格式应为 YYYY-MM-DD HH:MM:SS）")
    if not EARLIEST_YEAR <= when.year <= int(now_cst_str()[:4]) + 1:
        raise LedgerError(f"消费时间是 {when.year} 年，看看年份是不是填错了")
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def paid_cents(bill: Any) -> int:
    """当初付了多少。找“是不是同一笔”都要比它：退过一部分款的账，截图上显示的仍是付款金额。"""
    return bill["amount_cents"] + bill["refunded_cents"]


# === 一单里有几类商品 ===
#
# 钱只付了一次，按商品类别拆成几笔账，各归各的分类。这几笔的 split_of_id 相同，都是第一笔的编号；第一笔的 bill_key
# 仍是整单的金额，其余的没有。别的截图、手记和退款说的都是整单，所以找重复、配退款时要把这几笔合起来看。


def share_out(cents: int, weights: list[int]) -> list[int]:
    """把一笔钱按比例分成几份，精确到分，加起来正好不变。"""
    whole = sum(weights)
    shares = [cents * w // whole for w in weights]
    by_fraction = sorted(range(len(weights)), key=lambda i: -(cents * weights[i] % whole))
    for i in by_fraction[: cents - sum(shares)]:
        shares[i] += 1
    return shares


def split_amounts(parts: list[dict[str, Any]], refunded_cents: int) -> list[tuple[int, int]]:
    """拆开后每一笔 (实际计入的, 退掉的)，退款按各类的金额分摊。退得只剩几分钱、不够分的返回空的，就别拆了。"""
    paid = [p["amount_cents"] for p in parts]
    if not paid:
        return []
    kept = share_out(sum(paid) - refunded_cents, paid)
    return [] if 0 in kept else [(k, p - k) for k, p in zip(kept, paid)]


def goods_of(conn: sqlite3.Connection, bill: Any) -> list[dict[str, Any]]:
    """这笔账是从截图里一单几类商品来的、还没拆开：返回能拆成哪几类。没得拆，或者金额后来改过、对不上了，就是空的。"""
    if bill["split_of_id"] or not bill["inbox_job_id"]:
        return []
    row = conn.execute(
        "SELECT item_json FROM inbox_rows WHERE expense_id = ? AND outcome IN ('recorded', 'differs') ORDER BY id DESC",
        (bill["id"],),
    ).fetchone()
    parts = json.loads(row["item_json"]).get("parts") if row else None
    return parts if parts and sum(p["amount_cents"] for p in parts) == paid_cents(bill) else []


def active_category_id(conn: sqlite3.Connection, name: str) -> int | None:
    row = conn.execute("SELECT id FROM categories WHERE name = ? AND is_active = 1", (name,)).fetchone()
    return row["id"] if row else None


def split_bill(conn: sqlite3.Connection, expense_id: int, parts: list[dict[str, Any]]) -> bool:
    """把已经记下的一笔按商品类别拆成几笔，总额不变。返回有没有拆成。"""
    bill = dict(conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone())
    amounts = split_amounts(parts, bill["refunded_cents"])
    if bill["status"] != "active" or bill["split_of_id"] or not amounts or sum(map(sum, amounts)) != paid_cents(bill):
        return False
    for i, (part, (amount, refunded)) in enumerate(zip(parts, amounts)):
        bill.update(
            amount_cents=amount, refunded_cents=refunded, note=part["note"] or bill["note"], split_of_id=expense_id,
            category_id=active_category_id(conn, part["category_name"]) or bill["category_id"], updated_at=now_cst_str(),
        )
        if i == 0:
            columns = ("amount_cents", "refunded_cents", "note", "split_of_id", "category_id", "updated_at")
            conn.execute(
                f"UPDATE expenses SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ?",
                (*(bill[c] for c in columns), expense_id),
            )
            # 要问人的事只跟着第一笔；编号和截图上的身份也只有第一笔有
            bill.update(external_id=None, bill_key="", needs_review=0, review_kind="", review_reason="", duplicate_of_id=None)
            del bill["id"]
        else:
            conn.execute(
                f"INSERT INTO expenses ({', '.join(bill)}) VALUES ({', '.join('?' * len(bill))})", tuple(bill.values())
            )
    return True


def payment_of(conn: sqlite3.Connection, bill: Any) -> list[Any]:
    """和这笔是同一次付款的全部账单，删掉的也在内。没拆开过的就是它自己。"""
    if not bill["split_of_id"]:
        return [bill]
    return conn.execute("SELECT * FROM expenses WHERE split_of_id = ? ORDER BY id", (bill["split_of_id"],)).fetchall()


def payment_cents(conn: sqlite3.Connection, bill: Any) -> int:
    """这次付款一共付了多少。拆开后又删掉的不算。"""
    left = [b for b in payment_of(conn, bill) if b["status"] != "deleted"]
    return sum(map(paid_cents, left)) if left else paid_cents(bill)


def _as_payments(bills: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """把一次付款拆出来的几笔归到一起，其余每笔自成一组，先后顺序不变。"""
    groups: dict[int, list[sqlite3.Row]] = {}
    for b in bills:
        groups.setdefault(b["split_of_id"] or b["id"], []).append(b)
    return list(groups.values())


def split_payments(
    conn: sqlite3.Connection, user_id: int, cents: int, first: str, last: str, max_id: int
) -> list[dict[str, Any]]:
    """这几天里拆开记过的付款，整单正好是这么多钱的。id 是还留着的第一笔，bill_key 是整单的。"""
    rows = conn.execute(
        """
        SELECT MIN(e.id) AS id, e.split_of_id, e.occurred_at, e.merchant, m.bill_key,
               SUM(e.amount_cents + e.refunded_cents) AS paid
        FROM expenses e JOIN expenses m ON m.id = e.split_of_id
        WHERE e.split_of_id IS NOT NULL AND e.split_of_id <= ? AND e.user_id = ? AND e.status != 'deleted'
          AND substr(e.occurred_at, 1, 10) BETWEEN ? AND ?
        GROUP BY e.split_of_id
        """,
        (max_id, user_id, first, last),
    ).fetchall()
    return [
        {**dict(r), "status": "active", "duplicate_of_id": None}
        for r in rows if cents in (r["paid"], printed_cents(r["bill_key"]))
    ]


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
    large_transfer_cents: int = LARGE_TRANSFER_CENTS,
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
        cap = max(large_transfer_cents - 1, amount_cents * 2)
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
        WHERE status = 'active' AND needs_review = 1 AND review_kind IN ('', 'category') AND split_of_id IS NULL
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
        WHERE e.user_id = ? AND ? IN (e.amount_cents, e.amount_cents + e.refunded_cents)
          AND substr(e.occurred_at, 1, 10) = ? AND e.status IN ('active', 'pending_confirm')
        ORDER BY e.id DESC LIMIT 5
        """,
        (user_id, amount_cents, occurred_at[:10]),
    ).fetchall()
    orders = split_payments(conn, user_id, amount_cents, occurred_at[:10], occurred_at[:10], max_id=2**62)
    rows += [get_expense(conn, p["id"]) for p in orders]
    return [r for r in rows if r["id"] not in exclude_ids]


# === 删除 / 恢复 / 合并 ===


def delete_expense(conn: sqlite3.Connection, expense_id: int, refund_at: str = "") -> None:
    """refund_at：是因为整笔退了才移除的，填退款的时间。和删除一步写完，撤销时才能回到原来的样子。"""
    exp = dict(get_expense(conn, expense_id))
    if exp["status"] == "deleted":
        return
    if refund_at:
        exp.update(review_kind="refund", refund_at=refund_at)
    conn.execute(
        """
        UPDATE expenses SET status = 'deleted', status_before_delete = ?, review_kind = ?, refund_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (exp["status"], exp["review_kind"], exp["refund_at"], now_cst_str(), expense_id),
    )
    asked = "(status = 'pending_confirm' OR needs_review = 1) AND review_kind = 'duplicate'"  # 后一种已经计入，只是问一句
    left = next((b for b in payment_of(conn, exp) if b["id"] != expense_id and b["status"] != "deleted"), None)
    if left:  # 同一单里还有别的商品留着：疑似和这一单重复的改为对照剩下的，不能放行，否则整单又算了一遍
        conn.execute(
            f"UPDATE expenses SET duplicate_of_id = ? WHERE duplicate_of_id = ? AND {asked}", (left["id"], expense_id)
        )
    elif exp["review_kind"] == "refund":
        # 因为整笔退款而移除的：疑似同一笔的那条不能跟着放行，否则退掉的钱又算回来了
        conn.execute(
            f"""
            UPDATE expenses SET review_kind = 'refund', refund_at = ?, updated_at = ?,
                review_reason = '疑似同一笔的那条已按全额退款移除，这条' ||
                    CASE status WHEN 'active' THEN '目前仍计入' ELSE '也没有计入' END || '，请确认是不是退了'
            WHERE duplicate_of_id = ? AND {asked}
            """,
            (exp["refund_at"], now_cst_str(), expense_id),
        )
    _release_duplicates(conn, expense_id)


def forget_expense(conn: sqlite3.Connection, expense_id: int) -> None:
    """
    整条去掉，就当没记过。只有两处用：撤销导入（同一个文件改好了还能再导入）、撤销按商品拆开（拆出来的几笔）。
    其他账单删除时都要留着，好参与去重。
    """
    _release_duplicates(conn, expense_id)
    conn.execute(
        "UPDATE inbox_rows SET outcome = 'refund_unmatched' WHERE expense_id = ? AND outcome = 'refund_matched'",
        (expense_id,),
    )
    conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))


def purge_trash(conn: sqlite3.Connection, before: str = "") -> int:
    """
    把回收站里的账单清掉，返回清了几笔。before：只清这个时间之前删的，留空就是全部。

    清掉的只是不再显示、不能恢复，行本身留着：删了它，重传有重叠的截图、再导入同一个 CSV 时，这些账又会冒出来。
    """
    return conn.execute(
        """
        UPDATE expenses SET purged_at = ?, image_path = ''
        WHERE status = 'deleted' AND purged_at = '' AND (? = '' OR updated_at < ?)
        """,
        (now_cst_str(), before, before),
    ).rowcount


def _release_duplicates(conn: sqlite3.Connection, expense_id: int) -> None:
    """因“疑似与本条重复”而挂起的账单失去了参照，必须放行计入，否则这笔支出会两头落空。"""
    conn.execute(
        """
        UPDATE expenses
        SET status = 'active', needs_review = 1, review_kind = 'released',
            review_reason = '原先疑似重复的那笔已删除，这笔已改为正式计入', updated_at = ?
        WHERE duplicate_of_id = ? AND status = 'pending_confirm' AND review_kind = 'duplicate'
        """,
        (now_cst_str(), expense_id),
    )
    # 本来就已经计入、只是问一句是不是记重了的：另一笔没了，也就不用问了
    conn.execute(
        """
        UPDATE expenses SET needs_review = 0, review_kind = '', review_reason = '', updated_at = ?
        WHERE duplicate_of_id = ? AND status = 'active' AND needs_review = 1 AND review_kind = 'duplicate'
        """,
        (now_cst_str(), expense_id),
    )


def restore_expense(conn: sqlite3.Connection, expense_id: int) -> None:
    exp = get_expense(conn, expense_id)
    if exp["status"] != "deleted":
        return
    if exp["purged_at"]:
        raise LedgerError("这笔已经从回收站里清掉了，不能再恢复，需要的话请重新记一笔", 409)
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
    paid, refunded = paid_cents(target), max(target["refunded_cents"], exp["refunded_cents"])
    if exp["source"] == "ai_image" and target["source"] in HAND_SOURCES and not target["split_of_id"]:
        # 金额与时间以平台账单为准（口头记“插排 89”，实付 89.3）
        paid = paid_cents(exp)
        if _bill_key_has_clock(exp["bill_key"]):
            updates["occurred_at"] = exp["occurred_at"]
    if refunded < paid and not target["split_of_id"]:  # 按商品拆开过的，这笔只是整单的一部分，不能照着整单改
        updates.update(amount_cents=paid - refunded, refunded_cents=refunded)
    goods: list[dict[str, Any]] = []
    if target["needs_review"] and target["review_kind"] in ("", "category"):
        # 保留方原本就分类存疑，而被合并方带有具体商品，改用后者的分类
        if exp["note"] and not target["note"]:
            updates["category_id"] = exp["category_id"]
            goods = goods_of(conn, exp)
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
    conn.execute(
        "UPDATE inbox_rows SET expense_id = ? WHERE expense_id = ? AND outcome LIKE 'refund%'", (target_id, expense_id)
    )
    if goods:
        split_bill(conn, target_id, goods)
    elif target["split_of_id"] and exp["refunded_cents"]:
        mark_refunded(conn, target, exp["refunded_cents"])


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
        # 删掉后又重新记过的，对上还留着的那笔
        "SELECT id, bill_key FROM expenses WHERE bill_key >= ? AND bill_key < ? AND id <= ? ORDER BY status = 'deleted', id",
        (prefix, prefix[:-1] + "}", max_id),
    ).fetchall():
        if r["id"] not in claimed and merchants_compatible(r["bill_key"].split("|", 3)[3], merchant):
            return r["id"]
    return None


def _day_window(occurred_at: str) -> tuple[str, str]:
    day = _parse_dt(occurred_at)
    return ((day - timedelta(days=1)).strftime("%Y-%m-%d"), (day + timedelta(days=1)).strftime("%Y-%m-%d"))


def hand_recorded_candidates(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, max_id: int
) -> list[tuple[float, sqlite3.Row]]:
    """
    同成员前后 1 天内同金额、且尚未被其他截图行对上号的人工记录，附带时间差（秒）。
    退过一部分款的，手记时填的可能是付款金额，也可能是退完剩下的，两种都认。
    用户裁定“不是重复”后（duplicate_of_id 指向它的记录为 active），该人工记录重新可被匹配。
    """
    day_min, day_max = _day_window(item.occurred_at)
    marks = ",".join("?" * len(HAND_SOURCES))
    rows = conn.execute(
        f"""
        SELECT e.id, e.occurred_at FROM expenses e
        WHERE e.user_id = ? AND e.amount_cents + e.refunded_cents IN (?, ?) AND e.status = 'active' AND e.id <= ?
          AND e.split_of_id IS NULL
          AND e.source IN ({marks})
          AND substr(e.occurred_at, 1, 10) BETWEEN ? AND ?
          AND NOT EXISTS (
              SELECT 1 FROM expenses x
              WHERE x.duplicate_of_id = e.id AND x.source = 'ai_image'
                AND x.status IN ('pending_confirm', 'deleted')
          )
        """,
        (user_id, item.amount_cents, item.net_cents, max_id, *HAND_SOURCES, day_min, day_max),
    ).fetchall()
    now_dt = _parse_dt(item.occurred_at)
    return [(abs((_parse_dt(r["occurred_at"]) - now_dt).total_seconds()), r) for r in rows]


def find_cross_screenshot_duplicate(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, max_id: int, claimed: set[int]
) -> Any | None:
    """
    同一笔消费分别出现在“订单页”和“微信/支付宝账单列表”两种截图里：金额相同，但商户一个是店名、一个是平台名，
    或其中一张没有具体时分。两边都有时分且都是同类名称（如午晚餐同额）则视为两笔独立消费。
    """
    day_min, day_max = _day_window(item.occurred_at)
    rows = conn.execute(
        """
        SELECT id, occurred_at, merchant, bill_key, status, duplicate_of_id FROM expenses
        WHERE user_id = ? AND amount_cents + refunded_cents = ? AND source = 'ai_image' AND id <= ?
          AND split_of_id IS NULL
          AND substr(occurred_at, 1, 10) BETWEEN ? AND ?
          AND (status IN ('active', 'pending_confirm') OR (status = 'deleted' AND duplicate_of_id IS NOT NULL))
        ORDER BY id DESC
        """,
        (user_id, item.amount_cents, max_id, day_min, day_max),
    ).fetchall()
    new_generic = is_generic_merchant(item.merchant)
    orders = split_payments(conn, user_id, item.amount_cents, day_min, day_max, max_id)
    for r in sorted([dict(r) for r in rows] + orders, key=lambda r: -r["id"]):
        key = r.get("split_of_id") or r["id"]
        if key in claimed:
            continue
        platform_vs_shop = is_generic_merchant(r["merchant"]) != new_generic
        if item.has_clock and _bill_key_has_clock(r["bill_key"]):
            gap = abs((_parse_dt(r["occurred_at"]) - _parse_dt(item.occurred_at)).total_seconds())
            same = platform_vs_shop and gap <= 600
        else:
            same = platform_vs_shop or merchants_compatible(r["merchant"], item.merchant)
        if not same:
            continue
        claimed.add(key)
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


# === 退款 ===


def money(cents: int) -> str:
    return f"¥{cents / 100:,.2f}"


def correct_expense(conn: sqlite3.Connection, expense_id: int, item: ParsedBillItem) -> None:
    """按重新识别出的样子改金额和日期。"""
    bill = get_expense(conn, expense_id)
    refunded = max(bill["refunded_cents"], item.refunded_cents)
    if refunded >= item.amount_cents:
        refunded = item.refunded_cents
    occurred_at = item.occurred_at if item.has_clock else item.occurred_at[:10] + bill["occurred_at"][10:]
    conn.execute(
        "UPDATE expenses SET amount_cents = ?, refunded_cents = ?, occurred_at = ?, updated_at = ? WHERE id = ?",
        (item.amount_cents - refunded, refunded, occurred_at, now_cst_str(), expense_id),
    )


def refund_candidates(conn: sqlite3.Connection, user_id: int, item: ParsedBillItem) -> list[sqlite3.Row]:
    """没配上的退款可能退的是哪几笔，由人来选。最像的排前面。"""
    since = (_parse_dt(item.occurred_at) - timedelta(days=REFUND_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    rows = conn.execute(
        EXPENSE_SELECT + """
        WHERE e.status = 'active' AND substr(e.occurred_at, 1, 10) BETWEEN ? AND ?
          AND (e.amount_cents + e.refunded_cents >= ? OR order_cents >= ?)
        ORDER BY e.occurred_at DESC, e.id DESC
        """,
        (since, item.occurred_at[:10], item.amount_cents, item.amount_cents),
    ).fetchall()
    rows.sort(key=lambda b: (not _same_shop(b, item), b["user_id"] != user_id))
    return rows[:30]


def assign_refund(conn: sqlite3.Connection, expense_id: int, item: ParsedBillItem) -> None:
    """人指明了退的是哪笔账：从里面扣掉，整笔都退了的就移除。"""
    bill = get_expense(conn, expense_id)
    if bill["status"] != "active":
        raise LedgerError("这笔现在没有计入总支出，请换一笔", 409)
    order = [b for b in payment_of(conn, bill) if b["status"] == "active"]
    if item.amount_cents > max(paid_cents(bill), sum(map(paid_cents, order))):
        raise LedgerError("退的钱比这笔当初付的还多，应该不是它")
    if unexplained_refund(conn, bill) >= item.amount_cents:
        return  # 之前已经手动填过这笔退款了
    total = bill["refunded_cents"] + item.amount_cents
    if total < paid_cents(bill):
        deduct_refund(conn, bill, total, _printed_on(bill))
        return
    # 比这一笔还多的，是连同一单里别的商品一起退了
    left = sum(b["amount_cents"] for b in order) - item.amount_cents
    gone = [bill] if item.amount_cents <= paid_cents(bill) else order if left <= 0 else []
    if not gone and not _spread_refund(conn, order, item.amount_cents):
        gone = order
    for b in gone:
        delete_expense(conn, b["id"], refund_at=item.occurred_at[:16])


def follow_merge(conn: sqlite3.Connection, expense_id: int) -> sqlite3.Row:
    """
    这笔账要是并到别的账单上了，找到最后留下的那笔（那笔也可能后来又删了）。
    按商品拆开过、这笔删了而同一单里别的还在的，给出还在的那笔。
    """
    seen: set[int] = set()
    while True:
        seen.add(expense_id)
        bill = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
        merged_into = bill["duplicate_of_id"] if bill["status"] == "deleted" else None
        if merged_into is None or merged_into in seen:
            if bill["status"] != "deleted":
                return bill
            return next((b for b in payment_of(conn, bill) if b["status"] != "deleted"), bill)
        expense_id = merged_into


def printed_cents(bill_key: str) -> int:
    """截图上印着的金额；不是截图来的账单返回 0。"""
    return int(bill_key.split("|", 3)[2]) if bill_key else 0


def _printed_on(bill: sqlite3.Row) -> int:
    """截图上印着的这笔的金额。拆开过的，印着的是整单的，和这一笔没法比，当作没有。"""
    return 0 if bill["split_of_id"] else printed_cents(bill["bill_key"])


def deduct_refund(conn: sqlite3.Connection, bill: sqlite3.Row, total: int, printed: int, reason: str = "") -> None:
    """把这笔账一共退了多少改成 total（小于当初付的），从计入的金额里扣掉。reason 不为空时请人确认。"""
    amount = paid_cents(bill) - total
    if not bill["refunded_cents"] and printed - bill["amount_cents"] == total:
        # 旧版没有地方填退款，只能直接把金额改小：钱已经减过了，补记上退款就行
        amount, reason = bill["amount_cents"], ""
    updates: dict[str, Any] = {"amount_cents": amount, "refunded_cents": total, "updated_at": now_cst_str()}
    if reason and bill["needs_review"]:  # 原来就有话要问的，两件事一起问
        updates["review_reason"] = "；".join(filter(None, (bill["review_reason"], reason)))
    elif reason:
        updates.update(needs_review=1, review_kind="partial_refund", review_reason=reason)
    columns = ", ".join(f"{c} = ?" for c in updates)
    conn.execute(f"UPDATE expenses SET {columns} WHERE id = ?", (*updates.values(), bill["id"]))


def _spread_refund(conn: sqlite3.Connection, bills: list[sqlite3.Row], cents: int, reason: str = "") -> bool:
    """一单退了一部分，又说不清退的是哪几样：按各笔的金额分摊着扣。只在第一笔上问。返回扣没扣成。"""
    amounts = [b["amount_cents"] for b in bills]
    if cents >= sum(amounts) or 0 in (kept := share_out(sum(amounts) - cents, amounts)):
        return False
    for i, (b, left) in enumerate(zip(bills, kept)):
        deduct_refund(conn, b, paid_cents(b) - left, 0, reason if i == 0 else "")
    return True


def _take_back(conn: sqlite3.Connection, bills: list[sqlite3.Row], cents: int, at: str, what: str) -> bool:
    """从一次付款（拆成的几笔）里扣掉退款。正好等于其中一笔的，就是那几样退了。"""
    exact = [b for b in bills if b["amount_cents"] == cents]
    if exact and len(bills) > 1:
        _ask_if_refunded(conn, exact[0], at, what, sure=True)
        return True
    return _spread_refund(conn, bills, cents, f"{what}，说不清是哪几样，已按金额分摊扣掉，请确认")


def mark_refunded(conn: sqlite3.Connection, bill: sqlite3.Row, refunded_cents: int) -> bool:
    """原消费行上标着这一单已经退了多少，而这一单是拆开记的。"""
    order = payment_of(conn, bill)
    more = refunded_cents - returned_cents(order)
    if more <= 0:
        return False
    what = f"账单上标着这一单已退款 {money(refunded_cents)}"
    return _take_back(conn, [b for b in order if b["status"] == "active"], more, bill["occurred_at"][:16], what)


def apply_refund_mark(conn: sqlite3.Connection, expense_id: int, item: ParsedBillItem) -> bool:
    """之前记过的那行消费，这次截图上标着“已退款(¥x)”：把退掉的从那笔账里扣出来。"""
    bill = follow_merge(conn, expense_id)
    if bill["split_of_id"]:
        return mark_refunded(conn, bill, item.refunded_cents)
    if bill["status"] == "deleted" or not bill["refunded_cents"] < item.refunded_cents < paid_cents(bill):
        return False
    reason = f"账单上标着已退款 {money(item.refunded_cents)}，已从这笔 {money(paid_cents(bill))} 里扣掉，请确认"
    deduct_refund(conn, bill, item.refunded_cents, item.amount_cents, reason)
    return True


def returned_cents(order: list[Any]) -> int:
    """一次付款里一共退了多少。拆开过的，其中一笔整笔退了、移出去的也算。"""
    gone = [b for b in order if len(order) > 1 and b["review_kind"] == "refund" and b["status"] != "active"]
    return sum(b["refunded_cents"] for b in order) + sum(b["amount_cents"] for b in gone)


def unexplained_refund(conn: sqlite3.Connection, bill: Any) -> int:
    """这次付款的退款里，有多少还没对上具体哪一行退款到账：手动填的，或者原消费行上标着的。"""
    order = payment_of(conn, bill)
    marks = ", ".join("?" * len(order))
    rows = conn.execute(
        f"SELECT bill_key FROM inbox_rows WHERE expense_id IN ({marks}) AND outcome = 'refund_matched'",
        [b["id"] for b in order],
    ).fetchall()
    return returned_cents(order) - sum(printed_cents(r["bill_key"]) for r in rows)


def settle_refund(
    conn: sqlite3.Connection,
    user_id: int,
    item: ParsedBillItem,
    max_row_id: int,
    claimed: set[int],
    recorded_id: int | None = None,
) -> tuple[str, int | None]:
    """
    截图里出现一行退款时，落到当初那笔消费上，否则退掉的钱会一直留在总支出里。返回 (处理结果, 账单 ID)。

    - 全退了：先移出总额等人确认；只有金额对得上（原账单没写商户等）且唯一的，仍计入、只提示核对；
    - 退了一部分：同一家店、付的比退的多，而且只有一笔符合，才从那笔里扣掉，并请人确认；
    - 都不是就不猜，留在识别记录里，由人指明是哪一笔。

    recorded_id：标着“已全额退款”的原消费行，之前已经记成了哪笔账。
    max_row_id、claimed：同一张图里两行一样的退款是退了两次，不能互相抵掉，只和之前的识别记录比。
    """
    past = _past_refunds(conn, user_id, item)
    first, last = _day_window(item.occurred_at)
    when = item.occurred_at[: 16 if item.has_clock else 10]
    for r in past:
        # 一张图写了几点几分、另一张只有日期的，前后差一天以内就算同一行
        same = r["when"] == when or (len(r["when"]) != len(when) and first <= r["when"][:10] <= last)
        if same and r["id"] <= max_row_id and r["id"] not in claimed:
            claimed.add(r["id"])
            return "overlap", r["expense_id"]
    old = conn.execute(
        """
        SELECT id FROM expenses e
        WHERE user_id = ? AND refund_at = ? AND ? IN (amount_cents, amount_cents + refunded_cents)
          AND NOT EXISTS (SELECT 1 FROM inbox_rows r WHERE r.expense_id = e.id AND r.outcome = 'refund_matched')
        """,
        (user_id, item.occurred_at[:16], item.amount_cents),
    ).fetchone()
    if old:  # 旧版处理过的退款没有识别记录，只在账单上留了时间
        return "overlap", old["id"]
    return (_settle_voided(conn, user_id, item, past, recorded_id) if item.voided
            else _settle_arrival(conn, user_id, item, past))


def _past_refunds(conn: sqlite3.Connection, user_id: int, item: ParsedBillItem) -> list[dict[str, Any]]:
    """识别记录里同一家店、同一金额的退款行，按时间先后。voided：是标着“已全额退款”的原消费行，不是退款到账的那行。"""
    around = timedelta(days=REFUND_LOOKBACK_DAYS)
    day = _parse_dt(item.occurred_at)
    found = []
    for r in conn.execute(
        """
        SELECT id, bill_key, item_json, outcome, expense_id FROM inbox_rows
        WHERE outcome LIKE 'refund%' AND bill_key >= ? AND bill_key < ?
        """,
        (f"{user_id}|{day - around:%Y-%m-%d}", f"{user_id}|{day + around:%Y-%m-%d}~"),
    ).fetchall():
        _, when, cents, merchant = r["bill_key"].split("|", 3)
        if int(cents) == item.amount_cents and merchants_compatible(merchant, item.merchant):
            voided = json.loads(r["item_json"])["refunded_cents"] == item.amount_cents
            found.append({**dict(r), "when": when, "voided": voided})
    return sorted(found, key=lambda r: (r["when"], r["id"]))


# 微信里一次全额退款会显示两行：原来那行消费标上“已全额退款”，另外还有一行退款到账。
# 说的是同一笔退款，先处理了哪行，另一行就记成 refund_seen，不能再去找别的账单扣。


def _settle_voided(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, past: list[dict[str, Any]], recorded_id: int | None
) -> tuple[str, int | None]:
    """标着“已全额退款”的原消费行。时间就是付款时间，所以只看前后一天。"""
    first, last = _day_window(item.occurred_at)
    paired = {r["expense_id"] for r in past if r["voided"] and r["expense_id"]}
    arrivals = [
        r for r in past
        if not r["voided"] and r["outcome"] != "refund_seen" and r["expense_id"] not in paired
        and r["when"][:10] >= item.occurred_at[:10]
    ]
    what = f"账单上这笔 {money(item.amount_cents)} 标着已全额退款"

    if recorded_id:
        bill = follow_merge(conn, recorded_id)
        if bill["status"] == "pending_confirm" and bill["review_kind"] == "duplicate":
            # 这一行正挂着没算，计入总额的是它疑似重复的那笔
            twin = follow_merge(conn, bill["duplicate_of_id"])
            bill = bill if twin["status"] == "deleted" else twin
        order = payment_of(conn, bill)
        if {r["expense_id"] for r in arrivals} & {b["id"] for b in order}:
            return "refund_seen", bill["id"]
        if bill["status"] == "deleted" or bill["refund_at"]:
            return "refunded", bill["id"]
        for b in order:
            if b["status"] != "deleted" and not b["refund_at"]:
                _ask_if_refunded(conn, b, item.occurred_at, what, sure=True)
        return "refund_matched", bill["id"]

    for r in arrivals:
        if r["outcome"] == "refund_unmatched":
            conn.execute("UPDATE inbox_rows SET outcome = 'refund_seen' WHERE id = ?", (r["id"],))
            return "refunded", None
        bill = conn.execute("SELECT occurred_at FROM expenses WHERE id = ?", (r["expense_id"],)).fetchone()
        if bill and first <= bill["occurred_at"][:10] <= last:
            return "refund_seen", r["expense_id"]

    def gap(bill: sqlite3.Row) -> float:
        return abs((_parse_dt(bill["occurred_at"]) - _parse_dt(item.occurred_at)).total_seconds())

    nearby = _bills_between(conn, user_id, first, last)
    clocked = {b["split_of_id"] or b["id"] for b in nearby if _bill_key_has_clock(b["bill_key"])}
    near = [
        b for b in nearby
        # 两边都有几点几分却差得远，是另一笔同样金额的消费
        if b["status"] == "active"
        and (gap(b) <= 600 or not (item.has_clock and (b["split_of_id"] or b["id"]) in clocked))
    ]
    bill = _refunded_in_full(conn, sorted(near, key=gap), item, what)
    return ("refund_matched", bill["id"]) if bill else ("refunded", None)


def _settle_arrival(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, past: list[dict[str, Any]]
) -> tuple[str, int | None]:
    """退款到账的那一行。只知道是哪家店、退了多少，要往前找是哪笔消费。"""
    amount, minute, day = item.amount_cents, item.occurred_at[:16], item.occurred_at[:10]
    before = [r for r in past if r["when"][:10] <= day]
    paired = [r["expense_id"] for r in before if not r["voided"] and r["outcome"] == "refund_seen"]
    for r in before:
        if r["voided"] and r["outcome"] != "refund_seen":
            if r["expense_id"] not in paired:
                return "refund_seen", r["expense_id"]
            paired.remove(r["expense_id"])

    since = (_parse_dt(item.occurred_at) - timedelta(days=REFUND_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    # 手记的时间不一定准，所以当天的都算；退款之前的、离得近的优先
    bills = sorted(_bills_between(conn, user_id, since, day), key=lambda b: b["occurred_at"][:16] > minute)
    for b in bills:
        if (b["refunded_cents"] or b["split_of_id"]) and _same_shop(b, item) and unexplained_refund(conn, b) == amount:
            return "refund_matched", b["id"]  # 原消费行上就标着，或者手动填过
    bills = [b for b in bills if b["status"] == "active"]
    if bill := _refunded_in_full(conn, bills, item, f"{minute} 有同额 {money(amount)} 退款"):
        return "refund_matched", bill["id"]

    # 综合平台上能买好几家的东西，只凭平台名看不出退的是哪一笔
    bigger = [
        order for order in _as_payments(bills)
        if sum(b["amount_cents"] for b in order) > amount and _same_shop(order[0], item)
        and not is_generic_merchant(order[0]["merchant"]) and not is_generic_merchant(item.merchant)
    ]
    if len(bigger) != 1:
        return "refund_unmatched", None
    bill = min(bigger[0], key=lambda b: b["id"])
    if bill["split_of_id"] and unexplained_refund(conn, bill) < amount:
        if not _take_back(conn, bigger[0], amount, item.occurred_at, f"{minute} 这一单退了 {money(amount)}"):
            return "refund_unmatched", None
    elif unexplained_refund(conn, bill) < amount:
        reason = f"{minute} 退了 {money(amount)}，已从这笔 {money(paid_cents(bill))} 里扣掉，请确认"
        deduct_refund(conn, bill, bill["refunded_cents"] + amount, _printed_on(bill), reason)
    return "refund_matched", bill["id"]


def _bills_between(conn: sqlite3.Connection, user_id: int, first: str, last: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM expenses
        WHERE user_id = ? AND status != 'deleted' AND substr(occurred_at, 1, 10) BETWEEN ? AND ?
        ORDER BY occurred_at DESC, id DESC
        """,
        (user_id, first, last),
    ).fetchall()


def _same_shop(bill: sqlite3.Row, item: ParsedBillItem) -> bool:
    named = merchant_core(bill["merchant"]) and merchant_core(item.merchant)
    return bool(named) and merchants_compatible(bill["merchant"], item.merchant)


def _refunded_in_full(
    conn: sqlite3.Connection, bills: list[sqlite3.Row], item: ParsedBillItem, what: str
) -> sqlite3.Row | None:
    """在这些账单里找整笔退掉的那笔，找到就请人确认。bills 里最可能的排在前面；问过一次的不再问。"""
    orders = _as_payments(bills)
    if not item.voided:  # 退款到账的，还可能只是一单里的某一样
        orders = [[b] for b in bills] + [order for order in orders if len(order) > 1]
    equal = [
        order for order in orders
        if item.amount_cents in (sum(b["amount_cents"] for b in order), sum(map(paid_cents, order)))
        and not any(b["refund_at"] for b in order)
    ]
    same_shop = [order for order in equal if _same_shop(order[0], item)]
    unclear = [o for o in equal if is_generic_merchant(item.merchant) or is_generic_merchant(o[0]["merchant"])]
    if not same_shop and len(unclear) != 1:
        return None
    order = (same_shop or unclear)[0]
    for b in order:
        _ask_if_refunded(conn, b, item.occurred_at, what, sure=bool(same_shop))
    return min(order, key=lambda b: b["id"])


def _ask_if_refunded(conn: sqlite3.Connection, bill: sqlite3.Row, at: str, what: str, sure: bool) -> None:
    ask = "已暂时移出总支出，请确认是不是退了" if sure else "请确认是否就是这笔（目前仍计入）"
    conn.execute(
        """
        UPDATE expenses
        SET status = ?, needs_review = 1, review_kind = 'refund', review_reason = ?, refund_at = ?, updated_at = ?
        WHERE id = ?
        """,
        ("pending_confirm" if sure else "active", f"{what}，{ask}", at[:16], now_cst_str(), bill["id"]),
    )
