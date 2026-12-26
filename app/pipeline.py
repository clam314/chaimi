from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.ai import AIUnavailableError, ParsedBillItem, default_category_name, parse_with_ai
from app.config import Settings
from app.db import CST, Database, now_cst_str
from app.ledger import (
    LARGE_TRANSFER_CENTS,
    apply_refund,
    find_cross_screenshot_duplicate,
    find_overlapping_rows,
    hand_recorded_candidates,
    is_family_transfer,
    is_personal_payee,
    make_bill_key,
    match_merchant_rule,
    merchants_compatible,
)

logger = logging.getLogger("jizhang.pipeline")

IMAGE_CONCURRENCY = 3
MAX_RETRY_BACKOFF_SECONDS = 6 * 3600
MAX_RETRIES = 30  # 退避封顶 6 小时，30 次约覆盖一周的断网/欠费

EMPTY_SUMMARY = {
    "inserted_count": 0,
    "skipped_non_expense": 0,
    "skipped_overlap": 0,
    "flagged_review": 0,
    "refunds_matched": 0,
}


def _family_aliases(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    aliases = set(settings.couple_aliases)
    for row in conn.execute("SELECT name, payment_aliases FROM users").fetchall():
        aliases.add(row["name"])
        aliases.update(json.loads(row["payment_aliases"] or "[]"))
    return [a for a in aliases if a]


def ingest_parsed_items(
    conn: sqlite3.Connection,
    settings: Settings,
    user_id: int,
    source: str,
    items: list[ParsedBillItem],
    inbox_job_id: int | None = None,
    image_path: str = "",
    collapse_identical: bool = False,
) -> dict[str, Any]:
    """
    把“同一张截图”或“同一句话”识别出的账单按确定性规则落库，在调用方事务内执行。

    collapse_identical：条目来自多张截图却分不清出自哪张时设为 True，批内完全相同的行按重叠行丢弃。
    """
    now = now_cst_str()
    from_image = source == "ai_image"
    summary: dict[str, Any] = {**EMPTY_SUMMARY, "inserted_ids": []}

    cat_rows = conn.execute(
        "SELECT id, name FROM categories ORDER BY is_active DESC, sort_order ASC, id ASC"
    ).fetchall()
    cat_by_name = {r["name"]: r["id"] for r in cat_rows}
    fallback_cat_id = cat_by_name[default_category_name([r["name"] for r in cat_rows])]
    aliases = _family_aliases(conn, settings)
    # 只与本批之前已有的记录比对，本批内部的重复单独处理
    baseline_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM expenses").fetchone()[0]
    claimed: set[int] = set()

    # Step 1: 过滤非消费与家庭内部互转；退款留到最后与原消费配对
    refunds: list[ParsedBillItem] = []
    candidates: list[tuple[ParsedBillItem, str]] = []
    for item in items:
        if item.tx_type == "refund":
            refunds.append(item)
            continue
        if (
            item.tx_type in ("income", "repayment")
            or item.amount_cents <= 0
            or (item.tx_type == "transfer" and is_family_transfer(item.merchant, aliases))
        ):
            summary["skipped_non_expense"] += 1
            continue

        # Step 2: 连续滚动截图的重叠行去重（仅限截图来源）
        bill_key = ""
        if from_image:
            bill_key = make_bill_key(user_id, item.occurred_at, item.has_clock, item.amount_cents, item.merchant)
            seen_id = find_overlapping_rows(conn, bill_key, baseline_id, claimed)
            if seen_id is not None:
                claimed.add(seen_id)
                summary["skipped_overlap"] += 1
                continue
        candidates.append((item, bill_key))

    # Step 3: “先手记、后补截图”撞车配对。按时间差从小到大一对一分配：一笔手记只能抵一行截图
    hand_match: dict[int, sqlite3.Row] = {}
    if from_image:
        pairs = [
            (gap, idx, row)
            for idx, (item, _) in enumerate(candidates)
            for gap, row in hand_recorded_candidates(
                conn, user_id, item.amount_cents, item.occurred_at, baseline_id
            )
        ]
        taken: set[int] = set()
        for _, idx, row in sorted(pairs, key=lambda p: (p[0], p[1])):
            if idx not in hand_match and row["id"] not in taken:
                hand_match[idx] = row
                taken.add(row["id"])

    batch_rows: list[tuple[int, ParsedBillItem]] = []
    for idx, (item, bill_key) in enumerate(candidates):
        # Step 4: 熟店/收款人记忆
        category_id = cat_by_name.get(item.category_name, fallback_cat_id)
        note, confidence, reason = item.note, item.confidence, item.low_confidence_reason
        rule = match_merchant_rule(conn, item.merchant, item.note, item.amount_cents)
        if rule and rule["origin"] != "user":
            # 内置品牌规则只在“看不出买了什么”时兜底：山姆买的奶粉应归孩子，不能因为是山姆就归吃喝。
            # 带金额区间的内置规则（小额物业=停车费）是 AI 不掌握的经验，始终生效。
            bounded = rule["min_amount_cents"] is not None or rule["max_amount_cents"] is not None
            if item.note and item.confidence == "high" and not bounded:
                rule = None
        if rule:
            category_id = rule["category_id"]
            note = note or rule["default_note"]
            confidence, reason = "high", ""
            conn.execute("UPDATE merchant_rules SET hit_count = hit_count + 1 WHERE id = ?", (rule["id"],))

        # Step 5: 分级定状态。拿不准“该不该计入” -> 挂起；只是“分类拿不准” -> 先计入再打问号
        status, kind, duplicate_of_id = "active", "", None
        amount_text = f"¥{item.amount_cents / 100:.2f}"
        twin = next(
            (
                (rid, other)
                for rid, other in batch_rows
                if from_image
                and other.amount_cents == item.amount_cents
                and item.has_clock
                and other.has_clock
                and other.occurred_at[:16] == item.occurred_at[:16]
                and merchants_compatible(other.merchant, item.merchant)
            ),
            None,
        )
        if twin and collapse_identical:
            summary["skipped_overlap"] += 1
            continue
        large_transfer = item.amount_cents >= LARGE_TRANSFER_CENTS and (
            item.tx_type == "transfer" or is_personal_payee(item.merchant)
        )

        if idx in hand_match:
            target = hand_match[idx]
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", target["id"]
            reason = f"疑似与 {target['occurred_at'][:16]} 已记的 {amount_text} 重复，暂未重复计入"
        elif twin:
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", twin[0]
            reason = f"同一张截图里有两行完全相同的 {amount_text}，请确认是不是真的付了两次"
        elif from_image and (
            other := find_cross_screenshot_duplicate(
                conn, user_id, item.amount_cents, item.occurred_at, item.has_clock, item.merchant, baseline_id, claimed
            )
        ):
            status, kind, duplicate_of_id = "pending_confirm", "duplicate", other["id"]
            reason = f"疑似与另一张截图里 {other['occurred_at'][:16]} 的 {amount_text} 是同一笔，暂未重复计入"
        elif from_image and large_transfer and not (rule and rule["origin"] == "user"):
            status, kind = "pending_confirm", "transfer"
            reason = "大额个人转账/红包，请确认是否计入家庭支出"
        elif not from_image and (same := _same_day_same_category(conn, user_id, item, category_id, baseline_id)):
            # 一句话是人主动说的，默认计入，只提示一下
            kind, duplicate_of_id = "duplicate", same["id"]
            reason = f"当天 {same['occurred_at'][11:16]} 已有一笔同类 {amount_text}，请确认是否重复（目前两笔都已计入）"
        elif confidence == "low":
            kind = "category"
            reason = reason or "缺少商品明细或陌生收款方，请顺手核对分类"
        else:
            reason = ""

        cur = conn.execute(
            """
            INSERT INTO expenses (
                user_id, amount_cents, occurred_at, category_id,
                merchant, note, raw_excerpt, source, inbox_job_id, image_path,
                status, needs_review, review_kind, review_reason, duplicate_of_id,
                bill_key, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id, item.amount_cents, item.occurred_at, category_id,
                item.merchant, note, item.raw_excerpt, source, inbox_job_id, image_path,
                status, 1 if kind else 0, kind, reason, duplicate_of_id,
                bill_key, now, now,
            ),
        )
        batch_rows.append((cur.lastrowid, item))
        summary["inserted_ids"].append(cur.lastrowid)
        summary["inserted_count"] += 1
        summary["flagged_review"] += 1 if kind else 0

    # Step 6: 退款不单独记账，但要把之前已计入的原消费找出来请人确认
    for item in refunds:
        if apply_refund(conn, user_id, item.amount_cents, item.occurred_at, item.merchant):
            summary["refunds_matched"] += 1
        else:
            summary["skipped_non_expense"] += 1

    return summary


def _same_day_same_category(
    conn: sqlite3.Connection, user_id: int, item: ParsedBillItem, category_id: int, max_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT id, occurred_at FROM expenses
        WHERE user_id = ? AND amount_cents = ? AND category_id = ? AND status = 'active'
          AND substr(occurred_at, 1, 10) = ? AND id <= ?
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, item.amount_cents, category_id, item.occurred_at[:10], max_id),
    ).fetchone()


def add_summary(total: dict[str, Any], part: dict[str, Any]) -> dict[str, Any]:
    return {k: int(total.get(k, 0)) + int(part.get(k, 0)) for k in EMPTY_SUMMARY}


class InboxProcessor:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self._tasks: set[asyncio.Task[Any]] = set()
        self._bg_task: asyncio.Task[None] | None = None

    def trigger_job(self, job_id: int) -> None:
        # 必须持有引用，否则事件循环可能在执行途中回收该任务
        task = asyncio.create_task(self.process_job(job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def process_job(self, job_id: int) -> dict[str, Any]:
        if self.settings.recognizer != "model":
            # 没配模型：任务原样留在队列里等外部助理来取，不计失败次数；以后配上模型也会自动接着识别
            with self.db.session() as conn:
                job = conn.execute("SELECT status FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
            return {"status": job["status"] if job else "not_found"}
        with self.db.session() as conn:
            claimed = conn.execute(
                """
                UPDATE inbox_jobs SET status = 'processing', updated_at = ?
                WHERE id = ? AND status IN ('pending', 'waiting_retry', 'failed')
                """,
                (now_cst_str(), job_id),
            ).rowcount
            job = conn.execute("SELECT * FROM inbox_jobs WHERE id = ?", (job_id,)).fetchone()
            if not claimed:
                return {"status": job["status"] if job else "not_found"}
            categories = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order ASC"
                ).fetchall()
            ]

        files: list[dict[str, Any]] = json.loads(job["files_json"] or "[]")
        # 一句话 = 1 个处理单元；多张截图 = 每张一个单元，独立识别、独立落库，失败时只重试没成功的那几张
        units: list[int | None] = [i for i, f in enumerate(files) if not f.get("done")] if files else [None]
        sem = asyncio.Semaphore(IMAGE_CONCURRENCY)

        async def parse(unit: int | None) -> tuple[list[ParsedBillItem], str]:
            image: tuple[Path, str] | None = None
            if unit is not None:
                path = self.settings.uploads_dir / files[unit]["rel_path"]
                if not path.is_file():
                    raise FileNotFoundError(files[unit].get("orig_name") or "图片")
                image = (path, files[unit].get("mime_type") or "image/jpeg")
            async with sem:
                return await parse_with_ai(
                    settings=self.settings,
                    reference_time=job["created_at"],
                    categories=categories,
                    image_file=image,
                    raw_text=job["raw_text_input"] or "",
                )

        results = await asyncio.gather(*(parse(u) for u in units), return_exceptions=True)

        run_summary = dict(EMPTY_SUMMARY)
        errors: list[str] = []
        provider = job["provider_used"]
        failed = False
        for unit, result in zip(units, results):
            if isinstance(result, FileNotFoundError):
                files[unit]["done"] = True  # 原图已不在磁盘上，重试也没有意义
                errors.append(f"原图已丢失：{result}")
                continue
            if isinstance(result, BaseException):
                failed = True
                if isinstance(result, AIUnavailableError):
                    errors.append(str(result))
                else:
                    logger.error("Inbox job %s unit %s failed", job_id, unit, exc_info=result)
                    errors.append(f"解析异常 ({type(result).__name__})")
                continue

            items, provider = result
            # 入库与“该图已完成”的标记在同一事务内提交，进程中途退出也不会重复入账
            with self.db.session() as conn:
                part = ingest_parsed_items(
                    conn,
                    self.settings,
                    user_id=job["user_id"],
                    source="ai_image" if unit is not None else "ai_text",
                    items=items,
                    inbox_job_id=job_id,
                    image_path=files[unit]["rel_path"] if unit is not None else "",
                )
                run_summary = add_summary(run_summary, part)
                if unit is not None:
                    files[unit]["done"] = True
                    files[unit]["item_count"] = len(items)
                self._save_progress(conn, job, files, provider, run_summary)

        finished = all(f.get("done") for f in files) if files else not errors
        if finished:
            status = "failed" if errors and not run_summary["inserted_count"] else "done"
        elif job["retry_count"] + 1 >= MAX_RETRIES:
            status = "failed"
        else:
            status = "waiting_retry"
        error_msg = "；".join(dict.fromkeys(errors))[:300]
        with self.db.session() as conn:
            self._save_progress(conn, job, files, provider, run_summary)
            conn.execute(
                """
                UPDATE inbox_jobs
                SET status = ?, retry_count = retry_count + ?, error_msg = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, 1 if failed else 0, error_msg, now_cst_str(), job_id),
            )
        out = {"status": status, "provider": provider, **run_summary}
        if error_msg:
            out["error"] = error_msg
        return out

    @staticmethod
    def _save_progress(
        conn: sqlite3.Connection, job: sqlite3.Row, files: list[dict[str, Any]], provider: str, run: dict[str, Any]
    ) -> None:
        total = add_summary(json.loads(job["result_json"] or "{}"), run)
        conn.execute(
            """
            UPDATE inbox_jobs
            SET files_json = ?, provider_used = ?, parsed_count = ?, result_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(files, ensure_ascii=False),
                provider,
                total["inserted_count"],
                json.dumps(total),
                now_cst_str(),
                job["id"],
            ),
        )

    def recover_interrupted_jobs(self) -> int:
        """服务重启时，把上次中断在“识别中”的任务放回队列，否则它们会永远卡住。"""
        with self.db.session() as conn:
            return conn.execute(
                "UPDATE inbox_jobs SET status = 'pending', updated_at = ? WHERE status = 'processing'",
                (now_cst_str(),),
            ).rowcount

    def _is_due(self, row: sqlite3.Row) -> bool:
        if row["status"] == "pending" or row["retry_count"] == 0:
            return True
        wait = min(
            self.settings.inbox_retry_interval_seconds * 2 ** min(row["retry_count"] - 1, 10),
            MAX_RETRY_BACKOFF_SECONDS,
        )
        last = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
        return datetime.now(CST) - last >= timedelta(seconds=wait)

    async def retry_pending_jobs_once(self, ignore_backoff: bool = False) -> int:
        self.db.auto_expire_stale_review_flags(hours=72)
        if self.settings.recognizer != "model":
            return 0
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT id, status, retry_count, updated_at FROM inbox_jobs
                WHERE status IN ('pending', 'waiting_retry')
                ORDER BY id ASC
                """
            ).fetchall()
        done = 0
        for row in [r for r in rows if ignore_backoff or self._is_due(r)][:10]:
            res = await self.process_job(row["id"])
            done += res.get("status") == "done"
        return done

    async def _periodic_loop(self) -> None:
        first_pass = True
        while True:
            try:
                await self.retry_pending_jobs_once(ignore_backoff=first_pass)
            except Exception:
                logger.exception("Periodic inbox retry error")
            first_pass = False
            await asyncio.sleep(max(30, self.settings.inbox_retry_interval_seconds))

    def start_background_loop(self) -> None:
        if self._bg_task is None:
            self.recover_interrupted_jobs()
            self._bg_task = asyncio.create_task(self._periodic_loop())

    def stop_background_loop(self) -> None:
        if self._bg_task is not None:
            self._bg_task.cancel()
            self._bg_task = None
