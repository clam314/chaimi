from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import mimetypes
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.ai import AIUnavailableError, ParsedBillItem, reclassify_expenses_with_ai
from app.auth import COOKIE_NAME, Actor, create_user_session, resolve_actor
from app.config import Settings, get_settings
from app.db import CST, Database, now_cst_str
from app.pipeline import InboxProcessor, ingest_parsed_items

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _yuan(cents: int | None) -> float:
    return round((cents or 0) / 100.0, 2)


def _to_cents(val: Any) -> int:
    try:
        c = int(round(float(val) * 100))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"无效金额: {val}")
    if c <= 0:
        raise HTTPException(status_code=400, detail="金额必须大于 0")
    return c


def _require_actor(request: Request) -> Actor:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    actor = resolve_actor(request, db, settings)
    if not actor:
        raise HTTPException(status_code=401, detail="未登录或凭证无效，请先输入家庭配对码")
    return actor


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        return await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法的 JSON")


def _resolve_category_id(conn: Any, category_id: Any = None, category_name: Any = None) -> int:
    if category_id is not None and str(category_id).strip() != "":
        row = conn.execute("SELECT id FROM categories WHERE id = ?", (int(category_id),)).fetchone()
        if row:
            return row["id"]
    if category_name:
        cname = str(category_name).strip()
        row = conn.execute("SELECT id FROM categories WHERE name = ?", (cname,)).fetchone()
        if row:
            return row["id"]
        # Fuzzy contains fallback for voice input (e.g. "吃喝" -> "日常吃喝", "交通" -> "车与交通")
        row = conn.execute(
            "SELECT id FROM categories WHERE name LIKE ? ORDER BY sort_order ASC LIMIT 1",
            (f"%{cname}%",),
        ).fetchone()
        if row:
            return row["id"]
    raise HTTPException(status_code=400, detail=f"找不到对应分类: {category_name or category_id}")


