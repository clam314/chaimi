from __future__ import annotations

import calendar
import csv
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app import activity, admin_prefs, ai_settings, api_accounts, api_admin, api_inbox, api_tidy, mcp, oauth
from app.ai import AIUnavailableError, reclassify_expenses_with_ai
from app.api_common import (
    as_int,
    assistant_names,
    category_to_find,
    json_body,
    member_to_find,
    recognizer,
    require_actor,
    require_admin,
    resolve_category_id,
    resolve_user_id,
    serialize_expense,
    yuan,
)
from app.auth import COOKIE_NAME, LoginThrottle, count_passkeys, get_member, has_admin, sync_env_assistant
from app.webauthn import ChallengeStore, inspect_origin
from app.backup import BackupError, BackupKeeper, open_database
from app.config import Settings, get_settings
from app.db import CST, Database, now_cst_str
from app.ledger import (
    EXPENSE_SELECT,
    LARGE_TRANSFER_CENTS,
    VALID_SOURCES,
    LedgerError,
    amounts_from_body,
    check_rule_pattern,
    delete_expense,
    find_same_day_same_amount,
    get_expense,
    goods_of,
    learn_rule_from_expense,
    merge_expense,
    normalize_occurred_at,
    paid_cents,
    restore_expense,
    rule_limits,
    save_merchant_rule,
    split_bill,
)
from app.pipeline import InboxProcessor
from app.review import Reviewer

logger = logging.getLogger("jizhang")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _source_text(val: Any) -> str:
    """账单来源。旧版接口把助理来源写作 muse，已接入的助理可能还在传，等同 assistant。"""
    text = str(val or "").strip()
    return "assistant" if text == "muse" else text


def _period_param(raw: str, default: str = "") -> str:
    """校验 YYYY 或 YYYY-MM。"""
    period = raw.strip() or default
    if period and not re.fullmatch(r"[12]\d{3}(-(0[1-9]|1[0-2]))?", period):
        raise HTTPException(status_code=400, detail="月份格式应为 YYYY-MM 或 YYYY")
    return period


def _moment_param(raw: str, fill_time: str, label: str) -> str:
    """校验查账的起止时间，只有日期时补 fill_time。写错了要说出来，拿去硬比会悄悄少算或多算。"""
    if not raw.strip():
        return ""
    try:
        return normalize_occurred_at(raw, fill_time)
    except LedgerError:
        raise HTTPException(status_code=400, detail=f"{label} 要写成 2026-11-01 这样的日期")


def _collect_field_updates(conn: Any, existing: Any, body: dict[str, Any]) -> dict[str, Any]:
    """从请求体收集账单字段修改，编辑 (PATCH) 与核对 (resolve) 共用。"""
    updates: dict[str, Any] = {}
    if any(f"{name}_{unit}" in body for name in ("amount", "paid", "refunded") for unit in ("yuan", "cents")):
        updates["amount_cents"], updates["refunded_cents"] = amounts_from_body(body, existing)
    if "category_id" in body or "category_name" in body:
        updates["category_id"] = resolve_category_id(
            conn, body.get("category_id"), body.get("category_name"), keep=existing["category_id"]
        )
    if "user_id" in body or "user_name" in body:
        updates["user_id"] = resolve_user_id(
            conn, existing["user_id"], body.get("user_id"), body.get("user_name")
        )
    if "occurred_at" in body:
        updates["occurred_at"] = normalize_occurred_at(body["occurred_at"], existing["occurred_at"][11:])
    if "merchant" in body:
        updates["merchant"] = str(body["merchant"] or "").strip()[:100]
    if "note" in body:
        updates["note"] = str(body["note"] or "").strip()[:150]
    return updates


def _write_expense(conn: Any, expense_id: int, updates: dict[str, Any]) -> None:
    updates = {**updates, "updated_at": now_cst_str()}
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE expenses SET {cols} WHERE id = ?", [*updates.values(), expense_id])


def _log_rule(conn: Any, rule_id: int) -> None:
    rule = conn.execute(
        "SELECT mr.pattern, c.name FROM merchant_rules mr JOIN categories c ON c.id = mr.category_id WHERE mr.id = ?",
        (rule_id,),
    ).fetchone()
    activity.log(conn, "ledger", f"记住「{rule['pattern']}」归到「{rule['name']}」")


def _maybe_learn_rule(
    conn: Any,
    expense_id: int,
    body: dict[str, Any],
    large_transfer_cents: int = LARGE_TRANSFER_CENTS,
) -> int | None:
    if not body.get("save_merchant_rule"):
        return None
    exp = get_expense(conn, expense_id)
    rule_id = learn_rule_from_expense(
        conn,
        merchant=exp["merchant"],
        category_id=exp["category_id"],
        default_note=exp["note"],
        amount_cents=exp["amount_cents"],
        pattern=str(body.get("rule_pattern") or ""),
        large_transfer_cents=large_transfer_cents,
    )
    if rule_id:
        _log_rule(conn, rule_id)
    return rule_id


# === Route Handlers ===


async def api_health(request: Request) -> JSONResponse:
    with request.app.state.db.session() as conn:
        return JSONResponse({"ok": True, "recognizer": recognizer(conn, request.app.state.settings)})


