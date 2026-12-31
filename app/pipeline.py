from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Coroutine

from app.ai import AIUnavailableError, ParsedBillItem, default_category_name, parse_voice_with_ai, parse_with_ai
from app.auth import Actor
from app.config import Settings
from app.db import CST, Database, now_cst_str
from app.ledger import (
    LARGE_TRANSFER_CENTS,
    active_category_id,
    apply_refund_mark,
    find_cross_screenshot_duplicate,
    find_overlapping_rows,
    follow_merge,
    hand_recorded_candidates,
    is_family_transfer,
    is_personal_payee,
    make_bill_key,
    mark_refunded,
    match_merchant_rule,
    merchants_compatible,
    money,
    payment_cents,
    payment_of,
    settle_refund,
    split_payments,
)

logger = logging.getLogger("jizhang.pipeline")

IMAGE_CONCURRENCY = 3
MAX_RETRY_BACKOFF_SECONDS = 6 * 3600
MAX_RETRIES = 30  # 退避封顶 6 小时，30 次约覆盖一周的断网/欠费

MODEL_ACTOR = Actor("system", "自动识别")

# 识别出的每一行最后怎么处理的（inbox_rows.outcome）。网页和助理看到的就是这里的说法
OUTCOMES = {
    "recorded": "记了一笔",
    "differs": "重新识别的结果和记下的不一样",
    "missing": "上次记的，重新识别时没再认出这一行",
    "overlap": "之前处理过，没有重复记",
    "income": "收入，不算支出",
    "repayment": "还款、提现或理财，不算支出",
    "family": "家里人之间转账，不算支出",
    "refund_matched": "退款，已对应到当初那笔账",
    "refund_seen": "和另一行说的是同一笔退款",
    "refund_unmatched": "退款，没找到是哪一笔",
    "refunded": "买了又全退了",
    "unconfirmed": "确认入账时没有这一笔，没有自动记",
}
# 已经动过账的行，重新识别时不能推倒重来
_SETTLED = ("recorded", "differs", "missing", "refund_matched")

_COUNTED_AS = {
    "recorded": ("inserted_count",),
    "differs": ("inserted_count",),
    "missing": ("inserted_count",),
    "overlap": ("skipped_overlap",),
    "refund_matched": ("refunds_matched",),
    "refund_unmatched": ("refunds_unmatched", "skipped_non_expense"),
}

EMPTY_SUMMARY = {
    "inserted_count": 0,
    "skipped_non_expense": 0,
    "skipped_overlap": 0,
    "flagged_review": 0,
    "refunds_matched": 0,
    "refunds_unmatched": 0,
    "split_orders": 0,  # 一单里有几类商品、拆成了几笔的，有几单
}


