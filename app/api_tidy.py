"""整理账单的接口：漏记提示、批量改分类和删除、合并分类。"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.activity import SideChange, log
from app.api_common import as_int, json_body, require_actor, require_admin, resolve_category_id, resolve_user_id
from app.db import CST, now_cst_str
from app.hints import all_hints
from app.ledger import delete_expense, money

MAX_BATCH = 5000


# === 漏记提示 ===


def _today() -> date:
    return datetime.now(CST).date()


async def api_hints(request: Request) -> JSONResponse:
    """
    可能漏记的：gaps（断档的日子）、bills（没出现的固定账单）。muted 是不再提醒的固定账单。

    成员只看到自己的断档；固定账单全家一起看。助理能看到每个人的断档，user_name 说明是谁的。
    """
    actor = require_actor(request, "assistant")
    with request.app.state.db.session() as conn:
        members = [actor.user_id]
        if actor.kind == "assistant":
            members = [r["id"] for r in conn.execute("SELECT id FROM users WHERE disabled_at = '' ORDER BY id")]
        return JSONResponse(all_hints(conn, members, _today()))


def _day(body: dict[str, Any], name: str) -> date:
    try:
        return date.fromisoformat(str(body.get(name)))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} 的格式应为 YYYY-MM-DD")


async def api_hint_days(request: Request) -> JSONResponse:
    """{"from", "to"} 这几天没花钱，不用再提。"quiet": false 是收回这句话。助理代答时加 user_name。"""
    actor = require_actor(request, "assistant")
    body = await json_body(request)
    first, last = _day(body, "from"), _day(body, "to")
    if not timedelta(0) <= last - first <= timedelta(days=366):
        raise HTTPException(status_code=400, detail="日期范围不对")
    days = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    with request.app.state.db.session(actor) as conn:
        user_id = resolve_user_id(conn, actor.user_id, body.get("user_id"), body.get("user_name"))
        sql = "INSERT OR IGNORE INTO quiet_days (user_id, day) VALUES (?, ?)"
        if not body.get("quiet", True):
            sql = "DELETE FROM quiet_days WHERE user_id = ? AND day = ?"
        conn.executemany(sql, [(user_id, d) for d in days])
    return JSONResponse({"ok": True})


async def api_hint_bills(request: Request) -> JSONResponse:
    """{"label", "month"} 这一期没有这笔固定账单；不写 month 就是以后都不提醒。"skip": false 是收回这句话。"""
    actor = require_actor(request, "assistant")
    body = await json_body(request)
    label, month = str(body.get("label") or "").strip(), str(body.get("month") or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="缺少 label")
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(status_code=400, detail="month 的格式应为 YYYY-MM，照抄提示里的就行")
    sql = "INSERT OR IGNORE INTO skipped_bills (label, month) VALUES (?, ?)"
    if not body.get("skip", True):
        sql = "DELETE FROM skipped_bills WHERE label = ? AND month = ?"
    with request.app.state.db.session(actor) as conn:
        conn.execute(sql, (label[:50], month))
    return JSONResponse({"ok": True})


# === 批量整理 ===


async def api_expenses_batch(request: Request) -> JSONResponse:
    """
    一次整理很多笔：{"ids": [...], "category_id": 5} 改分类，{"ids": [...], "action": "delete"} 删除。

    返回的 batch 可以用 POST /activity/{batch}/undo 整批撤销。
    """
    actor = require_actor(request)
    body = await json_body(request)
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="ids 要是账单编号的数组，至少一个")
    if len(ids) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"一次最多整理 {MAX_BATCH} 笔，请分几次来")
    ids = list(dict.fromkeys(as_int(i, "ids") for i in ids))
    with request.app.state.db.session(actor) as conn:
        marks = ", ".join("?" * len(ids))
        bills = conn.execute(f"SELECT * FROM expenses WHERE id IN ({marks}) AND status != 'deleted'", ids).fetchall()
        if body.get("action") == "delete":
            for b in bills:
                delete_expense(conn, b["id"])
            cents = sum(b["amount_cents"] for b in bills if b["status"] == "active")
            said = f"删除了 {len(bills)} 笔，共 {money(cents)}"
        else:
            category_id = resolve_category_id(conn, body.get("category_id"), body.get("category_name"))
            name = conn.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()["name"]
            bills = [b for b in bills if b["category_id"] != category_id]
            conn.executemany(
                "UPDATE expenses SET category_id = ?, updated_at = ? WHERE id = ?",
                [(category_id, now_cst_str(), b["id"]) for b in bills],
            )
            # 人已经亲自定了分类，“分类拿不准”的就不用再问了；是不是重复、有没有退款还得照问
            conn.executemany(
                """
                UPDATE expenses SET needs_review = 0, review_kind = '', review_reason = ''
                WHERE id = ? AND status = 'active' AND review_kind IN ('', 'category')
                """,
                [(b["id"],) for b in bills],
            )
            said = f"把 {len(bills)} 笔改到「{name}」"
        if len(bills) > 1:  # 只有一笔时，操作记录自己会写清楚改了什么
            log(conn, "ledger", said)
        batch = conn.batch()
    return JSONResponse({"changed": len(bills), "batch": batch})


async def api_category_merge(request: Request) -> JSONResponse:
    """
    把一个分类并到另一个：{"into_category_id": 5}。账单（包括删掉的）和商户记忆都搬过去，原来的分类停用。

    返回的 batch 可以用 POST /activity/{batch}/undo 撤销，全部搬回来。
    """
    actor = require_admin(request)
    source_id = int(request.path_params["category_id"])
    target_id = as_int((await json_body(request)).get("into_category_id"), "into_category_id")
    with request.app.state.db.session(actor) as conn:
        found = {r["id"]: r for r in conn.execute("SELECT * FROM categories WHERE id IN (?, ?)", (source_id, target_id))}
        if len(found) != 2:
            raise HTTPException(status_code=400, detail="请选择另一个分类来合并")
        source, target = found[source_id], found[target_id]
        if not target["is_active"]:
            raise HTTPException(status_code=400, detail=f"「{target['name']}」已停用，请先启用再合并")
        changed = conn.execute(
            """
            UPDATE expenses SET category_id = ?, updated_at = CASE status WHEN 'deleted' THEN updated_at ELSE ? END
            WHERE category_id = ?
            """,
            (target_id, now_cst_str(), source_id),
        ).rowcount
        also: list[SideChange] = [
            ("merchant_rules", r["id"], {"category_id": (source_id, target_id)})
            for r in conn.execute("SELECT id FROM merchant_rules WHERE category_id = ?", (source_id,))
        ]
        conn.execute("UPDATE merchant_rules SET category_id = ? WHERE category_id = ?", (target_id, source_id))
        if source["is_active"]:
            conn.execute("UPDATE categories SET is_active = 0 WHERE id = ?", (source_id,))
            also.append(("categories", source_id, {"is_active": (1, 0)}))
        log(conn, "ledger", f"把分类「{source['name']}」并入「{target['name']}」", also=also)
        batch = conn.batch()
    return JSONResponse({"changed": changed, "batch": batch})


ROUTES = [
    Route("/api/v1/hints", api_hints, methods=["GET"]),
    Route("/api/v1/hints/days", api_hint_days, methods=["POST"]),
    Route("/api/v1/hints/bills", api_hint_bills, methods=["POST"]),
    Route("/api/v1/expenses/batch", api_expenses_batch, methods=["POST"]),
    Route("/api/v1/categories/{category_id:int}/merge", api_category_merge, methods=["POST"]),
]
