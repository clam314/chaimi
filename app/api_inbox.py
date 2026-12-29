"""收件箱接口：提交截图和文字、外部助理接管识别、查看识别记录、重新识别。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.activity import log
from app.ai import (
    AIUnavailableError,
    ParsedBillItem,
    audio_type,
    build_extraction_prompt,
    build_voice_extraction_prompt,
    default_category_name,
    image_type,
    normalize_parsed_items,
    parse_voice_with_ai,
)
from app.api_common import (
    as_int,
    assistant_names,
    json_body,
    recognizer,
    require_actor,
    resolve_category_id,
    resolve_user_id,
    serialize_expense,
    yuan,
)
from app.config import Settings
from app.db import CST, Database, now_cst_str
from app.ledger import (
    EXPENSE_SELECT,
    amount_from_body,
    amounts_from_body,
    assign_refund,
    correct_expense,
    find_same_day_same_amount,
    follow_merge,
    get_expense,
    is_family_transfer,
    make_bill_key,
    match_merchant_rule,
    normalize_occurred_at,
    paid_cents,
    payment_of,
    refund_candidates,
    settle_refund,
    split_bill,
)
from app.pipeline import (
    EMPTY_SUMMARY,
    OUTCOMES,
    InboxProcessor,
    add_summary,
    classify,
    family_aliases,
    ingest_parsed_items,
    insert_payment,
    preview_classify,
    row_item,
    save_progress,
    save_tally,
)

MAX_UPLOAD_FILES = 60
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
EXTENSIONS = {
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/amr": ".amr",
}
PAGE_SIZE = 30


# === 提交 ===


def _processed_file_hashes(db: Database, user_id: int, input_type: str = "images") -> set[str]:
    """
    同一成员已处理过（或正在排队）的截图或语音哈希，用于拦截重复上传。
    识别失败、已放弃、或识别出 0 笔的素材不算，允许重新上传再试。
    """
    hashes: set[str] = set()
    with db.session() as conn:
        rows = conn.execute(
            "SELECT status, parsed_count, files_json FROM inbox_jobs WHERE user_id = ? AND input_type = ?",
            (user_id, input_type),
        ).fetchall()
    for row in rows:
        queued = row["status"] in ("pending", "processing", "waiting_retry")
        for f in json.loads(row["files_json"] or "[]"):
            if "item_count" in f:
                handled = f["item_count"] > 0
            else:  # 外部助理接管完成的、或旧版本留下的任务没有逐文件计数
                handled = row["status"] == "done" and row["parsed_count"] > 0
            if f.get("sha256") and (queued or handled):
                hashes.add(f["sha256"])
    return hashes


def _save_upload_bytes(settings: Settings, data: bytes, orig_name: str, mime: str, sha: str | None = None) -> dict[str, str]:
    month_folder = datetime.now(CST).strftime("%Y-%m")
    target_dir = settings.uploads_dir / month_folder
    target_dir.mkdir(parents=True, exist_ok=True)
    ext = EXTENSIONS.get(mime, ".m4a" if mime.startswith("audio/") else ".jpg")
    fname = f"{datetime.now(CST).strftime('%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
    rel_path = f"{month_folder}/{fname}"
    (settings.uploads_dir / rel_path).write_bytes(data)
    return {
        "rel_path": rel_path,
        "orig_name": orig_name[:100],
        "sha256": sha or hashlib.sha256(data).hexdigest(),
        "mime_type": mime,
    }


async def _read_voice_upload(request: Request) -> tuple[Any, bytes, str, str]:
    if "multipart/form-data" not in request.headers.get("Content-Type", ""):
        raise HTTPException(status_code=400, detail="请以 multipart/form-data 上传语音文件")
    form = await request.form()
    up = form.get("audio")
    if not isinstance(up, UploadFile):
        raise HTTPException(status_code=400, detail="缺少语音文件 audio")
    if (up.size or 0) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="语音文件不能超过 15MB")
    data = await up.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="语音文件不能超过 15MB")
    if not data:
        raise HTTPException(status_code=400, detail="语音文件为空")
    mime = audio_type(data[:16], up.content_type or "")
    if not mime:
        raise HTTPException(status_code=400, detail=f"「{(up.filename or '')[:100]}」不是支持的语音音频格式")
    return form, data, mime, up.filename or "voice.m4a"


async def api_inbox_submit(request: Request) -> JSONResponse:
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    processor: InboxProcessor = request.app.state.processor
    with db.session() as conn:
        recognized_by, assistants = recognizer(conn, settings), assistant_names(conn)
    if recognized_by == "none":
        # 没有任何一方能识别，收下只会永远排队，必须当场说清楚
        raise HTTPException(status_code=409, detail="还没接入 AI 模型或 AI 助理，不能识别截图、语音和文字，请直接手动记账")

    ctype = request.headers.get("Content-Type", "")
    saved_files: list[dict[str, str]] = []
    skipped_dup_files: list[str] = []
    raw_text = ""
    wait_sync = False
    request_id: str | None = None
    target_user_id = actor.user_id
    is_voice = False

    if "multipart/form-data" in ctype:
        form = await request.form()
        raw_text = str(form.get("text") or "").strip()
        wait_sync = str(form.get("sync") or "") in {"1", "true", "yes"}
        request_id = str(form.get("request_id") or "").strip()[:100] or None
        user_name = str(form.get("user_name") or "").strip()
        upload_items = [up for up in form.getlist("files") if isinstance(up, UploadFile)]
        audio_items = [up for up in form.getlist("audio") if isinstance(up, UploadFile)]
        if upload_items and audio_items:
            raise HTTPException(status_code=400, detail="不能同时上传截图和语音，请分开提交")
        expected_type = "voice" if audio_items else ("images" if upload_items else "text")

        with db.session() as conn:
            if user_name:
                target_user_id = resolve_user_id(conn, actor.user_id, user_name=user_name)

        pending_uploads: list[tuple[bytes, str, str, str]] = []  # (data, orig_name, mime, sha)
        if audio_items:
            is_voice = True
            if len(audio_items) > 1:
                raise HTTPException(status_code=400, detail="一次只能提交一条语音")
            up = audio_items[0]
            if (up.size or 0) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="语音文件不能超过 15MB")
            data = await up.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="语音文件不能超过 15MB")
            if not data:
                raise HTTPException(status_code=400, detail="语音文件为空")
            mime = audio_type(data[:16], up.content_type or "")
            if not mime:
                raise HTTPException(status_code=400, detail=f"「{(up.filename or '')[:100]}」不是支持的语音音频格式")
            pending_uploads.append((data, up.filename or "voice.m4a", mime, hashlib.sha256(data).hexdigest()))
        else:
            if len(upload_items) > MAX_UPLOAD_FILES:
                raise HTTPException(status_code=400, detail=f"一次最多上传 {MAX_UPLOAD_FILES} 张，请分批上传")
            # 存第一张之前就全部看一遍，不然前面几张存进了磁盘，却没有哪条记录认得它们
            if any((up.size or 0) > MAX_UPLOAD_BYTES for up in upload_items):
                raise HTTPException(status_code=413, detail="单张图片不能超过 15MB")
            for up in upload_items:
                data = await up.read(MAX_UPLOAD_BYTES + 1)
                if len(data) > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="单张图片不能超过 15MB")
                if not data:
                    continue
                mime = image_type(data[:16], up.content_type or "")
                if not mime:
                    raise HTTPException(status_code=400, detail=f"「{(up.filename or '')[:100]}」不是图片，这里只收账单截图")
                pending_uploads.append((data, up.filename or "image.jpg", mime, hashlib.sha256(data).hexdigest()))

        existing_hashes = (
            _processed_file_hashes(db, target_user_id, "voice" if is_voice else "images")
            if pending_uploads
            else set()
        )
        if request_id:
            with db.session() as conn:
                prior = conn.execute(
                    "SELECT id, user_id, input_type, status, raw_text_input, files_json FROM inbox_jobs WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
            if prior:
                prior_shas = [f.get("sha256") for f in json.loads(prior["files_json"] or "[]") if f.get("sha256")]
                upload_shas = [u[3] for u in pending_uploads]
                same_files = (
                    prior_shas == upload_shas
                    or (
                        bool(prior_shas)
                        and set(prior_shas) <= set(upload_shas)
                        and all(s in existing_hashes for s in upload_shas if s not in prior_shas)
                    )
                )
                if (
                    prior["user_id"] != target_user_id
                    or prior["input_type"] != expected_type
                    # 语音识别完，raw_text_input 就换成了听写内容，不能再拿来比；是同一段录音就是同一次提交
                    or (not is_voice and prior["raw_text_input"] != raw_text)
                    or not same_files
                ):
                    raise HTTPException(status_code=409, detail=f"没有收下：编号 {request_id} 已经用过，换个编号重发")
                return JSONResponse({"job_id": prior["id"], "status": prior["status"], "message": "这条已经收到过了"})

        seen_shas = set(existing_hashes)
        for data, orig_name, mime, sha in pending_uploads:
            if sha in seen_shas:
                skipped_dup_files.append(orig_name)
                continue
            seen_shas.add(sha)
            saved_files.append(_save_upload_bytes(settings, data, orig_name, mime, sha))
    else:
        body = await json_body(request)
        raw_text = str(body.get("text") or "").strip()
        wait_sync = bool(body.get("sync", False))
        request_id = str(body.get("request_id") or "").strip()[:100] or None
        with db.session() as conn:
            target_user_id = resolve_user_id(
                conn, actor.user_id, body.get("user_id"), body.get("user_name")
            )
            if request_id:
                prior = conn.execute(
                    "SELECT id, user_id, input_type, status, raw_text_input FROM inbox_jobs WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if prior and (
                    prior["user_id"] != target_user_id
                    or prior["input_type"] != "text"
                    or prior["raw_text_input"] != raw_text
                ):
                    raise HTTPException(status_code=409, detail=f"没有收下：编号 {request_id} 已经用过，换个编号重发")
                if prior:
                    return JSONResponse(
                        {"job_id": prior["id"], "status": prior["status"], "message": "这句话已经收到过了"}
                    )

    if not saved_files and not raw_text:
        if skipped_dup_files:
            return JSONResponse(
                {
                    "job_id": None,
                    "status": "duplicate_file_skipped",
                    "message": "所选素材之前已上传过，已自动跳过重复文件" if is_voice else "所选图片之前已上传过，已自动跳过重复文件",
                    "skipped_files": skipped_dup_files,
                }
            )
        raise HTTPException(status_code=400, detail="请上传至少一张截图、一条语音或输入记账文字")

    now = now_cst_str()
    input_type = "voice" if is_voice else ("images" if saved_files else "text")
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

    by_model = recognized_by == "model"
    if by_model:
        processor.trigger_job(job_id)
    return JSONResponse(
        {
            "job_id": job_id,
            "status": "queued",
            "saved_files_count": len(saved_files),
            "skipped_files": skipped_dup_files,
            "message": (
                "已收进收件箱，后台自动识别中" if by_model else f"已收进收件箱，等「{assistants[0]}」识别后入账"
            ),
        },
        status_code=202,
    )


# === 查看 ===


def _serialize_job(row: sqlite3.Row) -> dict[str, Any]:
    files = json.loads(row["files_json"] or "[]")
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "user_name": row["user_name"],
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
    """没识别完的全部列出（排在前面），再加上最近提交的 25 条。"""
    require_actor(request, "assistant")
    db: Database = request.app.state.db
    with db.session() as conn:
        rows = conn.execute(
            """
            SELECT j.*, u.name AS user_name
            FROM inbox_jobs j
            JOIN users u ON u.id = j.user_id
            WHERE j.status NOT IN ('done', 'discarded') OR j.id IN (SELECT id FROM inbox_jobs ORDER BY id DESC LIMIT 25)
            ORDER BY j.status IN ('done', 'discarded'), j.id DESC
            """
        ).fetchall()
    return JSONResponse({"jobs": [_serialize_job(r) for r in rows]})


async def api_inbox_list(request: Request) -> JSONResponse:
    """识别记录：交过的每一批截图和文字，新的在前。往前翻页传 ?before=上一页最后一条的 id。"""
    require_actor(request, "assistant")
    before = as_int(request.query_params.get("before") or 0, "before")
    with request.app.state.db.session() as conn:
        rows = conn.execute(
            """
            SELECT j.*, u.name AS user_name FROM inbox_jobs j JOIN users u ON u.id = j.user_id
            WHERE ? = 0 OR j.id < ? ORDER BY j.id DESC LIMIT ?
            """,
            (before, before, PAGE_SIZE),
        ).fetchall()
    return JSONResponse({"jobs": [_serialize_job(r) for r in rows], "has_more": len(rows) == PAGE_SIZE})


def _find_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    job = conn.execute(
        "SELECT j.*, u.name AS user_name FROM inbox_jobs j JOIN users u ON u.id = j.user_id WHERE j.id = ?", (job_id,)
    ).fetchone()
    if not job:
        raise HTTPException(status_code=404, detail="收件箱任务不存在")
    return job


def _row_action(row: sqlite3.Row, item: ParsedBillItem, bill: sqlite3.Row | None) -> str:
    """
    这一行还能怎么处理，网页照这个显示按钮，没有就是空的。

    record：当时跳过的，或者记过又彻底清掉的，还是记上；correct：按重新识别的结果改；refund：指明退的是哪一笔；
    restore：恢复被删掉的那笔；split：一单里有几类商品，现在是合在一起记的，按商品拆开
    """
    outcome = row["outcome"]
    if outcome == "refund_unmatched":
        return "refund"
    if bill is None:
        return "" if outcome in ("refund_matched", "refund_seen") else "record"
    if outcome.startswith("refund"):
        return ""
    if bill["status"] == "deleted":
        return "record" if bill["purged_at"] else "restore"  # 回收站里已经清掉的恢复不了，只能重新记
    if bill["split_of_id"]:  # 拆开记了的，要改就去改那几笔
        return "record" if outcome == "overlap" else ""
    if outcome == "differs" and _what_and_when(item) != (paid_cents(bill), bill["occurred_at"][:10]):
        return "correct"
    if item.parts and bill["status"] == "active" and item.amount_cents == paid_cents(bill):
        return "split"
    return "record" if outcome == "overlap" else ""


def _what_and_when(item: ParsedBillItem) -> tuple[int, str]:
    return item.amount_cents, item.occurred_at[:10]


def _linked_bill(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    return follow_merge(conn, row["expense_id"]) if row["expense_id"] else None


def _serialize_row(conn: sqlite3.Connection, row: sqlite3.Row, user_id: int) -> dict[str, Any]:
    item, bill = row_item(row), _linked_bill(conn, row)
    out = {
        "id": row["id"],
        "file_index": row["file_index"],
        "tx_type": item.tx_type,
        "occurred_at": item.occurred_at,
        "has_clock": item.has_clock,
        "amount_yuan": yuan(item.amount_cents),
        "refunded_yuan": yuan(item.refunded_cents),
        "merchant": item.merchant,
        "note": item.note,
        "raw_excerpt": item.raw_excerpt,
        "outcome": row["outcome"],
        "outcome_text": OUTCOMES[row["outcome"]],
        "expense": serialize_expense(get_expense(conn, bill["id"])) if bill else None,
        # 这一单里有哪几类商品，以及拆开后记成了哪几笔。只有一类的、没拆的是空的
        "goods": [{**p, "amount_yuan": yuan(p["amount_cents"])} for p in item.parts],
        "split_into": [],
        "action": _row_action(row, item, bill),
    }
    if bill and bill["split_of_id"] and not row["outcome"].startswith("refund"):
        order = [b["id"] for b in payment_of(conn, bill) if not b["purged_at"]]
        out["split_into"] = [serialize_expense(get_expense(conn, i)) for i in order]
    if out["action"] == "refund":
        out["candidates"] = [serialize_expense(r) for r in refund_candidates(conn, user_id, item)]
    return out


async def api_inbox_detail(request: Request) -> JSONResponse:
    """一次提交识别出的每一行，以及最后怎么处理的。action 是这一行还能做的事，见 _row_action。"""
    require_actor(request, "assistant")
    with request.app.state.db.session() as conn:
        job = _find_job(conn, int(request.path_params["job_id"]))
        rows = conn.execute(
            """
            SELECT * FROM inbox_rows WHERE inbox_job_id = ?
            ORDER BY file_index IS NULL, file_index,
                     substr(json_extract(item_json, '$.occurred_at'), 1, 10) DESC,
                     json_extract(item_json, '$.has_clock') DESC,
                     json_extract(item_json, '$.occurred_at') DESC, id
            """,
            (job["id"],),
        ).fetchall()
        out = {**_serialize_job(job), "rows": [_serialize_row(conn, r, job["user_id"]) for r in rows]}
    return JSONResponse({"job": out})


# === 识别 ===


async def api_inbox_pending(request: Request) -> JSONResponse:
    """
    供外部助理拉取待识别的素材：没配模型时由它负责全部识别，配了模型时只在模型断联时接管。

    每条任务附带与服务端模型完全相同的识别要求 (instructions)，因此换哪个助理、用什么模型，口径都一致。
    """
    require_actor(request, "assistant")
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    with db.session() as conn:
        recognized_by = recognizer(conn, settings)
        categories = [
            dict(r)
            for r in conn.execute(
                "SELECT name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
            ).fetchall()
        ]
        aliases = family_aliases(conn, settings)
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
        job = _serialize_job(r)
        if job["input_type"] == "voice":
            if any(f.get("again") for f in json.loads(r["files_json"] or "[]")):
                job["raw_text_input"] = ""  # 重新识别时，这里是上次的听写，给了会把上次听错的带进来
            job["instructions"] = build_voice_extraction_prompt(
                reference_time=job["created_at"],
                categories=categories,
                family_aliases=aliases,
                extra_user_text=job["raw_text_input"],
                large_transfer_yuan=settings.large_transfer_yuan,
            )
        else:
            job["instructions"] = build_extraction_prompt(
                reference_time=job["created_at"],
                categories=categories,
                family_aliases=aliases,
                extra_user_text=job["raw_text_input"],
                has_image=bool(job["files"]),
                large_transfer_yuan=settings.large_transfer_yuan,
            )
        jobs.append(job)
    return JSONResponse({"recognizer": recognized_by, "pending_jobs": jobs})


async def api_inbox_retry(request: Request) -> JSONResponse:
    require_actor(request)
    if not request.app.state.settings.ai_models:
        raise HTTPException(status_code=409, detail="没有配置 AI 模型，无法由服务端重试")
    processor: InboxProcessor = request.app.state.processor
    job_id = int(request.path_params["job_id"])
    res = await processor.process_job(job_id)
    if res["status"] == "not_found":
        raise HTTPException(status_code=404, detail="收件箱任务不存在")
    return JSONResponse({"job_id": job_id, **res})


async def api_inbox_discard(request: Request) -> JSONResponse:
    """放弃一条识别不了的素材（如误传的照片），不再重试。已入账的部分不受影响。"""
    actor = require_actor(request)
    db: Database = request.app.state.db
    job_id = int(request.path_params["job_id"])
    with db.session(actor) as conn:
        job = _find_job(conn, job_id)
        if job["status"] not in ("pending", "waiting_retry", "failed"):
            raise HTTPException(status_code=409, detail="任务正在识别或已经完成")
        files = json.loads(job["files_json"] or "[]")
        # 只是想重新识别一遍又不想等了：回到原来识别完的样子
        again = [f for f in files if f.pop("again", False)]
        for f in again:
            f["done"] = True
        status = "done" if again and all(f.get("done") for f in files) else "discarded"
        conn.execute(
            "UPDATE inbox_jobs SET status = ?, files_json = ?, error_msg = '', updated_at = ? WHERE id = ?",
            (status, json.dumps(files, ensure_ascii=False), now_cst_str(), job_id),
        )
        if status == "discarded":
            log(conn, "ledger", f"放弃识别「{job['user_name']}」{job['created_at'][5:16]} 提交的素材")
    return JSONResponse({"ok": True, "job_id": job_id, "status": status})


async def api_inbox_complete(request: Request) -> JSONResponse:
    """外部助理自行识图后，把结构化结果回填并完结该收件箱任务。"""
    actor = require_actor(request, "assistant")
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    job_id = int(request.path_params["job_id"])
    body = await json_body(request)
    raw_items = body.get("items")
    if not isinstance(raw_items, list):
        raise HTTPException(status_code=400, detail="缺少 items 数组")

    with db.session(actor) as conn:
        job = _find_job(conn, job_id)
        if job["status"] in ("done", "discarded"):
            return JSONResponse({"job_id": job_id, "status": "already_done"})
        if job["status"] == "processing":
            raise HTTPException(status_code=409, detail="该任务正在识别中，请稍后再试")
        names = [
            r["name"]
            for r in conn.execute("SELECT name FROM categories WHERE is_active = 1 ORDER BY sort_order").fetchall()
        ]
        files = json.loads(job["files_json"] or "[]")
        waiting = [i for i, f in enumerate(files) if not f.get("done")]

        # 按 file_index 分组，每张图各自去重并关联到正确的原图；未标注且有多张图时归为一组
        groups: dict[int | None, list[dict[str, Any]]] = {}
        for i, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail=f"items[{i}] 必须是对象")
            # 外部助理提交的金额不合法要明确报错，而不是悄悄丢掉
            raw = {**raw, "amount_yuan": amount_from_body(raw) / 100}
            idx = raw.get("file_index")
            if idx is None:
                idx = waiting[0] if len(waiting) == 1 else None
            elif not isinstance(idx, int) or not 0 <= idx < len(files):
                raise HTTPException(status_code=400, detail=f"items[{i}].file_index 超出范围")
            if idx is not None and files[idx].get("done"):
                continue  # 这张图之前已由服务端识别入账
            groups.setdefault(idx, []).append(raw)

        transcript = str(body.get("transcript") or "").strip()[:500]
        run = dict(EMPTY_SUMMARY)
        inserted_ids: list[int] = []
        for idx, group in sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
            if job["input_type"] == "voice" and transcript:
                group = [{**g, "raw_excerpt": g.get("raw_excerpt") or transcript[:240]} for g in group]
            items = normalize_parsed_items(group, job["created_at"], set(names), default_category_name(names))
            part = ingest_parsed_items(conn, settings, job, idx, items)
            inserted_ids += part["inserted_ids"]
            run = add_summary(run, part)
        for i in waiting:
            files[i]["done"] = True
            files[i].pop("again", None)
            if None not in groups:  # 有的行没说出自哪张图，就说不准每张图有几行
                kept_cnt = conn.execute(
                    "SELECT COUNT(*) FROM inbox_rows WHERE inbox_job_id = ? AND file_index = ?", (job_id, i)
                ).fetchone()[0]
                files[i]["item_count"] = max(len(groups.get(i, [])), kept_cnt)
        if job["input_type"] == "voice" and transcript:
            conn.execute("UPDATE inbox_jobs SET raw_text_input = ? WHERE id = ?", (transcript, job_id))
        save_progress(conn, job_id, files, "assistant", batch=conn.batch())
        conn.execute("UPDATE inbox_jobs SET status = 'done', error_msg = '' WHERE id = ?", (job_id,))
    return JSONResponse(
        {"job_id": job_id, "status": "done", "provider": "assistant", "inserted_ids": inserted_ids, **run}
    )


async def api_inbox_recheck(request: Request) -> JSONResponse:
    """
    把一张截图重新识别一遍：{"file_index": 0}。结果会和上次逐行对照，漏掉的补上，记过的不会重复记，见 pipeline。

    配了 AI 模型的当场识别；只接了助理的放回队列，等它来取。
    """
    require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    job_id = int(request.path_params["job_id"])
    body = await json_body(request)
    index = as_int(body.get("file_index", 0), "file_index")
    with db.session() as conn:
        recognized_by = recognizer(conn, settings)
        if recognized_by == "none":
            raise HTTPException(status_code=409, detail="还没接入 AI 模型或 AI 助理，不能识别截图")
        job = _find_job(conn, job_id)
        if job["status"] in ("pending", "processing", "waiting_retry"):
            raise HTTPException(status_code=409, detail="这批还没识别完，等它识别完再试")
        files = json.loads(job["files_json"] or "[]")
        if not 0 <= index < len(files):
            raise HTTPException(status_code=400, detail="没有这份文件" if job["input_type"] == "voice" else "没有这张图")
        if not (settings.uploads_dir / files[index]["rel_path"]).is_file():
            what = "原录音" if job["input_type"] == "voice" else "原图"
            raise HTTPException(status_code=409, detail=f"{what}已经不在了，没法重新识别")
        files[index].update(done=False, again=True)
        if job["provider_used"] == "voice_confirmed":
            files[index]["confirmed"] = True  # 识别完 provider_used 会变成模型名，得另外记住，见 pipeline
        conn.execute(
            "UPDATE inbox_jobs SET status = 'pending', files_json = ?, retry_count = 0, error_msg = '', updated_at = ? WHERE id = ?",
            (json.dumps(files, ensure_ascii=False), now_cst_str(), job_id),
        )
        assistants = assistant_names(conn)
    if recognized_by == "model":
        processor: InboxProcessor = request.app.state.processor
        return JSONResponse({"job_id": job_id, **await processor.process_job(job_id)})
    return JSONResponse({"job_id": job_id, "status": "queued", "message": f"已经放回队列，等{assistants[0]}来识别"})


async def api_inbox_row_resolve(request: Request) -> JSONResponse:
    """
    处理识别记录里的一行，能做哪一种以这一行的 action 为准：
      - "record": 当时跳过了，其实该记，按识别出的样子记一笔；记过又从回收站里清掉的，也这样重新记
      - "correct": 把账单改成重新识别出的金额和日期
      - "refund": 指明这笔退款退的是哪一笔（expense_id），从那笔里扣掉；整笔退掉的直接移除
      - "split": 一单里有几类商品，现在合在一起记的，按商品类别拆成几笔
    返回的 batch 可以用 POST /activity/{batch}/undo 撤销。
    """
    actor = require_actor(request)
    body = await json_body(request)
    action = str(body.get("action") or "")
    with request.app.state.db.session(actor) as conn:
        row = conn.execute("SELECT * FROM inbox_rows WHERE id = ?", (int(request.path_params["row_id"]),)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="这一行已经不在了，请刷新看看")
        item, bill = row_item(row), _linked_bill(conn, row)
        if action not in ("record", "correct", "refund", "split") or action != _row_action(row, item, bill):
            raise HTTPException(status_code=409, detail="这一行已经处理过了，请刷新看看")
        job = _find_job(conn, row["inbox_job_id"])
        if action == "record":
            if item.voided:
                item = replace(item, refunded_cents=0)
            category_id, note, _ = classify(conn, item)
            files = json.loads(job["files_json"] or "[]")
            image = (
                files[row["file_index"]]["rel_path"]
                if (job["input_type"] == "images" and row["file_index"] is not None)
                else ""
            )
            bill_id, outcome = insert_payment(conn, job, image, item, category_id, note)[0], "recorded"
            what = "把识别时跳过的一行记上了" if bill is None or not bill["purged_at"] else "把清掉的一行重新记上了"
        elif action == "correct":
            correct_expense(conn, bill["id"], item)
            conn.execute(
                "UPDATE expenses SET bill_key = ? WHERE id = ? AND bill_key != ''", (row["bill_key"], row["expense_id"])
            )
            bill_id, outcome, what = row["expense_id"], "recorded", "按重新识别的结果改了一笔"
        elif action == "split":
            if not split_bill(conn, bill["id"], item.parts):
                raise HTTPException(status_code=409, detail="这一单拆不开了，请在流水里手动改")
            bill_id, outcome, what = row["expense_id"], row["outcome"], f"把一单按商品拆成了 {len(item.parts)} 类"
        else:
            bill_id = as_int(body.get("expense_id"), "expense_id")
            assign_refund(conn, bill_id, item)
            outcome, what = "refund_matched", f"指明了 {item.occurred_at[5:10]} 的一笔退款退的是哪笔账"
        conn.execute("UPDATE inbox_rows SET outcome = ?, expense_id = ? WHERE id = ?", (outcome, bill_id, row["id"]))
        change = {"outcome": (row["outcome"], outcome), "expense_id": (row["expense_id"], bill_id)}
        log(conn, "ledger", what, also=[("inbox_rows", row["id"], change)])
        save_tally(conn, job["id"])
        expense = serialize_expense(get_expense(conn, follow_merge(conn, bill_id)["id"]))
        batch = conn.batch()
    return JSONResponse({"ok": True, "expense": expense, "batch": batch})


# 语音里听到的、不算支出的几种，记进识别记录时写成什么。退款要去找当初那笔账，另外处理
_NOT_SPENT = {"income": "income", "repayment": "repayment", "transfer": "family"}


async def api_inbox_voice_preview(request: Request) -> JSONResponse:
    """
    语音记账「先确认再入账」第一步：当场识别出原话与账单明细返回前端核对，不写库、不存文件。

    退款、收入、家里互转这些不算支出的放在 skipped 里，弹窗要照样列出来，不能听到了却不吭声。
    """
    require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    if not settings.ai_models:
        raise HTTPException(status_code=409, detail="还没有配置服务端 AI 识别模型，无法当场预览，请改用直接入账或先配置模型")
    form, data, mime, _ = await _read_voice_upload(request)
    extra_text = str(form.get("text") or "").strip()
    now = now_cst_str()
    with db.session() as conn:
        categories = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
            ).fetchall()
        ]
        aliases = family_aliases(conn, settings)
    try:
        transcript, parsed, provider = await parse_voice_with_ai(
            settings=settings,
            reference_time=now,
            categories=categories,
            family_aliases=aliases,
            audio_data=data,
            mime_type=mime,
            extra_user_text=extra_text,
        )
    except AIUnavailableError as exc:
        raise HTTPException(status_code=502, detail=f"语音识别暂时没连上：{exc}")

    preview_items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    with db.session() as conn:
        for item in parsed:
            cid, cname, note = preview_classify(conn, item)
            heard = {
                "amount_yuan": yuan(item.net_cents),
                "category_id": cid,
                "category_name": cname,
                "note": note,
                "merchant": item.merchant,
                "occurred_at": item.occurred_at,
                "has_clock": item.has_clock,
            }
            if item.tx_type in ("income", "repayment", "refund") or (
                item.tx_type == "transfer" and is_family_transfer(item.merchant, aliases)
            ):
                reason = "退款，确认后去找当初那笔扣掉" if item.tx_type == "refund" else OUTCOMES[_NOT_SPENT[item.tx_type]]
                skipped.append(
                    {**heard, "amount_yuan": yuan(item.amount_cents), "tx_type": item.tx_type, "reason": reason}
                )
            else:
                preview_items.append(heard)
    return JSONResponse(
        {
            "transcript": transcript,
            "provider": provider,
            "items": preview_items,
            "skipped": skipped,
        }
    )


def _form_rows(form: Any, name: str) -> list[dict[str, Any]]:
    try:
        rows = json.loads(str(form.get(name) or "[]"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} 不是合法的 JSON")
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise HTTPException(status_code=400, detail=f"{name} 必须是对象数组")
    if len(rows) > 50:
        raise HTTPException(status_code=400, detail="单条语音最多入账 50 笔")
    return rows


def _skipped_item(entry: dict[str, Any], now: str, transcript: str) -> ParsedBillItem:
    if entry.get("tx_type") not in ("refund", *_NOT_SPENT):
        raise HTTPException(status_code=400, detail="skipped 里只能放退款、收入、还款和家里互转")
    return ParsedBillItem(
        occurred_at=normalize_occurred_at(entry.get("occurred_at") or now, now[11:]),
        amount_cents=amount_from_body(entry),
        tx_type=entry["tx_type"],
        merchant=str(entry.get("merchant") or "").strip()[:100],
        note=str(entry.get("note") or "").strip()[:150],
        raw_excerpt=transcript[:240],
        category_name=str(entry.get("category_name") or "").strip()[:50],
        confidence="high",
        has_clock=bool(entry.get("has_clock")),
    )


async def api_inbox_voice_confirm(request: Request) -> JSONResponse:
    """
    语音记账「先确认再入账」第二步：按成员核对后的账单写入账本，同时将原始录音存入 uploads 并关联到识别记录。

    skipped 是预览里不算支出、本人也没改主意的那几行：退款和直接入账时一样去找当初那笔扣掉，其余只留在识别记录里。
    """
    actor = require_actor(request)
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    form, data, mime, orig_name = await _read_voice_upload(request)
    transcript = str(form.get("transcript") or "").strip()[:500]
    request_id = str(form.get("request_id") or "").strip()[:100] or None
    raw_items, raw_skipped = _form_rows(form, "items"), _form_rows(form, "skipped")
    if not raw_items and not any(x.get("tx_type") == "refund" for x in raw_skipped):
        raise HTTPException(status_code=400, detail="请至少保留一笔有效支出再入账")

    now = now_cst_str()
    sha = hashlib.sha256(data).hexdigest()
    # 确认的是哪些内容。账单记下后可能又改过、被退款扣过，重发时只能拿当初提交的样子来比
    asked = hashlib.sha256(json.dumps([raw_items, raw_skipped], sort_keys=True).encode()).hexdigest()
    skipped = [_skipped_item(x, now, transcript) for x in raw_skipped]
    with db.session() as conn:
        prepared: list[dict[str, Any]] = []
        cat_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories").fetchall()}
        for entry in raw_items:
            amount_cents, refunded_cents = amounts_from_body(entry)
            cid = resolve_category_id(conn, entry.get("category_id"), entry.get("category_name"))
            has_clock = bool(entry.get("has_clock"))
            occ = normalize_occurred_at(entry.get("occurred_at") or now, now[11:])
            prepared.append(
                {
                    "amount_cents": amount_cents,
                    "refunded_cents": refunded_cents,
                    "category_id": cid,
                    "category_name": cat_names.get(cid, ""),
                    "occurred_at": occ,
                    "has_clock": has_clock,
                    "merchant": str(entry.get("merchant") or "").strip()[:100],
                    "note": str(entry.get("note") or "").strip()[:150],
                }
            )

        if request_id:
            prior = conn.execute(
                "SELECT id, user_id, input_type, raw_text_input, files_json, result_json FROM inbox_jobs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if prior:
                prior_files = json.loads(prior["files_json"] or "[]")
                prior_sha = prior_files[0].get("sha256") if prior_files else ""
                exps = [
                    serialize_expense(r)
                    for r in conn.execute(
                        EXPENSE_SELECT + " WHERE e.inbox_job_id = ? AND e.status != 'deleted' ORDER BY e.id",
                        (prior["id"],),
                    ).fetchall()
                ]
                if (
                    prior["user_id"] != actor.user_id
                    or prior["input_type"] != "voice"
                    or prior_sha != sha
                    or prior_files[0].get("asked") != asked
                ):
                    raise HTTPException(status_code=409, detail=f"没有记：编号 {request_id} 已经用过，请换个编号重试")
                result = json.loads(prior["result_json"] or "{}")
                return JSONResponse(
                    {
                        "job_id": prior["id"], "expenses": exps, "batch": result.get("batch"),
                        "refunds_matched": result.get("refunds_matched", 0),
                        "refunds_unmatched": result.get("refunds_unmatched", 0),
                    }
                )

    saved = _save_upload_bytes(settings, data, orig_name, mime, sha)
    saved.update(done=True, item_count=len(prepared) + len(skipped), asked=asked)
    created: list[dict[str, Any]] = []
    try:
        with db.session(actor) as conn:
            cur = conn.execute(
                """
                INSERT INTO inbox_jobs
                    (user_id, input_type, files_json, raw_text_input, status, provider_used, parsed_count, request_id, created_at, updated_at)
                VALUES (?, 'voice', ?, ?, 'done', 'voice_confirmed', ?, ?, ?, ?)
                """,
                (actor.user_id, json.dumps([saved], ensure_ascii=False), transcript, len(prepared), request_id, now, now),
            )
            job_id = cur.lastrowid
            last_row_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM inbox_rows").fetchone()[0]

            def keep(item: ParsedBillItem, outcome: str, expense_id: int | None) -> None:
                bkey = make_bill_key(actor.user_id, item.occurred_at, item.has_clock, item.amount_cents, item.merchant)
                conn.execute(
                    """
                    INSERT INTO inbox_rows (inbox_job_id, file_index, bill_key, item_json, outcome, expense_id, created_at)
                    VALUES (?, 0, ?, ?, ?, ?, ?)
                    """,
                    (job_id, bkey, json.dumps(item.__dict__, ensure_ascii=False), outcome, expense_id, now),
                )

            eids: list[int] = []
            for it in prepared:
                rule = match_merchant_rule(conn, it["merchant"], it["note"], it["amount_cents"] + it["refunded_cents"])
                if rule and rule["category_id"] == it["category_id"]:
                    conn.execute("UPDATE merchant_rules SET hit_count = hit_count + 1 WHERE id = ?", (rule["id"],))
                ecur = conn.execute(
                    """
                    INSERT INTO expenses
                        (user_id, amount_cents, refunded_cents, occurred_at, category_id, merchant, note, raw_excerpt,
                         source, inbox_job_id, status, needs_review, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ai_voice', ?, 'active', 0, ?, ?)
                    """,
                    (
                        actor.user_id,
                        it["amount_cents"],
                        it["refunded_cents"],
                        it["occurred_at"],
                        it["category_id"],
                        it["merchant"],
                        it["note"],
                        transcript[:240],
                        job_id,
                        now,
                        now,
                    ),
                )
                eid = ecur.lastrowid
                eids.append(eid)
                row_obj = ParsedBillItem(
                    occurred_at=it["occurred_at"],
                    amount_cents=it["amount_cents"] + it["refunded_cents"],
                    tx_type="expense",
                    merchant=it["merchant"],
                    note=it["note"],
                    raw_excerpt=transcript[:240],
                    category_name=it["category_name"],
                    confidence="high",
                    has_clock=it["has_clock"],
                    refunded_cents=it["refunded_cents"],
                )
                keep(row_obj, "recorded", eid)
            # 和直接入账一样，支出都记好了再处理退款：退的可能就是同一段话里说的那笔
            seen_refunds: set[int] = set()
            refunds = {"refunds_matched": 0, "refunds_unmatched": 0}
            for item in skipped:
                outcome, bill_id = _NOT_SPENT.get(item.tx_type, ""), None
                if item.tx_type == "refund":
                    outcome, bill_id = settle_refund(conn, actor.user_id, item, last_row_id, seen_refunds)
                keep(item, outcome, bill_id)
                refunds["refunds_matched"] += outcome == "refund_matched"
                refunds["refunds_unmatched"] += outcome == "refund_unmatched"
            for eid, it in zip(eids, prepared):
                dups = find_same_day_same_amount(
                    conn, actor.user_id, it["amount_cents"] + it["refunded_cents"], it["occurred_at"], eids
                )
                ser = serialize_expense(get_expense(conn, eid))
                ser["possible_duplicates"] = [serialize_expense(d) for d in dups]
                created.append(ser)
            batch = conn.batch()
            save_tally(conn, job_id, batch=batch)
    except Exception:
        (settings.uploads_dir / saved["rel_path"]).unlink(missing_ok=True)
        raise
    return JSONResponse({"job_id": job_id, "expenses": created, "batch": batch, **refunds}, status_code=201)


ROUTES = [
    Route("/api/v1/inbox", api_inbox_list, methods=["GET"]),
    Route("/api/v1/inbox", api_inbox_submit, methods=["POST"]),
    Route("/api/v1/inbox/voice-preview", api_inbox_voice_preview, methods=["POST"]),
    Route("/api/v1/inbox/voice-confirm", api_inbox_voice_confirm, methods=["POST"]),
    Route("/api/v1/inbox/recent", api_inbox_recent, methods=["GET"]),
    Route("/api/v1/inbox/pending", api_inbox_pending, methods=["GET"]),
    Route("/api/v1/inbox/{job_id:int}", api_inbox_detail, methods=["GET"]),
    Route("/api/v1/inbox/{job_id:int}/retry", api_inbox_retry, methods=["POST"]),
    Route("/api/v1/inbox/{job_id:int}/recheck", api_inbox_recheck, methods=["POST"]),
    Route("/api/v1/inbox/{job_id:int}/discard", api_inbox_discard, methods=["POST"]),
    Route("/api/v1/inbox/{job_id:int}/complete", api_inbox_complete, methods=["POST"]),
    Route("/api/v1/inbox/rows/{row_id:int}/resolve", api_inbox_row_resolve, methods=["POST"]),
]
