"""管理后台的接口：AI 模型、备份与恢复、导入账单。成员、设备和密钥在 api_accounts.py，操作记录在 main.py。"""
from __future__ import annotations

import itertools
import json
import sqlite3
import time
import uuid
from datetime import datetime
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from app import ai_settings, importer, restore
from app.activity import log
from app.ai import check_model
from app.api_common import json_body, require_admin, yuan
from app.auth import Actor
from app.backup import DOWNLOADED, BackupError, BackupKeeper
from app.config import AIModel
from app.db import CST

# === AI 模型 ===


def _slot(request: Request) -> str:
    slot = request.path_params["slot"]
    if slot not in ai_settings.SLOTS:
        raise HTTPException(status_code=404, detail="只有 main（主模型）和 fallback（备用模型）")
    return slot


async def _model_from_form(request: Request) -> AIModel:
    form = await json_body(request)
    try:
        return ai_settings.model_from_form(request.app.state.settings, _slot(request), form)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _apply(request: Request, actor: Any, change: Callable[[], None], detail: str) -> JSONResponse:
    settings = request.app.state.settings
    try:
        change()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"配置没能保存：{exc.strerror or exc}")
    with request.app.state.db.session(actor) as conn:
        log(conn, "account", detail)
    request.app.state.processor.retry_waiting_now()
    return JSONResponse(ai_settings.describe(settings))


async def api_ai(request: Request) -> JSONResponse:
    require_admin(request)
    return JSONResponse(ai_settings.describe(request.app.state.settings))


async def api_ai_save(request: Request) -> JSONResponse:
    """换模型，保存后立即生效。没传 api_key 就沿用已保存的密钥；换了服务地址时必须重新填。"""
    actor, slot = require_admin(request), _slot(request)
    model = await _model_from_form(request)
    return _apply(
        request, actor, lambda: ai_settings.save_slot(request.app.state.settings, slot, model),
        f"{model.role}换成 {model.model}（{model.host}）",
    )


async def api_ai_remove(request: Request) -> JSONResponse:
    actor, slot = require_admin(request), _slot(request)
    return _apply(
        request, actor, lambda: ai_settings.save_slot(request.app.state.settings, slot, None),
        f"不再使用{ai_settings.SLOTS[slot]}",
    )


async def api_ai_use_env(request: Request) -> JSONResponse:
    actor = require_admin(request)
    return _apply(
        request, actor, lambda: ai_settings.use_env(request.app.state.settings), "AI 模型改回用 .env 里的配置"
    )


async def api_ai_test(request: Request) -> JSONResponse:
    """用一张假账单截图试一遍表单里填的模型，不保存。"""
    require_admin(request)
    model = await _model_from_form(request)
    started = time.monotonic()
    ok, message = await check_model(model, request.app.state.settings.ai_timeout_seconds)
    return JSONResponse({"ok": ok, "message": message, "seconds": round(time.monotonic() - started, 1)})


# === 备份与恢复 ===


async def _work(fn: Callable[..., Any], *args: Any) -> Any:
    """读写备份文件的活都放到线程里，不耽误别人记账；磁盘满了这类错误也要说人话。"""
    try:
        return await run_in_threadpool(fn, *args)
    except (OSError, sqlite3.Error) as exc:
        raise BackupError(f"服务器读写文件时出错：{exc}") from exc


async def api_backup_status(request: Request) -> JSONResponse:
    require_admin(request)
    return JSONResponse(await _work(request.app.state.backups.status))


async def api_backup_run(request: Request) -> JSONResponse:
    require_admin(request)
    keeper: BackupKeeper = request.app.state.backups
    await _work(keeper.run)
    return JSONResponse(await _work(keeper.status), status_code=201)