def family_aliases(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    """家里人在微信、支付宝里可能出现的所有名字，转给这些名字的钱算内部互转。停用的人也算，旧截图里还会有。"""
    aliases = list(settings.couple_aliases)
    for row in conn.execute("SELECT name, payment_aliases FROM users ORDER BY id").fetchall():
        aliases += [row["name"], *json.loads(row["payment_aliases"] or "[]")]
    return list(dict.fromkeys(a for a in aliases if a))


def ingest_parsed_items(
    conn: sqlite3.Connection,
    settings: Settings,
    job: sqlite3.Row,
    file_index: int | None,
    items: list[ParsedBillItem],
) -> dict[str, Any]:
    """
    把“同一张截图”或“同一句话”识别出的账单按确定性规则落库，在调用方事务内执行。每一行怎么处理的都记进 inbox_rows。

    file_index：任务里的第几张图。一句话，或者条目来自多张图却分不清出自哪张时为 None；
    后一种情况下，批内完全相同的行按重叠行丢弃。
    """
    now, user_id = now_cst_str(), job["user_id"]
    files = json.loads(job["files_json"] or "[]")
    from_image = job["input_type"] == "images"
    image_path = files[file_index]["rel_path"] if (from_image and file_index is not None) else ""
    summary: dict[str, Any] = {**EMPTY_SUMMARY, "inserted_ids": []}

    def keep(item: ParsedBillItem, outcome: str, expense_id: int | None = None) -> None:
        conn.execute(
            """
            INSERT INTO inbox_rows (inbox_job_id, file_index, bill_key, item_json, outcome, expense_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (job["id"], file_index, _key(user_id, item), _item_json(item), outcome, expense_id, now),
        )
        for name in _COUNTED_AS.get(outcome, ("skipped_non_expense",)):
            summary[name] += 1

    # Step 0: 重新识别的图，先和上次的结果对照，只处理剩下的行
    items, batch_rows = _compare_with_last_time(conn, job, file_index, items)
    claimed = {eid for eid, _ in batch_rows}
    # 本人核对过才入账的录音：重新识别多听出来的，可能正是当时去掉的，不能自己动账，留在识别记录里由人决定
    confirmed = file_index is not None and files[file_index].get("confirmed")
    # 只与本批之前已有的记录比对，本批内部的重复单独处理
    baseline_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM expenses").fetchone()[0]
    last_row_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM inbox_rows").fetchone()[0]
    aliases = family_aliases(conn, settings)

    # Step 1: 过滤非消费与家庭内部互转；退款留到最后与原消费配对
    refunds: list[tuple[ParsedBillItem, int | None]] = []
    candidates: list[ParsedBillItem] = []
    for item in items:
        if item.tx_type in ("income", "repayment"):
            keep(item, item.tx_type)
            continue
        if item.parts and not from_image:
            item = replace(item, parts=[])  # 一句话里说了好几样的，本来就该是分开的几行
        if item.tx_type == "transfer" and is_family_transfer(item.merchant, aliases):
            keep(item, "family")
            continue
        if item.voided and not from_image:
            item = replace(item, refunded_cents=0)  # 一句话里没有“原消费行”，说的就是退款这件事
        if confirmed:
            keep(item, "refund_unmatched" if item.tx_type == "refund" else "unconfirmed")
            continue
        # Step 2: 连续滚动截图的重叠行去重（仅限截图来源）
        seen_id = None
        if from_image and (item.tx_type != "refund" or item.voided):
            seen_id = find_overlapping_rows(conn, _key(user_id, item), baseline_id, claimed)
            if seen_id is not None:
                claimed.add(seen_id)
        if item.tx_type == "refund":
            refunds.append((item, seen_id))
        elif seen_id is not None:
            keep(item, "overlap", seen_id)
            apply_refund_mark(conn, seen_id, item)
        else:
            candidates.append(item)

    # Step 3: “先手记、后补截图”撞车配对。按时间差从小到大一对一分配：一笔手记只能抵一行截图
    hand_match: dict[int, sqlite3.Row] = {}
    if from_image:
        pairs = [
            (gap, idx, row)
            for idx, item in enumerate(candidates)
            for gap, row in hand_recorded_candidates(conn, user_id, item, baseline_id)
        ]
        taken: set[int] = set()
        for _, idx, row in sorted(pairs, key=lambda p: (p[0], p[1])):
            if idx not in hand_match and row["id"] not in taken:
                hand_match[idx] = row
                taken.add(row["id"])

    for idx, item in enumerate(candidates):
        # Step 4: 熟店/收款人记忆
        category_id, note, rule = classify(conn, item)
        confidence, reason = ("high", "") if rule else (item.confidence, item.low_confidence_reason)

        # Step 5: 分级定状态。拿不准“该不该计入” -> 挂起；只是“分类拿不准” -> 先计入再打问号
        status, kind, duplicate_of_id = "active", "", None
        amount_text = money(item.amount_cents)
        twin = next(
            (
                (rid, other)
                for rid, other in batch_rows
                if from_image
                and other.amount_cents == item.amount_cents
                and item.has_clock
                and other.has_clock
                and other.occurred_at[:16] == item.occurred_at[:16]
                and merchants_compatible(other.merchant, item.merchant)
            ),
            None,
        )
        if twin and file_index is None:
            keep(item, "overlap", twin[0])
            continue
        large_transfer = item.amount_cents >= settings.large_transfer_cents and (
            item.tx_type == "transfer" or is_personal_payee(item.merchant)
        )

        if idx in hand_match:
            target = hand_match[idx]
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", target["id"]
            reason = f"疑似与 {target['occurred_at'][:16]} 已记的 {amount_text} 重复，暂未重复计入"
        elif twin:
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", twin[0]
            reason = f"同一张截图里有两行完全相同的 {amount_text}，请确认是不是真的付了两次"
        elif from_image and (
            other := find_cross_screenshot_duplicate(conn, user_id, item, baseline_id, claimed)
        ):
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", other["id"]
            reason = f"疑似与另一张截图里 {other['occurred_at'][:16]} 的 {amount_text} 是同一笔，暂未重复计入"
        elif from_image and large_transfer and not (rule and rule["origin"] == "user"):
            status, kind = "pending_confirm", "transfer"
            reason = "大额个人转账/红包，请确认是否计入家庭支出"
        elif not from_image and (same := _same_day_same_category(conn, user_id, item, category_id, baseline_id)):
            # 一句话是人主动说的，默认计入，只提示一下
            kind, duplicate_of_id = "duplicate", same["id"]
            reason = f"当天 {same['occurred_at'][11:16]} 已有一笔同类 {amount_text}，请确认是否重复（目前两笔都已计入）"
        elif confidence == "low":
            kind = "category"
            reason = reason or "缺少商品明细或陌生收款方，请顺手核对分类"
        else:
            reason = ""
        if item.parts and status != "active":
            reason += f"。要是计入，会按商品拆成 {len(item.parts)} 类"

        review = dict(
            status=status, needs_review=1 if kind else 0, review_kind=kind, review_reason=reason,
            duplicate_of_id=duplicate_of_id,
        )
        ids = insert_payment(conn, job, image_path, item, category_id, note, **review)
        summary["split_orders"] += len(ids) > 1
        keep(item, "recorded", ids[0])
        batch_rows.append((ids[0], item))
        summary["inserted_ids"] += ids
        # 一单里退了一部分的，拆开后说不清退的是哪几样，也要问，见 ledger.mark_refunded()
        summary["flagged_review"] += 1 if kind or (item.refunded_cents and len(ids) > 1) else 0

    # Step 6: 退款不单独记账，但要落到当初那笔消费上。先看原消费行，再看退款到账的那行，都按时间先后
    seen_refunds: set[int] = set()
    for item, recorded_id in sorted(refunds, key=lambda r: (not r[0].voided, r[0].occurred_at)):
        outcome, expense_id = settle_refund(conn, user_id, item, last_row_id, seen_refunds, recorded_id)
        keep(item, outcome, expense_id)

    return summary


def _key(user_id: int, item: ParsedBillItem) -> str:
    return make_bill_key(user_id, item.occurred_at, item.has_clock, item.amount_cents, item.merchant)


def _item_json(item: ParsedBillItem) -> str:
    return json.dumps(asdict(item), ensure_ascii=False)


def row_item(row: sqlite3.Row) -> ParsedBillItem:
    return ParsedBillItem(**json.loads(row["item_json"]))


def preview_classify(conn: sqlite3.Connection, item: ParsedBillItem) -> tuple[int, str, str]:
    """预览阶段只读归类（不累加商户规则命中次数），返回 (分类 ID, 分类名, 备注)。"""
    cats = conn.execute("SELECT id, name FROM categories WHERE is_active = 1 ORDER BY sort_order, id").fetchall()
    by_id = {r["id"]: r["name"] for r in cats}
    category_id = active_category_id(conn, item.category_name)
    if category_id is None:
        category_id = active_category_id(conn, default_category_name([r["name"] for r in cats]))
    if item.parts:
        return category_id, by_id[category_id], item.note
    rule = match_merchant_rule(conn, item.merchant, item.note, item.amount_cents)
    if rule and rule["origin"] != "user":
        bounded = rule["min_amount_cents"] is not None or rule["max_amount_cents"] is not None
        if item.note and item.confidence == "high" and not bounded:
            rule = None
    if not rule:
        return category_id, by_id[category_id], item.note
    cid = rule["category_id"] if rule["category_id"] in by_id else category_id
    return cid, by_id[cid], item.note or rule["default_note"]


def always_applies(rule: dict[str, Any]) -> bool:
    """
    人教过的规则一定照办。内置品牌规则只在“看不出买了什么”时兜底：山姆买的奶粉应归孩子，不能因为是山姆就归吃喝；
    但带金额区间的（小额物业=停车费）是 AI 不掌握的经验，也始终生效。
    """
    return rule["origin"] == "user" or rule["min_amount_cents"] is not None or rule["max_amount_cents"] is not None


def classify(conn: sqlite3.Connection, item: ParsedBillItem) -> tuple[int, str, dict[str, Any] | None]:
    """这一行该归到哪个分类，返回 (分类 ID, 备注, 用上的商户规则)。"""
    category_id = active_category_id(conn, item.category_name)  # 识别之后分类可能停用了，不能再往里记
    if category_id is None:
        names = conn.execute("SELECT name FROM categories WHERE is_active = 1 ORDER BY sort_order, id").fetchall()
        category_id = active_category_id(conn, default_category_name([r["name"] for r in names]))
    if item.parts:
        return category_id, item.note, None  # 看得清买了哪几类东西，就按商品分，不按店名归到一类
    rule = match_merchant_rule(conn, item.merchant, item.note, item.amount_cents)
    if rule and not always_applies(rule) and item.note and item.confidence == "high":
        rule = None
    if not rule:
        return category_id, item.note, None
    conn.execute("UPDATE merchant_rules SET hit_count = hit_count + 1 WHERE id = ?", (rule["id"],))
    return rule["category_id"], item.note or rule["default_note"], rule


def insert_expense(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    image_path: str,
    item: ParsedBillItem,
    category_id: int,
    note: str,
    **review: Any,
) -> int:
    """把识别出的一行记成账单。review 是状态和要问人的事，不传就是直接计入。"""
    now, from_image = now_cst_str(), job["input_type"] == "images"
    source = {"images": "ai_image", "voice": "ai_voice"}.get(job["input_type"], "ai_text")
    values = {
        "user_id": job["user_id"],
        "amount_cents": item.net_cents,
        "refunded_cents": item.refunded_cents,
        "occurred_at": item.occurred_at,
        "category_id": category_id,
        "merchant": item.merchant,
        "note": note,
        "raw_excerpt": item.raw_excerpt,
        "source": source,
        "inbox_job_id": job["id"],
        "image_path": image_path,
        "bill_key": _key(job["user_id"], item) if from_image else "",
        **review,
        "created_at": now,
        "updated_at": now,
    }
    sql = f"INSERT INTO expenses ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})"
    return conn.execute(sql, tuple(values.values())).lastrowid


def insert_payment(
    conn: sqlite3.Connection, job: sqlite3.Row, image_path: str, item: ParsedBillItem, category_id: int, note: str, **review: Any
) -> list[int]:
    """
    把识别出的一行（一次付款）记进账本，返回账单编号。一单里有几类商品的，每类记一笔，见 ledger.py「一单里有几类商品」。

    还挂着的先不拆，等人确认了要计入再拆，见 main.api_expense_resolve()。
    """
    if not item.parts or review.get("status", "active") != "active":
        return [insert_expense(conn, job, image_path, item, category_id, note, **review)]
    ids: list[int] = []
    for part in item.parts:
        one = replace(item, amount_cents=part["amount_cents"], refunded_cents=0)
        first = {**review, "bill_key": _key(job["user_id"], item)}
        ids.append(insert_expense(
            conn, job, image_path, one, active_category_id(conn, part["category_name"]) or category_id,
            part["note"] or item.note, **({"bill_key": "", "split_of_id": ids[0]} if ids else first),
        ))
        conn.execute("UPDATE expenses SET split_of_id = ? WHERE id = ?", (ids[0], ids[0]))
    if item.refunded_cents:
        mark_refunded(conn, conn.execute("SELECT * FROM expenses WHERE id = ?", (ids[0],)).fetchone(), item.refunded_cents)
    return ids


def _same_day_same_category(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, category_id: int, max_id: int
) -> Any | None:
    day = item.occurred_at[:10]
    same = conn.execute(
        """
        SELECT id, occurred_at FROM expenses
        WHERE user_id = ? AND ? IN (amount_cents, amount_cents + refunded_cents) AND category_id = ?
          AND status = 'active' AND substr(occurred_at, 1, 10) = ? AND id <= ?
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, item.amount_cents, category_id, day, max_id),
    ).fetchone()
    return same or next(  # 按商品拆开记的，说的可能是整单
        (
            order for order in split_payments(conn, user_id, item.amount_cents, day, day, max_id)
            if any(b["category_id"] == category_id for b in payment_of(conn, order))
        ),
        None,
    )


