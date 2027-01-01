"""管理后台的接口：AI 模型、每晚复核、助理用的 Skill、备份与恢复、导入账单。成员、设备和密钥在 api_accounts.py，操作记录在 main.py。"""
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
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from app import admin_prefs, admin_stats, ai_settings, assistant_skill, flow, importer, restore
from app.activity import log
from app.ai import AIUnavailableError, check_model
from app.api_common import as_int, json_body, require_admin
from app.auth import Actor
from app.backup import DOWNLOADED, BackupError, BackupKeeper, list_backups
from app.config import AIModel
from app.db import CST
from app.review import Reviewer, ReviewBusy, ReviewStopped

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


# === 每晚复核 ===


async def api_review_status(request: Request) -> JSONResponse:
    """每晚复核由谁做；识别模型上次的结果、没做成的原因；每个助理上次什么时候来的。"""
    require_admin(request)
    return JSONResponse(request.app.state.reviewer.status())


async def api_review_save(request: Request) -> JSONResponse:
    """{"by": "assistant" | "model" | "off"}，马上生效。换成识别模型的，从下一个晚上做起。"""
    actor, state = require_admin(request), request.app.state
    body, before = await json_body(request), state.settings.review_by
    if body.get("by") == "model" and not state.settings.ai_models:
        raise HTTPException(status_code=409, detail="还没有识别模型，先在「识别模型」里添加一个")
    if "by" not in body:
        raise HTTPException(status_code=400, detail="缺少 by")
    try:
        detail = admin_prefs.save_reviewer(state.settings, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"没能保存：{exc.strerror or exc}")
    if state.settings.review_by != before:  # 选的还是原来那个，不能把今晚这次往后推
        state.reviewer.switched()
        with state.db.session(actor) as conn:
            log(conn, "ledger", detail)
    return JSONResponse(state.reviewer.status())


async def api_review_run(request: Request) -> JSONResponse:
    """不等到晚上，现在就让识别模型把最近两天的看一遍。等它看完才返回。"""
    require_admin(request)
    reviewer: Reviewer = request.app.state.reviewer
    if request.app.state.settings.review_by != "model":
        raise HTTPException(status_code=409, detail="每晚复核现在不是由识别模型来做")
    try:
        done = await reviewer.run()
    except ReviewBusy:
        raise HTTPException(status_code=409, detail="正在复核，等一会儿再看")
    except ReviewStopped:
        raise HTTPException(status_code=409, detail="复核刚刚换了人来做，这次没有改账")
    except AIUnavailableError as exc:
        raise HTTPException(status_code=503, detail=f"没做成，账都没有动。{exc}")
    return JSONResponse({**reviewer.status(), "done": done})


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


async def api_backup_schedule(request: Request) -> JSONResponse:
    """更新自动备份开关、频率、执行时间点与快照保留天数，立即生效。"""
    actor = require_admin(request)
    body = await json_body(request)
    try:
        detail = admin_prefs.save_backup_schedule(request.app.state.settings, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"备份配置没能保存：{exc.strerror or exc}")
    with request.app.state.db.session(actor) as conn:
        log(conn, "account", detail)
    return JSONResponse(await _work(request.app.state.backups.status))


async def api_backup_file_download(request: Request) -> FileResponse:
    """单独下载备份清单里的某一份历史账本快照（.db）。"""
    actor = require_admin(request)
    settings = request.app.state.settings
    target = restore._find(settings, request.path_params["name"])
    # 下载的是最新那份，才算把账本存到了别处；拿走一份很久以前的，该提醒的还得提醒
    is_latest = target in list_backups(settings, "daily")[-1:]
    with request.app.state.db.session(actor) as conn:
        log(conn, "account", DOWNLOADED if is_latest else f"下载了旧备份 {target.path.name}")
    return FileResponse(
        target.path,
        media_type="application/octet-stream",
        filename=target.path.name,
    )


async def api_backup_delete(request: Request) -> JSONResponse:
    """删除清单里的某一份备份快照文件。"""
    actor = require_admin(request)
    target = restore._find(request.app.state.settings, request.path_params["name"])
    try:
        target.path.unlink(missing_ok=True)
    except OSError as exc:
        raise BackupError(f"没能删除这份备份：{exc.strerror or exc}") from exc
    with request.app.state.db.session(actor) as conn:
        log(conn, "account", f"删除了备份快照 {target.path.name}")
    return JSONResponse(await _work(request.app.state.backups.status))


async def api_storage_cleanup(request: Request) -> JSONResponse:
    """清理回收站里的已删账单、已放弃任务及不再被引用的截图。"""
    actor = require_admin(request)
    body = await json_body(request)
    days = as_int(body.get("older_than_days", 30), "older_than_days")
    if not 0 <= days <= 3650:
        raise HTTPException(status_code=400, detail="older_than_days 需在 0 到 3650 之间")
    keeper: BackupKeeper = request.app.state.backups
    res = await _work(keeper.cleanup_storage, actor, days)
    return JSONResponse({**res, "backup": await _work(keeper.status)})


async def api_preferences_get(request: Request) -> JSONResponse:
    require_admin(request)
    return JSONResponse(admin_prefs.describe(request.app.state.settings))