async def api_backup_download(request: Request) -> StreamingResponse:
    """下载当前账本和全部截图的压缩包；?images=0 只要账本。NAS 定时拉取用「备份下载」密钥。"""
    actor = require_admin(request, "backup")
    stream = request.app.state.backups.stream_zip(with_images=request.query_params.get("images") != "0")
    # 先取第一段：账本快照要是失败，这里就能报错，而不是让人下到一个打不开的压缩包
    first = await _work(next, stream)
    if actor.kind == "user":
        with request.app.state.db.session(actor) as conn:
            log(conn, "account", DOWNLOADED)
    fname = f"chaimi-{datetime.now(CST).strftime('%Y%m%d-%H%M')}.zip"
    return StreamingResponse(
        itertools.chain([first], stream),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


async def api_backup_preview(request: Request) -> JSONResponse:
    require_admin(request)
    state = request.app.state
    return JSONResponse(await _work(restore.preview, state.db, state.settings, request.path_params["name"]))


async def api_backup_restore(request: Request) -> JSONResponse:
    actor = require_admin(request)
    state = request.app.state
    after = await _work(restore.restore, state.db, state.settings, request.path_params["name"], actor)
    state.processor.retry_waiting_now()  # 备份那会儿还没识别完的截图，接着识别
    return JSONResponse({"ok": True, **after})


async def api_backup_upload(request: Request) -> JSONResponse:
    """把下载过的备份传回来，请求体就是文件本身。只收进备份清单，确认恢复之前不动账本。"""
    actor = require_admin(request)
    state = request.app.state
    partial = state.settings.backup_dir / f"upload-{uuid.uuid4().hex}.partial"
    try:
        partial.parent.mkdir(parents=True, exist_ok=True)
        with partial.open("wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        name = await _work(restore.accept_upload, state.settings, partial)
    except OSError as exc:
        raise BackupError(f"没能保存上传的文件：{exc.strerror or exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
    with state.db.session(actor) as conn:
        log(conn, "account", "上传了一份备份")
    return JSONResponse({"name": name}, status_code=201)


# === 导入账单 ===

MAX_IMPORT_BYTES = 10 * 1024**2


async def _read_import(request: Request, actor: Actor) -> tuple[importer.Statement, dict[str, Any]]:
    """表单里 file 是 CSV 文件；choices 是 JSON，写着分类和成员各归到哪里，见 importer.preview。"""
    form = await request.form()
    upload = form.get("file")
    if not hasattr(upload, "read"):
        raise HTTPException(status_code=400, detail="请选择要导入的 CSV 文件")
    data = await upload.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="文件太大了，请按年份分开导出，再分几次导入")
    try:
        chosen = json.loads(form.get("choices") or "{}")
        choices = {k: dict(chosen.get(k) or {}) for k in ("categories", "members")}
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="choices 的格式不对")
    choices["members"].setdefault("", actor.user_id)  # 文件里没写是谁的，先当作自己的
    choices["twins"] = bool(chosen.get("twins"))
    return await run_in_threadpool(importer.parse, data, upload.filename or "CSV"), choices


async def api_import_preview(request: Request) -> JSONResponse:
    """看看会导入什么，不写进账本。每改一个选择就重新预览一次。"""
    actor, state = require_admin(request), request.app.state
    statement, choices = await _read_import(request, actor)

    def work() -> dict[str, Any]:
        with state.db.session() as conn:
            return importer.preview(conn, state.settings, statement, choices)

    return JSONResponse(await run_in_threadpool(work))


async def api_import(request: Request) -> JSONResponse:
    """确认导入。返回的 batch 可以用 POST /activity/{batch}/undo 整批撤销。"""
    actor, state = require_admin(request), request.app.state
    statement, choices = await _read_import(request, actor)

    def work() -> dict[str, Any]:
        with state.db.session(actor) as conn:
            return {**importer.run(conn, state.settings, statement, choices), "batch": conn.batch()}

    return JSONResponse(await run_in_threadpool(work), status_code=201)


async def api_flow(request: Request) -> JSONResponse:
    """管理后台「运转全景」各节点实时统计：入口来源笔数、收件箱队列与过滤漏斗、待核对分级、熟店记忆命中次数。"""
    require_admin(request)
    with request.app.state.db.session() as conn:
        src_rows = conn.execute(
            """
            SELECT source, COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS cents
            FROM expenses WHERE status = 'active'
            GROUP BY source
            """
        ).fetchall()
        by_source = {r["source"]: {"count": r["cnt"], "yuan": yuan(r["cents"])} for r in src_rows}
        active_count = sum(r["cnt"] for r in src_rows)
        active_yuan = yuan(sum(r["cents"] for r in src_rows))
        deleted_count = conn.execute("SELECT COUNT(*) FROM expenses WHERE status = 'deleted'").fetchone()[0]
        question_count = conn.execute(
            "SELECT COUNT(*) FROM expenses WHERE status = 'active' AND needs_review = 1"
        ).fetchone()[0]
        held_count = conn.execute("SELECT COUNT(*) FROM expenses WHERE status = 'pending_confirm'").fetchone()[0]

        job_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM inbox_jobs GROUP BY status").fetchall()
        job_map = {r["status"]: r["cnt"] for r in job_rows}

        out_rows = conn.execute("SELECT outcome, COUNT(*) AS cnt FROM inbox_rows GROUP BY outcome").fetchall()
        out_map = {r["outcome"]: r["cnt"] for r in out_rows}

        rule_row = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN origin = 'user' THEN 1 ELSE 0 END), 0) AS user_taught,
                   COALESCE(SUM(hit_count), 0) AS hits
            FROM merchant_rules
            """
        ).fetchone()
        active_cats = conn.execute("SELECT COUNT(*) FROM categories WHERE is_active = 1").fetchone()[0]

    return JSONResponse(
        {
            "ledger": {
                "active_count": active_count,
                "active_yuan": active_yuan,
                "deleted_count": deleted_count,
                "active_categories": active_cats,
                "by_source": by_source,
            },
            "review": {
                "question_count": question_count,
                "held_count": held_count,
            },
            "inbox": {
                "jobs_done": job_map.get("done", 0),
                "jobs_waiting": job_map.get("pending", 0)
                + job_map.get("processing", 0)
                + job_map.get("waiting_retry", 0),
                "jobs_failed": job_map.get("failed", 0),
                "rows_recorded": out_map.get("recorded", 0)
                + out_map.get("differs", 0)
                + out_map.get("missing", 0),
                "rows_filtered": sum(
                    out_map.get(k, 0)
                    for k in ("overlap", "income", "repayment", "family", "refunded", "refund_seen")
                ),
                "rows_refund": out_map.get("refund_matched", 0) + out_map.get("refund_unmatched", 0),
            },
            "rules": {
                "total": rule_row["total"],
                "user_taught": rule_row["user_taught"],
                "hits": rule_row["hits"],
            },
        }
    )


ROUTES = [
    Route("/api/v1/flow", api_flow, methods=["GET"]),
    Route("/api/v1/ai", api_ai, methods=["GET"]),
    Route("/api/v1/ai", api_ai_use_env, methods=["DELETE"]),
    Route("/api/v1/ai/{slot}", api_ai_save, methods=["PUT"]),
    Route("/api/v1/ai/{slot}", api_ai_remove, methods=["DELETE"]),
    Route("/api/v1/ai/{slot}/test", api_ai_test, methods=["POST"]),
    Route("/api/v1/backups", api_backup_status, methods=["GET"]),
    Route("/api/v1/backups", api_backup_run, methods=["POST"]),
    Route("/api/v1/backups/upload", api_backup_upload, methods=["POST"]),
    Route("/api/v1/backups/{name}", api_backup_preview, methods=["GET"]),
    Route("/api/v1/backups/{name}/restore", api_backup_restore, methods=["POST"]),
    Route("/api/v1/admin/backup", api_backup_download, methods=["GET"]),
    Route("/api/v1/import/preview", api_import_preview, methods=["POST"]),
    Route("/api/v1/import", api_import, methods=["POST"]),
]
