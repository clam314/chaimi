"""
操作记录：谁在什么时候改了什么，以及把一次操作恢复回去。

账单的增删改由数据库触发器记下改动前后的样子（见 db.py），不靠各个接口自觉；分类、规则、账号这类操作由接口
调用 log() 写一句话。同一次操作的所有改动共用一个 batch，恢复时一起恢复。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.db import EXPENSE_SNAPSHOT, EXPENSE_TRACKED, now_cst_str
from app.ledger import LedgerError, delete_expense, forget_expense, money

MAX_LINES = 6

_FIELD_LABELS = {
    "amount_cents": "金额", "refunded_cents": "退款", "occurred_at": "时间", "category_id": "分类",
    "merchant": "商户", "note": "备注", "user_id": "记账人",
}


# 账单以外的一处改动：(表, 编号, {列: (改之前, 改之后)})
SideChange = tuple[str, int, dict[str, Any]]


def log(conn: sqlite3.Connection, topic: str, detail: str, also: list[SideChange] | None = None) -> None:
    """
    topic: ledger（分类与规则，所有成员可见）| account（成员、设备、密钥、备份，只有管理员可见）

    also：账单以外的连带改动，例如合并分类时搬走的商户记忆，撤销时一起还原。
    """
    conn.execute(
        "INSERT INTO activity (at, topic, detail, before_json) VALUES (?, ?, ?, ?)",
        (now_cst_str(), topic, detail, json.dumps(also, ensure_ascii=False) if also else ""),
    )


_IN_BATCH = "(batch = ? OR (batch IS NULL AND id = ?))"


def _batch_rows(conn: sqlite3.Connection, batch: int) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM activity WHERE {_IN_BATCH} ORDER BY id", (batch, batch)).fetchall()


def _bill_changes(rows: list[sqlite3.Row]) -> dict[int, tuple[dict[str, Any] | None, dict[str, Any]]]:
    """账单 ID -> (改动前, 改动后)。一次操作可能对同一笔账改了几步，只取最初和最后的样子；新记的账没有“改动前”。"""
    changes: dict[int, tuple[dict[str, Any] | None, dict[str, Any]]] = {}
    for r in rows:
        if r["topic"] != "expense":
            continue
        before = _bill(r["before_json"]) if r["before_json"] else None
        if r["expense_id"] in changes:
            before = changes[r["expense_id"]][0]
        changes[r["expense_id"]] = (before, _bill(r["after_json"]))
    return changes


def _bill(snapshot: str) -> dict[str, Any]:
    return {"refunded_cents": 0, "split_of_id": None, **json.loads(snapshot)}  # 旧版留下的记录里没有这两项


def _was_there(before: dict[str, Any] | None) -> bool:
    """改动之前是一笔没删掉的账。恢复这次改动就要让它回来，从回收站里清掉之后就做不到了。"""
    return before is not None and before["status"] != "deleted"


def _side_changes(rows: list[sqlite3.Row]) -> list[SideChange]:
    return [change for r in rows if r["topic"] != "expense" and r["before_json"] for change in json.loads(r["before_json"])]


# === 查看 ===


class Wording:
    """把改动前后的数据写成一句人话。"""

    def __init__(self, conn: sqlite3.Connection):
        self.users = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM users")}
        self.categories = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}
        self.purged = {r["id"] for r in conn.execute("SELECT id FROM expenses WHERE purged_at != ''")}

    def bill(self, b: dict[str, Any]) -> str:
        return f"{b['note'] or b['merchant'] or self.categories.get(b['category_id'], '账单')} {money(b['amount_cents'])}"

    def value(self, field: str, val: Any) -> str:
        if field in ("amount_cents", "refunded_cents"):
            return money(val)
        if field == "occurred_at":
            return val[:16]
        if field in ("category_id", "user_id"):
            return (self.categories if field == "category_id" else self.users).get(val, "未知")
        return val or "（空）"

    def details(self, before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
        if before is None:
            return []
        return [
            f"{label} {self.value(f, before[f])} → {self.value(f, after[f])}"
            for f, label in _FIELD_LABELS.items()
            if before[f] != after[f]
        ]

    @staticmethod
    def action(before: dict[str, Any] | None, after: dict[str, Any]) -> str:
        if before is None:
            return "记了" if after["status"] == "active" else "挂起"
        if before["status"] == after["status"]:
            return "修改"
        if before["status"] == "deleted":
            return "恢复"
        return {"deleted": "删除", "pending_confirm": "挂起", "active": "确认计入"}[after["status"]]


def _render(rows: list[sqlite3.Row], words: Wording, max_lines: int = MAX_LINES) -> dict[str, Any]:
    bills = _bill_changes(rows)
    changes = list(bills.values())
    gone = any(eid in words.purged and _was_there(before) for eid, (before, _) in bills.items())
    title = "；".join(r["detail"] for r in rows if r["detail"])
    lines = []
    for before, after in changes:
        details = words.details(before, after)
        lines.append(f"{words.action(before, after)} {words.bill(after)}" + (f"（{'，'.join(details)}）" if details else ""))
    if not title and len(changes) == 1:
        title, lines = f"{words.action(*changes[0])} {words.bill(changes[0][1])}", words.details(*changes[0])
    elif not title and all(before is None for before, _ in changes):
        title = f"记了 {len(changes)} 笔，共 {money(sum(after['amount_cents'] for _, after in changes))}"
    elif not title:
        title = f"改动了 {len(changes)} 笔"
    head = rows[0]
    return {
        "id": head["batch"] or head["id"],
        "at": head["at"],
        "actor_kind": head["actor_kind"],
        "actor_name": head["actor_name"] or "直接改库",
        "title": title,
        "lines": lines[:max_lines],
        "more_lines": max(0, len(lines) - max_lines),
        "undone": head["undone_at"] != "",
        "can_undo": bool(changes or _side_changes(rows)) and not head["undone_at"] and not gone,
    }


def list_activity(
    conn: sqlite3.Connection,
    with_account: bool,
    with_new_bills: bool,
    before: int = 0,
    limit: int = 30,
    topic: str = "",
    actor_kind: str = "",
    actor_id: int = 0,
) -> list[dict[str, Any]]:
    """
    最近的操作，新的在前。before 传上一页最后一条的 id 即可接着往下翻；topic、actor_* 用来筛选，留空就是不限。

    with_new_bills=False 时略去单纯的新记账，否则真正要找的修改和删除会被淹没。
    """
    where = ["(:before = 0 OR id < :before)", "(:topic = '' OR topic = :topic)"]
    where += ["(:kind = '' OR actor_kind = :kind)", "(:actor = 0 OR actor_id = :actor)"]
    if not with_account:
        where.append("topic != 'account'")
    if not with_new_bills:
        where.append("(before_json != '' OR detail != '')")
    batches: list[int] = []
    for r in conn.execute(
        f"SELECT COALESCE(batch, id) AS batch FROM activity WHERE {' AND '.join(where)} ORDER BY id DESC",
        {"before": before, "topic": topic, "kind": actor_kind, "actor": actor_id},
    ):
        if r["batch"] not in batches:
            if len(batches) == limit:
                break
            batches.append(r["batch"])
    words = Wording(conn)
    return [_render(_batch_rows(conn, b), words) for b in batches]


def get_activity(conn: sqlite3.Connection, batch: int, with_account: bool) -> dict[str, Any]:
    """一次操作的全部明细。列表里一次改动很多笔时只显示前几行。"""
    rows = _batch_rows(conn, batch)
    if not rows or (not with_account and any(r["topic"] == "account" for r in rows)):
        raise LedgerError("找不到这条操作记录", 404)
    return _render(rows, Wording(conn), max_lines=len(rows))


# === 恢复 ===


def undo(conn: sqlite3.Connection, batch: int) -> None:
    """
    把一次操作涉及的账单恢复成操作之前的样子；那次新记的账则删掉。恢复本身也是一次操作，同样会被记下、可以再撤回。

    只要其中有一笔后来又被改过就整个拒绝：悄悄盖掉别人后来的修改，或者只恢复一半，都会让总额出错。
    商户记忆这类连带改动不影响总额，后来又改过的就留着不动。
    """
    rows = _batch_rows(conn, batch)
    changes, side = _bill_changes(rows), _side_changes(rows)
    if not changes and not side:
        raise LedgerError("这条记录没有可以恢复的账单", 404)
    if rows[0]["undone_at"]:
        raise LedgerError("这次操作已经恢复过了", 409)
    words = Wording(conn)
    imported = set()
    for eid, (before, after) in changes.items():
        now = conn.execute("SELECT * FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not now or any(now[f] != after[f] for f in EXPENSE_TRACKED):
            raise LedgerError(f"「{words.bill(after)}」后来又被改过，不能直接恢复，请在流水里手动修改", 409)
        if now["purged_at"] and _was_there(before):
            raise LedgerError(f"「{words.bill(after)}」已经从回收站里清掉了，不能再恢复", 409)
        twin = before["duplicate_of_id"] if before else None
        if twin and not conn.execute("SELECT 1 FROM expenses WHERE id = ?", (twin,)).fetchone():
            raise LedgerError(f"和「{words.bill(after)}」重复的那笔已经不在了，不能直接恢复", 409)
        if now["source"] == "csv_import":
            imported.add(eid)

    log(conn, "ledger", f"恢复了 {rows[0]['actor_name']} 在 {rows[0]['at'][5:16]} 的操作", also=_revert(conn, side))
    columns = ", ".join(f"{c} = ?" for c in EXPENSE_SNAPSHOT)
    for eid, (before, after) in reversed(changes.items()):
        whole = changes.get(after["split_of_id"], (None, None))[0]
        # 那次把一单拆成了几笔的，拆出来的也整条去掉：留在回收站里，一恢复就和整单算重了
        carved = whole is not None and not whole["split_of_id"]
        if before is None and (eid in imported or carved):
            forget_expense(conn, eid)
        elif before is None:
            delete_expense(conn, eid)
        else:
            conn.execute(
                f"UPDATE expenses SET {columns}, updated_at = ? WHERE id = ?",
                (*(before[c] for c in EXPENSE_SNAPSHOT), now_cst_str(), eid),
            )
    conn.execute(f"UPDATE activity SET undone_at = ? WHERE {_IN_BATCH}", (now_cst_str(), batch, batch))


def _revert(conn: sqlite3.Connection, side: list[SideChange]) -> list[SideChange]:
    """还原账单以外的改动，返回这次又改了什么，好让恢复本身也能撤回。"""
    done: list[SideChange] = []
    for table, row_id, columns in side:
        now = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        if not now or any(now[c] != after for c, (_, after) in columns.items()):
            continue
        conn.execute(
            f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ?",
            (*(before for before, _ in columns.values()), row_id),
        )
        done.append((table, row_id, {c: (after, before) for c, (before, after) in columns.items()}))
    return done