# === 重新识别 ===


def _compare_with_last_time(
    conn: sqlite3.Connection, job: sqlite3.Row, file_index: int | None, items: list[ParsedBillItem]
) -> tuple[list[ParsedBillItem], list[tuple[int, ParsedBillItem]]]:
    """
    同一张图再识别一遍时，和上次的结果逐行对照。返回 (还要接着处理的行, 已经对上的 (账单 ID, 行))。

    上次就记对了的不动，漏掉的会接着往下处理、补记进来；金额或日期和上次不一样的不直接改，记成 differs 由人决定。
    上次记了、这次没认出来的记成 missing，也不删。上次没记成账的行则重新判断一遍。
    """
    if not items:
        return [], []  # 什么都没认出来，多半是这次没看清，上次的结果都留着
    marks = ", ".join("?" * len(_SETTLED))
    # 早先的一版清理回收站时会把账单整条删掉，那些行已经没有账单可以对照，也重新判断
    conn.execute(
        f"""
        DELETE FROM inbox_rows WHERE inbox_job_id = ? AND file_index IS ?
          AND (outcome NOT IN ({marks}) OR (expense_id IS NULL AND outcome != 'refund_matched'))
        """,
        (job["id"], file_index, *_SETTLED),
    )
    # 没标出自哪张图的旧行也拿来对照，对上了就归到这张图
    last = {
        r["id"]: r
        for r in conn.execute(
            f"""
            SELECT * FROM inbox_rows
            WHERE inbox_job_id = ? AND (file_index IS ? OR file_index IS NULL) AND outcome IN ({marks})
              AND (expense_id IS NOT NULL OR outcome = 'refund_matched')
            """,
            (job["id"], file_index, *_SETTLED),
        )
    }
    if not last:
        return items, []

    before = {rid: row_item(r) for rid, r in last.items()}
    likeness = sorted(
        (
            (_likeness(item, old, spoken=job["input_type"] == "voice"), -i, -rid)
            for i, item in enumerate(items) for rid, old in before.items()
        ),
        reverse=True,
    )
    found: dict[int, int] = {}
    for score, i, rid in likeness:
        if score and -i not in found and -rid not in found.values():
            found[-i] = -rid
    # 单句语音只认出一笔支出、重听还是只有一笔支出：即便物品词和金额都重听变了，也是同一句的不同听写，标 differs 由人拍板而不是翻倍记两笔
    if not found and job["input_type"] == "voice" and len(items) == 1 and len(before) == 1:
        only_rid, only_old = next(iter(before.items()))
        if _item_kind(items[0]) == _item_kind(only_old) == "expense":
            found[0] = only_rid

    todo: list[ParsedBillItem] = []
    same: list[tuple[int, ParsedBillItem]] = []
    for i, item in enumerate(items):
        if i not in found:
            todo.append(item)
            continue
        row, old = last.pop(found[i]), before[found[i]]
        if old.tx_type == "refund":  # 已经从账单里扣过，也请人确认过了
            conn.execute("UPDATE inbox_rows SET file_index = ? WHERE id = ?", (file_index, row["id"]))
            continue
        bill = follow_merge(conn, row["expense_id"])
        outcome = "recorded" if row["outcome"] == "missing" else row["outcome"]
        changed = (item.amount_cents, item.occurred_at[:10]) != (old.amount_cents, old.occurred_at[:10])
        if item.voided or (changed and bill["status"] == "deleted"):
            # 这次才看出是全退了的；或者上次认错、已经被人删掉的：当成新的一行重新处理
            conn.execute("DELETE FROM inbox_rows WHERE id = ?", (row["id"],))
            todo.append(item)
            continue
        if changed:
            now_is = (payment_cents(conn, bill), bill["occurred_at"][:10])
            fixed_by_hand = (item.amount_cents, item.occurred_at[:10]) == now_is
            outcome = "recorded" if fixed_by_hand else "differs"
        conn.execute(
            "UPDATE inbox_rows SET file_index = ?, bill_key = ?, item_json = ?, outcome = ? WHERE id = ?",
            (file_index, _key(job["user_id"], item), _item_json(item), outcome, row["id"]),
        )
        apply_refund_mark(conn, bill["id"], item)
        same.append((row["expense_id"], item))

    for rid, row in last.items():
        if row["file_index"] != file_index or row["outcome"] == "refund_matched":
            continue
        if follow_merge(conn, row["expense_id"])["status"] == "deleted":
            conn.execute("DELETE FROM inbox_rows WHERE id = ?", (rid,))
        else:
            conn.execute("UPDATE inbox_rows SET outcome = 'missing' WHERE id = ?", (rid,))
    return todo, same


