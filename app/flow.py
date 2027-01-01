"""
运转全景的数据：账从哪些入口进来、途中拦下了什么、归到哪些分类，以及最近几次记账各走了哪条路。

账按消费日期算在哪个月、哪一年，和统计页、手机首页一样，同一个“本月”不能有两个数。收过几份素材没有消费日期，按交上来的时间算。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, datetime
from typing import Any

from app.db import CST
from app.ledger import LedgerError, match_merchant_rule, payment_of

# 全景图里入口的顺序，bills 里用它的下标指代
SOURCES = ("manual", "assistant", "csv_import", "ai_image", "ai_voice", "ai_text")

# 识别出来却没有另记一笔的行，按大家听得懂的原因归成几类
SKIPPED = {
    "overlap": "overlap", "refund_seen": "overlap",
    "family": "family", "income": "income", "repayment": "repayment",
    "refund_matched": "refund", "refund_unmatched": "refund", "refunded": "refund",
    "unconfirmed": "overlap",  # 录音本人核对着记过了，重新识别时多听出来的不再记
}

PERIODS = {"month": 7, "year": 4, "all": 0}  # 看本月、全年还是全部：2026-12-31 这样的日期，前几位要和今天一样

MAX_DOTS = 900  # 画面上最多这么多光点，再多就一个点代表好几笔
MAX_STORY_ROWS = 60
RECENT_STORIES = 8


def snapshot(conn: sqlite3.Connection, period: str = "all", review: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    整张图的数据。period 是 PERIODS 里的一个；返回的 dates 是这段时间的日期开头，"2026-12"、"2026" 或空的，
    网页用它判断刚记的一笔在不在里面。review 是上次每晚复核，见 Reviewer.story()。
    """
    conn.execute("BEGIN")  # 几次查询看的是同一刻的账本，数字才对得上，也不会漏掉夹在中间记进来的
    today = _today()
    dates = today[: PERIODS[period]]
    stories = recent_stories(conn, dates) + ([review] if review and review["looked"] != 0 else [])
    return {
        "period": period,
        "dates": dates,
        "today": today,
        "cursor": _cursor(conn),
        **_recorded(conn, dates),
        **_recognized(conn, dates),
        **_queue(conn),
        "held": dict(conn.execute(
            """
            SELECT COUNT(*) AS count, COALESCE(SUM(amount_cents), 0) / 100.0 AS yuan
            FROM expenses WHERE status = 'pending_confirm'
            """
        ).fetchone()),
        "asked": conn.execute("SELECT COUNT(*) FROM expenses WHERE status = 'active' AND needs_review = 1").fetchone()[0],
        "memory": dict(conn.execute(
            """
            SELECT COUNT(*) AS shops, COALESCE(SUM(origin = 'user'), 0) AS taught, COALESCE(SUM(hit_count), 0) AS hits
            FROM merchant_rules
            """
        ).fetchone()),
        "stories": sorted((s for s in stories if _within(s, dates)), key=lambda s: s["at"]),
        "review": review,
    }


def _today() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def _within(story: dict[str, Any], dates: str) -> bool:
    """这次记账里有没有这段时间的账。复核没挑出错的没有账可看，看是哪天复核的。"""
    return any(day.startswith(dates) for day in [r["day"] for r in story["rows"]] or [story["at"]])


