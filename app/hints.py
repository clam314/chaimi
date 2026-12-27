"""
漏记提示：哪几天一笔都没记，哪个固定账单到了日子还没出现。

只拿账本自己的规律来比，不靠 AI；宁可少提，不能乱提。只在有人打开流水页或问起时才算，不推送。
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher
from functools import reduce
from math import gcd
from statistics import median_low
from typing import Any, Callable

from app.ledger import is_generic_merchant, merchant_core

# === 断档的日子 ===

HABIT_DAYS = 200
HABIT_MIN_RECORDED = 10  # 才记了几天的人，还看不出习惯
LONG_GAP_DAYS = 14  # 隔得比这还久，不算平时的习惯
GAP_AT_LEAST = 3
STILL_FRESH_DAYS = 14  # 过了两周还没补的，不再提
STOPPED_DAYS = 30  # 空了一个多月又回来记的，是停了一阵子，不是漏记


def find_gaps(conn: sqlite3.Connection, user_id: int, today: date) -> list[tuple[date, date]]:
    """
    这个人最近有哪几段日子空得比平时久。返回 [(第一天, 最后一天)]，新的在前。今天还没过完，不算。

    当天哪怕只有一笔后来删掉的，也说明那天的账看过了；说过“没花钱”的日子同样算记过。
    """
    since = today - timedelta(days=HABIT_DAYS)
    rows = conn.execute(
        """
        SELECT substr(occurred_at, 1, 10) AS day FROM expenses WHERE user_id = :user AND occurred_at >= :since
        UNION SELECT day FROM quiet_days WHERE user_id = :user AND day >= :since
        ORDER BY day
        """,
        {"user": user_id, "since": since.isoformat()},
    ).fetchall()
    recorded = [d for d in (date.fromisoformat(r["day"]) for r in rows) if d < today]
    if len(recorded) < HABIT_MIN_RECORDED:
        return []
    empty = [(b - a).days - 1 for a, b in zip(recorded, recorded[1:])]
    usual = sorted(n for n in empty if n <= LONG_GAP_DAYS)
    limit = max(GAP_AT_LEAST, usual[int(len(usual) * 0.9)] + 1) if usual else GAP_AT_LEAST

    gaps = []
    for a, b in zip(reversed(recorded), [today, *reversed(recorded)]):
        length = (b - a).days - 1
        if (today - b).days >= STILL_FRESH_DAYS:
            break
        if length >= limit and (length <= STOPPED_DAYS or b == today):
            gaps.append((a + timedelta(days=1), b - timedelta(days=1)))
    return gaps


# === 没出现的固定账单 ===

HISTORY_DAYS = 400
MIN_CYCLES = 3
MAX_SPREAD_DAYS = 10  # 每次都在差不多的日子交，才算固定账单
GRACE_DAYS = 3
STILL_USEFUL_DAYS = 60
GIVE_UP_AFTER = 3  # 连着这么多次都没有，多半是不交了

_NOISE = re.compile(r"(?:\d{2,4}年)?\d{1,2}月份?|\d{2,4}年|[上本这当]个?月|[\d\W_]+")


@dataclass
class _Bill:
    label: str
    note: str
    category_id: int
    day: date
    cents: int


@dataclass
class _Series:
    """同一种固定账单。shift：把日期挪几天再看月份，这样月底月初交的也落在同一期里。"""

    label: str
    category_id: int
    days: list[date] = field(default_factory=list)
    cents: list[int] = field(default_factory=list)
    shift: int = 0
    step: int = 0

    def cycle_of(self, day: date) -> int:
        moved = day + timedelta(days=self.shift)
        return moved.year * 12 + moved.month - 1

    def day_in(self, cycle: int, position: int) -> date:
        """某一期里的第几天是哪天。position 从 0 开始，可以超过当月天数。"""
        return date(cycle // 12, cycle % 12 + 1, 1) + timedelta(days=position - self.shift)

    @property
    def cycles(self) -> list[int]:
        return sorted({self.cycle_of(d) for d in self.days})

    @property
    def positions(self) -> list[int]:
        return sorted((d + timedelta(days=self.shift)).day - 1 for d in self.days)


def bill_label(note: str, merchant: str) -> str:
    """固定账单叫什么：“12月电费”“电费（11月）”都是“电费”。看不出是什么的返回空。"""
    if not note.strip() and is_generic_merchant(merchant):
        return ""
    label = _NOISE.sub("", unicodedata.normalize("NFKC", note.strip() or merchant_core(merchant)))
    return label if len(label) >= 2 else ""


def _alike(a: str, b: str) -> bool:
    """“车充电费”和“汽车充电”、“燃气费”和“燃气”，多半是同一样东西。"""
    return bool(b) and (a in b or b in a or SequenceMatcher(None, a, b).ratio() >= 0.7)


def _month_boundary_shift(days: list[date]) -> int:
    """在一个月里最长的那段空当的正中间分期，这样早几天晚几天交都还算同一期。返回日期要挪几天。"""
    used = sorted({d.day for d in days})
    gaps = [(b - a, a) for a, b in zip(used, [*used[1:], used[0] + 31])]
    length, before = max(gaps)
    boundary = (before + (length + 1) // 2 - 1) % 31 + 1  # 每期从几号开始
    return 1 - boundary if boundary <= 15 else 32 - boundary


def _regular_series(bills: list[_Bill], is_busy: Callable[[_Series, int], bool]) -> list[_Series]:
    """从账单里找出有规律的：每期一笔左右、日子差不多、隔几个月一次很稳定。"""
    groups: dict[tuple[int, str], _Series] = {}
    for b in bills:
        if b.label:
            s = groups.setdefault((b.category_id, b.label), _Series(b.label, b.category_id))
            s.days.append(b.day)
            s.cents.append(b.cents)
    regular = []
    for s in groups.values():
        s.shift = _month_boundary_shift(s.days)
        cycles, spread = s.cycles, s.positions[-1] - s.positions[0]
        if len(cycles) < MIN_CYCLES or len(s.days) * 3 > len(cycles) * 4:
            continue
        if spread > min(MAX_SPREAD_DAYS, 2 * len(cycles) - 1):
            continue
        s.step = reduce(gcd, (b - a for a, b in zip(cycles, cycles[1:])))
        expected = [c for c in range(cycles[0], cycles[-1] + 1, s.step) if c in cycles or is_busy(s, c)]
        if len(cycles) * 5 >= len(expected) * 4:
            regular.append(s)
    return regular


def missing_bills(conn: sqlite3.Connection, today: date) -> list[dict[str, Any]]:
    """到了日子还没出现的固定账单，全家一起看，不管是谁记的。"""
    since = today - timedelta(days=HISTORY_DAYS)
    bills = [
        _Bill(bill_label(r["note"], r["merchant"]), r["note"], r["category_id"],
              date.fromisoformat(r["occurred_at"][:10]), r["amount_cents"])
        for r in conn.execute(
            """
            SELECT category_id, note, merchant, occurred_at, amount_cents FROM expenses
            WHERE status IN ('active', 'pending_confirm') AND occurred_at >= ? AND substr(occurred_at, 1, 10) <= ?
            ORDER BY occurred_at
            """,
            (since.isoformat(), today.isoformat()),
        )
    ]
    days = [b.day for b in bills]
    usual_count = median_low(Counter((d.year, d.month) for d in days).values()) if days else 0

    def is_busy(s: _Series, cycle: int) -> bool:
        """那半个月家里有没有在正常记账（至少有平时的四分之一）。大家都没怎么记的时候，缺的不只是这一笔，提了也没用。"""
        until = s.day_in(cycle, s.positions[-1]) + timedelta(days=GRACE_DAYS)
        seen = bisect_right(days, until) - bisect_left(days, until - timedelta(days=14))
        return seen * 2 * 4 >= usual_count

    series = _regular_series(bills, is_busy)
    known = {s.label for s in series}

    def is_paid(s: _Series, cycle: int) -> bool:
        """这一期记过没有。换了个写法的也算；但“车充电费”自己就是一种固定账单，不能当成“电费”。"""
        return any(
            s.cycle_of(b.day) == cycle
            and (b.label == s.label or (b.label not in known and (s.label in b.note or _alike(s.label, b.label))))
            for b in bills
        )

    skipped = {(r["label"], r["month"]) for r in conn.execute("SELECT label, month FROM skipped_bills")}
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}
    found = []
    for s in series:
        if (s.label, "") in skipped:
            continue
        cycles, first, last = s.cycles, s.positions[0], s.positions[-1]
        due = [
            c for c in range(cycles[-1] + s.step, s.cycle_of(today) + 1, s.step)
            if s.day_in(c, last) + timedelta(days=GRACE_DAYS) < today and is_busy(s, c) and not is_paid(s, c)
        ]
        if len(due) >= GIVE_UP_AFTER:
            continue
        # 中间漏掉的一期也提，只要还没过去太久
        due += [c for c in range(cycles[0], cycles[-1], s.step) if c not in cycles and is_busy(s, c) and not is_paid(s, c)]
        for c in due:
            month = f"{c // 12}-{c % 12 + 1:02d}"
            if (s.label, month) in skipped or (today - s.day_in(c, last)).days > STILL_USEFUL_DAYS:
                continue
            found.append(
                {
                    "label": s.label,
                    "month": month,
                    "category_id": s.category_id,
                    "category_name": names[s.category_id],
                    "date": s.day_in(c, median_low(s.positions)).isoformat(),
                    "text": f"{c % 12 + 1}月的{s.label}还没记",
                    "usual": f"往常每{'' if s.step == 1 else f' {s.step} 个'}月 "
                             f"{_day_range(s.day_in(c, first), s.day_in(c, last))}，{_money_range(s.cents)}",
                }
            )
    return sorted(found, key=lambda b: b["date"], reverse=True)


def _day_range(first: date, last: date) -> str:
    return f"{first.day} 号" if first == last else f"{first.day} 号到 {last.day} 号"


def _money_range(cents: list[int]) -> str:
    low, high = round(min(cents) / 100), round(max(cents) / 100)
    return f"¥{low:,}" if low == high else f"¥{low:,}–{high:,}"


# === 给网页和助理看的 ===


def _span(first: date, last: date) -> str:
    return f"{first.month}月{first.day}日到" + (f"{last.month}月" if last.month != first.month else "") + f"{last.day}日"


def all_hints(conn: sqlite3.Connection, user_ids: list[int], today: date) -> dict[str, Any]:
    """text 是一句完整的话，usual 是为什么觉得漏了。muted 是点过“不再提醒”的固定账单。"""
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM users")}
    gaps = [
        {
            "user_id": uid,
            "user_name": names[uid],
            "from": first.isoformat(),
            "to": last.isoformat(),
            "text": f"{_span(first, last)}一笔都没记",
            "usual": f"连着 {(last - first).days + 1} 天，比平时久",
        }
        for uid in user_ids
        for first, last in find_gaps(conn, uid, today)
    ]
    muted = [r["label"] for r in conn.execute("SELECT label FROM skipped_bills WHERE month = '' ORDER BY label")]
    return {"gaps": gaps, "bills": missing_bills(conn, today), "muted": muted}
