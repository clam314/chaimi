"""接口层共用：读取请求、判断是谁在操作、他能不能做这件事。"""
from __future__ import annotations

import sqlite3
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request

from app.auth import KEY_SCOPES, Actor, find_member, get_member, list_keys, resolve_actor
from app.config import Settings
from app.ledger import paid_cents


async def json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法的 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


def as_int(val: Any, label: str) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label} 必须是整数")


def require_actor(request: Request, *key_scopes: str) -> Actor:
    """
    已登录的成员都能通过；key_scopes 列出还允许哪几类访问密钥。

    不列就是只许真人操作：新接口忘了想这件事时，默认是关着的。
    """
    actor = resolve_actor(request, request.app.state.db)
    if not actor:
        raise HTTPException(status_code=401, detail="还没登录，或登录已失效")
    if actor.kind != "user" and actor.kind not in key_scopes:
        raise HTTPException(status_code=403, detail=f"「{KEY_SCOPES[actor.kind]}」密钥不能做这件事")
    return actor


def require_admin(request: Request, *key_scopes: str) -> Actor:
    actor = require_actor(request, *key_scopes)
    if actor.kind == "user" and not actor.is_admin:
        raise HTTPException(status_code=403, detail="只有管理员能做这件事")
    return actor


def assistant_names(conn: sqlite3.Connection) -> list[str]:
    """现在连得上的助理。登录授权已经断开的不算，否则截图会一直等它来认。"""
    return list(dict.fromkeys(k["name"] for k in list_keys(conn) if k["scope"] == "assistant" and k["connected"]))


def key_owner(conn: sqlite3.Connection, scope: str, user_id: Any) -> int | None:
    """助理可以指定默认替谁记账；备份密钥和谁都无关。"""
    if scope != "assistant" or user_id in (None, ""):
        return None
    member = get_member(conn, as_int(user_id, "user_id"))
    if member["disabled_at"]:
        raise HTTPException(status_code=409, detail=f"「{member['name']}」已停用，请选别人")
    return member["id"]


def recognizer(conn: sqlite3.Connection, settings: Settings) -> str:
    """
    截图和一句话由谁识别：
    model（服务端模型，失败时助理可接管）/ assistant（没配模型，全部交给助理）/ none（都没有，入口收起）
    """
    if settings.ai_models:
        return "model"
    return "assistant" if assistant_names(conn) else "none"


# === 账单 ===


def yuan(cents: int | None) -> float:
    return round((cents or 0) / 100.0, 2)


def resolve_category_id(conn: Any, category_id: Any = None, category_name: Any = None, keep: int | None = None) -> int:
    """
    停用的分类不能再往里记：助理手里的分类表可能是旧的，网页也可能好几天没刷新。
    keep：账单现在的分类。修改旧账时原样传回来，停用了也照旧。
    """
    found = None
    cname = str(category_name or "").strip()
    if category_id is not None and str(category_id).strip() != "":
        found = conn.execute("SELECT * FROM categories WHERE id = ?", (as_int(category_id, "category_id"),)).fetchone()
    if not found and cname:
        found = conn.execute("SELECT * FROM categories WHERE name = ?", (cname,)).fetchone()
    if found and (found["is_active"] or found["id"] == keep):
        return found["id"]
    if cname:
        # Fuzzy contains fallback for voice input (e.g. "吃喝" -> "日常吃喝", "交通" -> "车与交通")
        row = conn.execute(
            """
            SELECT id FROM categories WHERE instr(name, ?) > 0 AND is_active = 1
            ORDER BY sort_order ASC LIMIT 1
            """,
            (cname,),
        ).fetchone()
        if row:
            return row["id"]
    names = "、".join(
        r["name"] for r in conn.execute("SELECT name FROM categories WHERE is_active = 1 ORDER BY sort_order, id")
    )
    if found:
        raise HTTPException(status_code=400, detail=f"分类「{found['name']}」已停用，可选：{names}")
    raise HTTPException(status_code=400, detail=f"找不到分类「{cname or category_id or ''}」，可选：{names}")