def _recorded(conn: sqlite3.Connection, dates: str) -> dict[str, Any]:
    """
    记进账本的：总数、各入口、各分类、哪个入口进了哪一类各多少笔（links），以及按记进来的先后排好的每一笔 bills：
    [入口下标, 分类下标, 金额, 消费是从 from 那天起第几天, 叫什么, 记进来是第几天]。笔数太多时每 per_dot 笔取一笔。

    账本里有过账的分类都列出来，这段时间没有的是 0 笔，排在最后：月初头几笔账进来时，要有地方可落。
    """
    bills = conn.execute(
        """
        SELECT e.source, e.category_id, e.amount_cents, substr(e.occurred_at, 1, 10) AS day,
               substr(e.created_at, 1, 10) AS booked, COALESCE(NULLIF(e.note, ''), e.merchant) AS name
        FROM expenses e WHERE e.status = 'active' AND e.occurred_at LIKE ? || '%' ORDER BY e.created_at, e.id
        """,
        (dates,),
    ).fetchall()

    def total(rows: list[sqlite3.Row]) -> dict[str, Any]:
        return {"count": len(rows), "yuan": sum(r["amount_cents"] for r in rows) / 100}

    categories = [
        {"id": c["id"], "name": c["name"], "icon": c["icon"], **total([b for b in bills if b["category_id"] == c["id"]])}
        for c in conn.execute(
            "SELECT id, name, icon FROM categories WHERE id IN (SELECT category_id FROM expenses WHERE status = 'active')"
        )
    ]
    categories.sort(key=lambda c: (not c["count"], -c["yuan"], c["id"]))
    place = {c["id"]: i for i, c in enumerate(categories)}
    first = date.fromisoformat(min((b["day"] for b in bills), default=_today()))
    per_dot = max(1, -(-len(bills) // MAX_DOTS))
    return {
        "total": total(bills),
        "sources": [{"key": s, **total([b for b in bills if b["source"] == s])} for s in SOURCES],
        "categories": categories,
        "links": [
            [SOURCES.index(s), place[c], n]
            for (s, c), n in Counter((b["source"], b["category_id"]) for b in bills).items()
        ],
        "from": first.isoformat(),
        "per_dot": per_dot,
        "bills": [
            [SOURCES.index(b["source"]), place[b["category_id"]], b["amount_cents"] / 100,
             (date.fromisoformat(b["day"]) - first).days, b["name"], (date.fromisoformat(b["booked"]) - first).days]
            for b in bills[::per_dot]
        ],
    }


def _recognized(conn: sqlite3.Connection, dates: str) -> dict[str, Any]:
    """识别过多少素材、认出多少行，哪些行没有另记一笔：skipped 是 [入口, 原因, 行数]。"""
    jobs = conn.execute(
        """
        SELECT COUNT(*) AS jobs,
               COALESCE(SUM(CASE WHEN input_type = 'images' THEN json_array_length(files_json) ELSE 0 END), 0) AS images,
               COALESCE(SUM(input_type = 'voice'), 0) AS voices
        FROM inbox_jobs WHERE status = 'done' AND created_at LIKE ? || '%'
        """,
        (dates,),
    ).fetchone()
    rows, skipped = 0, dict[tuple[str, str], int]()
    for r in conn.execute(
        """
        SELECT j.input_type, r.outcome, COUNT(*) AS n
        FROM inbox_rows r JOIN inbox_jobs j ON j.id = r.inbox_job_id
        WHERE json_extract(r.item_json, '$.occurred_at') LIKE ? || '%' GROUP BY j.input_type, r.outcome
        """,
        (dates,),
    ):
        rows += r["n"]
        if r["outcome"] in SKIPPED:
            key = (_job_source(r), SKIPPED[r["outcome"]])
            skipped[key] = skipped.get(key, 0) + r["n"]
    return {"seen": {**dict(jobs), "rows": rows}, "skipped": [[*key, n] for key, n in sorted(skipped.items())]}


def _queue(conn: sqlite3.Connection) -> dict[str, int]:
    """收件箱这会儿的样子：正在识别的、排着队的、没连上 AI 等着再试的、试了很多次都没成的。"""
    n = dict(conn.execute("SELECT status, COUNT(*) FROM inbox_jobs GROUP BY status").fetchall())
    return {
        "working": n.get("processing", 0),
        "waiting": n.get("pending", 0),
        "retrying": n.get("waiting_retry", 0),
        "failed": n.get("failed", 0),
    }


def _job_source(job: sqlite3.Row) -> str:
    return {"images": "ai_image", "voice": "ai_voice"}.get(job["input_type"], "ai_text")


# === 一次记账走过的路 ===
#
# 每次记账是一个 story：谁、什么时候、从哪个入口（kind），以及 rows 里每一行最后去了哪（to）——
# 分类 ID 是进了账本，"held" 是等人点头，其余是没另记一笔的原因（SKIPPED 的值）。day 是哪天花的。
# 每晚复核也是一个 story，kind 是 "review"，由 review.py 给出：它的每一行还有 from，从账本里的哪一类取出来的。


def recent_stories(conn: sqlite3.Connection, dates: str = "") -> list[dict[str, Any]]:
    """
    最近几次记账，旧的在前。给了 dates 就只要有这段时间的账的，免得刚补记了一批旧账，本月的一次也看不到。
    截图和直接记的各占一半，免得手记得勤的人看不到截图是怎么走的。
    """
    jobs = conn.execute(
        """
        SELECT id FROM inbox_jobs WHERE status = 'done' AND id IN (
            SELECT r.inbox_job_id FROM inbox_rows r LEFT JOIN expenses e ON e.id = r.expense_id
            WHERE COALESCE(e.occurred_at, json_extract(r.item_json, '$.occurred_at')) LIKE ? || '%'
        ) ORDER BY id DESC LIMIT ?
        """,
        (dates, RECENT_STORIES),
    )
    batches = [s for r in jobs.fetchall() if (s := _batch(conn, r["id"]))][: RECENT_STORIES // 2]
    singles = conn.execute(
        """
        SELECT id FROM expenses WHERE status != 'deleted' AND source IN ('manual', 'assistant')
          AND (split_of_id IS NULL OR split_of_id = id) AND occurred_at LIKE ? || '%'
        ORDER BY id DESC LIMIT ?
        """,
        (dates, RECENT_STORIES - len(batches)),
    ).fetchall()
    newest_first = batches + [_direct(conn, [r["id"]]) for r in singles]
    return sorted(reversed(newest_first), key=lambda s: s["at"])  # 同一秒里的几次也要按先后排


def news(conn: sqlite3.Connection, cursor: str) -> dict[str, Any]:
    """
    cursor 之后的新动静，网页隔几秒来问一次。cursor 是上一次返回的那个。

    arrived 是刚交上来、还没看完的素材；stories 是记完的。截图一张张识别，同一批可能分几次出现在 stories 里。
    """
    try:
        after_change, after_row, after_job = (int(n) for n in cursor.split("-"))
    except ValueError:
        raise LedgerError("cursor 不对，请重新打开页面")
    conn.execute("BEGIN")
    arrived = conn.execute(
        """
        SELECT j.*, u.name AS who FROM inbox_jobs j JOIN users u ON u.id = j.user_id
        WHERE j.id > ? AND j.status != 'discarded' ORDER BY j.id
        """,
        (after_job,),
    ).fetchall()
    jobs = conn.execute(
        "SELECT DISTINCT inbox_job_id AS id FROM inbox_rows WHERE id > ? ORDER BY id", (after_row,)
    ).fetchall()
    bills = conn.execute(
        """
        SELECT e.id, e.source, e.user_id FROM activity a JOIN expenses e ON e.id = a.expense_id
        WHERE a.id > ? AND a.topic = 'expense' AND a.before_json = '' AND e.status != 'deleted'
          AND (e.split_of_id IS NULL OR e.split_of_id = e.id) ORDER BY a.id
        """,
        (after_change,),
    ).fetchall()
    direct: dict[tuple[str, int], list[int]] = {}  # 同一个人连着记的几笔算一次；导入的不分人，整批算一次
    for b in bills:
        if b["source"] in ("manual", "assistant", "csv_import"):
            direct.setdefault((b["source"], b["user_id"] if b["source"] != "csv_import" else 0), []).append(b["id"])
    return {
        "cursor": _cursor(conn),
        "today": _today(),
        "arrived": [
            {"job": j["id"], "kind": _job_source(j), "who": j["who"], "images": _images(j), "said": _said(j)}
            for j in arrived
        ],
        "stories": [s for r in jobs if (s := _batch(conn, r["id"], after_row))]
        + [_direct(conn, ids) for ids in direct.values()],
        **_queue(conn),
    }


def _cursor(conn: sqlite3.Connection) -> str:
    tables = ("activity", "inbox_rows", "inbox_jobs")
    return "-".join(str(conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {t}").fetchone()[0]) for t in tables)


def _images(job: sqlite3.Row) -> int:
    return len(json.loads(job["files_json"] or "[]")) if job["input_type"] == "images" else 0


def _said(job: sqlite3.Row) -> str:
    """一句话记账时写的那句，或者录音里听出来的原话（还没听完时是空的）。跟着截图一起交的补充说明不算。"""
    return "" if _images(job) else job["raw_text_input"][:60]


def _direct(conn: sqlite3.Connection, bill_ids: list[int]) -> dict[str, Any]:
    """没经过识别、直接记进来的：手记、助理代记，或者一次导入的好几笔。"""
    last = conn.execute(
        "SELECT e.source, e.created_at, u.name FROM expenses e JOIN users u ON u.id = e.user_id WHERE e.id = ?",
        (bill_ids[-1],),
    ).fetchone()
    return {"job": None, "kind": last["source"], "who": last["name"], "at": last["created_at"], "images": 0,
            "said": "", "count": len(bill_ids), "rows": [_bill_row(conn, i) for i in bill_ids[-MAX_STORY_ROWS:]]}


def _batch(conn: sqlite3.Connection, job_id: int, after_row: int = 0) -> dict[str, Any] | None:
    """一次传上来的截图、一段语音，或者一句话。一行都没认出来的不算。checked 是本人核对过才入账的语音。"""
    job = conn.execute(
        "SELECT j.*, u.name AS who FROM inbox_jobs j JOIN users u ON u.id = j.user_id WHERE j.id = ?", (job_id,)
    ).fetchone()
    found = conn.execute(
        "SELECT outcome, item_json, expense_id FROM inbox_rows WHERE inbox_job_id = ? AND id > ? ORDER BY id",
        (job_id, after_row),
    ).fetchall()
    rows = [row for r in found for row in _found_rows(conn, r)]
    if not rows:
        return None
    return {"job": job_id, "kind": _job_source(job), "who": job["who"], "at": job["created_at"],
            "images": _images(job), "said": _said(job), "checked": job["provider_used"] == "voice_confirmed",
            "count": len(rows), "rows": rows[:MAX_STORY_ROWS]}


def _found_rows(conn: sqlite3.Connection, row: sqlite3.Row) -> list[dict[str, Any]]:
    """识别出的一行去了哪。一单里有几类商品的，拆成几笔各去各的分类。"""
    if row["outcome"] in SKIPPED:
        item = json.loads(row["item_json"])
        return [{"name": item["note"] or item["merchant"] or "一笔账", "yuan": item["amount_cents"] / 100,
                 "day": item["occurred_at"][:10], "to": SKIPPED[row["outcome"]]}]
    if not row["expense_id"]:
        return []
    bill = conn.execute("SELECT * FROM expenses WHERE id = ?", (row["expense_id"],)).fetchone()
    return [shown for b in payment_of(conn, bill) if (shown := _bill_row(conn, b["id"]))]


def _bill_row(conn: sqlite3.Connection, expense_id: int) -> dict[str, Any] | None:
    """shop 是记得的那家店，而且就是照记忆归的类。why 是还要人看一眼的原因（review_kind），不用看就是空的。"""
    b = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if b["status"] == "deleted":
        return None
    rule = match_merchant_rule(conn, b["merchant"], b["note"], b["amount_cents"])
    return {
        "name": b["note"] or b["merchant"] or "一笔账",
        "yuan": b["amount_cents"] / 100,
        "day": b["occurred_at"][:10],
        "to": "held" if b["status"] == "pending_confirm" else b["category_id"],
        "shop": b["merchant"] if rule and rule["category_id"] == b["category_id"] else "",
        "why": b["review_kind"] if b["needs_review"] else "",
    }