async def api_preferences_save(request: Request) -> JSONResponse:
    actor = require_admin(request)
    body = await json_body(request)
    try:
        detail = admin_prefs.save_rule_prefs(request.app.state.settings, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"规则参数没能保存：{exc.strerror or exc}")
    with request.app.state.db.session(actor) as conn:
        log(conn, "ledger", detail)
    return JSONResponse(admin_prefs.describe(request.app.state.settings))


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
    """「运转全景」的数据：账从哪来、途中拦下什么、归到哪。?period=month 只看本月的，year 是全年，不给就是全部。"""
    require_admin(request)
    period = request.query_params.get("period", "all")
    if period not in flow.PERIODS:
        raise HTTPException(status_code=400, detail="period 只能是 month（本月）、year（全年）或 all（全部）")
    reviewer: Reviewer = request.app.state.reviewer
    with request.app.state.db.session() as conn:
        return JSONResponse({**flow.snapshot(conn, period, reviewer.story(conn)), "reviewing": reviewer.running})


async def api_flow_news(request: Request) -> JSONResponse:
    """全景图开着时隔几秒来问一次：上次之后又记了什么，收件箱在忙什么，复核做到哪了。"""
    require_admin(request)
    reviewer: Reviewer = request.app.state.reviewer
    with request.app.state.db.session() as conn:
        news = flow.news(conn, request.query_params.get("after", ""))
        return JSONResponse({**news, "review": reviewer.story(conn), "reviewing": reviewer.running})


async def api_admin_stats(request: Request) -> JSONResponse:
    """管理后台桌面端跨月分类对比矩阵与月度消费结构统计。"""
    require_admin(request)
    qp = request.query_params
    window = qp.get("window", "12m")
    user_id = as_int(qp.get("user_id", "0") or 0, "user_id")
    major_cents = request.app.state.settings.major_expense_cents
    with request.app.state.db.session() as conn:
        return JSONResponse(
            admin_stats.build_admin_stats(conn, window=window, user_id=user_id, major_cents=major_cents)
        )


async def api_assistant_skill(request: Request) -> Response:
    """
    下载给 AI 助理用的 Skill。?format=zip（默认，一个文件夹）|md（合成一个文件）；?base= 是助理连过来用的地址，不给就用现在访问的。

    里面没有密钥，也没有家里的任何信息。对助理开放，升级后它能自己来取新的。
    """
    require_admin(request, "assistant")
    scheme = request.headers.get("X-Forwarded-Proto", request.url.scheme).split(",")[0].strip()
    base = request.query_params.get("base", "").strip() or f"{scheme}://{request.headers.get('Host', '')}"
    origin = assistant_skill.clean_origin(base)
    if not origin:
        raise HTTPException(status_code=400, detail="服务地址不对，要像 https://jz.example.com 或 http://192.168.1.10:8000 这样")
    if request.query_params.get("format", "zip") == "md":
        body, kind, name = assistant_skill.as_markdown(origin).encode(), "text/markdown; charset=utf-8", "chaimi-skill.md"
    else:
        body, kind, name = assistant_skill.as_zip(origin), "application/zip", "chaimi-skill.zip"
    return Response(body, media_type=kind, headers={"Content-Disposition": f'attachment; filename="{name}"'})


ROUTES = [
    Route("/api/v1/assistant-skill", api_assistant_skill, methods=["GET"]),
    Route("/api/v1/admin/stats", api_admin_stats, methods=["GET"]),
    Route("/api/v1/preferences", api_preferences_get, methods=["GET"]),
    Route("/api/v1/preferences", api_preferences_save, methods=["PUT"]),
    Route("/api/v1/storage/cleanup", api_storage_cleanup, methods=["POST"]),
    Route("/api/v1/flow", api_flow, methods=["GET"]),
    Route("/api/v1/flow/news", api_flow_news, methods=["GET"]),
    Route("/api/v1/ai", api_ai, methods=["GET"]),
    Route("/api/v1/ai", api_ai_use_env, methods=["DELETE"]),
    Route("/api/v1/ai/{slot}", api_ai_save, methods=["PUT"]),
    Route("/api/v1/ai/{slot}", api_ai_remove, methods=["DELETE"]),
    Route("/api/v1/ai/{slot}/test", api_ai_test, methods=["POST"]),
    Route("/api/v1/review", api_review_status, methods=["GET"]),
    Route("/api/v1/review", api_review_save, methods=["PUT"]),
    Route("/api/v1/review/run", api_review_run, methods=["POST"]),
    Route("/api/v1/backups", api_backup_status, methods=["GET"]),
    Route("/api/v1/backups", api_backup_run, methods=["POST"]),
    Route("/api/v1/backups/schedule", api_backup_schedule, methods=["PUT"]),
    Route("/api/v1/backups/upload", api_backup_upload, methods=["POST"]),
    Route("/api/v1/backups/{name}/download", api_backup_file_download, methods=["GET"]),
    Route("/api/v1/backups/{name}", api_backup_preview, methods=["GET"]),
    Route("/api/v1/backups/{name}", api_backup_delete, methods=["DELETE"]),
    Route("/api/v1/backups/{name}/restore", api_backup_restore, methods=["POST"]),
    Route("/api/v1/admin/backup", api_backup_download, methods=["GET"]),
    Route("/api/v1/import/preview", api_import_preview, methods=["POST"]),
    Route("/api/v1/import", api_import, methods=["POST"]),
]