def _item_kind(item: ParsedBillItem) -> str:
    return "expense" if item.voided or item.tx_type == "transfer" else item.tx_type


def _likeness(a: ParsedBillItem, b: ParsedBillItem, spoken: bool = False) -> int:
    """两次识别里的两行有多像是同一行，0 是不像。spoken：是同一段录音听了两遍，不是截图。"""
    same_time = a.occurred_at[:16] == b.occurred_at[:16]
    same_day = a.occurred_at[:10] == b.occurred_at[:10]
    same_shop = merchants_compatible(a.merchant, b.merchant)
    if _item_kind(a) != _item_kind(b) or not (same_day or same_shop):
        return 0
    if a.amount_cents == b.amount_cents:
        return 16 + 8 * same_time + 4 * same_day + 2 * same_shop + (a.note == b.note)
    # 金额不同的，要时间和店名都对得上，才算是同一行看错了金额
    if same_time and same_shop and a.has_clock and b.has_clock and a.merchant != "" and b.merchant != "":
        return 2
    # 说话很少带时分和店名，说的是同一样东西就算。截图不能这样认：同一家店一天买两次“早餐”是两笔
    if spoken and same_day and same_shop and a.note != "" and b.note != "" and merchants_compatible(a.note, b.note):
        return 1
    return 0