def resolve_user_id(conn: Any, default_user_id: int, user_id: Any = None, user_name: Any = None) -> int:
    """未指定成员时用当前身份；指定了却找不到必须报错，不能悄悄记到别人名下。"""
    if user_id is not None and str(user_id).strip() != "":
        row = conn.execute("SELECT * FROM users WHERE id = ?", (as_int(user_id, "user_id"),)).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail=f"找不到家庭成员 ID: {user_id}")
    elif user_name and str(user_name).strip():
        name = str(user_name).strip()
        row = find_member(conn, name, by_alias=True)
        if not row:
            names = conn.execute("SELECT name FROM users WHERE disabled_at = '' ORDER BY id").fetchall()
            members = "、".join(r["name"] for r in names)
            raise HTTPException(status_code=400, detail=f"找不到家庭成员「{name}」，可选：{members}")
    else:
        return default_user_id
    # 停用的人不能再记新账；但修改 TA 名下的旧账时，记账人原样传回来是正常的
    if row["disabled_at"] and row["id"] != default_user_id:
        raise HTTPException(status_code=400, detail=f"「{row['name']}」已停用，不能记到 TA 名下")
    return row["id"]


def category_to_find(conn: Any, name: str) -> int:
    """
    查账用的分类，停用的也能查。找不到要报错：悄悄返回 0 笔的话，助理会告诉家里人“这个月没花钱”。
    """
    rows = conn.execute("SELECT id, name FROM categories ORDER BY is_active DESC, sort_order, id").fetchall()
    hits = [r for r in rows if r["name"] == name] or [r for r in rows if name in r["name"]]
    if len(hits) != 1:
        problem = "对应好几个分类" if hits else "找不到"
        raise HTTPException(status_code=400, detail=f"分类「{name}」{problem}，可选：{'、'.join(r['name'] for r in hits or rows)}")
    return hits[0]["id"]


def member_to_find(conn: Any, name: str) -> int:
    """查账用的成员，停用的也能查，说支付昵称也认得。找不到要报错，道理同上。"""
    row = find_member(conn, name, by_alias=True)
    if not row:
        members = "、".join(r["name"] for r in conn.execute("SELECT name FROM users ORDER BY id"))
        raise HTTPException(status_code=400, detail=f"找不到家庭成员「{name}」，可选：{members}")
    return row["id"]


def serialize_expense(row: Any) -> dict[str, Any]:
    d = dict(row)
    img = d.get("image_path") or ""
    aud = d.get("audio_path") or ""
    return {
        "id": d["id"],
        "external_id": d.get("external_id"),
        "user_id": d["user_id"],
        "user_name": d.get("user_name", ""),
        "amount_cents": d["amount_cents"],
        "amount_yuan": yuan(d["amount_cents"]),
        "refunded_cents": d["refunded_cents"],
        "refunded_yuan": yuan(d["refunded_cents"]),
        "paid_yuan": yuan(paid_cents(d)),
        # 一单里有几类商品、拆成几笔记的：split_of_id 相同的是同一单，order_yuan 是整单付了多少。没拆过的两项都是空的
        "split_of_id": d["split_of_id"],
        "order_yuan": yuan(d["order_cents"]) if d.get("order_cents") else None,
        "occurred_at": d["occurred_at"],
        "category_id": d["category_id"],
        "category_name": d.get("category_name", ""),
        "category_icon": d.get("category_icon", "📌"),
        "merchant": d["merchant"],
        "note": d["note"],
        "raw_excerpt": d["raw_excerpt"],
        "source": d["source"],
        "inbox_job_id": d["inbox_job_id"],
        "image_url": f"/api/v1/uploads/{img}" if img else "",
        "audio_url": f"/api/v1/uploads/{aud}" if aud else "",
        "status": d["status"],
        "needs_review": bool(d["needs_review"]),
        "review_kind": d["review_kind"],
        "review_reason": d["review_reason"],
        "duplicate_of_id": d["duplicate_of_id"],
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
    }
