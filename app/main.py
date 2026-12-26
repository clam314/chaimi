from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import re
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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

from app.ai import (
    AIUnavailableError,
    build_extraction_prompt,
    default_category_name,
    normalize_parsed_items,
    reclassify_expenses_with_ai,
)
from app.auth import COOKIE_NAME, Actor, create_user_session, resolve_actor
from app.config import Settings, get_settings
from app.db import CST, Database, now_cst_str
from app.ledger import (
    EXPENSE_SELECT,
    VALID_SOURCES,
    LedgerError,
    amount_from_body,
    delete_expense,
    find_same_day_same_amount,
    get_expense,
    learn_rule_from_expense,
    merge_expense,
    normalize_occurred_at,
    restore_expense,
    save_merchant_rule,
    yuan_to_cents,
)
from app.pipeline import EMPTY_SUMMARY, InboxProcessor, add_summary, ingest_parsed_items

logger = logging.getLogger("jizhang")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_UPLOAD_FILES = 60
MAX_UPLOAD_BYTES = 15 * 1024 * 1024


def _yuan(cents: int | None) -> float:
    return round((cents or 0) / 100.0, 2)


def _source_text(val: Any) -> str:
    """账单来源。旧版接口把助理来源写作 muse，已接入的助理可能还在传，等同 assistant。"""
    text = str(val or "").strip()
    return "assistant" if text == "muse" else text


def _as_int(val: Any, label: str) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label} 必须是整数")


def _period_param(raw: str, default: str = "") -> str:
    """校验 YYYY 或 YYYY-MM。"""
    period = raw.strip() or default
    if period and not re.fullmatch(r"\d{4}(-(0[1-9]|1[0-2]))?", period):
        raise HTTPException(status_code=400, detail="月份格式应为 YYYY-MM 或 YYYY")
    return period


def _require_actor(request: Request) -> Actor:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    actor = resolve_actor(request, db, settings)
    if not actor:
        raise HTTPException(status_code=401, detail="未登录或凭证无效，请先输入家庭配对码")
    return actor


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法的 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


def _resolve_category_id(conn: Any, category_id: Any = None, category_name: Any = None) -> int:
    if category_id is not None and str(category_id).strip() != "":
        row = conn.execute(
            "SELECT id FROM categories WHERE id = ?", (_as_int(category_id, "category_id"),)
        ).fetchone()
        if row:
            return row["id"]
    if category_name:
        cname = str(category_name).strip()
        row = conn.execute("SELECT id FROM categories WHERE name = ?", (cname,)).fetchone()
        if row:
            return row["id"]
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
    raise HTTPException(status_code=400, detail=f"找不到对应分类: {category_name or category_id}")


def _resolve_user_id(conn: Any, default_user_id: int, user_id: Any = None, user_name: Any = None) -> int:
    """未指定成员时用当前身份；指定了却找不到必须报错，不能悄悄记到别人名下。"""
    if user_id is not None and str(user_id).strip() != "":
        row = conn.execute("SELECT id FROM users WHERE id = ?", (_as_int(user_id, "user_id"),)).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail=f"找不到家庭成员 ID: {user_id}")
        return row["id"]
    if user_name and str(user_name).strip():
        name = str(user_name).strip()
        row = conn.execute("SELECT id FROM users WHERE name = ?", (name,)).fetchone()
        if not row:
            members = "、".join(r["name"] for r in conn.execute("SELECT name FROM users ORDER BY id").fetchall())
            raise HTTPException(status_code=400, detail=f"找不到家庭成员「{name}」，可选：{members}")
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
        "review_kind": d["review_kind"],
        "review_reason": d["review_reason"],
        "duplicate_of_id": d["duplicate_of_id"],
        "created_at": d["created_at"],
        "updated_at": d["updated_at"],
    }