async def api_meta(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings

    with db.session() as conn:
        me: dict[str, Any] = {"kind": actor.kind, "user_id": actor.user_id, "user_name": actor.user_name}
        passkey_cnt = 0
        if actor.kind == "user":
            member = get_member(conn, actor.user_id)
            has_password = bool(settings.password_login_enabled and member["password_hash"] != "")
            me.update(role=actor.role, has_password=has_password, voice_mode=member["voice_mode"])
            passkey_cnt = count_passkeys(conn, actor.user_id)
        assistants, recognized_by = assistant_names(conn), recognizer(conn, settings)
        users = []
        for u in conn.execute("SELECT id, name, payment_aliases, disabled_at FROM users ORDER BY id ASC").fetchall():
            users.append(
                {
                    "id": u["id"],
                    "name": u["name"],
                    "payment_aliases": json.loads(u["payment_aliases"] or "[]"),
                    "is_active": not u["disabled_at"],  # 停用的人不能再记新账，但旧账还在 TA 名下
                }
            )
        categories = []
        for c in conn.execute(
            "SELECT * FROM categories ORDER BY is_active DESC, sort_order ASC, id ASC"
        ).fetchall():
            categories.append(
                {
                    "id": c["id"],
                    "name": c["name"],
                    "icon": c["icon"],
                    "sort_order": c["sort_order"],
                    "is_active": bool(c["is_active"]),
                    "quick_tags": json.loads(c["quick_tags"] or "[]"),
                    "ai_hint": c["ai_hint"],
                }
            )
        review_cnt = conn.execute(
            """
            SELECT COUNT(*) FROM expenses
            WHERE (status = 'active' AND needs_review = 1) OR status = 'pending_confirm'
            """
        ).fetchone()[0]
        waiting_inbox_cnt = conn.execute(
            "SELECT COUNT(*) FROM inbox_jobs WHERE status IN ('pending', 'processing', 'waiting_retry')"
        ).fetchone()[0]

    return JSONResponse(
        {
            "now": now_cst_str(),
            "actor": me,
            "users": users,
            "categories": categories,
            "counts": {
                "review_queue_count": review_cnt,
                "waiting_inbox_count": waiting_inbox_cnt,
            },
            "ai": {
                "recognizer": recognized_by,
                "models": [{"role": m.role, "model": m.model, "host": m.host} for m in settings.ai_models],
                "problems": settings.ai_problems,
                "assistant": {"enabled": bool(assistants), "name": "、".join(assistants)},
                "nightly_review": settings.review_by,
            },
            "auth": {
                "password_login": settings.password_login_enabled,
                "passkey_count": passkey_cnt,
                "rp_id": settings.effective_rp_id,
                "webauthn": inspect_origin(request, settings).as_dict(),
            },
        }
    )


def _refuse_reused_id(old: Any, new: dict[str, Any], dated: bool, now: str) -> None:
    """
    同一个编号只有原样重发才当作同一笔。助理换个对话就可能从头编号，撞上以前用过的：
    要是照样回“成功”，这笔账其实没记上，谁也不会发现。
    """
    # 没写时间就是“刚刚”，只认今天记的那笔
    same_day = new["occurred_at"][:10] == old["occurred_at"][:10] if dated else now[:10] == old["created_at"][:10]
    if old["status"] != "deleted" and same_day and all(old[k] == v for k, v in new.items() if k != "occurred_at"):
        return
    what = old["note"] or old["merchant"] or old["category_name"]
    bill = f"{old['occurred_at'][:10]}「{old['user_name']}」{what} {yuan(paid_cents(old)):.2f} 元（id {old['id']}）"
    if old["status"] == "deleted":
        advice = "，后来删掉了。要的话把它恢复；是另一笔账，就换个编号重发"
    else:
        advice = "。是同一笔就不用再记；是另一笔账，就换个编号重发"
    raise HTTPException(status_code=409, detail=f"没有记：编号 {old['external_id']} 已经用过，记的是 {bill}{advice}")


async def api_expenses_create(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    body = await json_body(request)

    is_batch = "items" in body
    raw_list = body["items"] if is_batch else [body]
    if not isinstance(raw_list, list) or not raw_list or not all(isinstance(x, dict) for x in raw_list):
        raise HTTPException(status_code=400, detail="items 必须是非空的账单数组")
    now = now_cst_str()
    created: list[dict[str, Any]] = []

    with db.session(actor) as conn:
        for entry in raw_list:
            amount_cents, refunded_cents = amounts_from_body(entry)
            new = {
                "user_id": resolve_user_id(conn, actor.user_id, entry.get("user_id"), entry.get("user_name")),
                "amount_cents": amount_cents,
                "refunded_cents": refunded_cents,
                "occurred_at": normalize_occurred_at(entry.get("occurred_at") or now, now[11:]),
                "category_id": resolve_category_id(conn, entry.get("category_id"), entry.get("category_name")),
                "merchant": str(entry.get("merchant") or "").strip()[:100],
                "note": str(entry.get("note") or "").strip()[:150],
            }
            source = _source_text(entry.get("source")) or ("assistant" if actor.kind == "assistant" else "manual")
            if source not in VALID_SOURCES:
                raise HTTPException(status_code=400, detail=f"不支持的 source: {source}")

            ext_id = str(entry.get("request_id") or entry.get("external_id") or "").strip() or None
            bill = None
            if ext_id:
                bill = conn.execute(EXPENSE_SELECT + " WHERE e.external_id = ?", (ext_id,)).fetchone()
            if bill:
                _refuse_reused_id(bill, new, bool(entry.get("occurred_at")), now)
            else:
                cur = conn.execute(
                    f"""
                    INSERT INTO expenses ({", ".join(new)}, external_id, source, status, needs_review, created_at, updated_at)
                    VALUES ({", ".join("?" * len(new))}, ?, ?, 'active', 0, ?, ?)
                    """,
                    (*new.values(), ext_id, source, now, now),
                )
                bill = get_expense(conn, cur.lastrowid)
            ser = serialize_expense(bill)
            # 先传了截图、又随手补记同一笔：人主动记的不拦截，但要提醒。只看比它先记的，重发时的回答才和第一次一样
            batch_ids = [bill["id"], *(c["id"] for c in created)]
            ser["possible_duplicates"] = [
                serialize_expense(r)
                for r in find_same_day_same_amount(conn, bill["user_id"], paid_cents(bill), bill["occurred_at"], batch_ids)
                if r["id"] < bill["id"]
            ]
            created.append(ser)

    if is_batch:
        return JSONResponse({"expenses": created, "count": len(created)}, status_code=201)
    return JSONResponse({"expense": created[0]}, status_code=201)


async def api_expenses_list(request: Request) -> JSONResponse:
    require_actor(request, "assistant")
    db: Database = request.app.state.db
    qp = request.query_params

    where = ["e.purged_at = ''"]  # 从回收站里清掉的，哪里都不再列出来
    params: list[Any] = []

    status_filter = qp.get("status", "active").strip()
    if status_filter not in ("active", "pending_confirm", "deleted", "all_visible", "all"):
        raise HTTPException(status_code=400, detail=f"不支持的 status: {status_filter}")
    if status_filter == "all_visible":
        where.append("e.status IN ('active', 'pending_confirm')")
    elif status_filter == "all":
        pass
    else:
        where.append("e.status = ?")
        params.append(status_filter)

    month = _period_param(qp.get("month", ""))
    if month:
        where.append("e.occurred_at LIKE ?")
        params.append(f"{month}%")

    if since := _moment_param(qp.get("from", ""), "00:00:00", "from"):
        where.append("e.occurred_at >= ?")
        params.append(since)
    if until := _moment_param(qp.get("to", ""), "23:59:59", "to"):
        where.append("e.occurred_at <= ?")
        params.append(until)

    with db.session() as conn:
        if qp.get("category_id"):
            where.append("e.category_id = ?")
            params.append(as_int(qp["category_id"], "category_id"))
        elif name := qp.get("category_name", "").strip():
            where.append("e.category_id = ?")
            params.append(category_to_find(conn, name))
        if qp.get("user_id"):
            where.append("e.user_id = ?")
            params.append(as_int(qp["user_id"], "user_id"))
        elif name := qp.get("user_name", "").strip():
            where.append("e.user_id = ?")
            params.append(member_to_find(conn, name))

    if qp.get("source"):
        where.append("e.source = ?")
        params.append(_source_text(qp["source"]))

    if qp.get("needs_review") in {"1", "true"}:
        where.append("e.needs_review = 1")

    kw = qp.get("keyword", "").strip()
    if kw:
        # 不用 LIKE：搜“50%”时，百分号会被当成“随便什么都行”。各栏之间隔一个换行，免得两栏拼起来碰巧对上
        columns = " || char(10) || ".join(["e.merchant", "e.note", "e.raw_excerpt", "c.name"])
        where.append(f"instr(lower({columns}), lower(?)) > 0")
        params.append(kw)

    where_sql = "WHERE " + " AND ".join(where)
    order = "e.updated_at DESC, e.id DESC" if qp.get("sort") == "updated" else "e.occurred_at DESC, e.id DESC"
    limit = min(5000, max(1, as_int(qp.get("limit", "100"), "limit")))
    offset = max(0, as_int(qp.get("offset", "0"), "offset"))

    with db.session() as conn:
        agg = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt, COALESCE(SUM(CASE WHEN e.status = 'active' THEN e.amount_cents ELSE 0 END), 0) AS total_cents
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            {where_sql}
            """,
            params,
        ).fetchone()
        rows = conn.execute(
            EXPENSE_SELECT + f"""
            {where_sql}
            ORDER BY {order}
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return JSONResponse(
        {
            "total_count": agg["cnt"],
            "active_sum_yuan": yuan(agg["total_cents"]),
            "expenses": [serialize_expense(r) for r in rows],
        }
    )


async def api_expense_update(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await json_body(request)
    new_status = body.get("status")
    if new_status is not None and new_status not in ("active", "pending_confirm", "deleted"):
        raise HTTPException(status_code=400, detail=f"不支持的 status: {new_status}")

    with db.session(actor) as conn:
        existing = get_expense(conn, eid)
        if existing["status"] == "deleted" and new_status != "deleted":
            if new_status is None:  # 一个人刚删掉，另一个人在没刷新的页面上改了它：不能悄悄又算回来
                raise HTTPException(status_code=409, detail="这笔已经删掉了，要改的话先从回收站里恢复")
            restore_expense(conn, eid)  # 因它删除才放行的那笔要重新挂起，只改 status 会两笔都算
            existing = get_expense(conn, eid)
        updates = _collect_field_updates(conn, existing, body)
        if new_status in {"active", "pending_confirm"}:
            updates["status"] = new_status
        was_held, final_status = existing["status"] == "pending_confirm", updates.get("status", existing["status"])
        if final_status == "pending_confirm" and not was_held:
            updates.update(needs_review=1, review_kind=existing["review_kind"] or "transfer")
        elif final_status != "pending_confirm" and (was_held or "needs_review" in body):
            if body.get("needs_review"):
                updates.update(
                    needs_review=1,
                    review_kind=existing["review_kind"] or "category",
                    review_reason=str(body.get("review_reason") or existing["review_reason"] or "").strip()[:150],
                )
            else:
                updates.update(needs_review=0, review_kind="", review_reason="")
        _write_expense(conn, eid, updates)
        if new_status == "deleted":
            delete_expense(conn, eid)
        saved_rule_id = _maybe_learn_rule(
            conn, eid, body, large_transfer_cents=request.app.state.settings.large_transfer_cents
        )
        updated = serialize_expense(get_expense(conn, eid))

    return JSONResponse({"expense": updated, "saved_merchant_rule_id": saved_rule_id})


async def api_expense_delete(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session(actor) as conn:
        delete_expense(conn, eid)
    return JSONResponse({"ok": True, "id": eid, "status": "deleted"})


async def api_expense_restore(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session(actor) as conn:
        restore_expense(conn, eid)
        row = get_expense(conn, eid)
    return JSONResponse({"expense": serialize_expense(row)})


async def api_review_queue(request: Request) -> JSONResponse:
    """
    返回当前所有待核对条目（已入账但分类存疑 + 暂挂起未入账的疑似重复/大额未知转账）。
    若传入 ?recent_days=2，同时附带近 N 天全部已入账流水供外部助理做晚间全局跨账单复核。
    nightly_review 是每晚复核由谁来做：不是 assistant 的，助理按时来了也到此为止。
    """
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    expire_hours = request.app.state.settings.review_expire_hours
    if expire_hours > 0:
        db.auto_expire_stale_review_flags(hours=expire_hours)

    recent_days = min(31, as_int(request.query_params.get("recent_days", "0"), "recent_days"))

    with db.session() as conn:
        rows = conn.execute(
            EXPENSE_SELECT + """
            WHERE (e.status = 'active' AND e.needs_review = 1)
               OR e.status = 'pending_confirm'
            ORDER BY CASE WHEN e.status = 'pending_confirm' THEN 0 ELSE 1 END,
                     e.occurred_at DESC, e.id DESC
            """
        ).fetchall()

        items = []
        for r in rows:
            ser = serialize_expense(r)
            if r["duplicate_of_id"]:
                orig = conn.execute(
                    EXPENSE_SELECT + """
                    WHERE e.id = ?
                    """,
                    (r["duplicate_of_id"],),
                ).fetchone()
                if orig:
                    ser["duplicate_target"] = serialize_expense(orig)
            items.append(ser)

        recent_context: list[dict[str, Any]] = []
        if recent_days > 0:
            # 同时看“最近发生”和“最近录入”：周末集中补传的往往是一周前的消费，只按消费时间筛会全部漏掉
            since = (datetime.now(CST) - timedelta(days=recent_days)).strftime("%Y-%m-%d %H:%M:%S")
            recent_rows = conn.execute(
                EXPENSE_SELECT + """
                WHERE e.status = 'active'
                  AND (e.occurred_at >= ? OR e.created_at >= ?)
                ORDER BY e.occurred_at DESC
                """,
                (since, since),
            ).fetchall()
            recent_context = [serialize_expense(x) for x in recent_rows]

    review_by = request.app.state.settings.review_by
    payload: dict[str, Any] = {"count": len(items), "items": items, "nightly_review": review_by}
    if recent_days > 0:
        if actor.kind == "assistant" and review_by == "assistant":
            request.app.state.reviewer.assistant_came(actor.ref_id)
        payload["recent_active_expenses"] = recent_context
    return JSONResponse(payload)


async def api_expense_resolve(request: Request) -> JSONResponse:
    """
    裁决存疑账单：
    action:
      - "confirm" / "update": 计入总支出(active)并消除问号；可同时修改金额/分类/备注/商户/时间/成员
      - "merge_into_existing": 确认是重复记录，将本条的信息补全到原账单上，并软删除本条
      - "discard": 非家庭支出、确认已退款或确认多余，软删除本条
    save_merchant_rule: bool (可选记住该商户归类规则)
    """
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await json_body(request)
    action = str(body.get("action") or "confirm").strip()

    with db.session(actor) as conn:
        exp = get_expense(conn, eid)
        if exp["status"] == "deleted":
            # 两个人先后处理同一条时，后来的“确认”不能把已忽略的账单重新计入
            raise HTTPException(status_code=409, detail="这笔已经被处理过了，请刷新查看")

        saved_rule_id = None
        if action in {"confirm", "update"}:
            updates = _collect_field_updates(conn, exp, body)
            updates.update(status="active", needs_review=0, review_kind="", review_reason="", reviewed=1)
            _write_expense(conn, eid, updates)
            saved_rule_id = _maybe_learn_rule(
                conn, eid, body, large_transfer_cents=request.app.state.settings.large_transfer_cents
            )
            if action == "confirm" and "category_id" not in updates:  # 人自己定了分类的就不拆
                split_bill(conn, eid, goods_of(conn, get_expense(conn, eid)))
        elif action == "merge_into_existing":
            target_id = body.get("target_expense_id") or exp["duplicate_of_id"]
            if not target_id:
                raise HTTPException(status_code=400, detail="缺少合并目标 target_expense_id")
            merge_expense(conn, eid, as_int(target_id, "target_expense_id"))
        elif action == "discard":
            delete_expense(conn, eid)
        else:
            raise HTTPException(status_code=400, detail=f"不支持的裁决动作: {action}")

        row = get_expense(conn, eid)

    return JSONResponse(
        {
            "ok": True,
            "action": action,
            "saved_merchant_rule_id": saved_rule_id,
            "expense": serialize_expense(row),
        }
    )


FIXED_CATEGORY = "固定账单"


def _prev_period(period: str) -> str:
    if len(period) == 4:
        return f"{int(period) - 1:04d}"
    y, m = int(period[:4]), int(period[5:7])
    return f"{y - 1:04d}-12" if m == 1 else f"{y:04d}-{m - 1:02d}"


def _same_span_end(period: str, prev_period: str, now: datetime) -> str | None:
    """
    本期还没过完时，返回上期“同期”的截止日（含）；本期已结束返回 None。
    月初拿 3 天的支出去比上个月整月，会永远显示“大幅下降”，没有意义。
    """
    if not now.strftime("%Y-%m-%d").startswith(period):
        return None
    year = int(prev_period[:4])
    month = int(prev_period[5:] or now.month)
    day = min(now.day, calendar.monthrange(year, month)[1])  # 上个月不一定有 31 日
    return f"{year}-{month:02d}-{day:02d}"


def _trend(conn: Any, period: str, today: date) -> tuple[list[dict[str, Any]], int, int]:
    """
    按月看是每天花了多少，按年看是每月。另外返回算平均要用的天数和格数：从这一期开头到今天（或期末）；
    账本是半路才开始记的，从第一笔账那天算起，不让没记账的日子把平均摊薄。
    """
    by_day = len(period) == 7
    year, month = int(period[:4]), int(period[5:] or 1)
    size = calendar.monthrange(year, month)[1] if by_day else 12
    start = date(year, month, 1)
    end = date(year, month, size) if by_day else date(year, 12, 31)

    first = conn.execute("SELECT MIN(occurred_at) FROM expenses WHERE status = 'active'").fetchone()[0]
    since = max(start, date.fromisoformat(first[:10])) if first else start
    until = min(end, today)
    days = max(1, (until - since).days + 1)
    buckets = days if by_day else max(1, until.month - since.month + 1)

    width = 10 if by_day else 7
    spent = {
        r["bucket"]: r
        for r in conn.execute(
            """
            SELECT substr(occurred_at, 1, ?) AS bucket, COUNT(*) AS cnt, SUM(amount_cents) AS cents
            FROM expenses WHERE status = 'active' AND occurred_at LIKE ?
            GROUP BY bucket
            """,
            (width, f"{period}%"),
        )
    }
    series = []
    for i in range(1, size + 1):
        key = f"{period}-{i:02d}"
        got = spent.get(key)
        series.append(
            {
                "key": key,
                "label": str(i) if by_day else f"{i}月",
                "title": f"{month}月{i}日" if by_day else f"{i}月",
                "count": got["cnt"] if got else 0,
                "amount_yuan": yuan(got["cents"] if got else 0),
                "is_future": key > today.isoformat()[:width],
            }
        )
    return series, days, buckets


async def api_stats_monthly(request: Request) -> JSONResponse:
    """
    支持 ?month=YYYY-MM（月度统计，默认当月）或 ?month=YYYY（年度汇总统计）。
    """
    require_actor(request, "assistant")
    db: Database = request.app.state.db
    now_dt = datetime.now(CST)
    period = _period_param(request.query_params.get("month", ""), now_dt.strftime("%Y-%m"))
    prev_period = _prev_period(period)
    span_end = _same_span_end(period, prev_period, now_dt)

    with db.session() as conn:
        # Available months list for UI picker
        avail_months = [
            r["ym"]
            for r in conn.execute(
                """
                SELECT DISTINCT substr(occurred_at, 1, 7) AS ym
                FROM expenses
                WHERE status = 'active'
                ORDER BY ym DESC
                """
            ).fetchall()
            if r["ym"]
        ]

        tot_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS total_cents
            FROM expenses
            WHERE status = 'active' AND occurred_at LIKE ?
            """,
            (f"{period}%",),
        ).fetchone()
        total_cents = tot_row["total_cents"]
        total_count = tot_row["cnt"]

        prev_cents = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0)
            FROM expenses
            WHERE status = 'active' AND occurred_at LIKE ?
            """,
            (f"{prev_period}%",),
        ).fetchone()[0]
        compare_cents = prev_cents
        if span_end:
            compare_cents = conn.execute(
                """
                SELECT COALESCE(SUM(amount_cents), 0) FROM expenses
                WHERE status = 'active' AND occurred_at LIKE ? AND substr(occurred_at, 1, 10) <= ?
                """,
                (f"{prev_period}%", span_end),
            ).fetchone()[0]
        pending = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS cents FROM expenses
            WHERE status = 'pending_confirm' AND occurred_at LIKE ?
            """,
            (f"{period}%",),
        ).fetchone()

        cat_rows = conn.execute(
            """
            SELECT c.id, c.name, c.icon,
                   COUNT(e.id) AS cnt,
                   COALESCE(SUM(e.amount_cents), 0) AS sum_cents
            FROM categories c
            LEFT JOIN expenses e
              ON e.category_id = c.id AND e.status = 'active' AND e.occurred_at LIKE ?
            GROUP BY c.id
            HAVING cnt > 0
            ORDER BY sum_cents DESC
            """,
            (f"{period}%",),
        ).fetchall()

        prev_cat_sql = """
            SELECT category_id, COALESCE(SUM(amount_cents), 0) AS cents
            FROM expenses
            WHERE status = 'active' AND occurred_at LIKE ?
        """
        prev_cat_params: list[Any] = [f"{prev_period}%"]
        if span_end:
            prev_cat_sql += " AND substr(occurred_at, 1, 10) <= ?"
            prev_cat_params.append(span_end)
        prev_cat_sql += " GROUP BY category_id"
        prev_cat_map = {
            r["category_id"]: r["cents"] for r in conn.execute(prev_cat_sql, prev_cat_params).fetchall()
        }

        by_category = []
        for cr in cat_rows:
            note_rows = conn.execute(
                """
                SELECT
                    CASE
                        WHEN trim(note) != '' THEN trim(note)
                        WHEN trim(merchant) != '' THEN trim(merchant)
                        ELSE '未填明细'
                    END AS label,
                    COUNT(*) AS cnt,
                    SUM(amount_cents) AS sum_cents
                FROM expenses
                WHERE status = 'active' AND category_id = ? AND occurred_at LIKE ?
                GROUP BY label
                ORDER BY sum_cents DESC
                LIMIT 8
                """,
                (cr["id"], f"{period}%"),
            ).fetchall()
            top_items = [
                {"label": nr["label"], "count": nr["cnt"], "amount_yuan": yuan(nr["sum_cents"])} for nr in note_rows
            ]
            rest_count = cr["cnt"] - sum(nr["cnt"] for nr in note_rows)
            if rest_count > 0:
                rest_cents = cr["sum_cents"] - sum(nr["sum_cents"] for nr in note_rows)
                top_items.append({"label": "其余明细", "count": rest_count, "amount_yuan": yuan(rest_cents)})
            prev_cat_cents = prev_cat_map.get(cr["id"], 0)
            by_category.append(
                {
                    "category_id": cr["id"],
                    "category_name": cr["name"],
                    "icon": cr["icon"],
                    "count": cr["cnt"],
                    "amount_yuan": yuan(cr["sum_cents"]),
                    "compare_yuan": yuan(prev_cat_cents),
                    "diff_yuan": yuan(cr["sum_cents"] - prev_cat_cents),
                    "share_pct": round(cr["sum_cents"] / total_cents * 100, 1) if total_cents else 0.0,
                    "top_items": top_items,
                }
            )

        # 大额：单笔到了这个数的，再加上固定账单（话费几十块也不算日常花销）。这个分类改过名、停用了就只看金额
        fixed = conn.execute(
            "SELECT id, name FROM categories WHERE name = ? AND is_active = 1", (FIXED_CATEGORY,)
        ).fetchone()
        major_threshold = request.app.state.settings.major_expense_cents
        major_cents, major_cnt = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0), COUNT(*) FROM expenses
            WHERE status = 'active' AND occurred_at LIKE ? AND (amount_cents >= ? OR category_id = ?)
            """,
            (f"{period}%", major_threshold, fixed["id"] if fixed else None),
        ).fetchone()
        everyday_cents = total_cents - major_cents
        everyday_cnt = total_count - major_cnt
        everyday_pct = round(everyday_cents / total_cents * 100, 1) if total_cents else 0.0
        major_pct = round(100.0 - everyday_pct, 1) if total_cents else 0.0

        series, days, buckets = _trend(conn, period, now_dt.date())

        user_rows = conn.execute(
            """
            SELECT u.id, u.name, COUNT(e.id) AS cnt, COALESCE(SUM(e.amount_cents), 0) AS sum_cents
            FROM users u
            LEFT JOIN expenses e
              ON e.user_id = u.id AND e.status = 'active' AND e.occurred_at LIKE ?
            GROUP BY u.id
            HAVING cnt > 0 OR u.disabled_at = ''
            ORDER BY sum_cents DESC
            """,
            (f"{period}%",),
        ).fetchall()

        top_rows = conn.execute(
            EXPENSE_SELECT + """
            WHERE e.status = 'active' AND e.occurred_at LIKE ?
            ORDER BY e.amount_cents DESC
            LIMIT 10
            """,
            (f"{period}%",),
        ).fetchall()

        review_cnt = conn.execute(
            "SELECT COUNT(*) FROM expenses WHERE (status = 'active' AND needs_review = 1) OR status = 'pending_confirm'"
        ).fetchone()[0]

    diff_cents = total_cents - compare_cents
    diff_pct = round(diff_cents / compare_cents * 100, 1) if compare_cents else None

    return JSONResponse(
        {
            "period": period,
            "available_months": avail_months,
            "total_yuan": yuan(total_cents),
            "total_count": total_count,
            "prev_period": prev_period,
            "prev_total_yuan": yuan(prev_cents),
            # 本期未结束时，环比只和上期同期（截至 compare_until 当天）比较
            "is_partial": span_end is not None,
            "compare_until": span_end,
            "compare_total_yuan": yuan(compare_cents),
            "pending_count": pending["cnt"],
            "pending_yuan": yuan(pending["cents"]),
            "diff_yuan": yuan(diff_cents),
            "diff_pct": diff_pct,
            "review_queue_count": review_cnt,
            "series": series,
            "structure": {
                "days": days,
                "daily_avg_yuan": yuan(round(total_cents / days)),
                "bucket_avg_yuan": yuan(round(total_cents / buckets)),
                "everyday_yuan": yuan(everyday_cents),
                "everyday_count": everyday_cnt,
                "everyday_pct": everyday_pct,
                "major_yuan": yuan(major_cents),
                "major_count": major_cnt,
                "major_pct": major_pct,
                "major_threshold_yuan": yuan(major_threshold),
                "fixed_category": fixed["name"] if fixed else "",
            },
            "by_category": by_category,
            "by_user": [
                {
                    "user_id": ur["id"],
                    "user_name": ur["name"],
                    "count": ur["cnt"],
                    "amount_yuan": yuan(ur["sum_cents"]),
                    "share_pct": round(ur["sum_cents"] / total_cents * 100, 1) if total_cents else 0.0,
                }
                for ur in user_rows
            ],
            "top_expenses": [serialize_expense(tr) for tr in top_rows],
        }
    )


def _category_texts(body: dict[str, Any]) -> dict[str, str]:
    """请求里的分类名称、图标、AI 归类说明，没传的不在里面。"""
    texts = {col: str(body[col] or "").strip() for col in ("name", "icon", "ai_hint") if col in body}
    if "name" in texts and not 1 <= len(texts["name"]) <= 20:
        raise HTTPException(status_code=400, detail="分类名称要 1 到 20 个字")
    if len(texts.get("icon", "")) > 16:  # 一家四口那样的一个 emoji，拆开算有七八个字
        raise HTTPException(status_code=400, detail="图标用一个 emoji 就好")
    return texts


def _ensure_category_name_free(conn: Any, name: str, own_id: int | None = None) -> None:
    row = conn.execute("SELECT id, is_active FROM categories WHERE name = ?", (name,)).fetchone()
    if row and row["id"] != own_id:
        hint = "" if row["is_active"] else "（目前已停用，可直接重新启用）"
        raise HTTPException(status_code=409, detail=f"分类「{name}」已存在{hint}")


async def api_categories_create(request: Request) -> JSONResponse:
    actor = require_admin(request)
    db: Database = request.app.state.db
    body = await json_body(request)
    texts = _category_texts({"name": "", **body})
    name = texts["name"]
    icon = texts.get("icon") or "📌"
    quick_tags = body.get("quick_tags") if isinstance(body.get("quick_tags"), list) else []
    sort_order = as_int(body.get("sort_order", 100), "sort_order")

    with db.session(actor) as conn:
        _ensure_category_name_free(conn, name)
        cur = conn.execute(
            """
            INSERT INTO categories (name, icon, sort_order, is_active, quick_tags, ai_hint)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (name, icon, sort_order, json.dumps(quick_tags, ensure_ascii=False), texts.get("ai_hint", "")),
        )
        cid = cur.lastrowid
        activity.log(conn, "ledger", f"新增分类「{name}」")
    return JSONResponse({"id": cid, "name": name, "icon": icon}, status_code=201)


async def api_categories_update(request: Request) -> JSONResponse:
    actor = require_admin(request)
    db: Database = request.app.state.db
    cid = int(request.path_params["category_id"])
    body = await json_body(request)

    texts = _category_texts(body)
    fields = [f"{col} = ?" for col in texts]
    params: list[Any] = list(texts.values())
    if "sort_order" in body:
        fields.append("sort_order = ?")
        params.append(as_int(body["sort_order"], "sort_order"))
    if "is_active" in body:
        fields.append("is_active = ?")
        params.append(1 if body["is_active"] else 0)
    if "quick_tags" in body and isinstance(body["quick_tags"], list):
        fields.append("quick_tags = ?")
        params.append(json.dumps([str(x).strip() for x in body["quick_tags"] if str(x).strip()], ensure_ascii=False))

    if not fields:
        raise HTTPException(status_code=400, detail="无更新字段")

    params.append(cid)
    with db.session(actor) as conn:
        old = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="分类不存在")
        if "name" in texts:
            _ensure_category_name_free(conn, texts["name"], cid)
        if "is_active" in body and not body["is_active"]:
            others = conn.execute(
                "SELECT COUNT(*) FROM categories WHERE is_active = 1 AND id != ?", (cid,)
            ).fetchone()[0]
            if not others:
                raise HTTPException(status_code=400, detail="至少要保留一个启用的分类")
        conn.execute(f"UPDATE categories SET {', '.join(fields)} WHERE id = ?", params)
        new = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        if new["is_active"] != old["is_active"]:
            activity.log(conn, "ledger", f"{'启用' if new['is_active'] else '停用'}分类「{new['name']}」")
        elif new["name"] != old["name"]:
            activity.log(conn, "ledger", f"分类「{old['name']}」改名为「{new['name']}」")
        elif tuple(new) != tuple(old):
            activity.log(conn, "ledger", f"修改分类「{new['name']}」的设置")
    return JSONResponse({"ok": True, "id": cid})


async def api_categories_reclassify(request: Request) -> JSONResponse:
    """
    分类调整后重整历史账单，分两步，AI 只提建议、由人确认后才落库：
    1. 预览：{} 或 {"source_category_id": 5}，返回 changes 建议列表，不修改任何数据；
    2. 应用：{"apply": [{"id": 1, "from_category_id": 5, "to_category_id": 11}, ...]}。
       仅当该账单当前分类仍等于 from_category_id 时才修改；把 from/to 对调再提交一次即可撤销。
    """
    actor = require_admin(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    body = await json_body(request)

    if "apply" in body:
        changes = body["apply"]
        if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
            raise HTTPException(status_code=400, detail="apply 必须是数组")
        changed = 0
        with db.session(actor) as conn:
            for c in changes:
                to_id = as_int(c.get("to_category_id"), "to_category_id")
                resolve_category_id(conn, to_id, keep=to_id)  # 撤销时要放回原来的分类，停用了也得放回去
                changed += conn.execute(
                    "UPDATE expenses SET category_id = ?, updated_at = ? WHERE id = ? AND category_id = ?",
                    (
                        to_id,
                        now_cst_str(),
                        as_int(c.get("id"), "id"),
                        as_int(c.get("from_category_id"), "from_category_id"),
                    ),
                ).rowcount
            if changed:
                activity.log(conn, "ledger", f"批量调整了 {changed} 笔的分类")
        return JSONResponse({"ok": True, "changed_count": changed})

    with db.session() as conn:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
            ).fetchall()
        ]
        sql = """
            SELECT e.id, e.occurred_at, e.amount_cents, e.merchant, e.note, e.raw_excerpt,
                   e.category_id, c.name AS category_name
            FROM expenses e
            JOIN categories c ON c.id = e.category_id
            WHERE e.status = 'active'
              AND (trim(e.merchant) != '' OR trim(e.note) != '' OR trim(e.raw_excerpt) != '')
        """
        q_params: list[Any] = []
        if body.get("source_category_id"):
            sql += " AND e.category_id = ?"
            q_params.append(as_int(body["source_category_id"], "source_category_id"))
        sql += " ORDER BY e.occurred_at DESC"
        target_rows = [dict(r) for r in conn.execute(sql, q_params).fetchall()]

    if not settings.ai_models:
        raise HTTPException(status_code=409, detail="没有配置 AI 模型，无法检查历史账单分类")
    try:
        mapping, provider = await reclassify_expenses_with_ai(settings, target_rows, cats)
    except AIUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    cat_by_name = {c["name"]: c["id"] for c in cats}
    return JSONResponse(
        {
            "ok": True,
            "provider": provider,
            "scanned_count": len(target_rows),
            "changes": [
                {
                    "id": r["id"],
                    "occurred_at": r["occurred_at"],
                    "amount_yuan": yuan(r["amount_cents"]),
                    "label": r["note"] or r["merchant"] or r["raw_excerpt"],
                    "from_category_id": r["category_id"],
                    "from_category_name": r["category_name"],
                    "to_category_id": cat_by_name[mapping[r["id"]]],
                    "to_category_name": mapping[r["id"]],
                }
                for r in target_rows
                if r["id"] in mapping
            ],
        }
    )


async def api_merchant_rules_list(request: Request) -> JSONResponse:
    require_admin(request)
    db: Database = request.app.state.db
    with db.session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT mr.*, c.name AS category_name, c.icon AS category_icon
                FROM merchant_rules mr
                JOIN categories c ON c.id = mr.category_id
                ORDER BY mr.hit_count DESC, mr.id DESC
                """
            ).fetchall()
        ]
    return JSONResponse({"rules": rows})


async def api_merchant_rules_create(request: Request) -> JSONResponse:
    actor = require_admin(request)
    db: Database = request.app.state.db
    body = await json_body(request)
    pattern = str(body.get("pattern") or "").strip()
    min_cents, max_cents = rule_limits(body)
    with db.session(actor) as conn:
        rid = save_merchant_rule(
            conn,
            pattern,
            resolve_category_id(conn, body.get("category_id"), body.get("category_name")),
            str(body.get("default_note") or "").strip(),
            match_type=str(body.get("match_type") or "contains"),
            min_cents=min_cents,
            max_cents=max_cents,
        )
        _log_rule(conn, rid)
    return JSONResponse({"id": rid, "pattern": pattern}, status_code=201)


async def api_merchant_rules_update(request: Request) -> JSONResponse:
    actor = require_admin(request)
    db: Database = request.app.state.db
    rid = int(request.path_params["rule_id"])
    body = await json_body(request)
    with db.session(actor) as conn:
        old = conn.execute("SELECT * FROM merchant_rules WHERE id = ?", (rid,)).fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="规则不存在")
        pat = check_rule_pattern(str(body.get("pattern", old["pattern"]) or ""))
        match_type = str(body.get("match_type", old["match_type"]) or "contains")
        if match_type not in ("contains", "exact"):
            raise LedgerError("match_type 只支持 contains 或 exact")
        cat_id = (
            resolve_category_id(conn, body.get("category_id"), body.get("category_name"), keep=old["category_id"])
            if ("category_id" in body or "category_name" in body)
            else old["category_id"]
        )
        default_note = (
            str(body.get("default_note") or "").strip()[:80]
            if "default_note" in body
            else old["default_note"]
        )
        min_cents, max_cents = rule_limits(body, old)
        conflict = conn.execute(
            """
            SELECT id FROM merchant_rules
            WHERE id != ? AND lower(pattern) = lower(?) AND match_type = ?
              AND min_amount_cents IS ? AND max_amount_cents IS ?
            """,
            (rid, pat, match_type, min_cents, max_cents),
        ).fetchone()
        if conflict:
            raise HTTPException(status_code=409, detail="已存在相同关键词和金额条件的规则")
        conn.execute(
            """
            UPDATE merchant_rules
            SET pattern = ?, match_type = ?, min_amount_cents = ?, max_amount_cents = ?,
                category_id = ?, default_note = ?, origin = 'user'
            WHERE id = ?
            """,
            (pat, match_type, min_cents, max_cents, cat_id, default_note, rid),
        )
        _log_rule(conn, rid)
    return JSONResponse({"ok": True, "id": rid})


async def api_merchant_rules_delete(request: Request) -> JSONResponse:
    actor = require_admin(request)
    db: Database = request.app.state.db
    rid = int(request.path_params["rule_id"])
    with db.session(actor) as conn:
        rule = conn.execute("SELECT pattern FROM merchant_rules WHERE id = ?", (rid,)).fetchone()
        if rule:
            conn.execute("DELETE FROM merchant_rules WHERE id = ?", (rid,))
            activity.log(conn, "ledger", f"不再记住「{rule['pattern']}」")
    return JSONResponse({"ok": True, "id": rid})


async def api_export_csv(request: Request) -> StreamingResponse:
    """导出计入总支出的账单，不给条件就是全部：?month=（某月或某年）、?from=&to=（日期，含当天）、?user_id="""
    require_admin(request)
    db: Database = request.app.state.db
    qp = request.query_params
    month = _period_param(qp.get("month", ""))
    where = "WHERE e.status = 'active'"
    params: list[Any] = []
    if month:
        where += " AND e.occurred_at LIKE ?"
        params.append(f"{month}%")
    for name, compare in (("from", ">="), ("to", "<=")):
        if day := qp.get(name, "").strip():
            where += f" AND substr(e.occurred_at, 1, 10) {compare} ?"
            params.append(day)
    if qp.get("user_id"):
        where += " AND e.user_id = ?"
        params.append(as_int(qp["user_id"], "user_id"))

    with db.session() as conn:
        rows = conn.execute(
            f"""
            SELECT e.id, e.occurred_at, c.name AS category_name, e.amount_cents, e.refunded_cents,
                   e.merchant, e.note, u.name AS user_name, e.source
            FROM expenses e
            JOIN categories c ON c.id = e.category_id
            JOIN users u ON u.id = e.user_id
            {where}
            ORDER BY e.occurred_at DESC
            """,
            params,
        ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["ID", "时间", "分类", "金额(元)", "已退款(元)", "商户/收款方", "备注", "记账人", "来源"])
    for r in rows:
        writer.writerow(
            [
                r["id"],
                r["occurred_at"],
                r["category_name"],
                f"{r['amount_cents'] / 100:.2f}",
                f"{r['refunded_cents'] / 100:.2f}" if r["refunded_cents"] else "",
                r["merchant"],
                r["note"],
                r["user_name"],
                r["source"],
            ]
        )
    fname = f"jizhang_{month or 'all'}.csv"
    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


async def api_activity_list(request: Request) -> JSONResponse:
    """
    最近的操作。默认略去单纯的新记账，?all=1 全部列出；账号类操作只有管理员看得到。

    筛选：?topic=expense|ledger|account，?by=user（成员）|user:3（某位成员）|assistant（助理）|system（自动处理）
    """
    actor = require_actor(request)
    qp = request.query_params
    limit = 30
    kind, _, ref_id = qp.get("by", "").partition(":")
    with request.app.state.db.session() as conn:
        items = activity.list_activity(
            conn,
            with_account=actor.is_admin,
            with_new_bills=qp.get("all") == "1",
            before=as_int(qp.get("before") or 0, "before"),
            limit=limit,
            topic=qp.get("topic", ""),
            actor_kind=kind,
            actor_id=as_int(ref_id or 0, "by"),
        )
    return JSONResponse({"items": items, "has_more": len(items) == limit})


async def api_activity_detail(request: Request) -> JSONResponse:
    actor = require_actor(request)
    with request.app.state.db.session() as conn:
        item = activity.get_activity(conn, int(request.path_params["batch"]), with_account=actor.is_admin)
    return JSONResponse({"item": item})


async def api_activity_undo(request: Request) -> JSONResponse:
    actor = require_actor(request)
    with request.app.state.db.session(actor) as conn:
        activity.undo(conn, int(request.path_params["batch"]))
    return JSONResponse({"ok": True})


async def api_serve_upload(request: Request) -> Response:
    require_actor(request, "assistant")
    settings: Settings = request.app.state.settings
    rel = request.path_params["rel_path"]
    target = (settings.uploads_dir / rel).resolve()
    if not target.is_relative_to(settings.uploads_dir.resolve()) or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    # 图入库后不再改动，自己的浏览器可以留一天；private 是不许中间的 CDN 留，见 SafetyHeaders
    return FileResponse(target, headers={"Cache-Control": "private, max-age=86400"})


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


async def ledger_error_handler(request: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)


async def unstorable_handler(request: Request, exc: OverflowError | UnicodeEncodeError) -> JSONResponse:
    """编号大到存不下、文字里夹着半个 emoji：都是传来的内容不对，不算服务器出错。"""
    why = "数字太大了" if isinstance(exc, OverflowError) else "文字里有坏掉的字符"
    return JSONResponse({"error": f"{why}，请检查传的内容"}, status_code=400)


async def backup_error_handler(request: Request, exc: BackupError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)


async def disconnect_handler(request: Request, exc: ClientDisconnect) -> Response:
    """传到一半取消了，或者网断了：对方已经收不到回复，也不算服务器出错，不必在日志里留一长串。"""
    return Response(status_code=400)


# 每次都来确认有没有新版。只写 no-cache 不够：Cloudflare 会把网页脚本的缓存时间改成自己默认的 4 小时，标了 private 它才不插手
ALWAYS_CHECK = "private, no-cache"


async def admin_page(request: Request) -> FileResponse:
    """管理后台的空壳，数据都由接口给；不是管理员的人打开了也看不到东西。"""
    return FileResponse(WEB_DIR / "admin.html", headers={"Cache-Control": ALWAYS_CHECK})


class WebFiles(StaticFiles):
    """网页文件每次打开都向服务器确认有没有新版（没变只回一个 304），免得升级后新旧脚本混用，打不开。"""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = ALWAYS_CHECK
        return resp


class SafetyHeaders:
    """
    第二道保险：万一哪里漏了转义，混进页面的脚本也执行不了，只有自家的脚本文件能跑。
    样式有不少直接写在标签上，所以放行；data: 和 blob: 是样式里的小图标和压缩截图要用的。

    接口返回的都是家里的账，一律标上 private：Cloudflare 这类 CDN 默认按扩展名缓存图片，
    不标的话，看过的账单截图会在它那里留一份，别人拿到网址不登录也能打开。
    """

    HEADERS = {
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
    }

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            app_obj = scope.get("app")
            if app_obj is not None and hasattr(app_obj.state, "settings"):
                admin_prefs.refresh_if_changed(app_obj.state.settings)
            if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
                # 凭浏览器 Cookie 发起的写请求，拒绝来自外站的跨站调用（外部助理走 Authorization 头，不受影响）
                if (
                    hdrs.get("sec-fetch-site") == "cross-site"
                    and not hdrs.get("authorization")
                    and f"{COOKIE_NAME}=" in hdrs.get("cookie", "")
                ):
                    resp = JSONResponse({"error": "拒绝跨站请求"}, status_code=403, headers=self.HEADERS)
                    await resp(scope, receive, send)
                    return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(self.HEADERS)
                if scope["path"].startswith("/api/"):
                    headers.setdefault("Cache-Control", ALWAYS_CHECK)
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


def create_app(settings: Settings | None = None) -> Starlette:
    cfg = settings or get_settings()
    ai_settings.load_saved(cfg)
    admin_prefs.load_saved(cfg)
    db = open_database(cfg)
    processor = InboxProcessor(db, cfg)
    backups = BackupKeeper(db, cfg)
    reviewer = Reviewer(db, cfg)
    for warning in cfg.config_warnings():
        logger.warning("配置提醒：%s", warning)
    with db.session() as conn:
        sync_env_assistant(conn, cfg)
        needs_setup = not has_admin(conn, password_login_enabled=cfg.password_login_enabled)
    if needs_setup:
        way = "设好密码" if cfg.password_login_enabled else "绑好通行密钥"
        logger.warning("还没有%s的管理员。请打开网页，用这个首次设置口令来设置：%s（每次启动都会换）", way, cfg.setup_code)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        processor.start_background_loop()
        backups.start()
        reviewer.start()
        yield
        reviewer.stop()
        backups.stop()
        processor.stop_background_loop()

    routes = [
        Route("/api/v1/health", api_health, methods=["GET"]),
        *api_accounts.ROUTES,
        *api_admin.ROUTES,
        Route("/api/v1/meta", api_meta, methods=["GET"]),
        *api_inbox.ROUTES,
        *api_tidy.ROUTES,
        Route("/api/v1/expenses", api_expenses_list, methods=["GET"]),
        Route("/api/v1/expenses", api_expenses_create, methods=["POST"]),
        Route("/api/v1/expenses/{expense_id:int}", api_expense_update, methods=["PATCH"]),
        Route("/api/v1/expenses/{expense_id:int}", api_expense_delete, methods=["DELETE"]),
        Route("/api/v1/expenses/{expense_id:int}/restore", api_expense_restore, methods=["POST"]),
        Route("/api/v1/expenses/{expense_id:int}/resolve", api_expense_resolve, methods=["POST"]),
        Route("/api/v1/review-queue", api_review_queue, methods=["GET"]),
        Route("/api/v1/stats/monthly", api_stats_monthly, methods=["GET"]),
        Route("/api/v1/categories", api_categories_create, methods=["POST"]),
        Route("/api/v1/categories/reclassify", api_categories_reclassify, methods=["POST"]),
        Route("/api/v1/categories/{category_id:int}", api_categories_update, methods=["PATCH"]),
        Route("/api/v1/merchant-rules", api_merchant_rules_list, methods=["GET"]),
        Route("/api/v1/merchant-rules", api_merchant_rules_create, methods=["POST"]),
        Route("/api/v1/merchant-rules/{rule_id:int}", api_merchant_rules_update, methods=["PATCH"]),
        Route("/api/v1/merchant-rules/{rule_id:int}", api_merchant_rules_delete, methods=["DELETE"]),
        Route("/api/v1/export/csv", api_export_csv, methods=["GET"]),
        Route("/api/v1/activity", api_activity_list, methods=["GET"]),
        Route("/api/v1/activity/{batch:int}", api_activity_detail, methods=["GET"]),
        Route("/api/v1/activity/{batch:int}/undo", api_activity_undo, methods=["POST"]),
        # 浏览器广告/隐私拦截扩展（如 EasyPrivacy / AdGuard）常将 /api/*/activity 当作埋点拦截，网页端改走 /changes
        Route("/api/v1/changes", api_activity_list, methods=["GET"]),
        Route("/api/v1/changes/{batch:int}", api_activity_detail, methods=["GET"]),
        Route("/api/v1/changes/{batch:int}/undo", api_activity_undo, methods=["POST"]),
        Route("/api/v1/uploads/{rel_path:path}", api_serve_upload, methods=["GET"]),
        *mcp.ROUTES,
        *oauth.ROUTES,
    ]

    WEB_DIR.mkdir(parents=True, exist_ok=True)
    routes += [Route(path, admin_page, methods=["GET"]) for path in ("/admin", "/admin/")]
    routes.append(Mount("/", app=WebFiles(directory=str(WEB_DIR), html=True), name="web"))

    app = Starlette(
        debug=False,
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(SafetyHeaders),
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
        exception_handlers={
            HTTPException: http_exception_handler,
            LedgerError: ledger_error_handler,
            BackupError: backup_error_handler,
            OverflowError: unstorable_handler,
            UnicodeEncodeError: unstorable_handler,
            ClientDisconnect: disconnect_handler,
        },
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.processor = processor
    app.state.backups = backups
    app.state.reviewer = reviewer
    app.state.login_throttle = LoginThrottle()
    app.state.challenges = ChallengeStore()
    return app


def __getattr__(name: str) -> Starlette:
    """uvicorn 来取 app.main:app 时才打开账本。只是导入这个文件（比如跑测试）不能碰到 ./data 里真正的账本。"""
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    app = globals()["app"] = create_app()
    return app


if __name__ == "__main__":
    import uvicorn

    s = get_settings()
    uvicorn.run(create_app(s), host=s.host, port=s.port)
