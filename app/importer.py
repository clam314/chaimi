"""
导入别的记账软件导出的 CSV：先预览，确认后再写入。两步都拿文件重新算一遍，服务器上不留文件。

只收支出。认不出的分类和成员由人来选，看不懂的行列出来，都不猜；疑似已经记过的默认不导入，免得重复计入总支出。
导错了在操作记录里撤销，整批都会去掉，改好文件还能再导一次（见 activity.undo）。
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Collection, Iterable

from app.activity import SideChange, log
from app.auth import clean_member_name, create_member, find_member
from app.config import Settings
from app.db import now_cst_str
from app.ledger import (
    MAX_BILL_CENTS,
    LedgerError,
    is_family_transfer,
    match_merchant_rule,
    money,
    normalize_occurred_at,
    paid_cents,
)
from app.pipeline import family_aliases

NEW = "new"  # 分类或成员选了“新建”
MAX_LINES = 100
_HEADER_WITHIN = 60  # 有的文件开头先写几十行说明，表头在后面
_LONG_ID = 12  # 比这短的编号（1、2、3）别的软件里也有，不能当成唯一编号
_DOUBLE_TAP_SECONDS = 15

# 每一项在各家文件里叫什么，排在前面的优先。比对前会去掉空格和括号里的单位
_COLUMNS = {
    "time": ("交易时间", "消费时间", "日期", "交易日期", "时间", "记账时间"),
    "amount": ("金额", "交易金额", "支出金额"),
    "refunded": ("已退款",),
    "kind": ("收/支", "收支", "收支类型", "类型", "交易类型"),
    "state": ("当前状态", "交易状态", "状态"),
    "currency": ("币种", "货币"),
    "category": ("分类", "一级分类", "类别", "交易分类"),
    "sub": ("二级分类", "子分类", "子类别"),
    "merchant": ("交易对方", "商户/收款方", "商户", "商家"),
    "note": ("备注", "商品说明", "商品"),
    "member": ("记账者", "记账人", "成员"),
    "id": ("交易单号", "交易订单号", "id"),
}

# 别的软件里常见的分类，对应到自带的十个分类。只是预先选好，导入前都能改
_FAMILIAR = {
    "孩子": "宝宝 母婴 母婴亲子 育儿",
    "日常吃喝": "三餐 餐饮 餐饮美食 食品酒水 早餐 午餐 晚餐 外卖 买菜 水果 零食 饮料",
    "车与交通": "汽车 交通 交通出行 行车交通 爱车养车",
    "固定账单": "住房 住房物业 房租 水电 水电煤 话费 话费网费 通讯 交流通讯 充值缴费 软件服务",
    "居家百货": "日用 日用品 日用百货 餐具 宠物 家居 家居家装 居家物业 快递 其它 其他 其他杂项",
    "孝亲人情": "父母 长辈 人情 人情往来 红包 礼物 礼金",
    "服饰美妆": "衣服 服饰 服饰装扮 衣服饰品 美妆 护肤 美容美发",
    "聚餐玩乐": "娱乐 休闲娱乐 聚餐 旅行 旅游 酒店旅游 文化休闲",
    "数码与自我": "数码 电器数码 数码电器 学习 学习进修 教育培训 运动 运动户外",
    "医疗健康": "医疗 医疗保健 药品",
}


@dataclass
class Entry:
    """文件里的一笔支出。"""

    key: str  # 存进 external_id，同一笔账每次导出都一样，重复导入时靠它跳过
    occurred_at: str
    has_clock: bool
    amount_cents: int
    refunded_cents: int
    category: str
    sub: str
    merchant: str
    note: str
    member: str
    category_id: int | None = None  # 文件里没写分类、但商户记忆里有的，直接用


@dataclass
class Statement:
    file_name: str
    entries: list[Entry] = field(default_factory=list)
    skipped: int = 0  # 收入、转账、没付成或全退了的
    problems: list[str] = field(default_factory=list)  # 第几行、为什么没法导入


# === 读文件 ===


def _decode(data: bytes) -> str:
    if data.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
        raise LedgerError("这是 Excel 文件，请用 Excel 或 WPS 打开，另存为 CSV 再来导入")
    encodings = ["utf-16"] if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"]
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise LedgerError("看不懂这个文件的文字编码，请另存为 UTF-8 编码的 CSV 再来导入")


def _read_table(data: bytes) -> tuple[dict[str, list[int]], list[tuple[int, list[str]]]]:
    """找到表头，返回 (每一项在哪几列, [(第几行, 各格内容)])。行号和用表格软件打开时看到的一致。"""
    text = _decode(data)
    for delimiter in ",\t;":
        try:
            table = list(enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter), 1))
        except csv.Error:
            continue
        for n, cells in table[:_HEADER_WITHIN]:
            heads = [re.sub(r"\(.*?\)|\s", "", unicodedata.normalize("NFKC", c)).lower() for c in cells]
            columns = {item: [heads.index(h) for h in names if h in heads] for item, names in _COLUMNS.items()}
            if columns["time"] and columns["amount"]:
                return columns, table[n:]
    raise LedgerError("没找到表头。文件里要有一行列名，至少包含“时间”（或“日期”）和“金额”")


_DATE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


def _when(text: str) -> tuple[str, bool] | None:
    """“2026/1/2 8:30” -> (2026-01-02 08:30:00, 有没有写几点)。看不懂的返回 None。"""
    text = unicodedata.normalize("NFKC", text)
    day, clock = _DATE.search(text), _CLOCK.search(text)
    if not day:
        return None
    parts = [*day.groups(), *(clock.groups("00") if clock else ("12", "00", "00"))]
    try:
        return normalize_occurred_at("{}-{:0>2}-{:0>2} {:0>2}:{}:{}".format(*parts), ""), bool(clock)
    except LedgerError:
        return None


def _cents(text: str) -> int | None:
    """“¥1,234.50” -> 123450，“-12元” -> -1200。不是数字的返回 None。"""
    number = re.sub(r"[¥,元\s]", "", unicodedata.normalize("NFKC", text))
    if not re.fullmatch(r"[-+]?\d{1,15}(\.\d+)?", number):
        return None
    return int((Decimal(number) * 100).quantize(Decimal(1), ROUND_HALF_UP))


def parse(data: bytes, file_name: str = "") -> Statement:
    columns, table = _read_table(data)
    typed = bool(columns["kind"])
    rows = []
    for n, cells in table:
        cells = ["" if c.strip() in ("/", "-") else c.strip() for c in cells]
        row = {k: next((cells[i] for i in at if i < len(cells) and cells[i]), "") for k, at in columns.items()}
        row["time"] = " ".join(cells[i] for i in columns["time"] if i < len(cells))  # 日期和几点可能分成两列
        if _when(row["time"]) or _cents(row["amount"]) is not None:  # 空行和分隔线不算
            rows.append((n, row))

    # 有的软件把支出写成负数。和大多数支出正负相反的，是收入或退款
    spent = [c for _, r in rows if (not typed or "支出" in r["kind"]) and (c := _cents(r["amount"]))]
    sign = -1 if sum(c < 0 for c in spent) * 2 > len(spent) else 1

    statement, seen = Statement(file_name), Counter()
    for n, row in rows:
        entry = _read_row(row, typed, sign)
        if entry is None:
            statement.skipped += 1
        elif isinstance(entry, str):
            what = " ".join(filter(None, (row["time"][:16], row["note"] or row["merchant"], row["amount"])))
            statement.problems.append(f"第 {n} 行 {what}：{entry}")
        else:
            seen[entry.key] += 1
            if entry.key.startswith("csv-"):  # 没有编号又一模一样的两行，是两笔账
                entry.key += f"-{seen[entry.key]}"
            statement.entries.append(entry)
    return statement


def _read_row(row: dict[str, str], typed: bool, sign: int) -> Entry | str | None:
    """这一行是一笔支出；不是支出返回 None；要人自己处理的返回原因。"""
    kind, state = row["kind"], row["state"]
    if re.search("全额退款|关闭|取消|失败", state):
        return None
    if typed and "支出" not in kind:
        is_refund = "退款" in kind + state and "收入" not in kind  # 微信的退款行写着收入，原来那笔上另有标注
        return "是一笔退款，不会自动从原来的账单里扣，请导入后在那笔账上填退款" if is_refund else None
    when, cents = _when(row["time"]), _cents(row["amount"])
    if when is None:
        return "看不懂时间"
    if cents is None:
        return "看不懂金额"
    if abs(cents) > MAX_BILL_CENTS:
        return "金额大得离谱，看看是不是填错了列"
    if not cents or (cents * sign < 0 and not typed):
        return None
    if cents * sign < 0:
        return "金额的正负和别的支出相反，可能是退款"
    if row["currency"].upper() not in ("", "CNY", "RMB", "人民币"):
        return f"币种是 {row['currency']}，请换算成人民币后手动补记"

    # 单独一列“已退款”的，金额是退完剩下的；写在状态里的（已退款￥12.00），金额是当初付的
    amount, refunded = abs(cents), _cents(row["refunded"]) or 0
    if partly := re.search(r"已退款\D*([\d.,]+)", state):
        refunded = _cents(partly[1]) or 0
        amount -= refunded
    if amount <= 0:
        return None
    what = [row[k] for k in ("category", "sub", "merchant", "note", "member")]
    content = "|".join([when[0], str(amount), *what])
    key = row["id"] if len(row["id"]) >= _LONG_ID else f"csv-{hashlib.sha256(content.encode()).hexdigest()[:20]}"
    return Entry(key, *when, amount, refunded, *what)


# === 归到哪个分类、记给谁、哪些不用导 ===


@dataclass
class _Plan:
    entries: list[Entry]  # 直接计入的
    twins: list[tuple[Entry, int]]  # 疑似已经记过的，和账本里的哪一笔重复
    known: int  # 以前导入过的
    skipped: int
    categories: list[dict[str, Any]]  # 文件里的每种叫法归到哪里，见 _targets
    members: list[dict[str, Any]]


def _targets(
    names: Iterable[str], chosen: dict[str, Any], valid: Collection[int], suggest: Callable[[str], int | None]
) -> list[dict[str, Any]]:
    """[{"name", "count", "to"}]。to 是人选的，没选过就用建议的；None 是认不出、必须选，排在最前面。"""
    found = []
    for name, count in Counter(names).most_common():
        to, suggested = chosen.get(name), suggest(name)
        if to not in valid and not (to == NEW and name):
            to = suggested
        found.append((suggested is not None, {"name": name, "count": count, "to": to}))
    return [row for _, row in sorted(found, key=lambda x: x[0])]


def _plan(conn: sqlite3.Connection, settings: Settings, statement: Statement, choices: dict[str, Any]) -> _Plan:
    keys = {e.key for e in statement.entries}
    done = {r[0] for r in conn.execute("SELECT external_id FROM expenses WHERE external_id IS NOT NULL")} & keys
    aliases = family_aliases(conn, settings)
    entries, known, skipped = [], 0, statement.skipped
    for e in statement.entries:
        if e.key in done:
            known += 1
            continue
        done.add(e.key)  # 同一个文件里重复的行也只导一次
        # 记账软件里写着分类的，是人自己认定的支出；支付平台的流水里，转给家里人的不算
        if (not e.category or "转账" in e.category) and is_family_transfer(e.merchant, aliases):
            skipped += 1
            continue
        if not e.category and (rule := match_merchant_rule(conn, e.merchant, e.note, e.amount_cents)):
            e.category_id, e.note = rule["category_id"], e.note or rule["default_note"]
        entries.append(e)

    def same_person(name: str) -> int | None:
        found = find_member(conn, name, by_alias=True)
        return found["id"] if found else None

    users = [r["id"] for r in conn.execute("SELECT id FROM users")]
    members = _targets((e.member for e in entries), choices.get("members", {}), users, same_person)
    fresh, twins = _split_recorded(conn, entries, {m["name"]: m["to"] for m in members}, keys)

    active = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories WHERE is_active = 1")}

    def similar(name: str) -> int | None:
        plain = re.sub(r"\W", "", name)  # 去掉名字前面的表情
        usual = next((ours for ours, theirs in _FAMILIAR.items() if plain in theirs.split()), "")
        return active.get(name) or active.get(plain) or active.get(usual)

    writing = fresh + ([e for e, _ in twins] if choices.get("twins") else [])
    unsorted = (e.category for e in writing if e.category_id is None)
    categories = _targets(unsorted, choices.get("categories", {}), active.values(), similar)
    return _Plan(fresh, twins, known, skipped, categories, members)


def _split_recorded(
    conn: sqlite3.Connection, entries: list[Entry], members: dict[str, Any], keys: set[str]
) -> tuple[list[Entry], list[tuple[Entry, int]]]:
    """
    分出疑似已经记过的：同一个人同一天同样金额，账本里已经有了。账本里的一笔只抵文件里的一笔。

    以前从同一个文件导入的不参与，否则一天里两笔同样金额的，第二笔会被当成第一笔。
    """
    recorded, orders = defaultdict(list), defaultdict(list)
    for b in conn.execute("SELECT * FROM expenses WHERE status != 'deleted' ORDER BY id"):
        if b["external_id"] not in keys:
            for cents in {b["amount_cents"], paid_cents(b)}:
                recorded[b["user_id"], b["occurred_at"][:10], cents].append(b["id"])
            if b["split_of_id"]:
                orders[b["split_of_id"]].append(b)
    for order in orders.values():  # 文件里是一整单，账本里按商品拆成了几笔
        recorded[order[0]["user_id"], order[0]["occurred_at"][:10], sum(map(paid_cents, order))].append(order[0]["id"])
    fresh, twins, used = [], [], set()
    for e in entries:
        same = [
            b for cents in (e.amount_cents + e.refunded_cents, e.amount_cents)
            for b in recorded.get((members[e.member], e.occurred_at[:10], cents), ()) if b not in used
        ]
        if same:
            used.add(same[0])
            twins.append((e, same[0]))
        else:
            fresh.append(e)
    return fresh, twins


# === 预览与写入 ===


def _note(e: Entry, category_name: str) -> str:
    """几个分类并成一个之后，原来更细的叫法留在备注里，以后还能按它找出来。"""
    sub, category = ("" if x in ("其他", "其它") or x in category_name else x for x in (e.sub, e.category))
    if not e.note:
        return sub or category
    return f"{sub} · {e.note}" if sub and sub not in e.note else e.note


def preview(
    conn: sqlite3.Connection, settings: Settings, statement: Statement, choices: dict[str, Any]
) -> dict[str, Any]:
    """
    choices：{"categories": {"文件里的叫法": 分类 ID 或 "new"}, "members": {…}, "twins": 疑似记过的要不要也导入}，
    没选的先按建议来。返回里 to 为 null 的，必须选好才能导入。
    """
    p = _plan(conn, settings, statement, choices)
    users = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM users")}
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}
    # 文件里的叫法导入后叫什么，还没选的是空的
    members = {m["name"]: m["name"] if m["to"] == NEW else users.get(m["to"], "") for m in p.members}
    categories = {c["name"]: c["name"] if c["to"] == NEW else names.get(c["to"], "") for c in p.categories}
    entries = sorted(p.entries, key=lambda e: e.occurred_at, reverse=True)

    def sample(e: Entry) -> dict[str, Any]:
        category = names.get(e.category_id) or categories.get(e.category, "")
        return {
            "date": e.occurred_at[:10], "category": category, "note": _note(e, category) or e.merchant,
            "amount": money(e.amount_cents), "member": members[e.member],
        }

    def lines(items: list[str]) -> dict[str, Any]:
        return {"count": len(items), "lines": items[:MAX_LINES]}

    return {
        "count": len(entries),
        "total_yuan": sum(e.amount_cents for e in entries) / 100,
        "first": entries[-1].occurred_at[:10] if entries else "",
        "last": entries[0].occurred_at[:10] if entries else "",
        "known": p.known,
        "skipped": p.skipped,
        "categories": p.categories,
        "members": p.members,
        "samples": [sample(e) for e in entries[:5]],
        "twins": lines([
            f"{e.occurred_at[:10]} {e.note or e.sub or e.merchant or e.category} {money(e.amount_cents)}"
            for e, _ in p.twins
        ]),
        "problems": lines(statement.problems),
    }


def run(
    conn: sqlite3.Connection, settings: Settings, statement: Statement, choices: dict[str, Any]
) -> dict[str, Any]:
    """写进账本，返回导入了几笔、其中几笔要核对。choices 见 preview。"""
    p = _plan(conn, settings, statement, choices)
    if undecided := [c["name"] or "没写的" for c in (*p.members, *p.categories) if c["to"] is None]:
        raise LedgerError(f"还没选好归到哪里：{'、'.join(undecided)}")
    rows = [(e, None) for e in p.entries] + (p.twins if choices.get("twins") else [])
    if not rows:
        raise LedgerError("没有可以导入的账单")
    also: list[SideChange] = []
    members = {
        m["name"]: create_member(conn, clean_member_name(m["name"])) if m["to"] == NEW else m["to"] for m in p.members
    }
    categories = {c["name"]: _add_category(conn, c["name"], also) if c["to"] == NEW else c["to"] for c in p.categories}
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}

    now, to_review = now_cst_str(), 0
    before: dict[int, tuple[Entry, int]] = {}
    for e, twin in sorted(rows, key=lambda r: r[0].occurred_at):
        user_id, category_id = members[e.member], e.category_id or categories[e.category]
        review: dict[str, Any] = {}
        if twin:
            review = {"status": "pending_confirm", "duplicate_of_id": twin,
                      "review_reason": f"当天已经记过一笔 {money(e.amount_cents)}，暂未重复计入"}
        elif user_id in before and (seconds := _double_tap(before[user_id][0], e)) is not None:
            review = {"duplicate_of_id": before[user_id][1],
                      "review_reason": f"和前一笔一样，只隔了 {seconds} 秒，可能是手抖记了两次（目前两笔都已计入）"}
        if review:
            review.update(needs_review=1, review_kind="duplicate")
            to_review += 1
        values = {
            "external_id": e.key,
            "user_id": user_id,
            "amount_cents": e.amount_cents,
            "refunded_cents": e.refunded_cents,
            "occurred_at": e.occurred_at,
            "category_id": category_id,
            "merchant": e.merchant[:100],
            "note": _note(e, names[category_id])[:150],
            "raw_excerpt": "导入：" + "/".join(filter(None, (e.category, e.sub, e.note))),
            "source": "csv_import",
            **review,
            "created_at": e.occurred_at,  # 不算“最近录入”，否则助理当晚要把几年的旧账都复核一遍
            "updated_at": now,
        }
        sql = f"INSERT INTO expenses ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})"
        before[user_id] = (e, conn.execute(sql, tuple(values.values())).lastrowid)

    total = sum(e.amount_cents for e, twin in rows if not twin)
    log(conn, "ledger", f"导入 {len(rows)} 笔历史账单，计入 {money(total)}（{statement.file_name}）", also=also)
    return {"count": len(rows), "total_yuan": total / 100, "to_review": to_review}


def _add_category(conn: sqlite3.Connection, name: str, also: list[SideChange]) -> int:
    """新建分类，停用过同名的就重新启用。撤销导入时会跟着停用。"""
    old = conn.execute("SELECT id, is_active FROM categories WHERE name = ?", (name,)).fetchone()
    if old and old["is_active"]:
        return old["id"]
    if old:
        conn.execute("UPDATE categories SET is_active = 1 WHERE id = ?", (old["id"],))
    category_id = old["id"] if old else conn.execute("INSERT INTO categories (name) VALUES (?)", (name,)).lastrowid
    also.append(("categories", category_id, {"is_active": (0, 1)}))
    return category_id


def _double_tap(a: Entry, b: Entry) -> int | None:
    """同一个人记的一模一样的两笔只隔几秒，多半是手抖。返回隔了几秒，不像的返回 None。"""
    if not (a.has_clock and b.has_clock) or (a.amount_cents, a.category) != (b.amount_cents, b.category):
        return None
    seconds = int((datetime.fromisoformat(b.occurred_at) - datetime.fromisoformat(a.occurred_at)).total_seconds())
    return seconds if seconds <= _DOUBLE_TAP_SECONDS else None