def _resolve_user_id(conn: Any, default_user_id: int, user_id: Any = None, user_name: Any = None) -> int:
    if user_id is not None and str(user_id).strip() != "":
        row = conn.execute("SELECT id FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row:
            return row["id"]
    if user_name:
        row = conn.execute("SELECT id FROM users WHERE name = ?", (str(user_name).strip(),)).fetchone()
        if row:
            return row["id"]
    return default_user_id


def _serialize_expense(row: Any) -> dict[str, Any]:
    d = dict(row)
    img = d.get("image_path") or ""
    return {
        "id": d["id"],
        "external_id": d.get("external_id"),
        "user_id": d["user_id"],
        "user_name": d.get("user_name", ""),
        "amount_cents": d["amount_cents"],
        "amount_yuan": _yuan(d["amount_cents"]),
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
        "status": d["status"],
        "needs_review": bool(d["needs_review"]),
        "review_reason": d["review_reason"],
        "duplicate_of_id": d["duplicate_of_id"],
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
    }


def _upsert_merchant_rule(
    conn: Any, pattern: str, category_id: int, default_note: str = ""
) -> int | None:
    pat = (pattern or "").strip()
    if not pat or pat in {"拼多多", "京东", "京东商城", "淘宝", "美团", "抖音", "微信转账", "二维码收款"}:
        # 通用电商大平台不能一刀切绑定到单一分类，避免后续误伤
        return None
    existing = conn.execute(
        "SELECT id FROM merchant_rules WHERE lower(pattern) = lower(?) AND min_amount_cents IS NULL AND max_amount_cents IS NULL",
        (pat,),
    ).fetchone()
    now = now_cst_str()
    if existing:
        conn.execute(
            "UPDATE merchant_rules SET category_id = ?, default_note = ? WHERE id = ?",
            (category_id, default_note[:80], existing["id"]),
        )
        rule_id = existing["id"]
    else:
        cur = conn.execute(
            """
            INSERT INTO merchant_rules (match_type, pattern, category_id, default_note, created_at)
            VALUES ('contains', ?, ?, ?, ?)
            """,
            (pat, category_id, default_note[:80], now),
        )
        rule_id = cur.lastrowid

    # 顺手把队列中同商户的其他待核对已入账记录一并更新并消掉问号
    conn.execute(
        """
        UPDATE expenses
        SET category_id = ?,
            note = CASE WHEN note = '' AND ? != '' THEN ? ELSE note END,
            needs_review = 0,
            review_reason = '',
            updated_at = ?
        WHERE status = 'active' AND needs_review = 1 AND lower(merchant) LIKE '%' || lower(?) || '%'
        """,
        (category_id, default_note[:80], default_note[:80], now, pat),
    )
    return rule_id


# === Route Handlers ===


async def api_health(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    return JSONResponse(
        {
            "ok": True,
            "gemini_configured": bool(settings.gemini_api_key),
            "fallback_configured": bool(settings.fallback_api_key),
        }
    )


async def api_auth_members(request: Request) -> JSONResponse:
    db: Database = request.app.state.db
    with db.session() as conn:
        users = [dict(r) for r in conn.execute("SELECT id, name FROM users ORDER BY id ASC").fetchall()]
    return JSONResponse({"members": users})


async def api_auth_pair(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    body = await _json_body(request)
    code = str(body.get("pair_code") or "").strip()
    user_name = str(body.get("user_name") or "").strip()
    device_label = str(body.get("device_label") or request.headers.get("User-Agent", ""))[:100]

    if not settings.pair_code or not hmac.compare_digest(code, settings.pair_code):
        raise HTTPException(status_code=403, detail="家庭配对口令不正确")

    with db.session() as conn:
        user = conn.execute("SELECT id, name FROM users WHERE name = ?", (user_name,)).fetchone()
        if not user:
            raise HTTPException(status_code=400, detail="请选择有效的家庭成员")

    token = create_user_session(db, user["id"], device_label)
    resp = JSONResponse({"token": token, "user": {"id": user["id"], "name": user["name"]}})
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=400 * 86400,
        httponly=False,
        samesite="lax",
        path="/",
    )
    return resp


async def api_meta(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings

    with db.session() as conn:
        users = []
        for u in conn.execute("SELECT id, name, payment_aliases FROM users ORDER BY id ASC").fetchall():
            users.append(
                {
                    "id": u["id"],
                    "name": u["name"],
                    "payment_aliases": json.loads(u["payment_aliases"] or "[]"),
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
            "actor": {"kind": actor.kind, "user_id": actor.user_id, "user_name": actor.user_name},
            "users": users,
            "categories": categories,
            "counts": {
                "review_queue_count": review_cnt,
                "waiting_inbox_count": waiting_inbox_cnt,
            },
            "ai_status": {
                "gemini_configured": bool(settings.gemini_api_key),
                "fallback_configured": bool(settings.fallback_api_key),
            },
        }
    )


async def api_inbox_submit(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    processor: InboxProcessor = request.app.state.processor

    ctype = request.headers.get("Content-Type", "")
    saved_files: list[dict[str, str]] = []
    skipped_dup_files: list[str] = []
    raw_text = ""
    wait_sync = False
    target_user_id = actor.user_id

    if "multipart/form-data" in ctype:
        form = await request.form()
        raw_text = str(form.get("text") or "").strip()
        wait_sync = str(form.get("sync") or "") in {"1", "true", "yes"}
        user_name = str(form.get("user_name") or "").strip()
        if user_name:
            with db.session() as conn:
                target_user_id = _resolve_user_id(conn, actor.user_id, user_name=user_name)

        upload_items = form.getlist("files")
        month_folder = datetime.now(CST).strftime("%Y-%m")
        target_dir = settings.uploads_dir / month_folder
        target_dir.mkdir(parents=True, exist_ok=True)

        # Gather existing image hashes for this user to block exact duplicate file re-uploads
        existing_hashes: set[str] = set()
        with db.session() as conn:
            for jrow in conn.execute(
                "SELECT files_json FROM inbox_jobs WHERE user_id = ? AND status != 'failed'",
                (target_user_id,),
            ).fetchall():
                for fm in json.loads(jrow["files_json"] or "[]"):
                    if fm.get("sha256"):
                        existing_hashes.add(fm["sha256"])

        for up in upload_items:
            if not hasattr(up, "read"):
                continue
            data = await up.read()
            if not data:
                continue
            sha = hashlib.sha256(data).hexdigest()
            orig_name = getattr(up, "filename", "image.jpg") or "image.jpg"
            if sha in existing_hashes:
                skipped_dup_files.append(orig_name)
                continue
            existing_hashes.add(sha)

            mime = getattr(up, "content_type", "") or mimetypes.guess_type(orig_name)[0] or "image/jpeg"
            ext = Path(orig_name).suffix.lower() or ".jpg"
            if ext not in {".jpg", ".jpeg", ".png", ".webp", ".heic"}:
                ext = ".jpg"
            fname = f"{datetime.now(CST).strftime('%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
            rel_path = f"{month_folder}/{fname}"
            (settings.uploads_dir / rel_path).write_bytes(data)
            saved_files.append(
                {
                    "rel_path": rel_path,
                    "orig_name": orig_name[:100],
                    "sha256": sha,
                    "mime_type": mime,
                }
            )
    else:
        body = await _json_body(request)
        raw_text = str(body.get("text") or "").strip()
        wait_sync = bool(body.get("sync", False))
        with db.session() as conn:
            target_user_id = _resolve_user_id(
                conn, actor.user_id, body.get("user_id"), body.get("user_name")
            )

    if not saved_files and not raw_text:
        if skipped_dup_files:
            return JSONResponse(
                {
                    "job_id": None,
                    "status": "duplicate_file_skipped",
                    "message": "所选图片之前已上传过，已自动跳过重复文件",
                    "skipped_files": skipped_dup_files,
                }
            )
        raise HTTPException(status_code=400, detail="请上传至少一张截图或输入记账文字")

    now = now_cst_str()
    input_type = "images" if saved_files else "text"
    with db.session() as conn:
        cur = conn.execute(
            """
            INSERT INTO inbox_jobs (user_id, input_type, files_json, raw_text_input, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                target_user_id,
                input_type,
                json.dumps(saved_files, ensure_ascii=False),
                raw_text,
                now,
                now,
            ),
        )
        job_id = cur.lastrowid

    if wait_sync:
        result = await processor.process_job(job_id)
        return JSONResponse({"job_id": job_id, "skipped_files": skipped_dup_files, **result})

    processor.trigger_job(job_id)
    return JSONResponse(
        {
            "job_id": job_id,
            "status": "queued",
            "saved_files_count": len(saved_files),
            "skipped_files": skipped_dup_files,
            "message": "已收进收件箱，后台自动识别中",
        },
        status_code=202,
    )


def _serialize_inbox_job(row: Any) -> dict[str, Any]:
    files = json.loads(row["files_json"] or "[]")
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "user_name": row["user_name"] if "user_name" in row.keys() else "",
        "input_type": row["input_type"],
        "files": [
            {
                "orig_name": f.get("orig_name", ""),
                "url": f"/api/v1/uploads/{f['rel_path']}",
                "mime_type": f.get("mime_type", "image/jpeg"),
            }
            for f in files
            if f.get("rel_path")
        ],
        "raw_text_input": row["raw_text_input"],
        "status": row["status"],
        "provider_used": row["provider_used"],
        "parsed_count": row["parsed_count"],
        "retry_count": row["retry_count"],
        "error_msg": row["error_msg"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def api_inbox_recent(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT j.*, u.name AS user_name
            FROM inbox_jobs j
            JOIN users u ON u.id = j.user_id
            ORDER BY CASE WHEN j.status IN ('pending', 'processing', 'waiting_retry') THEN 0 ELSE 1 END,
                     j.id DESC
            LIMIT 25
            """
        ).fetchall()
    return JSONResponse({"jobs": [_serialize_inbox_job(r) for r in rows]})


async def api_inbox_pending(request: Request) -> JSONResponse:
    """供 Muse 在主备模型均断联时拉取滞留收件箱任务接管识别。"""
    _require_actor(request)
    db: Database = request.app.state.db
    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT j.*, u.name AS user_name
            FROM inbox_jobs j
            JOIN users u ON u.id = j.user_id
            WHERE j.status IN ('pending', 'waiting_retry')
            ORDER BY j.id ASC
            """
        ).fetchall()
    return JSONResponse({"pending_jobs": [_serialize_inbox_job(r) for r in rows]})


async def api_inbox_retry(request: Request) -> JSONResponse:
    _require_actor(request)
    processor: InboxProcessor = request.app.state.processor
    job_id = int(request.path_params["job_id"])
    res = await processor.process_job(job_id)
    return JSONResponse({"job_id": job_id, **res})


async def api_inbox_complete_by_muse(request: Request) -> JSONResponse:
    """当 Gemini 与备用模型都不可用时，允许 Muse 自行识图后将结构化结果回填完结该收件箱任务。"""
    _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    job_id = int(request.path_params["job_id"])
    body = await _json_body(request)

    with db.session() as conn:
        job = conn.execute("SELECT * FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="收件箱任务不存在")
        if job["status"] == "done":
            return JSONResponse({"job_id": job_id, "status": "already_done"})
        valid_cats = {
            r["name"] for r in conn.execute("SELECT name FROM categories WHERE is_active = 1").fetchall()
        }

    files = json.loads(job["files_json"] or "[]")
    primary_rel = files[0]["rel_path"] if files and files[0].get("rel_path") else ""
    default_cat = "日常吃喝" if "日常吃喝" in valid_cats else next(iter(valid_cats))

    parsed_items: list[ParsedBillItem] = []
    for raw in body.get("items") or []:
        cname = str(raw.get("category_name") or default_cat).strip()
        if cname not in valid_cats:
            cname = default_cat
        parsed_items.append(
            ParsedBillItem(
                occurred_at=str(raw.get("occurred_at") or job["created_at"]).strip(),
                amount_cents=_to_cents(raw.get("amount_yuan")),
                tx_type=str(raw.get("tx_type") or "expense").strip(),
                merchant=str(raw.get("merchant") or "").strip(),
                note=str(raw.get("note") or "").strip(),
                raw_excerpt=str(raw.get("raw_excerpt") or "").strip(),
                category_name=cname,
                confidence=str(raw.get("confidence") or "high").strip(),
                low_confidence_reason=str(raw.get("low_confidence_reason") or "").strip(),
            )
        )

    source = "ai_image" if files else "ai_text"
    summary = ingest_parsed_items(
        db=db,
        settings=settings,
        user_id=job["user_id"],
        source=source,
        items=parsed_items,
        inbox_job_id=job_id,
        primary_image_path=primary_rel,
    )
    with db.session() as conn:
        conn.execute(
            """
            UPDATE inbox_jobs
            SET status = 'done', provider_used = 'muse', parsed_count = ?, error_msg = '', updated_at = ?
            WHERE id = ?
            """,
            (summary["inserted_count"], now_cst_str(), job_id),
        )
    return JSONResponse({"job_id": job_id, "status": "done", "provider": "muse", **summary})


async def api_expenses_create(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    body = await _json_body(request)

    raw_list = body.get("items") if isinstance(body.get("items"), list) else [body]
    now = now_cst_str()
    created: list[dict[str, Any]] = []

    with db.session() as conn:
        for entry in raw_list:
            ext_id = str(entry.get("request_id") or entry.get("external_id") or "").strip() or None
            if ext_id:
                existing = conn.execute(
                    """
                    SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
                    FROM expenses e
                    JOIN users u ON u.id = e.user_id
                    JOIN categories c ON c.id = e.category_id
                    WHERE e.external_id = ?
                    """,
                    (ext_id,),
                ).fetchone()
                if existing:
                    created.append(_serialize_expense(existing))
                    continue

            amount_cents = (
                int(entry["amount_cents"])
                if "amount_cents" in entry
                else _to_cents(entry.get("amount_yuan"))
            )
            cat_id = _resolve_category_id(conn, entry.get("category_id"), entry.get("category_name"))
            uid = _resolve_user_id(conn, actor.user_id, entry.get("user_id"), entry.get("user_name"))
            occ = str(entry.get("occurred_at") or now).strip()
            if len(occ) == 10:
                occ = occ + " " + now[11:]
            elif len(occ) == 16:
                occ = occ + ":00"

            source = str(entry.get("source") or ("muse" if actor.kind == "muse" else "manual")).strip()
            merchant = str(entry.get("merchant") or "").strip()[:100]
            note = str(entry.get("note") or "").strip()[:150]

            cur = conn.execute(
                """
                INSERT INTO expenses (
                    external_id, user_id, amount_cents, occurred_at, category_id,
                    merchant, note, raw_excerpt, source, status, needs_review,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, ?)
                """,
                (ext_id, uid, amount_cents, occ, cat_id, merchant, note, "", source, now, now),
            )
            row = conn.execute(
                """
                SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
                FROM expenses e
                JOIN users u ON u.id = e.user_id
                JOIN categories c ON c.id = e.category_id
                WHERE e.id = ?
                """,
                (cur.lastrowid,),
            ).fetchone()
            created.append(_serialize_expense(row))

    if "items" in body:
        return JSONResponse({"expenses": created, "count": len(created)}, status_code=201)
    return JSONResponse({"expense": created[0]}, status_code=201)


async def api_expenses_list(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    qp = request.query_params

    where = []
    params: list[Any] = []

    status_filter = qp.get("status", "active").strip()
    if status_filter == "all_visible":
        where.append("e.status IN ('active', 'pending_confirm')")
    elif status_filter == "all":
        pass
    else:
        where.append("e.status = ?")
        params.append(status_filter)

    month = qp.get("month", "").strip()
    if month:
        where.append("e.occurred_at LIKE ?")
        params.append(f"{month}%")

    from_date = qp.get("from", "").strip()
    if from_date:
        where.append("e.occurred_at >= ?")
        params.append(from_date if len(from_date) > 10 else f"{from_date} 00:00:00")

    to_date = qp.get("to", "").strip()
    if to_date:
        where.append("e.occurred_at <= ?")
        params.append(to_date if len(to_date) > 10 else f"{to_date} 23:59:59")

    if qp.get("category_id"):
        where.append("e.category_id = ?")
        params.append(int(qp["category_id"]))
    elif qp.get("category_name"):
        where.append("c.name = ?")
        params.append(qp["category_name"].strip())

    if qp.get("user_id"):
        where.append("e.user_id = ?")
        params.append(int(qp["user_id"]))
    elif qp.get("user_name"):
        where.append("u.name = ?")
        params.append(qp["user_name"].strip())

    if qp.get("source"):
        where.append("e.source = ?")
        params.append(qp["source"].strip())

    if qp.get("needs_review") in {"1", "true"}:
        where.append("e.needs_review = 1")

    kw = qp.get("keyword", "").strip()
    if kw:
        where.append("(e.merchant LIKE ? OR e.note LIKE ? OR e.raw_excerpt LIKE ? OR c.name LIKE ?)")
        like_kw = f"%{kw}%"
        params.extend([like_kw, like_kw, like_kw, like_kw])

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    limit = min(500, max(1, int(qp.get("limit", "100"))))
    offset = max(0, int(qp.get("offset", "0")))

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
            f"""
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            {where_sql}
            ORDER BY e.occurred_at DESC, e.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return JSONResponse(
        {
            "total_count": agg["cnt"],
            "active_sum_yuan": _yuan(agg["total_cents"]),
            "expenses": [_serialize_expense(r) for r in rows],
        }
    )


async def api_expense_update(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await _json_body(request)

    with db.session() as conn:
        existing = conn.execute("SELECT * FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="账单不存在")

        fields: list[str] = []
        params: list[Any] = []

        if "amount_yuan" in body or "amount_cents" in body:
            cents = (
                int(body["amount_cents"])
                if "amount_cents" in body
                else _to_cents(body["amount_yuan"])
            )
            fields.append("amount_cents = ?")
            params.append(cents)

        new_cat_id = existing["category_id"]
        if "category_id" in body or "category_name" in body:
            new_cat_id = _resolve_category_id(conn, body.get("category_id"), body.get("category_name"))
            fields.append("category_id = ?")
            params.append(new_cat_id)

        if "user_id" in body or "user_name" in body:
            uid = _resolve_user_id(conn, actor.user_id, body.get("user_id"), body.get("user_name"))
            fields.append("user_id = ?")
            params.append(uid)

        if "occurred_at" in body:
            occ = str(body["occurred_at"]).strip()
            if len(occ) == 10:
                occ += " " + existing["occurred_at"][11:]
            elif len(occ) == 16:
                occ += ":00"
            fields.append("occurred_at = ?")
            params.append(occ)

        new_merchant = existing["merchant"]
        if "merchant" in body:
            new_merchant = str(body["merchant"] or "").strip()[:100]
            fields.append("merchant = ?")
            params.append(new_merchant)

        new_note = existing["note"]
        if "note" in body:
            new_note = str(body["note"] or "").strip()[:150]
            fields.append("note = ?")
            params.append(new_note)

        if "status" in body and body["status"] in {"active", "pending_confirm", "deleted"}:
            fields.append("status = ?")
            params.append(body["status"])

        if "needs_review" in body:
            nr = 1 if body["needs_review"] else 0
            fields.append("needs_review = ?")
            params.append(nr)
            if nr == 0:
                fields.append("review_reason = ''")

        fields.append("updated_at = ?")
        params.append(now_cst_str())
        params.append(eid)

        conn.execute(f"UPDATE expenses SET {', '.join(fields)} WHERE id = ?", params)

        if body.get("save_merchant_rule") and new_merchant:
            _upsert_merchant_rule(conn, new_merchant, new_cat_id, new_note)

        updated = conn.execute(
            """
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            WHERE e.id = ?
            """,
            (eid,),
        ).fetchone()

    return JSONResponse({"expense": _serialize_expense(updated)})


async def api_expense_delete(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session() as conn:
        cur = conn.execute(
            "UPDATE expenses SET status = 'deleted', needs_review = 0, updated_at = ? WHERE id = ?",
            (now_cst_str(), eid),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="账单不存在")
    return JSONResponse({"ok": True, "id": eid, "status": "deleted"})


async def api_expense_restore(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session() as conn:
        cur = conn.execute(
            "UPDATE expenses SET status = 'active', updated_at = ? WHERE id = ?",
            (now_cst_str(), eid),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="账单不存在")
        row = conn.execute(
            """
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            WHERE e.id = ?
            """,
            (eid,),
        ).fetchone()
    return JSONResponse({"expense": _serialize_expense(row)})


async def api_review_queue(request: Request) -> JSONResponse:
    """
    返回当前所有待核对条目（已入账但分类存疑 + 暂挂起未入账的疑似重复/大额未知转账）。
    若传入 ?recent_days=2，同时附带近 N 天全部已入账流水供 Muse 做晚间全局跨账单复核。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    db.auto_expire_stale_review_flags(hours=72)

    recent_days = int(request.query_params.get("recent_days", "0"))

    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            WHERE (e.status = 'active' AND e.needs_review = 1)
               OR e.status = 'pending_confirm'
            ORDER BY CASE WHEN e.status = 'pending_confirm' THEN 0 ELSE 1 END,
                     e.occurred_at DESC, e.id DESC
            """
        ).fetchall()

        items = []
        for r in rows:
            ser = _serialize_expense(r)
            if r["duplicate_of_id"]:
                orig = conn.execute(
                    """
                    SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
                    FROM expenses e
                    JOIN users u ON u.id = e.user_id
                    JOIN categories c ON c.id = e.category_id
                    WHERE e.id = ?
                    """,
                    (r["duplicate_of_id"],),
                ).fetchone()
                if orig:
                    ser["duplicate_target"] = _serialize_expense(orig)
            items.append(ser)

        recent_context: list[dict[str, Any]] = []
        if recent_days > 0:
            recent_rows = conn.execute(
                """
                SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
                FROM expenses e
                JOIN users u ON u.id = e.user_id
                JOIN categories c ON c.id = e.category_id
                WHERE e.status = 'active'
                  AND e.occurred_at >= datetime('now', '+8 hours', ?)
                ORDER BY e.occurred_at DESC
                """,
                (f"-{recent_days} days",),
            ).fetchall()
            recent_context = [_serialize_expense(x) for x in recent_rows]

    payload: dict[str, Any] = {"count": len(items), "items": items}
    if recent_days > 0:
        payload["recent_active_expenses"] = recent_context
    return JSONResponse(payload)


async def api_expense_resolve(request: Request) -> JSONResponse:
    """
    裁决存疑账单：
    action:
      - "confirm": 保持/设为正式入账(active)，消除待核对问号
      - "update": 更新分类/备注/金额并设为正式入账(active)，消除问号
      - "merge_into_existing": 确认是单方重提，将本条的商户/备注/截图补全到原手记账单上，并软删除本条
      - "discard": 非家庭支出或确认多余，软删除本条
    save_merchant_rule: bool (可选记住该商户归类规则)
    """
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await _json_body(request)
    action = str(body.get("action") or "confirm").strip()
    now = now_cst_str()

    with db.session() as conn:
        exp = conn.execute("SELECT * FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not exp:
            raise HTTPException(status_code=404, detail="账单不存在")

        saved_rule_id = None
        if action in {"confirm", "update"}:
            cat_id = exp["category_id"]
            if "category_id" in body or "category_name" in body:
                cat_id = _resolve_category_id(conn, body.get("category_id"), body.get("category_name"))
            note = str(body["note"]).strip()[:150] if "note" in body else exp["note"]
            merchant = str(body["merchant"]).strip()[:100] if "merchant" in body else exp["merchant"]
            cents = (
                _to_cents(body["amount_yuan"])
                if "amount_yuan" in body
                else exp["amount_cents"]
            )
            conn.execute(
                """
                UPDATE expenses
                SET category_id = ?, note = ?, merchant = ?, amount_cents = ?,
                    status = 'active', needs_review = 0, review_reason = '',
                    reviewed_by_muse = 1, updated_at = ?
                WHERE id = ?
                """,
                (cat_id, note, merchant, cents, now, eid),
            )
            if body.get("save_merchant_rule"):
                pat = str(body.get("rule_pattern") or merchant).strip()
                saved_rule_id = _upsert_merchant_rule(conn, pat, cat_id, note)

        elif action == "merge_into_existing":
            target_id = body.get("target_expense_id") or exp["duplicate_of_id"]
            if not target_id:
                raise HTTPException(status_code=400, detail="缺少合并目标 target_expense_id")
            target = conn.execute("SELECT * FROM expenses WHERE id = ?", (int(target_id),)).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="合并目标账单不存在")

            merged_merchant = target["merchant"] or exp["merchant"]
            merged_note = target["note"] or exp["note"]
            merged_img = target["image_path"] or exp["image_path"]
            conn.execute(
                """
                UPDATE expenses
                SET merchant = ?, note = ?, image_path = ?, updated_at = ?
                WHERE id = ?
                """,
                (merged_merchant, merged_note, merged_img, now, target["id"]),
            )
            conn.execute(
                "UPDATE expenses SET status = 'deleted', needs_review = 0, updated_at = ? WHERE id = ?",
                (now, eid),
            )

        elif action == "discard":
            conn.execute(
                "UPDATE expenses SET status = 'deleted', needs_review = 0, updated_at = ? WHERE id = ?",
                (now, eid),
            )
        else:
            raise HTTPException(status_code=400, detail=f"不支持的裁决动作: {action}")

        row = conn.execute(
            """
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            WHERE e.id = ?
            """,
            (eid,),
        ).fetchone()

    return JSONResponse(
        {
            "ok": True,
            "action": action,
            "saved_merchant_rule_id": saved_rule_id,
            "expense": _serialize_expense(row),
        }
    )


def _prev_month_str(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    if m == 1:
        return f"{y - 1:04d}-12"
    return f"{y:04d}-{m - 1:02d}"


async def api_stats_monthly(request: Request) -> JSONResponse:
    """
    支持 ?month=YYYY-MM（月度统计，默认当月）或 ?month=YYYY（年度汇总统计）。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    period = request.query_params.get("month", "").strip()
    if not period:
        period = datetime.now(CST).strftime("%Y-%m")

    is_year = len(period) == 4 and period.isdigit()
    prev_period = str(int(period) - 1) if is_year else _prev_month_str(period)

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
            by_category.append(
                {
                    "category_id": cr["id"],
                    "category_name": cr["name"],
                    "icon": cr["icon"],
                    "count": cr["cnt"],
                    "amount_yuan": _yuan(cr["sum_cents"]),
                    "share_pct": round(cr["sum_cents"] / total_cents * 100, 1) if total_cents else 0.0,
                    "top_items": [
                        {
                            "label": nr["label"],
                            "count": nr["cnt"],
                            "amount_yuan": _yuan(nr["sum_cents"]),
                        }
                        for nr in note_rows
                    ],
                }
            )

        user_rows = conn.execute(
            """
            SELECT u.id, u.name, COUNT(e.id) AS cnt, COALESCE(SUM(e.amount_cents), 0) AS sum_cents
            FROM users u
            LEFT JOIN expenses e
              ON e.user_id = u.id AND e.status = 'active' AND e.occurred_at LIKE ?
            GROUP BY u.id
            ORDER BY sum_cents DESC
            """,
            (f"{period}%",),
        ).fetchall()

        top_rows = conn.execute(
            """
            SELECT e.*, u.name AS user_name, c.name AS category_name, c.icon AS category_icon
            FROM expenses e
            JOIN users u ON u.id = e.user_id
            JOIN categories c ON c.id = e.category_id
            WHERE e.status = 'active' AND e.occurred_at LIKE ?
            ORDER BY e.amount_cents DESC
            LIMIT 10
            """,
            (f"{period}%",),
        ).fetchall()

        review_cnt = conn.execute(
            "SELECT COUNT(*) FROM expenses WHERE (status = 'active' AND needs_review = 1) OR status = 'pending_confirm'"
        ).fetchone()[0]

    diff_cents = total_cents - prev_cents
    diff_pct = round(diff_cents / prev_cents * 100, 1) if prev_cents else None

    return JSONResponse(
        {
            "period": period,
            "available_months": avail_months,
            "total_yuan": _yuan(total_cents),
            "total_count": total_count,
            "prev_period": prev_period,
            "prev_total_yuan": _yuan(prev_cents),
            "diff_yuan": _yuan(diff_cents),
            "diff_pct": diff_pct,
            "review_queue_count": review_cnt,
            "by_category": by_category,
            "by_user": [
                {
                    "user_id": ur["id"],
                    "user_name": ur["name"],
                    "count": ur["cnt"],
                    "amount_yuan": _yuan(ur["sum_cents"]),
                    "share_pct": round(ur["sum_cents"] / total_cents * 100, 1) if total_cents else 0.0,
                }
                for ur in user_rows
            ],
            "top_expenses": [_serialize_expense(tr) for tr in top_rows],
        }
    )


async def api_categories_create(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    body = await _json_body(request)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="分类名称不能为空")
    icon = str(body.get("icon") or "📌").strip()
    quick_tags = body.get("quick_tags") if isinstance(body.get("quick_tags"), list) else []
    ai_hint = str(body.get("ai_hint") or "").strip()
    sort_order = int(body.get("sort_order", 100))

    with db.session() as conn:
        cur = conn.execute(
            """
            INSERT INTO categories (name, icon, sort_order, is_active, quick_tags, ai_hint)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (name, icon, sort_order, json.dumps(quick_tags, ensure_ascii=False), ai_hint),
        )
        cid = cur.lastrowid
    return JSONResponse({"id": cid, "name": name, "icon": icon}, status_code=201)


async def api_categories_update(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    cid = int(request.path_params["category_id"])
    body = await _json_body(request)

    fields: list[str] = []
    params: list[Any] = []
    for col in ("name", "icon", "ai_hint"):
        if col in body:
            fields.append(f"{col} = ?")
            params.append(str(body[col]).strip())
    if "sort_order" in body:
        fields.append("sort_order = ?")
        params.append(int(body["sort_order"]))
    if "is_active" in body:
        fields.append("is_active = ?")
        params.append(1 if body["is_active"] else 0)
    if "quick_tags" in body and isinstance(body["quick_tags"], list):
        fields.append("quick_tags = ?")
        params.append(json.dumps([str(x).strip() for x in body["quick_tags"] if str(x).strip()], ensure_ascii=False))

    if not fields:
        raise HTTPException(status_code=400, detail="无更新字段")

    params.append(cid)
    with db.session() as conn:
        conn.execute(f"UPDATE categories SET {', '.join(fields)} WHERE id = ?", params)
    return JSONResponse({"ok": True, "id": cid})


async def api_categories_reclassify(request: Request) -> JSONResponse:
    """
    分类调整后的历史账单重整接口：按保留的商户名与备注重新归类。
    可指定 {"source_category_id": 5} 仅重整某一类，或空对象重整所有带备注/商户的记录。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    body = await _json_body(request)
    src_cid = body.get("source_category_id")

    with db.session() as conn:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
            ).fetchall()
        ]
        cat_by_name = {c["name"]: c["id"] for c in cats}

        sql = """
            SELECT e.id, e.amount_cents, e.merchant, e.note, e.raw_excerpt, c.name AS category_name
            FROM expenses e
            JOIN categories c ON c.id = e.category_id
            WHERE e.status = 'active'
              AND (trim(e.merchant) != '' OR trim(e.note) != '' OR trim(e.raw_excerpt) != '')
        """
        q_params: list[Any] = []
        if src_cid:
            sql += " AND e.category_id = ?"
            q_params.append(int(src_cid))
        sql += " ORDER BY e.occurred_at DESC LIMIT 600"
        target_rows = [dict(r) for r in conn.execute(sql, q_params).fetchall()]

    try:
        mapping, provider = await reclassify_expenses_with_ai(settings, target_rows, cats)
    except AIUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    changed = 0
    now = now_cst_str()
    with db.session() as conn:
        for row in target_rows:
            new_name = mapping.get(row["id"])
            if new_name and new_name != row["category_name"] and new_name in cat_by_name:
                conn.execute(
                    "UPDATE expenses SET category_id = ?, updated_at = ? WHERE id = ?",
                    (cat_by_name[new_name], now, row["id"]),
                )
                changed += 1

    return JSONResponse(
        {
            "ok": True,
            "provider": provider,
            "scanned_count": len(target_rows),
            "changed_count": changed,
        }
    )


async def api_merchant_rules_list(request: Request) -> JSONResponse:
    _require_actor(request)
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
    _require_actor(request)
    db: Database = request.app.state.db
    body = await _json_body(request)
    pattern = str(body.get("pattern") or "").strip()
    if not pattern:
        raise HTTPException(status_code=400, detail="匹配关键词不能为空")

    with db.session() as conn:
        cid = _resolve_category_id(conn, body.get("category_id"), body.get("category_name"))
        max_cents = _to_cents(body["max_amount_yuan"]) if body.get("max_amount_yuan") else None
        min_cents = _to_cents(body["min_amount_yuan"]) if body.get("min_amount_yuan") else None
        cur = conn.execute(
            """
            INSERT INTO merchant_rules
                (match_type, pattern, min_amount_cents, max_amount_cents, category_id, default_note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(body.get("match_type") or "contains"),
                pattern,
                min_cents,
                max_cents,
                cid,
                str(body.get("default_note") or "").strip()[:80],
                now_cst_str(),
            ),
        )
        rid = cur.lastrowid
    return JSONResponse({"id": rid, "pattern": pattern}, status_code=201)


async def api_merchant_rules_delete(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    rid = int(request.path_params["rule_id"])
    with db.session() as conn:
        conn.execute("DELETE FROM merchant_rules WHERE id = ?", (rid,))
    return JSONResponse({"ok": True, "id": rid})


async def api_export_csv(request: Request) -> StreamingResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    month = request.query_params.get("month", "").strip()
    where = "WHERE e.status = 'active'"
    params: list[Any] = []
    if month:
        where += " AND e.occurred_at LIKE ?"
        params.append(f"{month}%")

    with db.session() as conn:
        rows = conn.execute(
            f"""
            SELECT e.id, e.occurred_at, c.name AS category_name, e.amount_cents,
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
    writer.writerow(["ID", "时间", "分类", "金额(元)", "商户/收款方", "备注", "记账人", "来源"])
    for r in rows:
        writer.writerow(
            [
                r["id"],
                r["occurred_at"],
                r["category_name"],
                f"{r['amount_cents'] / 100:.2f}",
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


async def api_admin_backup(request: Request) -> Response:
    """使用 SQLite 原生在线备份接口导出一致性快照，供家里 NAS 定时备份。"""
    _require_actor(request)
    db: Database = request.app.state.db
    tmp_file = Path(tempfile.mktemp(suffix=".db"))
    try:
        src = db.connect()
        dst = Database(tmp_file).connect()
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        content = tmp_file.read_bytes()
    finally:
        if tmp_file.exists():
            tmp_file.unlink()

    ts = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="jizhang_backup_{ts}.db"'},
    )


async def api_serve_upload(request: Request) -> Response:
    _require_actor(request)
    settings: Settings = request.app.state.settings
    rel = request.path_params["rel_path"]
    target = (settings.uploads_dir / rel).resolve()
    if not str(target).startswith(str(settings.uploads_dir.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(target)


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


def create_app(settings: Settings | None = None) -> Starlette:
    cfg = settings or get_settings()
    db = Database(cfg.db_path)
    db.init_and_seed(cfg.family_members, cfg.couple_aliases)
    processor = InboxProcessor(db, cfg)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        processor.start_background_loop()
        yield
        processor.stop_background_loop()

    routes = [
        Route("/api/v1/health", api_health, methods=["GET"]),
        Route("/api/v1/auth/members", api_auth_members, methods=["GET"]),
        Route("/api/v1/auth/pair", api_auth_pair, methods=["POST"]),
        Route("/api/v1/meta", api_meta, methods=["GET"]),
        Route("/api/v1/inbox", api_inbox_submit, methods=["POST"]),
        Route("/api/v1/inbox/recent", api_inbox_recent, methods=["GET"]),
        Route("/api/v1/inbox/pending", api_inbox_pending, methods=["GET"]),
        Route("/api/v1/inbox/{job_id:int}/retry", api_inbox_retry, methods=["POST"]),
        Route("/api/v1/inbox/{job_id:int}/complete", api_inbox_complete_by_muse, methods=["POST"]),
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
        Route("/api/v1/merchant-rules/{rule_id:int}", api_merchant_rules_delete, methods=["DELETE"]),
        Route("/api/v1/export/csv", api_export_csv, methods=["GET"]),
        Route("/api/v1/admin/backup", api_admin_backup, methods=["GET"]),
        Route("/api/v1/uploads/{rel_path:path}", api_serve_upload, methods=["GET"]),
    ]

    WEB_DIR.mkdir(parents=True, exist_ok=True)
    routes.append(Mount("/", app=StaticFiles(directory=str(WEB_DIR), html=True), name="web"))

    app = Starlette(
        debug=False,
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
        exception_handlers={HTTPException: http_exception_handler},
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.processor = processor
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    s = get_settings()
    uvicorn.run("app.main:app", host=s.host, port=s.port, reload=False)
