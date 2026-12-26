from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.ai import AIUnavailableError, ParsedBillItem, parse_with_ai
from app.config import Settings
from app.db import Database, now_cst_str

logger = logging.getLogger("jizhang.pipeline")


def _merchants_compatible(m1: str, m2: str) -> bool:
    """
    判断连续滚动截图中的商户名是否相容（兼容长店名被截断为 '...' 或前后缀省略）。
    """
    a = (m1 or "").strip().rstrip(".…").lower()
    b = (m2 or "").strip().rstrip(".…").lower()
    if not a or not b:
        return True
    if a in b or b in a:
        return True
    prefix_len = min(3, len(a), len(b))
    return prefix_len >= 2 and a[:prefix_len] == b[:prefix_len]


def _is_couple_transfer(merchant: str, note: str, couple_aliases: list[str]) -> bool:
    combined = f"{merchant} {note}".lower()
    for alias in couple_aliases:
        al = alias.strip().lower()
        if al and al in combined:
            return True
    return False


def ingest_parsed_items(
    db: Database,
    settings: Settings,
    user_id: int,
    source: str,
    items: list[ParsedBillItem],
    inbox_job_id: int | None = None,
    primary_image_path: str = "",
) -> dict[str, Any]:
    """
    确定性过滤、重叠行去重、手记撞车拦截、熟店规则覆盖与分级落库。
    """
    now = now_cst_str()
    inserted_ids: list[int] = []
    skipped_non_expense = 0
    skipped_overlap = 0
    flagged_review = 0

    with db.session() as conn:
        cat_rows = conn.execute("SELECT id, name FROM categories WHERE is_active = 1").fetchall()
        if not cat_rows:
            cat_rows = conn.execute("SELECT id, name FROM categories").fetchall()
        cat_by_name = {r["name"]: r["id"] for r in cat_rows}
        fallback_cat_id = cat_by_name.get("日常吃喝") or cat_rows[0]["id"]

        # Load all user payment aliases for couple-transfer filtering
        all_aliases = list(settings.couple_aliases)
        for urow in conn.execute("SELECT name, payment_aliases FROM users").fetchall():
            all_aliases.append(urow["name"])
            try:
                all_aliases.extend(json.loads(urow["payment_aliases"] or "[]"))
            except Exception:
                pass
        unique_aliases = list({x for x in all_aliases if x})

        for item in items:
            # Step 1: 硬过滤非消费与夫妻互转
            if item.tx_type in ("refund", "income", "repayment") or item.amount_cents <= 0:
                skipped_non_expense += 1
                continue

            if item.tx_type == "transfer" and _is_couple_transfer(
                item.merchant, item.note, unique_aliases
            ):
                skipped_non_expense += 1
                continue

            # Step 2: 连续截图重叠行自动去重（同一人 + 同一分钟 + 同金额 + 商户相容）
            minute_prefix = item.occurred_at[:16]
            same_min_rows = conn.execute(
                """
                SELECT id, merchant FROM expenses
                WHERE user_id = ?
                  AND status != 'deleted'
                  AND amount_cents = ?
                  AND substr(occurred_at, 1, 16) = ?
                """,
                (user_id, item.amount_cents, minute_prefix),
            ).fetchall()
            if any(_merchants_compatible(r["merchant"], item.merchant) for r in same_min_rows):
                skipped_overlap += 1
                continue

            # Step 3: 查收款方/熟店记忆字典
            category_id = cat_by_name.get(item.category_name, fallback_cat_id)
            note = item.note
            confidence = item.confidence
            reason = item.low_confidence_reason
            matched_rule = db.match_merchant_rule(
                conn, f"{item.merchant} {item.note}".strip(), item.amount_cents
            )
            is_known_rule = False
            if matched_rule:
                is_known_rule = True
                category_id = matched_rule["category_id"]
                if not note and matched_rule["default_note"]:
                    note = matched_rule["default_note"]
                confidence = "high"
                reason = ""
                conn.execute(
                    "UPDATE merchant_rules SET hit_count = hit_count + 1 WHERE id = ?",
                    (matched_rule["id"],),
                )

            # Step 4: 检查单方“先手记/语音记，后传截图”同日撞车
            try:
                dt = datetime.strptime(item.occurred_at[:10], "%Y-%m-%d")
                day_min = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
                day_max = (dt + timedelta(days=1)).strftime("%Y-%m-%d")
            except ValueError:
                day_min = day_max = item.occurred_at[:10]

            collision = None
            if source in ("ai_image", "ai_text"):
                collision = conn.execute(
                    """
                    SELECT id, occurred_at, source, note FROM expenses
                    WHERE user_id = ?
                      AND status = 'active'
                      AND amount_cents = ?
                      AND source IN ('manual', 'muse')
                      AND substr(occurred_at, 1, 10) BETWEEN ? AND ?
                      AND (? IS NULL OR inbox_job_id IS NULL OR inbox_job_id != ?)
                    ORDER BY ABS(julianday(occurred_at) - julianday(?)) ASC
                    LIMIT 1
                    """,
                    (
                        user_id,
                        item.amount_cents,
                        day_min,
                        day_max,
                        inbox_job_id,
                        inbox_job_id,
                        item.occurred_at,
                    ),
                ).fetchone()

            # Step 5: 分级确定 status 与 needs_review
            duplicate_of_id: int | None = None
            if collision:
                status = "pending_confirm"
                needs_review = 1
                duplicate_of_id = collision["id"]
                reason = f"疑似与 {collision['occurred_at'][:16]} 已记账单(¥{item.amount_cents/100:.2f})重复，暂未重复计入"
            elif item.tx_type == "transfer" and item.amount_cents >= 20000 and not is_known_rule:
                status = "pending_confirm"
                needs_review = 1
                reason = reason or "大额个人转账/红包，请确认是否计入家庭支出"
            elif confidence == "low" and not is_known_rule:
                status = "active"
                needs_review = 1
                reason = reason or "缺少商品明细或陌生收款方，请顺手核对分类"
            else:
                status = "active"
                needs_review = 0
                reason = ""

            if needs_review:
                flagged_review += 1

            cur = conn.execute(
                """
                INSERT INTO expenses (
                    user_id, amount_cents, occurred_at, category_id,
                    merchant, note, raw_excerpt, source,
                    inbox_job_id, image_path, status,
                    needs_review, review_reason, duplicate_of_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    item.amount_cents,
                    item.occurred_at,
                    category_id,
                    item.merchant,
                    note,
                    item.raw_excerpt,
                    source,
                    inbox_job_id,
                    primary_image_path,
                    status,
                    needs_review,
                    reason,
                    duplicate_of_id,
                    now,
                    now,
                ),
            )
            inserted_ids.append(cur.lastrowid)

    return {
        "inserted_count": len(inserted_ids),
        "inserted_ids": inserted_ids,
        "skipped_non_expense": skipped_non_expense,
        "skipped_overlap": skipped_overlap,
        "flagged_review": flagged_review,
    }


class InboxProcessor:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self._locks: set[int] = set()
        self._bg_task: asyncio.Task[None] | None = None

    def trigger_job(self, job_id: int) -> None:
        asyncio.create_task(self.process_job(job_id))

    async def process_job(self, job_id: int) -> dict[str, Any]:
        if job_id in self._locks:
            return {"status": "already_processing"}
        self._locks.add(job_id)
        try:
            with self.db.session() as conn:
                job = conn.execute("SELECT * FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
                if not job or job["status"] == "done":
                    return {"status": job["status"] if job else "not_found"}
                conn.execute(
                    "UPDATE inbox_jobs SET status = 'processing', updated_at = ? WHERE id = ?",
                    (now_cst_str(), job_id),
                )
                cats = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
                    ).fetchall()
                ]

            files_meta = json.loads(job["files_json"] or "[]")
            image_files: list[tuple[Path, str]] = []
            primary_rel_path = ""
            for fm in files_meta:
                rel = fm.get("rel_path", "")
                full = self.settings.uploads_dir / rel
                if full.exists():
                    image_files.append((full, fm.get("mime_type", "image/jpeg")))
                    if not primary_rel_path:
                        primary_rel_path = rel

            try:
                parsed_items, provider = await parse_with_ai(
                    settings=self.settings,
                    reference_time=job["created_at"],
                    categories=cats,
                    image_files=image_files,
                    raw_text=job["raw_text_input"] or "",
                )
            except AIUnavailableError as exc:
                with self.db.session() as conn:
                    conn.execute(
                        """
                        UPDATE inbox_jobs
                        SET status = 'waiting_retry',
                            retry_count = retry_count + 1,
                            error_msg = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (str(exc)[:300], now_cst_str(), job_id),
                    )
                return {"status": "waiting_retry", "error": str(exc)}
            except Exception as exc:
                logger.exception("Inbox job %s failed", job_id)
                with self.db.session() as conn:
                    conn.execute(
                        """
                        UPDATE inbox_jobs
                        SET status = 'waiting_retry',
                            retry_count = retry_count + 1,
                            error_msg = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (f"解析异常: {exc}"[:300], now_cst_str(), job_id),
                    )
                return {"status": "waiting_retry", "error": str(exc)}

            source = "ai_image" if image_files else "ai_text"
            summary = ingest_parsed_items(
                db=self.db,
                settings=self.settings,
                user_id=job["user_id"],
                source=source,
                items=parsed_items,
                inbox_job_id=job_id,
                primary_image_path=primary_rel_path,
            )

            with self.db.session() as conn:
                conn.execute(
                    """
                    UPDATE inbox_jobs
                    SET status = 'done',
                        provider_used = ?,
                        parsed_count = ?,
                        error_msg = '',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (provider, summary["inserted_count"], now_cst_str(), job_id),
                )
            return {"status": "done", "provider": provider, **summary}
        finally:
            self._locks.discard(job_id)

    async def retry_pending_jobs_once(self) -> int:
        self.db.auto_expire_stale_review_flags(hours=72)
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT id FROM inbox_jobs
                WHERE status IN ('pending', 'waiting_retry') AND retry_count < 20
                ORDER BY created_at ASC
                LIMIT 10
                """
            ).fetchall()
        count = 0
        for r in rows:
            res = await self.process_job(r["id"])
            if res.get("status") == "done":
                count += 1
        return count

    async def _periodic_loop(self) -> None:
        while True:
            await asyncio.sleep(max(30, self.settings.inbox_retry_interval_seconds))
            try:
                await self.retry_pending_jobs_once()
            except Exception:
                logger.exception("Periodic inbox retry error")

    def start_background_loop(self) -> None:
        if self._bg_task is None:
            self._bg_task = asyncio.create_task(self._periodic_loop())

    def stop_background_loop(self) -> None:
        if self._bg_task is not None:
            self._bg_task.cancel()
            self._bg_task = None