def tally(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    """一个任务到现在为止，一共记了几笔、跳过几行，以及记进去的摘要。"""
    total: dict[str, Any] = dict(EMPTY_SUMMARY)
    for r in conn.execute(
        "SELECT outcome, COUNT(*) AS n FROM inbox_rows WHERE inbox_job_id = ? GROUP BY outcome", (job_id,)
    ):
        for name in _COUNTED_AS.get(r["outcome"], ("skipped_non_expense",)):
            total[name] += r["n"]
    total["split_orders"] = conn.execute(
        "SELECT COUNT(DISTINCT split_of_id) FROM expenses WHERE inbox_job_id = ? AND split_of_id IS NOT NULL", (job_id,)
    ).fetchone()[0]
    total["flagged_review"] = conn.execute(
        "SELECT COUNT(*) FROM expenses WHERE inbox_job_id = ? AND needs_review = 1", (job_id,)
    ).fetchone()[0]
    bills = conn.execute(
        """
        SELECT e.amount_cents, e.note, e.merchant, c.name AS category_name
        FROM expenses e JOIN categories c ON c.id = e.category_id
        WHERE e.inbox_job_id = ? AND e.status != 'deleted' ORDER BY e.id
        """,
        (job_id,),
    ).fetchall()
    total["total_yuan"] = round(sum(b["amount_cents"] for b in bills) / 100, 2)
    total["items_preview"] = [
        {
            "label": b["note"] or b["merchant"] or b["category_name"],
            "category_name": b["category_name"],
            "amount_yuan": round(b["amount_cents"] / 100, 2),
        }
        for b in bills[:3]
    ]
    return total


def add_summary(total: dict[str, Any], part: dict[str, Any]) -> dict[str, Any]:
    return {k: int(total.get(k, 0)) + int(part.get(k, 0)) for k in EMPTY_SUMMARY}


def save_tally(conn: sqlite3.Connection, job_id: int, batch: int | None = None) -> None:
    total = tally(conn, job_id)
    if batch is None:
        old = conn.execute("SELECT result_json FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
        prev = json.loads((old["result_json"] if old else "") or "{}")
        batch = prev.get("batch")
    if batch and total["inserted_count"]:
        total["batch"] = batch
    conn.execute(
        "UPDATE inbox_jobs SET parsed_count = ?, result_json = ? WHERE id = ?",
        (total["inserted_count"], json.dumps(total, ensure_ascii=False), job_id),
    )


def save_progress(
    conn: sqlite3.Connection, job_id: int, files: list[dict[str, Any]], provider: str, batch: int | None = None
) -> None:
    conn.execute(
        "UPDATE inbox_jobs SET files_json = ?, provider_used = ?, updated_at = ? WHERE id = ?",
        (json.dumps(files, ensure_ascii=False), provider, now_cst_str(), job_id),
    )
    save_tally(conn, job_id, batch=batch)


class InboxProcessor:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self._tasks: set[asyncio.Task[Any]] = set()
        self._running: set[int] = set()  # 这会儿真的在识别的任务
        self._bg_task: asyncio.Task[None] | None = None

    def _run_in_background(self, work: Coroutine[Any, Any, Any]) -> None:
        # 必须持有引用，否则事件循环可能在执行途中回收该任务
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def trigger_job(self, job_id: int) -> None:
        self._run_in_background(self.process_job(job_id))

    def retry_waiting_now(self) -> None:
        """刚换好模型或刚恢复了账本：排着队的素材马上识别，不等下一轮。"""
        self._run_in_background(self.retry_pending_jobs_once(ignore_backoff=True))

    async def process_job(self, job_id: int) -> dict[str, Any]:
        if not self.settings.ai_models:
            # 没配模型：任务原样留在队列里等外部助理来取，不计失败次数；以后配上模型也会自动接着识别
            with self.db.session() as conn:
                job = conn.execute("SELECT status FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
            return {"status": job["status"] if job else "not_found"}
        with self.db.session() as conn:
            claimed = conn.execute(
                """
                UPDATE inbox_jobs SET status = 'processing', updated_at = ?
                WHERE id = ? AND status IN ('pending', 'waiting_retry', 'failed')
                """,
                (now_cst_str(), job_id),
            ).rowcount
            job = conn.execute("SELECT * FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
            if not claimed:
                return {"status": job["status"] if job else "not_found"}
            categories = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
                ).fetchall()
            ]
            aliases = family_aliases(conn, self.settings)
        self._running.add(job_id)
        try:
            return await self._recognize(job, categories, aliases)
        finally:
            self._running.discard(job_id)

    async def _recognize(
        self, job: sqlite3.Row, categories: list[dict[str, Any]], aliases: list[str]
    ) -> dict[str, Any]:
        job_id = job["id"]
        is_voice = job["input_type"] == "voice"
        files: list[dict[str, Any]] = json.loads(job["files_json"] or "[]")
        # 一句话 = 1 个处理单元；语音 = 1 个音频单元；多张截图 = 每张一个单元，独立识别、独立落库，失败时只重试没成功的那几张
        units: list[int | None] = [i for i, f in enumerate(files) if not f.get("done")] if files else [None]
        sem = asyncio.Semaphore(IMAGE_CONCURRENCY)

        async def parse(unit: int | None) -> tuple[str, list[ParsedBillItem], str]:
            if is_voice and unit is not None:
                path = self.settings.uploads_dir / files[unit]["rel_path"]
                if not path.is_file():
                    raise FileNotFoundError(files[unit].get("orig_name") or "语音")
                mime = files[unit].get("mime_type") or "audio/mp4"
                # 重新识别时不要把上次转写出的 raw_text_input 当补充说明喂回去，免得上次听错的字继续带偏模型
                hint_text = "" if files[unit].get("again") else (job["raw_text_input"] or "")
                async with sem:
                    return await parse_voice_with_ai(
                        settings=self.settings,
                        reference_time=job["created_at"],
                        categories=categories,
                        family_aliases=aliases,
                        audio_data=path.read_bytes(),
                        mime_type=mime,
                        extra_user_text=hint_text,
                    )
            image: tuple[Path, str] | None = None
            if unit is not None:
                path = self.settings.uploads_dir / files[unit]["rel_path"]
                if not path.is_file():
                    raise FileNotFoundError(files[unit].get("orig_name") or "图片")
                image = (path, files[unit].get("mime_type") or "image/jpeg")
            async with sem:
                items, used = await parse_with_ai(
                    settings=self.settings,
                    reference_time=job["created_at"],
                    categories=categories,
                    family_aliases=aliases,
                    image_file=image,
                    raw_text=job["raw_text_input"] or "",
                )
                return "", items, used

        results = await asyncio.gather(*(parse(u) for u in units), return_exceptions=True)

        run_summary = dict(EMPTY_SUMMARY)
        errors: list[str] = []
        provider = job["provider_used"]
        failed = False
        for unit, result in zip(units, results):
            try:
                if isinstance(result, BaseException):
                    raise result
                transcript, items, used = result
                after = [dict(f) for f in files]
                # 入库与“该图/该语音已完成”的标记在同一事务内提交，进程中途退出也不会重复入账
                with self.db.session(MODEL_ACTOR) as conn:
                    if is_voice and (transcript or (files[unit].get("again") and items)):
                        conn.execute("UPDATE inbox_jobs SET raw_text_input = ? WHERE id = ?", (transcript, job_id))
                    part = ingest_parsed_items(conn, self.settings, job, unit, items)
                    if unit is not None:
                        kept_cnt = conn.execute(
                            "SELECT COUNT(*) FROM inbox_rows WHERE inbox_job_id = ? AND file_index = ?",
                            (job_id, unit),
                        ).fetchone()[0]
                        after[unit].update(done=True, item_count=max(len(items), kept_cnt))
                        after[unit].pop("again", None)
                    save_progress(conn, job_id, after, used, batch=conn.batch())
                files, provider, run_summary = after, used, add_summary(run_summary, part)
            except FileNotFoundError as exc:
                files[unit]["done"] = True  # 原文件已不在磁盘上，重试也没有意义
                errors.append(f"{'原录音' if is_voice else '原图'}已丢失：{exc}")
            except AIUnavailableError as exc:
                failed = True
                errors.append(str(exc))
            except Exception:  # 一张图出了意外，别的图照记，这张过会儿再试
                failed = True
                logger.exception("Inbox job %s unit %s failed", job_id, unit)
                errors.append("处理时出了错，详情在服务器日志里")

        finished = all(f.get("done") for f in files) if files else not errors
        if finished:
            status = "failed" if errors and not run_summary["inserted_count"] else "done"
        elif job["retry_count"] + 1 >= MAX_RETRIES:
            status = "failed"
        else:
            status = "waiting_retry"
        error_msg = "；".join(dict.fromkeys(errors))[:300]
        with self.db.session() as conn:
            save_progress(conn, job_id, files, provider)
            conn.execute(
                """
                UPDATE inbox_jobs
                SET status = ?, retry_count = retry_count + ?, error_msg = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, 1 if failed else 0, error_msg, now_cst_str(), job_id),
            )
        out = {"status": status, "provider": provider, **run_summary}
        if error_msg:
            out["error"] = error_msg
        return out

    def recover_interrupted_jobs(self) -> int:
        """
        写着“识别中”其实没人在识别的任务放回队列：服务中途重启过，或者磁盘满了没能记下结果。
        不管它们的话会永远卡住，不能重试也不能放弃，连恢复备份都会被挡着。
        """
        with self.db.session() as conn:
            stuck = [
                r["id"]
                for r in conn.execute("SELECT id FROM inbox_jobs WHERE status = 'processing'")
                if r["id"] not in self._running
            ]
            conn.executemany(
                "UPDATE inbox_jobs SET status = 'pending', updated_at = ? WHERE id = ?",
                [(now_cst_str(), job_id) for job_id in stuck],
            )
        return len(stuck)

    def _is_due(self, row: sqlite3.Row) -> bool:
        if row["status"] == "pending" or row["retry_count"] == 0:
            return True
        wait = min(
            self.settings.inbox_retry_interval_seconds * 2 ** min(row["retry_count"] - 1, 10),
            MAX_RETRY_BACKOFF_SECONDS,
        )
        last = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
        return datetime.now(CST) - last >= timedelta(seconds=wait)

    async def retry_pending_jobs_once(self, ignore_backoff: bool = False) -> int:
        if self.settings.review_expire_hours > 0:
            self.db.auto_expire_stale_review_flags(hours=self.settings.review_expire_hours)
        self.recover_interrupted_jobs()
        if not self.settings.ai_models:
            return 0
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT id, status, retry_count, updated_at FROM inbox_jobs
                WHERE status IN ('pending', 'waiting_retry')
                ORDER BY id ASC
                """
            ).fetchall()
        done = 0
        for row in [r for r in rows if ignore_backoff or self._is_due(r)][:10]:
            try:
                done += (await self.process_job(row["id"]))["status"] == "done"
            except Exception:  # 这一份出了意外，后面排着的照常处理
                logger.exception("Inbox job %s failed", row["id"])
        return done

    async def _periodic_loop(self) -> None:
        first_pass = True
        while True:
            try:
                await self.retry_pending_jobs_once(ignore_backoff=first_pass)
            except Exception:
                logger.exception("Periodic inbox retry error")
            first_pass = False
            await asyncio.sleep(max(30, self.settings.inbox_retry_interval_seconds))

    def start_background_loop(self) -> None:
        if self._bg_task is None:
            self._bg_task = asyncio.create_task(self._periodic_loop())

    def stop_background_loop(self) -> None:
        if self._bg_task is not None:
            self._bg_task.cancel()
            self._bg_task = None