def _collect_field_updates(conn: Any, existing: Any, body: dict[str, Any]) -> dict[str, Any]:
    """从请求体收集账单字段修改，编辑 (PATCH) 与核对 (resolve) 共用。"""
    updates: dict[str, Any] = {}
    if "amount_yuan" in body or "amount_cents" in body:
        updates["amount_cents"] = amount_from_body(body)
    if "category_id" in body or "category_name" in body:
        updates["category_id"] = _resolve_category_id(conn, body.get("category_id"), body.get("category_name"))
    if "user_id" in body or "user_name" in body:
        updates["user_id"] = _resolve_user_id(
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


def _maybe_learn_rule(conn: Any, expense_id: int, body: dict[str, Any]) -> int | None:
    if not body.get("save_merchant_rule"):
        return None
    exp = get_expense(conn, expense_id)
    return learn_rule_from_expense(
        conn,
        merchant=exp["merchant"],
        category_id=exp["category_id"],
        default_note=exp["note"],
        amount_cents=exp["amount_cents"],
        pattern=str(body.get("rule_pattern") or ""),
    )


class PairThrottle:
    """
    家庭口令防爆破。服务会暴露在公网，而口令往往只有几位数字：
    连续错 5 次后开始锁定，每再错一次锁定时间翻倍，最长 6 小时；24 小时没有失败则清零。
    """

    FREE_ATTEMPTS = 5
    MAX_LOCK_SECONDS = 6 * 3600
    RESET_AFTER_SECONDS = 24 * 3600

    def __init__(self) -> None:
        self.failures = 0
        self.last_failure = 0.0
        self.locked_until = 0.0

    def remaining_lock(self) -> int:
        return max(0, int(self.locked_until - time.monotonic() + 0.999))

    def record_failure(self) -> None:
        now = time.monotonic()
        if now - self.last_failure > self.RESET_AFTER_SECONDS:
            self.failures = 0
        self.failures += 1
        self.last_failure = now
        if self.failures >= self.FREE_ATTEMPTS:
            self.locked_until = now + min(60 * 2 ** (self.failures - self.FREE_ATTEMPTS), self.MAX_LOCK_SECONDS)

    def reset(self) -> None:
        self.failures = 0
        self.locked_until = 0.0


# === Route Handlers ===


async def api_health(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    return JSONResponse(
        {
            "ok": True,
            "recognizer": settings.recognizer,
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

    throttle: PairThrottle = request.app.state.pair_throttle
    wait = throttle.remaining_lock()
    if wait:
        raise HTTPException(status_code=429, detail=f"口令错误次数过多，请 {max(1, round(wait / 60))} 分钟后再试")
    if not settings.pair_code or not hmac.compare_digest(code.encode(), settings.pair_code.encode()):
        throttle.record_failure()
        raise HTTPException(status_code=403, detail="家庭配对口令不正确")
    throttle.reset()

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
        httponly=True,
        secure=request.headers.get("X-Forwarded-Proto", request.url.scheme) == "https",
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
            "ai": {
                "recognizer": settings.recognizer,
                "models": [{"role": m.role, "model": m.model, "host": m.host} for m in settings.ai_models],
                "problems": settings.ai_problems,
                "assistant": {"enabled": settings.assistant_enabled, "name": settings.assistant_name},
            },
        }
    )


def _processed_image_hashes(db: Database, user_id: int) -> set[str]:
    """
    同一成员已处理过（或正在排队）的图片哈希，用于拦截重复上传。
    识别失败、已放弃、或识别出 0 笔的图片不算，允许重新上传再试。
    """
    hashes: set[str] = set()
    with db.session() as conn:
        rows = conn.execute(
            "SELECT status, parsed_count, files_json FROM inbox_jobs WHERE user_id = ? AND input_type = 'images'",
            (user_id,),
        ).fetchall()
    for row in rows:
        queued = row["status"] in ("pending", "processing", "waiting_retry")
        for f in json.loads(row["files_json"] or "[]"):
            if "item_count" in f:
                handled = f["item_count"] > 0
            else:  # 外部助理接管完成的、或旧版本留下的任务没有逐图计数
                handled = row["status"] == "done" and row["parsed_count"] > 0
            if f.get("sha256") and (queued or handled):
                hashes.add(f["sha256"])
    return hashes


async def api_inbox_submit(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    processor: InboxProcessor = request.app.state.processor
    if settings.recognizer == "none":
        # 没有任何一方能识别，收下只会永远排队，必须当场说清楚
        raise HTTPException(status_code=409, detail="还没接入 AI 模型或 AI 助理，不能识别截图和文字，请直接手动记账")

    ctype = request.headers.get("Content-Type", "")
    saved_files: list[dict[str, str]] = []
    skipped_dup_files: list[str] = []
    raw_text = ""
    wait_sync = False
    request_id: str | None = None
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
        if len(upload_items) > MAX_UPLOAD_FILES:
            raise HTTPException(status_code=400, detail=f"一次最多上传 {MAX_UPLOAD_FILES} 张，请分批上传")
        month_folder = datetime.now(CST).strftime("%Y-%m")
        target_dir = settings.uploads_dir / month_folder
        target_dir.mkdir(parents=True, exist_ok=True)

        existing_hashes = _processed_image_hashes(db, target_user_id)

        for up in upload_items:
            if not hasattr(up, "read"):
                continue
            data = await up.read()
            if not data:
                continue
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="单张图片不能超过 15MB")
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
        request_id = str(body.get("request_id") or "").strip()[:100] or None
        with db.session() as conn:
            if request_id:
                prior = conn.execute(
                    "SELECT id, status FROM inbox_jobs WHERE request_id = ?", (request_id,)
                ).fetchone()
                if prior:
                    return JSONResponse(
                        {"job_id": prior["id"], "status": prior["status"], "message": "这句话已经收到过了"}
                    )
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
            INSERT INTO inbox_jobs
                (user_id, input_type, files_json, raw_text_input, status, request_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                target_user_id,
                input_type,
                json.dumps(saved_files, ensure_ascii=False),
                raw_text,
                request_id,
                now,
                now,
            ),
        )
        job_id = cur.lastrowid

    if wait_sync:
        result = await processor.process_job(job_id)
        return JSONResponse({"job_id": job_id, "skipped_files": skipped_dup_files, **result})

    by_model = settings.recognizer == "model"
    if by_model:
        processor.trigger_job(job_id)
    return JSONResponse(
        {
            "job_id": job_id,
            "status": "queued",
            "saved_files_count": len(saved_files),
            "skipped_files": skipped_dup_files,
            "message": (
                "已收进收件箱，后台自动识别中" if by_model else f"已收进收件箱，等{settings.assistant_name}识别后入账"
            ),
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
                "file_index": i,
                "done": bool(f.get("done")),
            }
            for i, f in enumerate(files)
            if f.get("rel_path")
        ],
        "raw_text_input": row["raw_text_input"],
        "status": row["status"],
        "provider_used": row["provider_used"],
        "parsed_count": row["parsed_count"],
        "retry_count": row["retry_count"],
        "error_msg": row["error_msg"],
        "summary": {**EMPTY_SUMMARY, **json.loads(row["result_json"] or "{}")},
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
            ORDER BY CASE WHEN j.status IN ('pending', 'processing', 'waiting_retry', 'failed') THEN 0 ELSE 1 END,
                     j.id DESC
            LIMIT 25
            """
        ).fetchall()
    return JSONResponse({"jobs": [_serialize_inbox_job(r) for r in rows]})


async def api_inbox_pending(request: Request) -> JSONResponse:
    """
    供外部助理拉取待识别的素材：没配模型时由它负责全部识别，配了模型时只在模型断联时接管。

    每条任务附带与服务端模型完全相同的识别要求 (instructions)，因此换哪个助理、用什么模型，口径都一致。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    with db.session() as conn:
        categories = [
            dict(r)
            for r in conn.execute(
                "SELECT name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
            ).fetchall()
        ]
        rows = conn.execute(
            """
            SELECT j.*, u.name AS user_name
            FROM inbox_jobs j
            JOIN users u ON u.id = j.user_id
            WHERE j.status IN ('pending', 'waiting_retry', 'failed')
            ORDER BY j.id ASC
            """
        ).fetchall()
    jobs = []
    for r in rows:
        job = _serialize_inbox_job(r)
        job["instructions"] = build_extraction_prompt(
            reference_time=job["created_at"],
            categories=categories,
            couple_aliases=settings.couple_aliases,
            extra_user_text=job["raw_text_input"],
            has_image=bool(job["files"]),
        )
        jobs.append(job)
    return JSONResponse({"recognizer": settings.recognizer, "pending_jobs": jobs})


async def api_inbox_retry(request: Request) -> JSONResponse:
    _require_actor(request)
    settings: Settings = request.app.state.settings
    if settings.recognizer != "model":
        raise HTTPException(status_code=409, detail="没有配置 AI 模型，无法由服务端重试")
    processor: InboxProcessor = request.app.state.processor
    job_id = int(request.path_params["job_id"])
    res = await processor.process_job(job_id)
    if res["status"] == "not_found":
        raise HTTPException(status_code=404, detail="收件箱任务不存在")
    return JSONResponse({"job_id": job_id, **res})


async def api_inbox_discard(request: Request) -> JSONResponse:
    """放弃一条识别不了的素材（如误传的照片），不再重试。已入账的部分不受影响。"""
    _require_actor(request)
    db: Database = request.app.state.db
    job_id = int(request.path_params["job_id"])
    with db.session() as conn:
        cur = conn.execute(
            """
            UPDATE inbox_jobs SET status = 'discarded', error_msg = '', updated_at = ?
            WHERE id = ? AND status IN ('pending', 'waiting_retry', 'failed')
            """,
            (now_cst_str(), job_id),
        )
        if not cur.rowcount:
            raise HTTPException(status_code=409, detail="任务不存在、正在识别或已经完成")
    return JSONResponse({"ok": True, "job_id": job_id, "status": "discarded"})


async def api_inbox_complete(request: Request) -> JSONResponse:
    """外部助理自行识图后，把结构化结果回填并完结该收件箱任务。"""
    _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    job_id = int(request.path_params["job_id"])
    body = await _json_body(request)
    raw_items = body.get("items")
    if not isinstance(raw_items, list):
        raise HTTPException(status_code=400, detail="缺少 items 数组")

    with db.session() as conn:
        job = conn.execute("SELECT * FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="收件箱任务不存在")
        if job["status"] in ("done", "discarded"):
            return JSONResponse({"job_id": job_id, "status": "already_done"})
        if job["status"] == "processing":
            raise HTTPException(status_code=409, detail="该任务正在识别中，请稍后再试")
        names = [
            r["name"]
            for r in conn.execute("SELECT name FROM categories WHERE is_active = 1 ORDER BY sort_order").fetchall()
        ]
        files = json.loads(job["files_json"] or "[]")

        # 按 file_index 分组，每张图各自去重并关联到正确的原图；未标注且有多张图时归为一组
        groups: dict[int | None, list[dict[str, Any]]] = {}
        for i, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail=f"items[{i}] 必须是对象")
            amount_from_body(raw)  # 外部助理提交的金额不合法要明确报错，而不是悄悄丢掉
            if "amount_yuan" not in raw:
                raw = {**raw, "amount_yuan": raw["amount_cents"] / 100}
            idx = raw.get("file_index")
            if idx is None:
                idx = 0 if len(files) == 1 else None
            elif not isinstance(idx, int) or not 0 <= idx < len(files):
                raise HTTPException(status_code=400, detail=f"items[{i}].file_index 超出范围")
            if idx is not None and files[idx].get("done"):
                continue  # 这张图之前已由服务端识别入账
            groups.setdefault(idx, []).append(raw)

        run = dict(EMPTY_SUMMARY)
        inserted_ids: list[int] = []
        for idx, group in sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
            part = ingest_parsed_items(
                conn,
                settings,
                user_id=job["user_id"],
                source="ai_image" if files else "ai_text",
                items=normalize_parsed_items(group, job["created_at"], set(names), default_category_name(names)),
                inbox_job_id=job_id,
                image_path=files[idx]["rel_path"] if idx is not None and files else "",
                collapse_identical=bool(files) and idx is None,
            )
            inserted_ids += part["inserted_ids"]
            run = add_summary(run, part)
        total = add_summary(json.loads(job["result_json"] or "{}"), run)
        conn.execute(
            """
            UPDATE inbox_jobs
            SET status = 'done', provider_used = 'assistant', parsed_count = ?, result_json = ?, error_msg = '', updated_at = ?
            WHERE id = ?
            """,
            (total["inserted_count"], json.dumps(total), now_cst_str(), job_id),
        )
    return JSONResponse(
        {"job_id": job_id, "status": "done", "provider": "assistant", "inserted_ids": inserted_ids, **run}
    )


async def api_expenses_create(request: Request) -> JSONResponse:
    actor = _require_actor(request)
    db: Database = request.app.state.db
    body = await _json_body(request)

    is_batch = "items" in body
    raw_list = body["items"] if is_batch else [body]
    if not isinstance(raw_list, list) or not raw_list or not all(isinstance(x, dict) for x in raw_list):
        raise HTTPException(status_code=400, detail="items 必须是非空的账单数组")
    now = now_cst_str()
    created: list[dict[str, Any]] = []

    with db.session() as conn:
        for entry in raw_list:
            ext_id = str(entry.get("request_id") or entry.get("external_id") or "").strip() or None
            if ext_id:
                existing = conn.execute(EXPENSE_SELECT + " WHERE e.external_id = ?", (ext_id,)).fetchone()
                if existing:
                    created.append(_serialize_expense(existing))
                    continue

            amount_cents = amount_from_body(entry)
            cat_id = _resolve_category_id(conn, entry.get("category_id"), entry.get("category_name"))
            uid = _resolve_user_id(conn, actor.user_id, entry.get("user_id"), entry.get("user_name"))
            occ = normalize_occurred_at(entry.get("occurred_at") or now, now[11:])
            source = _source_text(entry.get("source")) or ("assistant" if actor.kind == "assistant" else "manual")
            if source not in VALID_SOURCES:
                raise HTTPException(status_code=400, detail=f"不支持的 source: {source}")

            cur = conn.execute(
                """
                INSERT INTO expenses (
                    external_id, user_id, amount_cents, occurred_at, category_id,
                    merchant, note, source, status, needs_review, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, ?)
                """,
                (
                    ext_id, uid, amount_cents, occ, cat_id,
                    str(entry.get("merchant") or "").strip()[:100],
                    str(entry.get("note") or "").strip()[:150],
                    source, now, now,
                ),
            )
            ser = _serialize_expense(get_expense(conn, cur.lastrowid))
            # 先传了截图、又随手补记同一笔：人主动记的不拦截，但要提醒
            batch_ids = [cur.lastrowid, *(c["id"] for c in created)]
            ser["possible_duplicates"] = [
                _serialize_expense(r) for r in find_same_day_same_amount(conn, uid, amount_cents, occ, batch_ids)
            ]
            created.append(ser)

    if is_batch:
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

    month = _period_param(qp.get("month", ""))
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
        params.append(_as_int(qp["category_id"], "category_id"))
    elif qp.get("category_name"):
        where.append("c.name = ?")
        params.append(qp["category_name"].strip())

    if qp.get("user_id"):
        where.append("e.user_id = ?")
        params.append(_as_int(qp["user_id"], "user_id"))
    elif qp.get("user_name"):
        where.append("u.name = ?")
        params.append(qp["user_name"].strip())

    if qp.get("source"):
        where.append("e.source = ?")
        params.append(_source_text(qp["source"]))

    if qp.get("needs_review") in {"1", "true"}:
        where.append("e.needs_review = 1")

    kw = qp.get("keyword", "").strip()
    if kw:
        where.append("(e.merchant LIKE ? OR e.note LIKE ? OR e.raw_excerpt LIKE ? OR c.name LIKE ?)")
        like_kw = f"%{kw}%"
        params.extend([like_kw, like_kw, like_kw, like_kw])

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    limit = min(500, max(1, _as_int(qp.get("limit", "100"), "limit")))
    offset = max(0, _as_int(qp.get("offset", "0"), "offset"))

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
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await _json_body(request)
    new_status = body.get("status")
    if new_status is not None and new_status not in {"active", "pending_confirm", "deleted"}:
        raise HTTPException(status_code=400, detail=f"不支持的 status: {new_status}")

    with db.session() as conn:
        existing = get_expense(conn, eid)
        updates = _collect_field_updates(conn, existing, body)
        if new_status in {"active", "pending_confirm"}:
            updates["status"] = new_status
        final_status = updates.get("status", existing["status"])
        if final_status == "pending_confirm" and existing["status"] != "pending_confirm":
            updates.update(needs_review=1, review_kind=existing["review_kind"] or "transfer")
        elif "needs_review" in body and final_status != "pending_confirm":
            if body["needs_review"]:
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
        saved_rule_id = _maybe_learn_rule(conn, eid, body)
        updated = _serialize_expense(get_expense(conn, eid))

    return JSONResponse({"expense": updated, "saved_merchant_rule_id": saved_rule_id})


async def api_expense_delete(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session() as conn:
        delete_expense(conn, eid)
    return JSONResponse({"ok": True, "id": eid, "status": "deleted"})


async def api_expense_restore(request: Request) -> JSONResponse:
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    with db.session() as conn:
        restore_expense(conn, eid)
        row = get_expense(conn, eid)
    return JSONResponse({"expense": _serialize_expense(row)})


async def api_review_queue(request: Request) -> JSONResponse:
    """
    返回当前所有待核对条目（已入账但分类存疑 + 暂挂起未入账的疑似重复/大额未知转账）。
    若传入 ?recent_days=2，同时附带近 N 天全部已入账流水供外部助理做晚间全局跨账单复核。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    db.auto_expire_stale_review_flags(hours=72)

    recent_days = min(31, _as_int(request.query_params.get("recent_days", "0"), "recent_days"))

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
            ser = _serialize_expense(r)
            if r["duplicate_of_id"]:
                orig = conn.execute(
                    EXPENSE_SELECT + """
                    WHERE e.id = ?
                    """,
                    (r["duplicate_of_id"],),
                ).fetchone()
                if orig:
                    ser["duplicate_target"] = _serialize_expense(orig)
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
            recent_context = [_serialize_expense(x) for x in recent_rows]

    payload: dict[str, Any] = {"count": len(items), "items": items}
    if recent_days > 0:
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
    _require_actor(request)
    db: Database = request.app.state.db
    eid = int(request.path_params["expense_id"])
    body = await _json_body(request)
    action = str(body.get("action") or "confirm").strip()

    with db.session() as conn:
        exp = get_expense(conn, eid)
        if exp["status"] == "deleted":
            # 两个人先后处理同一条时，后来的“确认”不能把已忽略的账单重新计入
            raise HTTPException(status_code=409, detail="这笔已经被处理过了，请刷新查看")

        saved_rule_id = None
        if action in {"confirm", "update"}:
            updates = _collect_field_updates(conn, exp, body)
            updates.update(status="active", needs_review=0, review_kind="", review_reason="", reviewed=1)
            _write_expense(conn, eid, updates)
            saved_rule_id = _maybe_learn_rule(conn, eid, body)
        elif action == "merge_into_existing":
            target_id = body.get("target_expense_id") or exp["duplicate_of_id"]
            if not target_id:
                raise HTTPException(status_code=400, detail="缺少合并目标 target_expense_id")
            merge_expense(conn, eid, _as_int(target_id, "target_expense_id"))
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
            "expense": _serialize_expense(row),
        }
    )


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
    # 31 日对应到上月可能不存在（如 2 月），按字符串比较即自然截止到月末
    return prev_period + now.strftime("-%m-%d" if len(period) == 4 else "-%d")


async def api_stats_monthly(request: Request) -> JSONResponse:
    """
    支持 ?month=YYYY-MM（月度统计，默认当月）或 ?month=YYYY（年度汇总统计）。
    """
    _require_actor(request)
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
                {"label": nr["label"], "count": nr["cnt"], "amount_yuan": _yuan(nr["sum_cents"])} for nr in note_rows
            ]
            rest_count = cr["cnt"] - sum(nr["cnt"] for nr in note_rows)
            if rest_count > 0:
                rest_cents = cr["sum_cents"] - sum(nr["sum_cents"] for nr in note_rows)
                top_items.append({"label": "其余明细", "count": rest_count, "amount_yuan": _yuan(rest_cents)})
            by_category.append(
                {
                    "category_id": cr["id"],
                    "category_name": cr["name"],
                    "icon": cr["icon"],
                    "count": cr["cnt"],
                    "amount_yuan": _yuan(cr["sum_cents"]),
                    "share_pct": round(cr["sum_cents"] / total_cents * 100, 1) if total_cents else 0.0,
                    "top_items": top_items,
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
            "total_yuan": _yuan(total_cents),
            "total_count": total_count,
            "prev_period": prev_period,
            "prev_total_yuan": _yuan(prev_cents),
            # 本期未结束时，环比只和上期同期（截至 compare_until 当天）比较
            "is_partial": span_end is not None,
            "compare_until": span_end,
            "compare_total_yuan": _yuan(compare_cents),
            "pending_count": pending["cnt"],
            "pending_yuan": _yuan(pending["cents"]),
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


def _ensure_category_name_free(conn: Any, name: str, own_id: int | None = None) -> None:
    row = conn.execute("SELECT id, is_active FROM categories WHERE name = ?", (name,)).fetchone()
    if row and row["id"] != own_id:
        hint = "" if row["is_active"] else "（目前已停用，可直接重新启用）"
        raise HTTPException(status_code=409, detail=f"分类「{name}」已存在{hint}")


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
    sort_order = _as_int(body.get("sort_order", 100), "sort_order")

    with db.session() as conn:
        _ensure_category_name_free(conn, name)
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
    if "name" in body and not str(body["name"] or "").strip():
        raise HTTPException(status_code=400, detail="分类名称不能为空")
    if "sort_order" in body:
        fields.append("sort_order = ?")
        params.append(_as_int(body["sort_order"], "sort_order"))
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
        if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (cid,)).fetchone():
            raise HTTPException(status_code=404, detail="分类不存在")
        if "name" in body:
            _ensure_category_name_free(conn, str(body["name"]).strip(), cid)
        if "is_active" in body and not body["is_active"]:
            others = conn.execute(
                "SELECT COUNT(*) FROM categories WHERE is_active = 1 AND id != ?", (cid,)
            ).fetchone()[0]
            if not others:
                raise HTTPException(status_code=400, detail="至少要保留一个启用的分类")
        conn.execute(f"UPDATE categories SET {', '.join(fields)} WHERE id = ?", params)
    return JSONResponse({"ok": True, "id": cid})


async def api_categories_reclassify(request: Request) -> JSONResponse:
    """
    分类调整后重整历史账单，分两步，AI 只提建议、由人确认后才落库：
    1. 预览：{} 或 {"source_category_id": 5}，返回 changes 建议列表，不修改任何数据；
    2. 应用：{"apply": [{"id": 1, "from_category_id": 5, "to_category_id": 11}, ...]}。
       仅当该账单当前分类仍等于 from_category_id 时才修改；把 from/to 对调再提交一次即可撤销。
    """
    _require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    body = await _json_body(request)

    if "apply" in body:
        changes = body["apply"]
        if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
            raise HTTPException(status_code=400, detail="apply 必须是数组")
        changed = 0
        with db.session() as conn:
            for c in changes:
                to_id = _resolve_category_id(conn, c.get("to_category_id"))
                changed += conn.execute(
                    "UPDATE expenses SET category_id = ?, updated_at = ? WHERE id = ? AND category_id = ?",
                    (
                        to_id,
                        now_cst_str(),
                        _as_int(c.get("id"), "id"),
                        _as_int(c.get("from_category_id"), "from_category_id"),
                    ),
                ).rowcount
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
            q_params.append(_as_int(body["source_category_id"], "source_category_id"))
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
                    "amount_yuan": _yuan(r["amount_cents"]),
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
    with db.session() as conn:
        rid = save_merchant_rule(
            conn,
            pattern,
            _resolve_category_id(conn, body.get("category_id"), body.get("category_name")),
            str(body.get("default_note") or "").strip(),
            match_type=str(body.get("match_type") or "contains"),
            min_cents=yuan_to_cents(body["min_amount_yuan"]) if body.get("min_amount_yuan") else None,
            max_cents=yuan_to_cents(body["max_amount_yuan"]) if body.get("max_amount_yuan") else None,
        )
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
    month = _period_param(request.query_params.get("month", ""))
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
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_file = Path(tmp_dir) / "backup.db"
        src = db.connect()
        dst = Database(tmp_file).connect()
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        content = tmp_file.read_bytes()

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
    if not target.is_relative_to(settings.uploads_dir.resolve()) or not target.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(target)


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


async def ledger_error_handler(request: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)


def create_app(settings: Settings | None = None) -> Starlette:
    cfg = settings or get_settings()
    db = Database(cfg.db_path)
    db.init_and_seed(cfg.family_members, cfg.couple_aliases)
    processor = InboxProcessor(db, cfg)
    for warning in cfg.config_warnings():
        logger.warning("配置提醒：%s", warning)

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
        Route("/api/v1/inbox/{job_id:int}/discard", api_inbox_discard, methods=["POST"]),
        Route("/api/v1/inbox/{job_id:int}/complete", api_inbox_complete, methods=["POST"]),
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
        exception_handlers={HTTPException: http_exception_handler, LedgerError: ledger_error_handler},
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.processor = processor
    app.state.pair_throttle = PairThrottle()
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    s = get_settings()
    uvicorn.run("app.main:app", host=s.host, port=s.port, reload=False)
