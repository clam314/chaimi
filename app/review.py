"""
每晚复核：识别的时候已经归好类的账，晚上再看一遍。谁来做在管理后台里选，存在 admin_prefs 的 review.by：

- assistant（默认）：外部助理按它自己的定时任务来做，见 assistant_skill/references/nightly-review.md。这里只记下哪个助理什么时候来过
- model：到点由这里拿识别模型来做
- off：不看第二遍，只靠识别时的把关

模型复核只看识别模型自己归的类，人定过的一概不动。十足有把握的直接改，拿不准的放进待核对，由人来定。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from app.activity import bill_changes
from app.ai import AIUnavailableError, Finding, review_bills_with_ai
from app.auth import Actor, list_keys
from app.config import Settings
from app.db import CST, Database, now_cst_str
from app.flow import MAX_STORY_ROWS
from app.ledger import match_merchant_rule, money, paid_cents
from app.pipeline import MODEL_ACTOR, always_applies

logger = logging.getLogger("jizhang.review")

REVIEW_ACTOR = Actor("system", "每晚复核")
START = (21, 30)
CHECK_INTERVAL_SECONDS = 300
RETRY_AFTER = timedelta(hours=1)
ABSENT = timedelta(hours=30)  # 每晚来一次的，隔了这么久还没再来，就是漏了一晚
VISIT = timedelta(hours=1)  # 助理来一趟算这么久：这段时间里再来看也是同一趟，动过的账都算这一趟处理的
RECENT = timedelta(days=2)
LOOK_BACK = timedelta(days=7)  # 停了很久才又开，最多往回看这么久，不去翻老账
BILLS_AT_ONCE = 60
MAX_OTHERS = 200
MAX_ASKS = 5  # 一次最多问这么多笔，待核对里堆满了就没人看了
ASKED = "复核时"  # 复核时问的都这样开头，和识别时就拿不准的分得开


class ReviewBusy(Exception):
    """上一次还没做完。"""


class ReviewStopped(Exception):
    """等模型看完的时候，家里人把复核换给了别人或者关掉了，账没有动。"""


def _text(at: datetime) -> str:
    return at.strftime("%Y-%m-%d %H:%M:%S")


def _to_check(conn: sqlite3.Connection, since: str) -> list[dict[str, Any]]:
    """
    since 之后记进来、由识别模型归的类，而且还没有人看过的账。

    自己选的分类、改过的、核对过的、照教过的商户归的，都是人定的；助理记的，它当场就说过归到了哪一类。
    复核自己改过的也不再看，免得改来改去。已经在待核对里的正等着人来定，也不看；问过没人理、问号自动消掉的
    （原因还留着），不再问第二遍。
    """
    rows = conn.execute(
        """
        SELECT * FROM expenses
        WHERE status = 'active' AND needs_review = 0 AND reviewed = 0 AND review_reason = ''
          AND source IN ('ai_image', 'ai_voice', 'ai_text') AND created_at >= ?
          AND id NOT IN (
              SELECT expense_id FROM activity
              WHERE expense_id IS NOT NULL AND at >= ?
                AND (actor_kind = 'user' OR (before_json != '' AND actor_name != ?))
          )
        ORDER BY id
        """,
        (since, since, MODEL_ACTOR.name),
    ).fetchall()

    def by_rule(b: sqlite3.Row) -> bool:
        rule = match_merchant_rule(conn, b["merchant"], b["note"], paid_cents(b))
        return bool(rule and rule["category_id"] == b["category_id"] and always_applies(rule))

    return [dict(b) for b in rows if not by_rule(b)]


def _around(conn: sqlite3.Connection, checking: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """和要复核的账日子挨着的所有账，用来查重。按消费的日子找：对得上的那笔可能前几天就记好了，早就复核过。"""
    if not checking:
        return []
    days = [datetime.fromisoformat(b["occurred_at"]) for b in checking]
    rows = conn.execute(
        "SELECT * FROM expenses WHERE status != 'deleted' AND occurred_at BETWEEN ? AND ? ORDER BY occurred_at DESC, id DESC",
        (_text(min(days) - RECENT), _text(max(days) + RECENT)),
    ).fetchall()
    return [dict(b) for b in rows]


def _may_be_same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """模型说是同一笔钱，也得金额和日子对得上。同一批交上来的、一单拆开的，识别时已经分清楚了。"""
    if b["duplicate_of_id"] == a["id"]:  # 识别时就问过了
        return False
    if a["split_of_id"] or b["split_of_id"] or (a["inbox_job_id"] and a["inbox_job_id"] == b["inbox_job_id"]):
        return False
    if a["id"] == b["id"] or abs(paid_cents(a) - paid_cents(b)) > max(100, paid_cents(a) // 50):
        return False
    return abs(datetime.fromisoformat(a["occurred_at"]) - datetime.fromisoformat(b["occurred_at"])) <= RECENT


class Reviewer:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self.running = False
        self.last_error = ""
        self._failed_at: datetime | None = None
        self._task: asyncio.Task[None] | None = None

    # === 上次什么时候做的。不进账本：恢复备份时，这台服务器上做过什么不该跟着变 ===

    def _read(self) -> dict[str, Any]:
        try:
            saved = json.loads(self.settings.review_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def _note(self, **changed: Any) -> None:
        path = self.settings.review_state_path
        partial = path.with_suffix(".partial")
        try:
            partial.write_text(json.dumps({**self._read(), **changed}, ensure_ascii=False), encoding="utf-8")
            os.replace(partial, path)
        except OSError as exc:  # 账已经复核好了，不能因为没记下时间就算失败
            logger.warning("没能记下复核的时间：%s", exc)

    def assistant_came(self, key_id: int, now: datetime | None = None) -> None:
        """接了几个助理的，各记各的，好知道是谁在做。"""
        now, visits = now or datetime.now(CST), self._visits()
        if visits.get(str(key_id), "") <= _text(now - VISIT):
            self._note(visits={**visits, str(key_id): _text(now)})

    def _visits(self) -> dict[str, str]:
        """密钥 ID -> 上次来复核的时间"""
        return self._read().get("visits") or {}

    def _assistants(self) -> list[dict[str, Any]]:
        """现在接着的每个助理：上次什么时候来复核的，那一趟改了几笔。没来过的 came_at 是空的。"""
        visits, out = self._visits(), []
        with self.db.session() as conn:
            for key in list_keys(conn):
                if key["scope"] != "assistant":
                    continue
                came_at, changed = visits.get(str(key["id"]), ""), 0
                if came_at:
                    changed = conn.execute(
                        """
                        SELECT COUNT(DISTINCT expense_id) FROM activity
                        WHERE actor_kind = 'assistant' AND actor_id = ? AND before_json != '' AND at BETWEEN ? AND ?
                        """,
                        (key["id"], came_at, _text(datetime.fromisoformat(came_at) + VISIT)),
                    ).fetchone()[0]
                out.append(
                    {"id": key["id"], "name": key["name"], "created_at": key["created_at"], "came_at": came_at, "changed": changed}
                )
        return sorted(out, key=lambda a: a["came_at"], reverse=True)

    def switched(self) -> None:
        """换了谁来做：从下一个晚上算起，不要一换就补做。"""
        self.last_error, self._failed_at = "", None
        self._note(switched_at=now_cst_str())

    def status(self) -> dict[str, Any]:
        assistants = self._assistants()
        return {
            "by": self.settings.review_by,
            "time": "{:02d}:{:02d}".format(*START),
            "last": self._read().get("last"),
            "assistants": assistants,
            "error": self.last_error,
            "running": self.running,
            "problem": self._problem(assistants),
        }

    def _problem(self, assistants: list[dict[str, Any]]) -> str:
        """该有人复核却没人做的，说清是怎么回事，后台首页和手机设置页照着提醒。没事、关掉了的是空的。"""
        if self.settings.review_by == "model":
            if not self.settings.ai_models:
                return "每晚复核没有人做：识别模型已经不用了"
            return f"每晚复核上次没做成：{self.last_error}" if self.last_error else ""
        if self.settings.review_by != "assistant":
            return ""
        switched_at = self._read().get("switched_at", "")
        if not assistants:  # 默认就是交给助理，从来没接过助理的人不用一直提醒
            return "每晚复核没有人做：现在没有接助理" if switched_at or self._visits() else ""
        # 刚接上、刚换过来的，先等它一晚。接了几个的，有一个在做就行
        latest = max([switched_at, *(a["came_at"] or a["created_at"] for a in assistants)])
        if latest > _text(datetime.now(CST) - ABSENT):
            return ""
        last = assistants[0]  # 最近来过的排在最前
        if last["came_at"]:
            return f"每晚复核停了：「{last['name']}」{last['came_at'][5:16]} 来过以后，没有助理再来"
        names = "".join(f"「{a['name']}」" for a in assistants)
        return f"每晚复核没有人做：{names}{'都' if len(assistants) > 1 else ''}还没有来过"

    # === 给运转全景看的 ===

    def story(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        """
        现在归它做的那一方上次复核的经过，写成运转全景里的一个 story（见 flow.py）。关掉了、还没做过的是 None。

        rows 里 from 是原来的分类，to 是看完以后的；"held" 是没计入、等人点头，"gone" 是去掉了。why 是拿不准、要问人的原因。
        looked 是看了几笔，助理看了几笔它不说，是 None。
        """
        by_model = self.settings.review_by == "model"
        if by_model:
            last = self._read().get("last")
            if not last:
                return None
            who, at, until, looked = REVIEW_ACTOR, last["at"], "9999", last["looked"]
        else:
            assistants = self._assistants() if self.settings.review_by == "assistant" else []
            if not assistants or not assistants[0]["came_at"]:
                return None
            key = assistants[0]  # 最近来过的排在最前
            who, at, looked = Actor("assistant", key["name"], key["id"]), key["came_at"], None
            until = _text(datetime.fromisoformat(at) + VISIT)
        changed = conn.execute(
            """
            SELECT * FROM activity WHERE topic = 'expense' AND before_json != '' AND undone_at = ''
              AND actor_kind = ? AND (actor_id = ? OR (actor_id IS NULL AND actor_name = ?)) AND at BETWEEN ? AND ?
            ORDER BY id
            """,
            (who.kind, who.ref_id, who.name, at, until),
        ).fetchall()
        rows = [
            {"name": after["note"] or after["merchant"] or "一笔账", "yuan": after["amount_cents"] / 100, "day": after["occurred_at"][:10],
             "from": _place(before), "to": _place(after), "why": ""}
            for bill_id, (before, after) in bill_changes(changed).items()
            if after["status"] == "deleted" or conn.execute(  # 后来删掉的不再演
                "SELECT 1 FROM expenses WHERE id = ? AND status != 'deleted'", (bill_id,)
            ).fetchone()
        ]
        if by_model:  # 只打了问号的没有改账，操作记录里没有，要看账单上还挂着的
            rows += [
                {"name": b["note"] or b["merchant"] or "一笔账", "yuan": b["amount_cents"] / 100, "day": b["occurred_at"][:10],
                 "from": _place(b), "to": _place(b), "why": b["review_kind"]}
                for b in conn.execute(
                    """
                    SELECT * FROM expenses WHERE status = 'active' AND needs_review = 1
                      AND review_reason LIKE ? || '%' AND updated_at >= ? ORDER BY id
                    """,
                    (ASKED, at),
                )
            ]
        return {"job": None, "kind": "review", "who": "识别模型" if by_model else who.name, "at": at, "images": 0, "said": "",
                "looked": looked, "count": len(rows), "rows": rows[:MAX_STORY_ROWS]}

    # === 由识别模型来做 ===

    async def run_if_due(self, now: datetime | None = None) -> bool:
        """每晚到点做一次。到点时关着机的，开机后补上；没做成的，过一小时再试。"""
        if self.settings.review_by != "model" or not self.settings.ai_models or self.running:
            return False
        now = now or datetime.now(CST)
        turn = now.replace(hour=START[0], minute=START[1], second=0, microsecond=0)
        if now < turn:
            turn -= timedelta(days=1)
        saved = self._read()
        last_at = (saved.get("last") or {}).get("at", "")
        if max(last_at, saved.get("switched_at", "")) >= _text(turn):
            return False
        if self._failed_at and now - self._failed_at < RETRY_AFTER:
            return False
        await self.run(max([last_at, *self._visits().values()]))  # 刚从助理换过来的，助理看过的不用再看
        return True

    async def run(self, since: str = "") -> dict[str, Any]:
        """
        复核 since 之后记进来的，不给就看最近两天的。返回看了几笔、改了几笔、问了几笔。

        没做成时抛出 AIUnavailableError，中途不归它做了抛出 ReviewStopped，账都一笔没动。
        """
        if self.running:
            raise ReviewBusy
        self.running = True
        now = datetime.now(CST)
        try:
            done = await self._review(max(since or _text(now - RECENT), _text(now - LOOK_BACK)))
        except ReviewStopped:
            raise
        except Exception as exc:
            self._failed_at = now
            self.last_error = str(exc) if isinstance(exc, AIUnavailableError) else "处理时出了错，详情在服务器日志里"
            raise
        finally:
            self.running = False
        self.last_error, self._failed_at = "", None
        self._note(last={"at": _text(now), **done})  # 开始的时间：做的过程中记进来的，下次再看
        return done

    async def _review(self, since: str) -> dict[str, Any]:
        with self.db.session() as conn:
            categories = [
                dict(r)
                for r in conn.execute("SELECT id, name, ai_hint FROM categories WHERE is_active = 1 ORDER BY sort_order, id")
            ]
            names = {
                table: {r["id"]: r["name"] for r in conn.execute(f"SELECT id, name FROM {table}")}
                for table in ("categories", "users")
            }
            checking = _to_check(conn, since)
            around = _around(conn, checking)

        def shown(b: dict[str, Any]) -> dict[str, Any]:
            words = {k: b[k] for k in ("merchant", "note", "raw_excerpt") if b[k]}
            return {
                "id": b["id"], "time": b["occurred_at"][:16], "who": names["users"][b["user_id"]],
                "amount_yuan": paid_cents(b) / 100, "category": names["categories"][b["category_id"]], **words,
            }

        findings: list[Finding] = []
        provider = ""
        for i in range(0, len(checking), BILLS_AT_ONCE):
            batch = checking[i : i + BILLS_AT_ONCE]
            ids = {b["id"] for b in batch}
            alike = [o for o in around if o["id"] not in ids and any(_may_be_same(b, o) for b in batch)]
            found, provider = await review_bills_with_ai(
                self.settings, [shown(b) for b in batch], [shown(o) for o in alike[:MAX_OTHERS]], categories
            )
            findings += found
        if self.settings.review_by != "model":
            raise ReviewStopped
        return {"by": provider, "looked": len(checking), **self._apply(findings, checking, around, categories)}

    def _apply(
        self, findings: list[Finding], checking: list[dict[str, Any]], around: list[dict[str, Any]], categories: list[dict[str, Any]]
    ) -> dict[str, int]:
        """改分类都在一次操作里，后台能整批撤销。"""
        done = {"fixed": 0, "asked": 0}
        if not findings:
            return done
        category_ids = {c["name"]: c["id"] for c in categories}
        mine = {b["id"]: b for b in checking}
        known = {b["id"]: b for b in around}
        asked: set[int] = set()
        with self.db.session(REVIEW_ACTOR) as conn:

            def unchanged(b: dict[str, Any]) -> bool:
                """等模型的这一会儿没有人动过它。"""
                row = conn.execute("SELECT * FROM expenses WHERE id = ?", (b["id"],)).fetchone()
                return row is not None and dict(row) == b

            def ask(b: dict[str, Any], kind: str, reason: str, duplicate_of: int | None = None) -> None:
                conn.execute(
                    """
                    UPDATE expenses
                    SET needs_review = 1, review_kind = ?, review_reason = ?, duplicate_of_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (kind, reason[:150], duplicate_of, now_cst_str(), b["id"]),
                )
                asked.add(b["id"])
                done["asked"] += 1

            # 先问记重的：它关系到总额，别被名额挤掉；而且对照的那笔这次也可能要改类，改过再问就对不上了
            for f in sorted(findings, key=lambda f: f.verdict != "same"):
                b, twin = mine[f.id], known.get(f.same_as)
                better = category_ids.get(f.category_name)
                if better == b["category_id"]:
                    better = None
                if not unchanged(b):
                    continue
                if f.verdict == "fix":
                    if better:
                        conn.execute(
                            "UPDATE expenses SET category_id = ?, updated_at = ? WHERE id = ?", (better, now_cst_str(), b["id"])
                        )
                        done["fixed"] += 1
                elif done["asked"] >= MAX_ASKS:
                    continue
                elif f.verdict == "ask":
                    if better or f.reason:
                        ask(b, "category", ASKED + (f"觉得更像「{f.category_name}」" if better else "拿不准分类") + _because(f))
                elif twin and twin["id"] not in asked and _may_be_same(b, twin) and unchanged(twin):
                    also = "" if twin["status"] == "pending_confirm" else "，目前两笔都已计入"
                    said = twin["note"] or twin["merchant"] or "另一笔"
                    ask(b, "duplicate", f"{ASKED}觉得和「{said}」{money(paid_cents(twin))} 是同一笔{also}{_because(f)}", twin["id"])
        return done

    # === 每晚自动运行 ===

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_if_due()
            except AIUnavailableError as exc:
                logger.warning("每晚复核没做成，过一小时再试：%s", exc)
            except ReviewStopped:
                logger.info("每晚复核做到一半换了人来做，这次不改账")
            except Exception:
                logger.exception("每晚复核出错，过一小时再试")
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None


def _place(bill: Any) -> int | str:
    """这笔账在全景图上的哪里"""
    return {"pending_confirm": "held", "deleted": "gone"}.get(bill["status"], bill["category_id"])


def _because(finding: Finding) -> str:
    return f"：{finding.reason}" if finding.reason else ""
