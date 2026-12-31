"""
业务规则回归测试：每个用例对应一条“总支出必须算对”的规则。
运行：.venv/bin/python tests/test_business_rules.py
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai, pipeline
from app.ai import ParsedBillItem
from app.api_inbox import MAX_UPLOAD_BYTES
from app.config import AIModel, Settings
from app.db import CST, Database, now_cst_str
from app.ledger import is_family_transfer, is_generic_merchant, merchant_core, merchants_compatible, money
from app.main import create_app

FAKE_MODEL = AIModel("主模型", "gemini", "fake-model", "http://model.test", "fake-key")
PASSWORD = "correct-horse-1"
TODAY = datetime.now(CST).replace(hour=12, minute=0, second=0, microsecond=0)


def at(days_ago: int, hhmm: str) -> str:
    return (TODAY - timedelta(days=days_ago)).strftime(f"%Y-%m-%d {hhmm}:00")


def bill(when: str, yuan: float, merchant: str = "", note: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "occurred_at": when, "amount_yuan": yuan, "tx_type": "expense", "merchant": merchant, "note": note,
        "raw_excerpt": "", "category_name": "日常吃喝", "confidence": "high", **extra,
    }


class Env:
    def __init__(self, app: Any, cfg: Settings, client: httpx.AsyncClient):
        self.app, self.cfg, self.client = app, cfg, client
        self.db: Database = app.state.db
        self.processor = app.state.processor
        self.hdr: dict[str, str] = {}
        self.assistant = {"Authorization": "Bearer test_assistant_tok"}
        self._img = 0

    def restart(self) -> None:
        """改了配置后重启服务，数据保持不变。"""
        self.drop_background_work()
        self.app = create_app(self.cfg)
        self.db, self.processor = self.app.state.db, self.app.state.processor
        self.client._transport = httpx.ASGITransport(app=self.app)

    def drop_background_work(self) -> None:
        for task in self.processor._tasks:
            task.cancel()

    async def sign_in(self, path: str, expect: int = 200, **body: Any) -> dict[str, str]:
        """登录类接口只通过 Cookie 发凭证；这里取出来放进请求头，方便同时扮演好几个人。"""
        r = await self.client.post(f"/api/v1/auth/{path}", json=body)
        self.client.cookies.clear()
        assert r.status_code == expect, f"{path} -> {r.status_code}: {r.text}"
        return {"Authorization": f"Bearer {r.cookies['jz_token']}"} if expect == 200 else {}

    async def join(self, **who: Any) -> dict[str, str]:
        """管理员发链接，对方设好密码。who: name=新成员 或 user_id=已有成员"""
        link = await self.req("POST", "/members/invites", 201, json=who)
        return await self.sign_in("invite/accept", token=link["token"], password="another-pass-9")

    async def req(self, method: str, path: str, expect: int | None = None, **kw: Any) -> Any:
        kw.setdefault("headers", self.hdr)
        r = await self.client.request(method, f"/api/v1{path}", **kw)
        if expect is not None:
            assert r.status_code == expect, f"{method} {path} -> {r.status_code}: {r.text}"
        return r.json()

    async def text(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        with patch("app.ai._call_gemini", return_value={"items": items}):
            return await self.req("POST", "/inbox", json={"text": "一句话", "sync": True})

    async def images(self, *per_image: Any) -> dict[str, Any]:
        """每个参数是一张截图的识别结果；传入异常表示该张识别失败。"""
        files, answers = [], {}
        for result in per_image:
            self._img += 1
            data = f"image-{self._img}".encode()
            answers[data] = result
            files.append(("files", (f"{self._img}.jpg", data, "image/jpeg")))
        with patch("app.ai._call_gemini", side_effect=self.answer_by_image(answers)):
            return await self.req("POST", "/inbox", files=files, data={"sync": "1"})

    @staticmethod
    def answer_by_image(answers: dict[bytes, Any]) -> Any:
        async def fake(_model: Any, _timeout: float, _prompt: str, images: list[tuple[bytes, str]], *_: Any) -> Any:
            result = answers[images[0][0]]
            if isinstance(result, Exception):
                raise result
            return {"items": result}

        return fake

    async def total(self) -> float:
        return (await self.req("GET", "/expenses"))["active_sum_yuan"]

    async def queue(self) -> list[dict[str, Any]]:
        return (await self.req("GET", "/review-queue"))["items"]

    async def manual(self, yuan: float, when: str, **extra: Any) -> dict[str, Any]:
        body = {"amount_yuan": yuan, "category_name": "日常吃喝", "occurred_at": when, **extra}
        return (await self.req("POST", "/expenses", 201, json=body))["expense"]

    async def resolve(self, eid: int, action: str, expect: int = 200, headers: dict[str, str] | None = None, **extra: Any) -> dict[str, Any]:
        return await self.req("POST", f"/expenses/{eid}/resolve", expect, json={"action": action, **extra}, headers=headers or self.hdr)


@asynccontextmanager
async def env(**overrides: Any):
    with tempfile.TemporaryDirectory() as tmp:
        options: dict[str, Any] = dict(
            data_dir=Path(tmp), setup_code="SETUP246", assistant_api_token="test_assistant_tok",
            family_members=["Alice", "小波"], couple_aliases=["老婆", "老公"],
            ai_models=[FAKE_MODEL], ai_problems=[],
        )
        cfg = Settings(**{**options, **overrides})
        cfg.ensure_dirs()
        app = create_app(cfg)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            e = Env(app, cfg, client)
            e.hdr = await e.sign_in("setup", code="setup246", name="Alice", password=PASSWORD)
            yield e
            e.drop_background_work()


# === 去重：不多算，也不少算 ===


async def test_one_sentence_with_equal_amounts_keeps_both():
    async with env() as e:
        r = await e.text([bill(at(0, "09:00"), 15, note="早餐"), bill(at(0, "09:00"), 15, note="停车")])
        assert r["inserted_count"] == 2 and await e.total() == 30


async def test_overlapping_screenshots_dedupe_but_same_image_twins_are_asked():
    async with env() as e:
        row = bill(at(1, "14:32"), 19.6, "麦当劳城东广场...")
        await e.images([row], [bill(at(1, "14:32"), 19.6, "麦当劳(城东广场店)"), bill(at(1, "19:45"), 19.6, "麦当劳")])
        assert await e.total() == 39.2, "重叠行只算一次，晚餐同额另算"
        # 同一张图里两行完全相同：可能真付了两次，不能静默丢，也不能直接多算
        await e.images([bill(at(2, "08:00"), 3, "地铁"), bill(at(2, "08:00"), 3, "地铁")])
        q = await e.queue()
        assert len(q) == 1 and q[0]["review_kind"] == "duplicate" and await e.total() == 42.2
        # 下一张重叠截图又拍到这两行：都应对上号，不再新增
        r = await e.images([bill(at(2, "08:00"), 3, "地铁"), bill(at(2, "08:00"), 3, "地铁")])
        assert r["skipped_overlap"] == 2 and r["inserted_count"] == 0


async def test_edited_or_discarded_rows_do_not_come_back():
    async with env() as e:
        rows = [bill(at(3, "10:00"), 60, "某某店"), bill(at(3, "11:00"), 500, "转账给王某", tx_type="transfer")]
        await e.images(rows)
        held = [x for x in await e.queue() if x["review_kind"] == "transfer"][0]
        await e.resolve(held["id"], "discard")
        kept = (await e.req("GET", "/expenses"))["expenses"][0]
        await e.req("PATCH", f"/expenses/{kept['id']}", 200, json={"merchant": "改过名的店", "amount_yuan": 58, "user_name": "小波"})
        r = await e.images(rows)
        assert r["skipped_overlap"] == 2 and r["inserted_count"] == 0 and await e.total() == 58


async def test_hand_records_of_every_kind_block_double_counting():
    async with env() as e:
        await e.text([bill(at(0, "09:00"), 89, note="插排")])
        r = await e.images([bill(at(0, "08:50"), 89, "淘宝", note="公牛插排")])
        assert r["flagged_review"] == 1 and await e.total() == 89
        dup = (await e.queue())[0]
        assert dup["duplicate_target"]["note"] == "插排"
        await e.resolve(dup["id"], "merge_into_existing")
        kept = (await e.req("GET", "/expenses"))["expenses"]
        assert len(kept) == 1 and kept[0]["merchant"] == "淘宝" and kept[0]["occurred_at"] == at(0, "08:50")


async def test_one_hand_record_offsets_only_the_nearest_screenshot_row():
    async with env() as e:
        lunch = await e.manual(19.6, at(1, "12:20"))
        await e.images([bill(at(1, "19:45"), 19.6, "麦当劳"), bill(at(1, "12:18"), 19.6, "麦当劳")])
        q = await e.queue()
        assert len(q) == 1 and q[0]["occurred_at"] == at(1, "12:18") and q[0]["duplicate_of_id"] == lunch["id"]
        assert await e.total() == 39.2


async def test_order_page_and_bill_list_are_the_same_purchase():
    async with env() as e:
        await e.images([bill(at(1, "20:01"), 63.9, "拼多多平台商户", confidence="low")])
        await e.images([bill(at(1, "20:00"), 63.9, "某某旗舰店", note="猫砂", category_name="居家百货")])
        held = [x for x in await e.queue() if x["review_kind"] == "duplicate"][0]
        assert await e.total() == 63.9
        await e.resolve(held["id"], "merge_into_existing")
        kept = (await e.req("GET", "/expenses"))["expenses"][0]
        assert kept["note"] == "猫砂" and kept["category_name"] == "居家百货" and not kept["needs_review"]
        # 两家不同的店，几分钟内刚好同额：各算各的
        await e.images([bill(at(5, "12:00"), 20, "瑞幸咖啡")])
        r = await e.images([bill(at(5, "12:05"), 20, "全家便利店")])
        assert r["flagged_review"] == 0


async def test_manual_after_screenshot_warns_without_blocking():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 35, "便利店")])
        exp = await e.manual(35, at(0, "12:00"))
        assert exp["status"] == "active" and exp["possible_duplicates"][0]["merchant"] == "便利店"


async def test_reused_request_id_never_loses_a_bill():
    """助理换个对话可能又从 1 开始编号。撞上以前的要报错，不能回“成功”却没记上。"""
    async with env() as e:
        one = {"request_id": "chat-1", "amount_yuan": 12, "category_name": "日常吃喝", "note": "早餐", "user_name": "Alice"}

        async def send(*items: dict[str, Any], expect: int = 201) -> Any:
            return await e.req("POST", "/expenses", expect, headers=e.assistant, json={"items": list(items)})

        twin = {**one, "request_id": "chat-2"}
        first = (await send(one, twin))["expenses"]
        again = (await send(one, twin))["expenses"]
        assert [x["id"] for x in again] == [x["id"] for x in first] and await e.total() == 24, "原样重发不会记成两笔"
        assert not again[0]["possible_duplicates"] and not again[1]["possible_duplicates"], "重发时的回答和第一次一样"
        for other in ({"amount_yuan": 35}, {"note": "打车"}, {"category_name": "车与交通"}, {"user_name": "小波"}, {"occurred_at": at(3, "08:00")}):
            r = await send({"amount_yuan": 7, "category_name": "孩子"}, {**one, **other}, expect=409)
            assert "chat-1" in r["error"] and "早餐" in r["error"], other
        assert await e.total() == 24, "有一笔不对，整批都不记"
        await e.req("DELETE", f"/expenses/{first[0]['id']}", 200)
        assert "删掉" in (await send(one, expect=409))["error"], "已经删掉的不能当作记好了"
        # 昨天用过的编号，今天一模一样的早餐是另一笔
        with e.db.session() as conn:
            conn.execute("UPDATE expenses SET created_at = ?, occurred_at = ? WHERE external_id = 'chat-2'", (at(1, "08:00"), at(1, "08:00")))
        await send(twin, expect=409)
        # 一句话快记也一样
        with patch("app.ai._call_gemini", return_value={"items": []}):
            await e.req("POST", "/inbox", 200, json={"text": "停车 10", "request_id": "t1", "sync": True})
            await e.req("POST", "/inbox", 409, json={"text": "打车 9", "request_id": "t1", "sync": True})


async def test_wrong_search_terms_are_errors_not_zero():
    """名字或日期写错时，回 0 笔会让助理告诉家里人“这个月没花钱”。"""
    async with env() as e:
        await e.manual(30, at(0, "12:00"), user_name="Alice")
        today, find = at(0, "12:00")[:10], lambda expect=200, **q: e.req("GET", "/expenses", expect, headers=e.assistant, params=q)
        for wrong in ({"user_name": "Carol"}, {"category_name": "吃饭"}, {"from": "昨天"}, {"to": "2026-11-1"}, {"status": "removed"}):
            assert (await find(400, **wrong))["error"], wrong
        assert "Alice" in (await find(400, user_name="Carol"))["error"], "说清楚能选谁"
        for q in ({"user_name": "alice"}, {"category_name": "吃喝"}, {"from": today, "to": today}, {"from": f"{today}T00:00", "to": f"{today} 12:00:00"}):
            assert (await find(**q))["active_sum_yuan"] == 30, q
        assert (await find(user_name="小波"))["total_count"] == 0 and (await find(category_id="0"))["total_count"] == 0
        # 停用的分类和成员，旧账照样查得到
        with e.db.session() as conn:
            conn.execute("UPDATE categories SET is_active = 0 WHERE name = '日常吃喝'")
            conn.execute("UPDATE users SET disabled_at = ? WHERE name = 'Alice'", (now_cst_str(),))
        assert (await find(user_name="Alice", category_name="日常吃喝"))["active_sum_yuan"] == 30


async def test_times_with_a_timezone_become_beijing_time():
    async with env() as e:
        for sent, stored in (
            ("2026-11-02T18:30:00Z", "2026-11-03 02:30:00"), ("2026-11-02T18:30:00.123+00:00", "2026-11-03 02:30:00"),
            ("2026-11-03T08:00:00+08:00", "2026-11-03 08:00:00"), ("2026-11-03T08:00", "2026-11-03 08:00:00"),
        ):
            assert (await e.manual(1, sent))["occurred_at"] == stored, sent
        for wrong in ("2026-11-03T08:00:00+99:00", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59-01:00"):
            await e.req("POST", "/expenses", 400, json={"amount_yuan": 1, "category_name": "孩子", "occurred_at": wrong})


# === 删除 / 恢复 / 裁决 ===


async def test_deleting_the_original_releases_the_held_duplicate():
    async with env() as e:
        orig = await e.manual(88, at(1, "10:00"))
        await e.images([bill(at(1, "10:20"), 88, "童装店")])
        held = (await e.queue())[0]
        await e.req("DELETE", f"/expenses/{orig['id']}", 200)
        assert await e.total() == 88, "两头都落空会丢掉这笔支出"
        await e.req("POST", f"/expenses/{orig['id']}/restore", 200)
        assert await e.total() == 88, "撤销删除后重复项应重新挂起"
        await e.resolve(held["id"], "merge_into_existing", target_expense_id=held["id"], expect=400)


async def test_restore_returns_to_previous_state_and_deleted_cannot_be_confirmed():
    async with env() as e:
        await e.images([bill(at(1, "10:00"), 900, "转账给李某", tx_type="transfer")])
        held = (await e.queue())[0]
        await e.req("DELETE", f"/expenses/{held['id']}", 200)
        await e.resolve(held["id"], "confirm", expect=409)
        await e.req("POST", f"/expenses/{held['id']}/restore", 200)
        assert await e.total() == 0 and (await e.queue())[0]["status"] == "pending_confirm"
        r = await e.resolve(held["id"], "update", occurred_at=at(9, "10:00"), user_name="小波")
        assert r["expense"]["occurred_at"] == at(9, "10:00") and r["expense"]["user_name"] == "小波"


async def test_editing_never_sneaks_a_bill_into_the_total():
    async with env() as e:
        mine = await e.manual(50, at(1, "12:00"), note="午饭")
        await e.images([bill(at(1, "12:05"), 50, "面馆")])
        [held] = await e.queue()
        r = await e.req("PATCH", f"/expenses/{held['id']}", 200, json={"note": "牛肉面", "needs_review": False})
        assert r["expense"]["status"] == "pending_confirm" and await e.total() == 50, "改个备注不等于同意计入"

        # 一个人删掉之后，另一个人在没刷新的页面上改了它
        await e.req("DELETE", f"/expenses/{mine['id']}", 200)
        await e.req("PATCH", f"/expenses/{mine['id']}", 409, json={"note": "午饭和水果"})
        assert await e.total() == 50 and (await e.queue())[0]["review_kind"] == "released", "删掉的没有悄悄回来"
        await e.req("PATCH", f"/expenses/{mine['id']}", 200, json={"status": "active"})
        assert await e.total() == 50, "明说要恢复时，因它放行的那笔重新挂起"

        r = await e.req("PATCH", f"/expenses/{held['id']}", 200, json={"status": "active"})
        assert await e.total() == 100 and not r["expense"]["needs_review"], "明说了计入，就不再问"
        assert r["expense"]["review_reason"] == "", "也不能还写着暂未计入"


async def test_nonsense_is_refused_with_a_reason():
    async with env() as e:
        for wrong in (
            {"amount_yuan": 10_000_001}, {"amount_cents": 10**12}, {"amount_yuan": "1" * 30},
            {"paid_yuan": 13800138000, "refunded_yuan": 1},
        ):
            await e.req("POST", "/expenses", 400, json={"category_name": "日常吃喝", **wrong})
        most = await e.manual(9_999_999.99, at(0, "10:00"))
        path = f"/expenses/{most['id']}"
        assert "1000 万" in (await e.req("PATCH", path, 400, json={"amount_yuan": 13800138000}))["error"]
        for when in ("0026-12-25 10:00", "2062-12-25"):  # 年份只敲了 26；26 敲成了 62
            assert "年份" in (await e.req("PATCH", path, 400, json={"occurred_at": when}))["error"]
        await e.req("PATCH", path, 400, json={"status": ["active"]})
        assert await e.total() == 9_999_999.99
        await e.req("DELETE", f"/expenses/{10**20}", 400)
        r = await e.req("PATCH", path, 400, content=r'{"note": "早餐\ud83c"}')
        assert "坏掉的字符" in r["error"], "半个 emoji 存不进数据库"
        await e.req("GET", "/stats/monthly?month=0000-01", 400)


# === 退款 ===


async def test_refund_takes_counted_purchase_out_of_total():
    async with env() as e:
        await e.images([bill(at(9, "10:00"), 199, "拼多多平台商户"), bill(at(8, "10:00"), 40, "拼多多平台商户")])
        refund = bill(at(2, "15:00"), 199, "拼多多退款", tx_type="refund")
        r = await e.images([refund])
        assert r["refunds_matched"] == 1 and await e.total() == 40
        held = (await e.queue())[0]
        assert held["review_kind"] == "refund" and held["amount_yuan"] == 199
        await e.resolve(held["id"], "confirm")
        assert await e.total() == 239, "用户说其实没退"
        await e.images([refund, bill(at(2, "16:00"), 5, "早餐铺")])
        assert await e.total() == 244, "同一条退款再次拍到时不重复追问"


# === 商户规则 ===


async def test_builtin_brand_rule_yields_to_specific_item():
    async with env() as e:
        await e.images([
            bill(at(1, "10:00"), 300, "山姆会员商店", note="奶粉", category_name="孩子"),
            bill(at(1, "11:00"), 200.5, "山姆会员商店", category_name="居家百货", confidence="low"),
            bill(at(1, "12:00"), 12, "某某物业管理有限公司", note="物业费", category_name="固定账单"),
        ])
        got = {x["amount_yuan"]: (x["category_name"], x["note"]) for x in (await e.req("GET", "/expenses"))["expenses"]}
        assert got[300] == ("孩子", "奶粉")
        assert got[200.5] == ("日常吃喝", "山姆采购")
        assert got[12][0] == "车与交通", "小额物业=停车费，带金额区间的内置规则始终生效"


async def test_rule_learned_from_small_payee_does_not_wave_through_large_transfer():
    async with env() as e:
        await e.images([bill(at(3, "08:00"), 26, "二维码收款-向(*强)付款", confidence="low")])
        r = await e.resolve((await e.queue())[0]["id"], "update", note="买菜", save_merchant_rule=True)
        assert r["saved_merchant_rule_id"]
        r = await e.images([
            bill(at(2, "08:00"), 31.5, "(*强)", confidence="low"),
            bill(at(2, "09:00"), 5000, "转账给(*强)", tx_type="transfer", confidence="low"),
        ])
        assert r["flagged_review"] == 1 and await e.total() == 57.5
        big = (await e.queue())[0]
        await e.resolve(big["id"], "update", category_name="孩子", note="学费", save_merchant_rule=True)
        r = await e.images([bill(at(1, "09:00"), 5000, "转账给(*强)", tx_type="transfer", confidence="low")])
        assert r["flagged_review"] == 0, "确认过大额后，同量级不再追问"


async def test_platforms_can_never_become_rules():
    async with env() as e:
        for name in ("拼多多", "拼多多平台商户", "京东商城", "微信转账", "二维码收款", "强"):
            await e.req("POST", "/merchant-rules", 400, json={"pattern": name, "category_name": "居家百货"})
        exp = await e.manual(10, at(0, "10:00"), merchant="美团平台商户")
        r = await e.req("PATCH", f"/expenses/{exp['id']}", 200, json={"save_merchant_rule": True})
        assert r["saved_merchant_rule_id"] is None
        a = await e.req("POST", "/merchant-rules", 201, json={"pattern": "李老师", "category_name": "孩子"})
        b = await e.req("POST", "/merchant-rules", 201, json={"pattern": "李老师", "category_name": "数码与自我"})
        assert a["id"] == b["id"], "同关键词覆盖而不是并存两条矛盾规则"


def test_merchant_helpers():
    assert merchant_core("二维码收款-向(*强)付款") == merchant_core("扫二维码付款-给（*强）") == "(*强)"
    assert merchant_core("转账给王某") == "王某" and merchant_core("向阳便利店") == "向阳便利店"
    assert not merchants_compatible("中国移动", "中国电信") and not merchants_compatible("(*强)", "(*明)")
    assert is_generic_merchant("京东商城平台商户") and not is_generic_merchant("京东-公牛旗舰店")
    assert is_family_transfer("转账给老婆", ["老婆"]) and not is_family_transfer("转账给李老师", ["老婆"])


# === 收件箱可靠性 ===


async def test_partial_failure_only_retries_failed_images():
    async with env() as e:
        r = await e.images([bill(at(1, "10:00"), 10, "甲店")], RuntimeError("boom"), [bill(at(1, "11:00"), 20, "乙店")])
        assert r["status"] == "waiting_retry" and await e.total() == 30, "成功的图片先入账"
        rows = (await e.req("GET", "/expenses"))["expenses"]
        assert rows[0]["image_url"] != rows[1]["image_url"], "每笔账单关联到自己的原图"
        seen: list[bytes] = []

        async def only_failed(_m: Any, _t: float, _p: str, images: list[tuple[bytes, str]], *_: Any) -> Any:
            seen.append(images[0][0])
            return {"items": [bill(at(1, "12:00"), 5, "丙店")]}

        with patch("app.ai._call_gemini", side_effect=only_failed):
            r = await e.req("POST", f"/inbox/{r['job_id']}/retry", 200)
        assert r["status"] == "done" and seen == [b"image-2"] and await e.total() == 35
        job = (await e.req("GET", "/inbox/recent"))["jobs"][0]
        assert job["summary"]["inserted_count"] == 3


async def test_interrupted_job_recovers_on_restart_and_backoff_never_strands():
    async with env() as e:
        with patch("app.ai._call_gemini", side_effect=RuntimeError("down")):
            jid = (await e.req("POST", "/inbox", json={"text": "停车 10", "sync": True}))["job_id"]
        with e.db.session() as conn:
            conn.execute("UPDATE inbox_jobs SET status = 'processing', retry_count = 25 WHERE id = ?", (jid,))
        assert e.processor.recover_interrupted_jobs() == 1
        with patch("app.ai._call_gemini", return_value={"items": [bill(at(0, "10:00"), 10, note="停车")]}):
            assert await e.processor.retry_pending_jobs_once() == 1
        assert await e.total() == 10


async def test_one_image_that_cannot_be_saved_does_not_hold_up_the_rest():
    async with env() as e:
        first, second = [bill(at(1, "10:00"), 10, "甲店")], [bill(at(1, "11:00"), 20, "乙店")]
        real = pipeline.ingest_parsed_items

        def full_disk(conn: Any, cfg: Any, job: Any, index: Any, items: Any) -> Any:
            done = real(conn, cfg, job, index, items)
            if index == 0:
                raise sqlite3.OperationalError("database or disk is full")
            return done

        with patch("app.pipeline.ingest_parsed_items", side_effect=full_disk):
            r = await e.images(first, second)
        assert r["status"] == "waiting_retry" and r["inserted_count"] == 1 and await e.total() == 20
        with patch("app.ai._call_gemini", return_value={"items": first}) as asked:
            r = await e.req("POST", f"/inbox/{r['job_id']}/retry", 200)
        assert r["status"] == "done" and asked.call_count == 1 and await e.total() == 30, "只补没存成的那张"


async def test_job_nobody_is_working_on_goes_back_to_the_queue():
    async with env() as e:
        with patch("app.ai._call_gemini", side_effect=RuntimeError("down")):
            for n in (1, 2):
                await e.req("POST", "/inbox", 200, json={"text": f"停车 {n}", "sync": True})
        real, tried = e.processor._recognize, []

        async def fails_once(job: Any, *rest: Any) -> Any:
            tried.append(job["id"])
            if len(tried) == 1:
                raise sqlite3.OperationalError("database or disk is full")
            assert e.processor.recover_interrupted_jobs() == 1, "只放回没人管的那份，正在识别的不动"
            return await real(job, *rest)

        with patch("app.ai._call_gemini", return_value={"items": [bill(at(0, "10:00"), 10, note="停车")]}):
            with patch.object(e.processor, "_recognize", fails_once):
                assert await e.processor.retry_pending_jobs_once(ignore_backoff=True) == 1, "前一份出错，后面的照常"
            with e.db.session() as conn:
                conn.execute("UPDATE inbox_jobs SET status = 'processing' WHERE id = ?", (tried[0],))
            assert await e.processor.retry_pending_jobs_once() == 1, "没重启服务也不会一直写着识别中"
        assert await e.total() == 20 and (await e.req("GET", "/meta"))["counts"]["waiting_inbox_count"] == 0


async def test_order_number_read_as_an_amount_only_skips_that_row():
    async with env() as e:
        r = await e.images([
            bill(at(0, "10:00"), 2.0e19, "某某超市"), bill(at(0, "11:00"), 12, "面馆"),
            bill(at(0, "12:00"), "¥1,234.50", "家电城"),
        ])
        assert r["status"] == "done" and r["inserted_count"] == 2 and await e.total() == 1246.5


async def test_oversized_image_is_refused_before_anything_is_stored():
    async with env() as e:
        shots = [b"fine", b"x" * (MAX_UPLOAD_BYTES + 1)]
        await e.req("POST", "/inbox", 413, files=[("files", (f"{i}.jpg", s, "image/jpeg")) for i, s in enumerate(shots)])
        assert not [p for p in e.cfg.uploads_dir.rglob("*") if p.is_file()], "不能留下没有哪条记录认得的图"


async def test_network_retry_makes_one_job_and_jobs_can_be_discarded():
    async with env() as e:
        with patch("app.ai._call_gemini", side_effect=RuntimeError("down")):
            r = await e.req("POST", "/inbox", json={"text": "停车 10", "sync": True, "request_id": "t1"})
            again = await e.req("POST", "/inbox", json={"text": "停车 10", "sync": True, "request_id": "t1"})
        assert r["status"] == "waiting_retry" and again["job_id"] == r["job_id"], "网络重试不产生两条任务"
        await e.req("POST", f"/inbox/{r['job_id']}/discard", 200)
        assert (await e.req("GET", "/meta"))["counts"]["waiting_inbox_count"] == 0


async def test_unreadable_image_can_be_uploaded_again():
    async with env() as e:
        up = {"files": [("files", ("x.jpg", b"same-bytes", "image/jpeg"))], "data": {"sync": "1"}}
        with patch("app.ai._call_gemini", return_value={"items": []}):
            assert (await e.req("POST", "/inbox", **up))["inserted_count"] == 0
        with patch("app.ai._call_gemini", return_value={"items": [bill(at(0, "10:00"), 9, "店")]}):
            assert (await e.req("POST", "/inbox", **up))["inserted_count"] == 1
        assert (await e.req("POST", "/inbox", **up))["status"] == "duplicate_file_skipped"


def test_ai_output_normalization_and_error_text():
    cats = {"日常吃喝", "孩子"}
    items = ai.normalize_parsed_items(
        [
            bill("2026-12-30 20:15:00", 10), bill("2026-01-02", 11), bill("乱写", 12),
            bill("2026-01-02 08:00", 13, category_name="不存在"), "垃圾",
        ],
        "2026-01-03 09:00:00", cats, "日常吃喝",
    )
    assert [i.occurred_at for i in items] == [
        "2025-12-30 20:15:00", "2026-01-02 09:00:00", "2026-01-03 09:00:00", "2026-01-02 08:00:00",
    ]
    assert [i.has_clock for i in items] == [True, False, False, True]
    assert items[3].confidence == "low", "分类不存在时要留问号"
    odd = [bill("2032-02-29 10:00:00", "38.5元"), bill("0026-02-09 10:00:00", "￥1,234"), bill("2028-02-09", 5, note="早餐\ud83c")]
    items = ai.normalize_parsed_items(odd, "2028-02-10 09:00:00", cats, "日常吃喝")
    assert [i.amount_cents for i in items] == [3850, 123400, 500]
    assert [i.occurred_at[:10] for i in items] == ["2028-02-10", "2028-02-10", "2028-02-09"], "说不准的日子按提交那天"
    assert items[2].note == "早餐", "半个 emoji 存不进数据库"
    req = httpx.Request("POST", "https://example.invalid/v1?key=SECRET")
    err = httpx.HTTPStatusError("SECRET in url", request=req, response=httpx.Response(400, request=req))
    assert "SECRET" not in ai.describe_ai_error(err)
    for broken in (httpx.ConnectError("no route"), KeyError("choices")):
        assert type(broken).__name__ not in ai.describe_ai_error(broken), "家里人看不懂程序里的名字"
    assert money(123456) == "¥1,234.56"


# === 核对队列与统计口径 ===


async def test_only_category_doubts_expire():
    async with env() as e:
        await e.images([bill(at(1, "08:00"), 26, "向(*强)付款", confidence="low")])
        old = await e.manual(9, at(200, "10:00"))
        await e.req("PATCH", f"/expenses/{old['id']}", 200, json={"needs_review": True})
        with e.db.session() as conn:
            conn.execute("UPDATE expenses SET created_at = '2020-01-01 00:00:00'")
        assert len(await e.queue()) == 2, "刚打的问号不能因为账单旧就立刻消失"
        with e.db.session() as conn:
            conn.execute("UPDATE expenses SET updated_at = '2020-01-01 00:00:00'")
            conn.execute("UPDATE expenses SET review_kind = 'duplicate' WHERE id = ?", (old["id"],))
        assert [x["id"] for x in await e.queue()] == [old["id"]], "疑似重复不会过期作废"


async def test_nightly_review_sees_backfilled_old_bills():
    async with env() as e:
        await e.images([bill(at(8, "10:00"), 70, "上周的店")])
        r = await e.req("GET", "/review-queue?recent_days=2", headers=e.assistant)
        assert [x["merchant"] for x in r["recent_active_expenses"]] == ["上周的店"]


async def test_keyword_is_taken_literally():
    async with env() as e:
        await e.manual(10, at(0, "09:00"), note="会员 50% 折扣")
        await e.manual(20, at(0, "09:00"), note="USB 线", merchant="数码_小店")
        for word, found in (("%", [10]), ("_", [20]), ("usb", [20]), ("日常", [20, 10]), ("折扣日常", [])):
            r = await e.req("GET", "/expenses", 200, params={"keyword": word})
            assert [x["amount_yuan"] for x in r["expenses"]] == found, word


async def test_stats_compare_same_span_and_show_pending():
    from app.main import _same_span_end

    now = datetime(2026, 3, 31, 9, 0, tzinfo=CST)
    assert _same_span_end("2026-03", "2026-02", now) == "2026-02-28"
    assert _same_span_end("2026-02", "2026-01", now) is None
    assert _same_span_end("2026", "2025", now) == "2025-03-31"
    assert _same_span_end("2028", "2027", datetime(2028, 2, 29, tzinfo=CST)) == "2027-02-28"
    assert _same_span_end("2027-01", "2026-12", datetime(2027, 1, 1, tzinfo=CST)) == "2026-12-01"
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 800, "转账给某人", tx_type="transfer")])
        s = await e.req("GET", "/stats/monthly", 200)
        assert s["is_partial"] and s["pending_count"] == 1 and s["pending_yuan"] == 800 and s["total_yuan"] == 0
        await e.req("GET", "/stats/monthly?month=2026-13", 400)


async def test_stats_trend_and_averages_start_from_the_first_bill():
    from app.main import _trend

    async with env() as e:
        await e.manual(100, "2025-04-10 12:00:00")
        await e.manual(40, "2025-05-10 12:00:00", note="午饭")
        await e.manual(460, "2025-05-20 18:00:00", note="电费")
        may = await e.req("GET", "/stats/monthly?month=2025-05", 200)
        assert len(may["series"]) == 31 and [d["key"] for d in may["series"] if d["count"]] == ["2025-05-10", "2025-05-20"]
        assert (may["structure"]["days"], may["structure"]["daily_avg_yuan"]) == (31, round(500 / 31, 2))
        assert may["by_category"][0]["diff_yuan"] == 400
        year = await e.req("GET", "/stats/monthly?month=2025", 200)
        assert [m["amount_yuan"] for m in year["series"][2:6]] == [0, 100, 500, 0] and len(year["series"]) == 12
        assert (year["structure"]["days"], year["structure"]["bucket_avg_yuan"]) == (266, round(600 / 9, 2)), "4 月 10 日才开始记账"

        with e.db.session() as conn:
            today = date(2025, 7, 3)
            series, days, months = _trend(conn, "2025", today)
            assert (days, months) == (85, 4) and [m["is_future"] for m in series[5:9]] == [False, False, True, True]
            assert _trend(conn, "2025-04", today)[1:] == (21, 21) and _trend(conn, "2025-07", today)[1:] == (3, 3)


async def test_stats_big_spending_follows_the_category():
    async with env() as e:
        await e.manual(40, "2025-05-10 12:00:00")
        await e.manual(300, "2025-05-11 12:00:00")
        await e.manual(59, "2025-05-12 12:00:00", note="话费", category_name="固定账单")

        async def structure() -> dict[str, Any]:
            return (await e.req("GET", "/stats/monthly?month=2025-05", 200))["structure"]

        s = await structure()
        assert (s["everyday_yuan"], s["major_yuan"], s["major_count"]) == (40, 359, 2), "满 300 的和固定账单都不算日常"
        assert (s["fixed_category"], s["major_threshold_yuan"]) == ("固定账单", 300)
        fixed = next(c["id"] for c in (await e.req("GET", "/meta"))["categories"] if c["name"] == "固定账单")
        await e.req("PATCH", f"/categories/{fixed}", 200, json={"name": "房子"})
        s = await structure()
        assert (s["fixed_category"], s["major_yuan"]) == ("", 300), "改名以后不知道它还是不是固定账单，只看金额"


async def test_reclassify_previews_then_applies_and_can_be_undone():
    async with env() as e:
        exp = await e.manual(30, at(0, "10:00"), note="猫砂")
        answer = {"mappings": [{"id": exp["id"], "category_name": "居家百货"}, {"id": 999, "category_name": "孩子"}]}
        with patch("app.ai._call_gemini", return_value=answer):
            p = await e.req("POST", "/categories/reclassify", 200, json={})
        assert len(p["changes"]) == 1
        assert (await e.req("GET", "/expenses"))["expenses"][0]["category_name"] == "日常吃喝", "预览不落库"
        r = await e.req("POST", "/categories/reclassify", 200, json={"apply": p["changes"]})
        assert r["changed_count"] == 1
        c = p["changes"][0]
        undo = [{"id": c["id"], "from_category_id": c["to_category_id"], "to_category_id": c["from_category_id"]}]
        await e.req("POST", "/categories/reclassify", 200, json={"apply": undo})
        assert (await e.req("GET", "/expenses"))["expenses"][0]["category_name"] == "日常吃喝"


# === 身份与输入校验 ===


async def test_member_attribution_and_validation():
    async with env() as e:
        ok = {"amount_yuan": 1, "category_name": "孩子"}
        for name in ("小波".encode(), b"%E5%B0%8F%E6%B3%A2"):
            r = await e.req("POST", "/expenses", 201, headers={**e.assistant, "X-User-Name": name}, json=ok)
            assert r["expense"]["user_name"] == "小波"
        await e.req("POST", "/expenses", 400, headers=e.assistant, json={**ok, "user_name": "不存在"})
        await e.req("POST", "/expenses", 400, headers={**e.assistant, "X-User-Name": "nobody"}, json=ok)
        for bad in ({"amount_cents": -5}, {"amount_yuan": "inf"}, {"occurred_at": "abc"}, {"category_id": "x"}):
            await e.req("POST", "/expenses", 400, json={**ok, **bad})
        await e.req("POST", "/categories", 409, json={"name": "孩子"})
        # 图标和名称会显示给全家看，不能塞进一大段东西
        for bad in ({"name": ""}, {"name": "长" * 21}, {"name": "宠物", "icon": "<img src=x onerror=alert(1)>"}):
            await e.req("POST", "/categories", 400, json=bad)
        cat = (await e.req("POST", "/categories", 201, json={"name": "宠物", "icon": "👨‍👩‍👧‍👦"}))["id"]
        await e.req("PATCH", f"/categories/{cat}", 400, json={"icon": "<img src=x onerror=alert(1)>"})
        await e.req("PATCH", f"/categories/{cat}", 200, json={"icon": "🐱"})


def test_old_database_is_upgraded_in_place():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "old.db"
        db = Database(path)
        db.init_and_seed(["Alice"], [])
        now = now_cst_str()
        conn = sqlite3.connect(path)
        for obj in ("INDEX idx_expenses_bill_key", "INDEX idx_inbox_request_id", "INDEX idx_expenses_user_paid",
                    "TRIGGER trg_expense_created", "TRIGGER trg_expense_changed"):
            conn.execute(f"DROP {obj}")
        for table, col in (
            ("merchant_rules", "origin"), ("inbox_jobs", "request_id"), ("inbox_jobs", "result_json"),
            ("expenses", "review_kind"), ("expenses", "bill_key"), ("expenses", "refund_at"),
            ("expenses", "status_before_delete"), ("expenses", "refunded_cents"),
        ):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        conn.execute("ALTER TABLE expenses RENAME COLUMN reviewed TO reviewed_by_muse")
        ins = (
            "INSERT INTO expenses (user_id, amount_cents, occurred_at, category_id, source, status, needs_review,"
            " review_reason, duplicate_of_id, merchant, created_at, updated_at) VALUES (1, 500, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        t = "2026-01-01 01:02:03"
        conn.execute(ins, (t, "csv_import", "active", 0, "", None, "", now, now))
        conn.execute(ins, (t, "csv_import", "active", 0, "历史账单疑似手抖连点重复（相隔 1 秒）", 1, "", now, now))
        conn.execute(ins, (t, "ai_image", "pending_confirm", 1, "大额", None, "转账给某人", now, now))
        conn.execute(ins, (t, "muse", "active", 0, "", None, "", now, now))
        conn.commit()
        conn.close()
        db.init_and_seed(["Alice"], [])
        db.init_and_seed(["Alice"], [])  # 重复启动应幂等
        with db.session() as c:
            rows = c.execute("SELECT needs_review, review_kind, bill_key FROM expenses ORDER BY id").fetchall()
            assert [tuple(r)[:2] for r in rows] == [(0, ""), (1, "duplicate"), (1, "transfer"), (0, "")]
            assert rows[2]["bill_key"] == "1|2026-01-01 01:02|500|转账给某人"
            last = c.execute("SELECT source, reviewed FROM expenses ORDER BY id DESC LIMIT 1").fetchone()
            assert tuple(last) == ("assistant", 0), "旧版写死的助理名字换成通用来源"
            assert c.execute("SELECT COUNT(*) FROM merchant_rules WHERE origin != 'builtin'").fetchone()[0] == 0


async def test_disabled_categories_take_no_new_bills():
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        old = await e.manual(10, at(2, "10:00"), category_name="孝亲人情")
        other = await e.manual(11, at(2, "11:00"))
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "某花店", "category_name": "孝亲人情"})
        rule = (await e.req("GET", "/merchant-rules"))["rules"][0]
        await e.req("PATCH", f"/categories/{cats['孝亲人情']}", 200, json={"is_active": False})

        wants = {"amount_yuan": 5, "category_id": cats["孝亲人情"]}
        said = (await e.req("POST", "/expenses", 400, json=wants))["error"]
        assert "已停用" in said and "日常吃喝" in said and "孝亲人情、" not in said, "要告诉助理有哪些能选"
        await e.req("POST", "/expenses", 400, json={"amount_yuan": 5, "category_name": "孝亲人情"})
        assert "日常吃喝" in (await e.req("POST", "/expenses", 400, json={"amount_yuan": 5, "category_name": "没这个"}))["error"]
        await e.req("PATCH", f"/expenses/{other['id']}", 400, json={"category_id": cats["孝亲人情"]})
        await e.req("POST", "/expenses/batch", 400, json={"ids": [other["id"]], "category_id": cats["孝亲人情"]})
        await e.req("POST", "/merchant-rules", 400, json={"pattern": "某礼品店", "category_name": "孝亲人情"})
        # 旧账和旧规则原样保存不受影响
        kept = await e.req("PATCH", f"/expenses/{old['id']}", 200, json={"note": "鲜花", "category_id": cats["孝亲人情"]})
        assert kept["expense"]["category_name"] == "孝亲人情"
        await e.req("PATCH", f"/merchant-rules/{rule['id']}", 200, json={"pattern": "某鲜花店", "category_id": cats["孝亲人情"]})
        # 截图识别完才停用的，归到兜底分类
        await e.images([bill(at(0, "10:00"), 7, "某店", category_name="孝亲人情")])
        assert (await e.req("GET", "/expenses?limit=1"))["expenses"][0]["category_name"] != "孝亲人情"


async def test_row_deleted_then_recorded_again_matches_the_live_bill():
    async with env() as e:
        first = await e.images([bill(at(2, "10:00"), 100, "某某店")])
        eid = (await e.req("GET", "/expenses"))["expenses"][0]["id"]
        await e.req("DELETE", f"/expenses/{eid}", 200)
        await e.req("POST", "/storage/cleanup", 200, json={"older_than_days": 0})  # 从回收站里清掉，再重新记上
        row = (await e.req("GET", f"/inbox/{first['job_id']}"))["job"]["rows"][0]
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "record"})
        assert await e.total() == 100
        # 又截了一次，这回标着退了 30：要从还留着的那笔里扣，不能对到删掉的那笔上
        await e.images([bill(at(2, "10:00"), 100, "某某店", refunded_yuan=30)])
        assert await e.total() == 70


async def test_undoing_a_pointed_out_refund_leaves_no_trace():
    async with env() as e:
        await e.images([bill(at(3, "10:00"), 60, "某某店")])
        r = await e.images([bill(at(1, "09:00"), 60, "拼多多", tx_type="refund"), bill(at(1, "09:30"), 60, "淘宝", tx_type="refund")])
        for q in await e.queue():
            await e.resolve(q["id"], "confirm")
        before = (await e.req("GET", "/expenses"))["expenses"]
        rows = (await e.req("GET", f"/inbox/{r['job_id']}"))["job"]["rows"]
        row = next(x for x in rows if x["action"] == "refund")
        done = await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "refund", "expense_id": before[0]["id"]})
        assert await e.total() == 0
        await e.req("POST", f"/activity/{done['batch']}/undo", 200)
        after = (await e.req("GET", "/expenses"))["expenses"]
        kinds = [(b["status"], b["review_kind"], b["needs_review"]) for b in after]
        assert kinds == [(b["status"], b["review_kind"], b["needs_review"]) for b in before], "撤销后不能还带着退款的标记"


async def test_hint_month_must_be_a_month():
    async with env() as e:
        for bad in ("2026", "2026-13", "2026-1", "上个月", "2026-11-01"):
            await e.req("POST", "/hints/bills", 400, json={"label": "电费", "month": bad})
        await e.req("POST", "/hints/bills", 200, json={"label": "电费", "month": "2026-11"})


async def test_voice_direct_and_confirm_modes_dedup_undo_and_screenshot_collision():
    m4a_1 = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00voice1"
    m4a_2 = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00voice2"
    async with env() as e:
        # 1) 直接入账模式：同一条语音里两笔同额（早饭15、停车15）都保留，重复上传同一文件跳过，支持按 batch 整批撤销
        parsed_two = [
            ParsedBillItem(
                occurred_at=at(0, "08:30"), amount_cents=1500, tx_type="expense", merchant="",
                note="早饭", raw_excerpt="早饭15", category_name="日常吃喝", confidence="high", has_clock=False,
            ),
            ParsedBillItem(
                occurred_at=at(0, "08:30"), amount_cents=1500, tx_type="expense", merchant="",
                note="停车", raw_excerpt="停车15", category_name="车与交通", confidence="high", has_clock=False,
            ),
        ]
        with patch("app.pipeline.parse_voice_with_ai", return_value=("早饭15，停车15", parsed_two, "gemini-4-hydrogen")):
            r1 = await e.req("POST", "/inbox", files=[("audio", ("a.m4a", m4a_1, "audio/mp4"))], data={"sync": "1"})
            assert r1["inserted_count"] == 2 and await e.total() == 30
            dup_file = await e.req("POST", "/inbox", files=[("audio", ("a.m4a", m4a_1, "audio/mp4"))])
            assert dup_file["status"] == "duplicate_file_skipped"

        job1 = (await e.req("GET", f"/inbox/{r1['job_id']}"))["job"]
        batch1 = job1["summary"]["batch"]
        assert batch1 and len(job1["summary"]["items_preview"]) == 2 and job1["summary"]["total_yuan"] == 30
        await e.req("POST", f"/activity/{batch1}/undo", 200)
        assert await e.total() == 0

        # 2) 先确认再入账模式：voice-preview 不落库、不留文件；修改金额后 voice-confirm 落库并留存音频，幂等防重提
        preview_parsed = [
            ParsedBillItem(
                occurred_at=at(0, "12:00"), amount_cents=4000, tx_type="expense", merchant="特来电",
                note="", raw_excerpt="特来电充电40", category_name="日常吃喝", confidence="high", has_clock=False,
            ),
            ParsedBillItem(
                occurred_at=at(0, "12:00"), amount_cents=20000, tx_type="transfer", merchant="老婆",
                note="", raw_excerpt="转给老婆200", category_name="日常吃喝", confidence="high", has_clock=False,
            ),
        ]
        files_before = set(e.cfg.uploads_dir.rglob("*.*"))
        with patch("app.api_inbox.parse_voice_with_ai", return_value=("特来电充电40，转给老婆200", preview_parsed, "gemini-4-hydrogen")):
            pv = await e.req("POST", "/inbox/voice-preview", 200, files=[("audio", ("b.m4a", m4a_2, "audio/mp4"))])
        assert pv["transcript"] == "特来电充电40，转给老婆200"
        assert [(s["tx_type"], s["amount_yuan"], s["reason"]) for s in pv["skipped"]] == [("transfer", 200, "家里人之间转账，不算支出")]
        assert len(pv["items"]) == 1 and pv["items"][0]["category_name"] == "车与交通" and pv["items"][0]["note"] == "汽车充电"
        assert await e.total() == 0 and set(e.cfg.uploads_dir.rglob("*.*")) == files_before, "预览阶段不写账本也不存文件"

        # 用户在预览框里把听错的 40 改成 46 后确认入账
        edited_items = json.dumps(
            [{"amount_yuan": 46, "category_id": pv["items"][0]["category_id"], "note": "汽车充电", "merchant": "特来电", "occurred_at": at(0, "12:00")}],
            ensure_ascii=False,
        )
        form_data = {"transcript": pv["transcript"], "items": edited_items, "request_id": "vcfm-test-1"}
        c1 = await e.req("POST", "/inbox/voice-confirm", 201, files=[("audio", ("b.m4a", m4a_2, "audio/mp4"))], data=form_data)
        c2 = await e.req("POST", "/inbox/voice-confirm", 200, files=[("audio", ("b.m4a", m4a_2, "audio/mp4"))], data=form_data)
        assert c1["job_id"] == c2["job_id"] and await e.total() == 46
        assert c1["expenses"][0]["source"] == "ai_voice" and c1["expenses"][0]["audio_url"].endswith(".m4a")
        # 同一个 request_id 改了金额重发必须报 409，不能悄悄返回旧的那笔
        changed_items = json.dumps(
            [{"amount_yuan": 99, "category_id": pv["items"][0]["category_id"], "note": "汽车充电"}],
            ensure_ascii=False,
        )
        await e.req(
            "POST", "/inbox/voice-confirm", 409,
            files=[("audio", ("b.m4a", m4a_2, "audio/mp4"))],
            data={"transcript": pv["transcript"], "items": changed_items, "request_id": "vcfm-test-1"},
        )

        # 3) 白天语音记过 46 元，晚上上传微信账单截图又出现同一天 46 元 -> 自动拦截挂起防重复算进总支出
        await e.images([bill(at(0, "12:03"), 46, "特来电新能源", category_name="车与交通")])
        assert await e.total() == 46
        q = await e.queue()
        assert len(q) == 1 and q[0]["review_kind"] == "duplicate" and q[0]["duplicate_of_id"] == c1["expenses"][0]["id"]
        await e.resolve(q[0]["id"], "merge_into_existing")
        assert await e.total() == 46

        # 4) 语音识别记录：重新识别不会把上次听错的转写喂回去，被跳过行点「还是记上」不会把音频路径塞进 image_url
        m4a_3 = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00voice3"
        first_try = [
            ParsedBillItem(
                occurred_at=at(0, "14:00"), amount_cents=2000, tx_type="income", merchant="",
                note="红包", raw_excerpt="抢红包20", category_name="日常吃喝", confidence="high", has_clock=False,
            )
        ]
        with patch("app.pipeline.parse_voice_with_ai", return_value=("抢红包20", first_try, "gemini-4-hydrogen")):
            r3 = await e.req("POST", "/inbox", files=[("audio", ("c.m4a", m4a_3, "audio/mp4"))], data={"sync": "1"})
        row3 = (await e.req("GET", f"/inbox/{r3['job_id']}"))["job"]["rows"][0]
        rec_res = await e.req("POST", f"/inbox/rows/{row3['id']}/resolve", 200, json={"action": "record"})
        assert rec_res["expense"]["image_url"] == "" and rec_res["expense"]["audio_url"].endswith(".m4a")

        seen_hints: list[str] = []
        async def fake_recheck_voice(**kwargs: Any) -> tuple[str, list[ParsedBillItem], str]:
            seen_hints.append(kwargs.get("extra_user_text", ""))
            return "买咖啡20", [
                ParsedBillItem(
                    occurred_at=at(0, "14:00"), amount_cents=2000, tx_type="expense", merchant="",
                    note="咖啡", raw_excerpt="买咖啡20", category_name="日常吃喝", confidence="high", has_clock=False,
                )
            ], "gemini-4-hydrogen"

        with patch("app.pipeline.parse_voice_with_ai", side_effect=fake_recheck_voice):
            await e.req("POST", f"/inbox/{r3['job_id']}/recheck", 200, json={"file_index": 0})
        assert seen_hints == [""], "重新识别不能被上一次听错的转写文字带偏"
        assert (await e.req("GET", f"/inbox/{r3['job_id']}"))["job"]["raw_text_input"] == "买咖啡20"

        # 5) 当天没提具体几点几分时（模型填了 12:00:00 占位且 has_clock_time=false），应取实际提交时刻而非中午 12:00
        norm = ai.normalize_parsed_items(
            [{**bill("2026-12-29 12:00:00", 15, note="早饭"), "has_clock_time": False}],
            "2026-12-29 08:25:10", {"日常吃喝"}, "日常吃喝",
        )
        assert norm[0].occurred_at == "2026-12-29 08:25:10" and norm[0].has_clock is False

        # 6) 语音重识别：第一次听错金额（16 -> 46）甚至连物品词都改了（买菜16 -> 买葱46），不能翻倍多记一笔，应标 differs 由人一键更正；
        #    重识别若偶发返回空，既不抹掉原转写，也不把文件计数清零导致重传重复入账
        m4a_4 = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00voice4"
        before_total = await e.total()
        misheard = [
            ParsedBillItem(
                occurred_at=at(0, "15:00"), amount_cents=1600, tx_type="expense", merchant="",
                note="买菜", raw_excerpt="买菜16", category_name="日常吃喝", confidence="high", has_clock=False,
            )
        ]
        with patch("app.pipeline.parse_voice_with_ai", return_value=("买菜16", misheard, "gemini-4-hydrogen")):
            r4 = await e.req(
                "POST", "/inbox",
                files=[("audio", ("d.m4a", m4a_4, "audio/mp4"))],
                data={"sync": "1", "request_id": "voc-req-4"},
            )
        assert await e.total() == before_total + 16
        # 同一个 request_id 换了不同语音内容重发必须 409，不能悄悄吞掉新语音
        m4a_other = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00voice-other"
        await e.req(
            "POST", "/inbox", 409,
            files=[("audio", ("e.m4a", m4a_other, "audio/mp4"))],
            data={"request_id": "voc-req-4"},
        )
        corrected_hear = [
            ParsedBillItem(
                occurred_at=at(1, "12:00"), amount_cents=4600, tx_type="expense", merchant="",
                note="买葱", raw_excerpt="昨天买葱46", category_name="日常吃喝", confidence="high", has_clock=False,
            )
        ]
        with patch("app.pipeline.parse_voice_with_ai", return_value=("昨天买葱46", corrected_hear, "gemini-4-hydrogen")):
            await e.req("POST", f"/inbox/{r4['job_id']}/recheck", 200, json={"file_index": 0})
        assert await e.total() == before_total + 16, "重听金额不同时先保留原账并标 differs，绝不翻倍记成 16+46"
        row4 = (await e.req("GET", f"/inbox/{r4['job_id']}"))["job"]["rows"][0]
        assert row4["outcome"] == "differs" and row4["action"] == "correct"
        await e.req("POST", f"/inbox/rows/{row4['id']}/resolve", 200, json={"action": "correct"})
        assert await e.total() == before_total + 46

        # 重识别偶发返回空结果：保留已有转写文字与去重哈希，不会让同一段录音重传再记一遍
        with patch("app.pipeline.parse_voice_with_ai", return_value=("", [], "gemini-4-hydrogen")):
            await e.req("POST", f"/inbox/{r4['job_id']}/recheck", 200, json={"file_index": 0})
        job4 = (await e.req("GET", f"/inbox/{r4['job_id']}"))["job"]
        assert job4["raw_text_input"] == "昨天买葱46"
        dup4 = await e.req("POST", "/inbox", files=[("audio", ("d.m4a", m4a_4, "audio/mp4"))])
        assert dup4["status"] == "duplicate_file_skipped"

        # 7) 分类解析边界：传入已停用的 category_id 同时附带 category_name 时能按名称平滑兜底（不抛 500），纯空白名称报 400
        cats = (await e.req("GET", "/meta"))["categories"]
        disabled_cat = next(c for c in cats if c["name"] == "服饰美妆")
        await e.req("PATCH", f"/categories/{disabled_cat['id']}", 200, json={"is_active": False})
        fb = await e.req(
            "POST", "/expenses", 201,
            json={"amount_yuan": 12, "category_id": disabled_cat["id"], "category_name": "交通", "note": "地铁"},
        )
        assert fb["expense"]["category_name"] == "车与交通"
        await e.req("POST", "/expenses", 400, json={"amount_yuan": 12, "category_name": "   "})


def spoken(yuan: float, note: str = "", merchant: str = "", tx_type: str = "expense", days_ago: int = 0) -> ParsedBillItem:
    return ParsedBillItem(
        occurred_at=at(days_ago, "12:00"), amount_cents=round(yuan * 100), tx_type=tx_type, merchant=merchant,
        note=note, raw_excerpt=note, category_name="日常吃喝", confidence="high", has_clock=False,
    )


def recording(name: str) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("audio", ("v.m4a", b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00" + name.encode(), "audio/mp4"))]


def heard(*items: ParsedBillItem, where: str = "pipeline") -> Any:
    return patch(f"app.{where}.parse_voice_with_ai", return_value=("听到的话", list(items), "fake"))


async def test_resending_a_recording_already_recognized():
    """录音已经收到也记上了，只是手机没收到回应：再点重试不能说没收下，否则人会重录一遍，记成两笔。"""
    async with env() as e:
        with heard(spoken(38.5, "买菜")):
            sent = {"request_id": "voc-1"}
            first = await e.req("POST", "/inbox", 200, files=recording("a"), data={**sent, "sync": "1"})
            again = await e.req("POST", "/inbox", 200, files=recording("a"), data=sent)
        assert again["job_id"] == first["job_id"] and again["status"] == "done" and await e.total() == 38.5
        await e.req("POST", "/inbox", 409, files=recording("b"), data=sent)
        await e.req("POST", "/inbox", 409, json={"text": "听到的话", "request_id": "voc-1"})


async def test_rechecking_a_screenshot_never_swallows_another_purchase():
    """同一家店一天买两次，备注一样、金额和时间不同，是两笔，不是同一行看错了金额。"""
    async with env() as e:
        job = await e.images([bill(at(0, "08:00"), 8, "全家便利店", note="早餐")])

        async def recheck(*rows: dict[str, Any]) -> list[tuple[float, str]]:
            with patch("app.ai._call_gemini", return_value={"items": list(rows)}):
                await e.req("POST", f"/inbox/{job['job_id']}/recheck", 200, json={"file_index": 0})
            got = (await e.req("GET", f"/inbox/{job['job_id']}"))["job"]["rows"]
            return sorted((r["amount_yuan"], r["outcome"]) for r in got)

        assert await recheck(bill(at(0, "11:30"), 12, "全家便利店", note="早餐")) == [(8, "missing"), (12, "recorded")]
        assert await e.total() == 20
        # 时间和店名都对得上的，仍然当成看错了金额，由人决定
        assert await recheck(
            bill(at(0, "08:00"), 9, "全家便利店", note="早餐"), bill(at(0, "11:30"), 12, "全家便利店", note="早餐")
        ) == [(9, "differs"), (12, "recorded")]
        assert await e.total() == 20


async def test_the_assistant_is_not_told_what_was_misheard():
    """交给助理重新听的录音，不能带着上次的听写；第一次听时附带的说明要照给。"""
    async with env() as e:
        e.cfg.ai_models = []
        job = await e.req("POST", "/inbox", 202, files=recording("a"), data={"text": "这是出差花的"})

        async def waiting() -> dict[str, Any]:
            return (await e.req("GET", "/inbox/pending", 200, headers=e.assistant))["pending_jobs"][0]

        assert "这是出差花的" in (await waiting())["instructions"]
        await e.req(
            "POST", f"/inbox/{job['job_id']}/complete", 200, headers=e.assistant,
            json={"transcript": "买葱十六", "items": [bill(at(0, "12:00"), 16, note="买葱")]},
        )
        await e.req("POST", f"/inbox/{job['job_id']}/recheck", 200, json={"file_index": 0})
        assert "买葱十六" not in json.dumps(await waiting(), ensure_ascii=False)


async def test_confirmed_recording_is_not_rebooked_by_a_recheck():
    """确认时去掉的那笔，重新识别又听出来了也不能自己记回去，要人点了才记。"""
    async with env() as e:
        done = await e.req(
            "POST", "/inbox/voice-confirm", 201, files=recording("a"),
            data={"items": json.dumps([{"amount_yuan": 15, "category_name": "日常吃喝", "note": "早饭"}])},
        )

        async def recheck() -> dict[str, dict[str, Any]]:
            with heard(spoken(15, "早饭"), spoken(46, "充电"), spoken(9, "杯子", tx_type="refund")):
                await e.req("POST", f"/inbox/{done['job_id']}/recheck", 200, json={"file_index": 0})
            return {r["note"]: r for r in (await e.req("GET", f"/inbox/{done['job_id']}"))["job"]["rows"]}

        await recheck()
        rows = await recheck()  # 识别过一次之后，仍然记得这是确认过的
        assert {n: (r["outcome"], r["action"]) for n, r in rows.items()} == {
            "早饭": ("recorded", ""), "充电": ("unconfirmed", "record"), "杯子": ("refund_unmatched", "refund"),
        }
        assert await e.total() == 15
        await e.req("POST", f"/inbox/rows/{rows['充电']['id']}/resolve", 200, json={"action": "record"})
        assert await e.total() == 61 and (await recheck())["充电"]["outcome"] == "recorded" and await e.total() == 61


async def test_refund_heard_in_confirm_mode_is_settled():
    """先确认再入账时说到退款，要和直接入账一样从当初那笔里扣；收入和家里互转不记，但识别记录里要有交代。"""
    async with env() as e:
        bought = await e.manual(300, at(2, "10:00"), merchant="优衣库", note="外套")
        said = [
            spoken(100, "外套", "优衣库", "refund"), spoken(500, "", "老婆", "transfer"), spoken(20, "红包", tx_type="income"),
        ]
        with heard(*said, where="api_inbox"):
            pv = await e.req("POST", "/inbox/voice-preview", 200, files=recording("a"))
        assert pv["items"] == [] and [s["tx_type"] for s in pv["skipped"]] == ["refund", "transfer", "income"]
        assert all(s["reason"] for s in pv["skipped"]) and await e.total() == 300

        async def confirm(expect: int, skipped: list[dict[str, Any]], request_id: str, items: Any = ()) -> dict[str, Any]:
            data = {"items": json.dumps(list(items)), "skipped": json.dumps(skipped), "request_id": request_id}
            return await e.req("POST", "/inbox/voice-confirm", expect, files=recording("a"), data=data)

        await confirm(400, pv["skipped"][1:], "r-0")  # 没有支出也没有退款，没什么可记的
        await confirm(400, [{**pv["skipped"][0], "tx_type": "expense"}], "r-0")
        done = await confirm(201, pv["skipped"], "r-1")
        assert (done["expenses"], done["refunds_matched"], done["refunds_unmatched"]) == ([], 1, 0)
        assert await e.total() == 200 and (await e.queue())[0]["id"] == bought["id"]
        rows = (await e.req("GET", f"/inbox/{done['job_id']}"))["job"]["rows"]
        assert sorted(r["outcome"] for r in rows) == ["family", "income", "refund_matched"]

        # 没收到回应又发了一遍，不能再扣一次；同一个编号换了内容要拒绝
        assert (await confirm(200, pv["skipped"], "r-1"))["refunds_matched"] == 1 and await e.total() == 200
        await confirm(409, pv["skipped"][:1], "r-1")
        await e.req("POST", f"/activity/{done['batch']}/undo", 200)
        assert await e.total() == 300

        # 找不到是哪笔的，照记支出，退款留着让人指明
        lost = {**pv["skipped"][0], "merchant": "", "note": "说不清", "amount_yuan": 7}
        mixed = await confirm(201, [lost], "r-2", [{"amount_yuan": 5, "category_name": "日常吃喝", "note": "水"}])
        assert mixed["refunds_unmatched"] == 1 and len(mixed["expenses"]) == 1 and await e.total() == 305


def run_tests(namespace: dict[str, Any]) -> None:
    tests = [(n, f) for n, f in namespace.items() if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        result = fn()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
        print(f"  ok  {name}")
    print(f"ALL {len(tests)} TESTS PASSED!")


if __name__ == "__main__":
    run_tests(dict(globals()))
