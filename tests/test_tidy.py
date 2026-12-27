"""
账单整理的回归测试：退款、识别记录与重新识别、漏记提示、批量整理。导入账单在 test_import.py。
运行：.venv/bin/python tests/test_tidy.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_accounts import names
from test_business_rules import Env, at, bill, env, run_tests

from app.api_tidy import MAX_BATCH
from app.db import Connection, Database
from app.hints import find_gaps, missing_bills

SHOP = "某某服饰"


def refund(when: str, yuan: float, merchant: str = SHOP + "-退款", **extra: Any) -> dict[str, Any]:
    """退款到账的那一行。"""
    return bill(when, yuan, merchant, tx_type="refund", **extra)


def voided(when: str, yuan: float, merchant: str = SHOP) -> dict[str, Any]:
    """标着“已全额退款”的原消费行。"""
    return bill(when, yuan, merchant, tx_type="refund", refunded_yuan=yuan, raw_excerpt=f"{merchant} 已全额退款")


async def bills(e: Env, status: str = "active") -> list[dict[str, Any]]:
    return (await e.req("GET", f"/expenses?status={status}"))["expenses"]


async def rows(e: Env, job: dict[str, Any]) -> list[dict[str, Any]]:
    return (await e.req("GET", f"/inbox/{job['job_id']}", 200))["job"]["rows"]


async def outcomes(e: Env, job: dict[str, Any]) -> list[str]:
    return [r["outcome"] for r in await rows(e, job)]


# === 部分退款 ===


async def test_refund_mark_and_its_arrival_row_count_once():
    async with env() as e:
        image = [refund(at(1, "15:00"), 30), bill(at(3, "10:00"), 100, SHOP, refunded_yuan=30)]
        job = await e.images(image)
        assert await e.total() == 70 and await outcomes(e, job) == ["refund_matched", "recorded"]
        got = (await bills(e))[0]
        assert (got["amount_yuan"], got["refunded_yuan"], got["paid_yuan"]) == (70, 30, 100)
        assert not got["needs_review"], "账单上写得明明白白的，不用再问"
        again = await e.images(image)
        assert again["skipped_overlap"] == 2 and await e.total() == 70


async def test_refund_mark_appearing_later_updates_the_recorded_bill():
    async with env() as e:
        await e.images([bill(at(3, "10:00"), 100, SHOP)])
        job = await e.images([refund(at(1, "15:00"), 30), bill(at(3, "10:00"), 100, SHOP, refunded_yuan=30)])
        assert await e.total() == 70 and await outcomes(e, job) == ["refund_matched", "overlap"]
        asked = (await e.queue())[0]
        assert asked["review_kind"] == "partial_refund" and "已退款 ¥30.00" in asked["review_reason"]
        # 又退了一次
        await e.images([refund(at(0, "09:00"), 20), bill(at(3, "10:00"), 100, SHOP, refunded_yuan=50)])
        assert await e.total() == 50


async def test_arrival_alone_is_deducted_only_when_there_is_one_candidate():
    async with env() as e:
        await e.images([bill(at(9, "10:00"), 100, SHOP), bill(at(8, "10:00"), 20, SHOP)])
        first = refund(at(2, "15:00"), 30)
        job = await e.images([first])
        assert job["refunds_matched"] == 1 and await e.total() == 90, "只有 100 那笔够退 30"
        asked = (await e.queue())[0]
        await e.resolve(asked["id"], "confirm")
        await e.images([first, bill(at(1, "10:00"), 1, "早餐铺")])
        assert await e.total() == 91, "重叠截图里的同一笔退款不会再扣一次"
        await e.images([refund(at(1, "16:00"), 25)])
        kept = next(x for x in await bills(e) if x["merchant"] == SHOP and x["paid_yuan"] == 100)
        assert kept["refunded_yuan"] == 55, "同一笔账可以退好几次"


async def test_ambiguous_refund_waits_for_a_person():
    async with env() as e:
        await e.images([bill(at(9, "10:00"), 100, SHOP), bill(at(8, "10:00"), 200, SHOP), bill(at(8, "11:00"), 300, "超市")])
        job = await e.images([refund(at(2, "15:00"), 30)])
        assert job["refunds_unmatched"] == 1 and await e.total() == 600, "分不清是哪笔就不猜"
        row = (await rows(e, job))[0]
        assert row["action"] == "refund" and [c["paid_yuan"] for c in row["candidates"]] == [200, 100, 300], "同一家店的排前面"
        pick = row["candidates"][1]
        r = await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "refund", "expense_id": pick["id"]})
        assert r["expense"]["amount_yuan"] == 70 and await e.total() == 570
        assert await outcomes(e, job) == ["refund_matched"]
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 409, json={"action": "refund", "expense_id": pick["id"]})
        await e.req("POST", f"/activity/{r['batch']}/undo", 200)
        assert await e.total() == 600 and await outcomes(e, job) == ["refund_unmatched"], "撤销要连识别记录一起退回去"
        # 指到金额刚好相等的那笔，就是整笔退了
        small = await e.manual(30, at(5, "10:00"))
        r = await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "refund", "expense_id": small["id"]})
        assert r["expense"]["status"] == "deleted" and await e.total() == 600


async def test_arrival_goes_to_the_bill_that_already_shows_it():
    async with env() as e:
        await e.images([bill(at(4, "10:00"), 100, SHOP), bill(at(5, "10:00"), 200, SHOP, refunded_yuan=30)])
        job = await e.images([refund(at(2, "15:00"), 30)])
        assert await outcomes(e, job) == ["refund_matched"] and await e.total() == 270 and not await e.queue()


async def test_refund_typed_by_hand_is_not_deducted_again():
    async with env() as e:
        exp = await e.manual(100, at(9, "10:00"), merchant=SHOP)
        r = await e.req("PATCH", f"/expenses/{exp['id']}", 200, json={"refunded_yuan": 30})
        assert r["expense"]["amount_yuan"] == 70
        job = await e.images([refund(at(2, "15:00"), 30)])
        assert await e.total() == 70 and await outcomes(e, job) == ["refund_matched"] and not await e.queue()


async def test_amount_lowered_by_hand_before_there_was_a_refund_field():
    async with env() as e:
        await e.images([bill(at(9, "10:00"), 100, SHOP)])
        exp = (await bills(e))[0]
        await e.req("PATCH", f"/expenses/{exp['id']}", 200, json={"amount_yuan": 70})
        await e.images([refund(at(2, "15:00"), 30)])
        got = (await bills(e))[0]
        assert (got["amount_yuan"], got["refunded_yuan"]) == (70, 30), "人已经减过一次，只补记退款，不再减"
        assert not await e.queue()


async def test_editing_paid_refunded_and_counted_amounts():
    async with env() as e:
        exp = await e.manual(100, at(1, "10:00"))
        path = f"/expenses/{exp['id']}"

        async def edit(expect: int = 200, **body: Any) -> Any:
            r = await e.req("PATCH", path, expect, json=body)
            return (r["expense"]["paid_yuan"], r["expense"]["refunded_yuan"], r["expense"]["amount_yuan"]) if expect == 200 else r

        assert await edit(refunded_yuan=30) == (100, 30, 70)
        assert await edit(refunded_yuan=99.99) == (100, 99.99, 0.01)
        assert "删除" in (await edit(400, refunded_yuan=100))["error"], "整笔退掉的应该删除，不留 0 元的账"
        assert await edit(refunded_cents=0) == (100, 0, 100)
        assert await edit(paid_yuan=80, refunded_yuan=30) == (80, 30, 50)
        assert await edit(amount_yuan=60) == (90, 30, 60), "只改计入的金额时，退款不变"
        assert await edit(amount_yuan=60, paid_yuan=60) == (60, 0, 60)
        await edit(400, amount_yuan=60, paid_yuan=100, refunded_yuan=10)
        await edit(400, refunded_yuan=-5)
        whole = await e.manual(200, at(1, "11:00"), refunded_yuan=30)
        assert (whole["amount_yuan"], whole["paid_yuan"]) == (200, 230), "amount 始终是实际计入的"


async def test_merging_keeps_the_refund():
    async with env() as e:
        hand = await e.manual(100, at(3, "09:00"), note="外套")
        job = await e.images([refund(at(1, "15:00"), 30), bill(at(3, "10:00"), 100, SHOP, refunded_yuan=30)])
        held = next(x for x in await e.queue() if x["review_kind"] == "duplicate")
        await e.resolve(held["id"], "merge_into_existing")
        got = (await bills(e))[0]
        assert (got["id"], got["amount_yuan"], got["refunded_yuan"]) == (hand["id"], 70, 30)
        assert (await e.images([refund(at(1, "15:00"), 30), bill(at(1, "18:00"), 1, "店")]))["inserted_count"] == 1
        assert await e.total() == 71
        await e.images([refund(at(0, "08:00"), 30)])
        assert await e.total() == 41, "又退了同样多的一笔，要接着扣"
        # 手记时填的就是退完剩下的，也认得是同一笔
        await e.manual(55, at(6, "09:00"))
        r = await e.images([bill(at(6, "10:00"), 60, "另一家店", refunded_yuan=5)])
        assert r["flagged_review"] == 1 and await e.total() == 96
        # 订单页上退过一部分，支付账单里还是原价，也是同一笔
        await e.images([bill(at(7, "10:00"), 40, "某某旗舰店", refunded_yuan=10)])
        r = await e.images([bill(at(7, "10:03"), 40, "拼多多平台商户")])
        assert r["flagged_review"] == 1 and await e.total() == 126


# === 全额退款 ===


async def test_the_two_rows_of_a_full_refund_are_one_refund():
    """微信里全额退款显示两行：原消费行标“已全额退款”，另有一行到账。隔天同价的那笔不能被牵连。"""
    async with env() as e:
        await e.images([bill(at(5, "09:15"), 9.9, "某某咖啡"), bill(at(6, "09:10"), 9.9, "某某咖啡")])
        image = [refund(at(5, "10:20"), 9.9, "某某咖啡-退款"), voided(at(5, "09:15"), 9.9, "某某咖啡")]
        job = await e.images(image)
        assert await outcomes(e, job) == ["refund_seen", "refund_matched"]
        asked = await e.queue()
        assert len(asked) == 1 and asked[0]["occurred_at"] == at(5, "09:15") and await e.total() == 9.9
        assert await outcomes(e, await e.images(image)) == ["overlap", "overlap"]
        await e.resolve(asked[0]["id"], "discard")
        assert await e.total() == 9.9
        # 下一次退款是新的一笔，照常去找
        await e.images([refund(at(4, "10:00"), 9.9, "某某咖啡-退款")])
        assert await e.total() == 0 and (await e.queue())[0]["occurred_at"] == at(6, "09:10")


async def test_two_rows_of_a_full_refund_on_different_screenshots():
    async with env() as e:
        await e.images([bill(at(5, "09:15"), 9.9, "某某咖啡"), bill(at(4, "09:10"), 9.9, "某某咖啡")])
        await e.images([refund(at(5, "10:20"), 9.9, "某某咖啡-退款")])
        job = await e.images([voided(at(5, "09:15"), 9.9, "某某咖啡")])
        assert await outcomes(e, job) == ["refund_seen"] and len(await e.queue()) == 1 and await e.total() == 9.9
        # 又一笔退款，不能因为上面那行还在就被当成同一笔吞掉
        await e.images([refund(at(4, "11:00"), 9.9, "某某咖啡-退款")])
        assert await e.total() == 0


async def test_bought_and_refunded_before_ever_being_recorded():
    async with env() as e:
        await e.images([bill(at(6, "09:10"), 9.9, "某某咖啡")])
        job = await e.images([refund(at(5, "10:20"), 9.9, "某某咖啡-退款"), voided(at(5, "09:15"), 9.9, "某某咖啡")])
        assert await outcomes(e, job) == ["refund_seen", "refunded"] and await e.total() == 9.9 and not await e.queue()
        row = (await rows(e, job))[1]
        assert row["action"] == "record"
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "record"})
        assert await e.total() == 19.8, "人说要记，就按付的钱记"


async def test_arrival_first_then_unmatched_row_is_explained():
    async with env() as e:
        first = await e.images([refund(at(5, "10:20"), 9.9, "某某咖啡-退款")])
        assert await outcomes(e, first) == ["refund_unmatched"]
        await e.images([voided(at(5, "09:15"), 9.9, "某某咖啡")])
        assert await outcomes(e, first) == ["refund_seen"], "后来看到了原消费行，就不用再问退的是哪笔"


async def test_full_refund_of_a_hand_recorded_purchase():
    async with env() as e:
        await e.manual(199, at(5, "12:00"), merchant=SHOP)
        await e.manual(199, at(9, "12:00"), merchant=SHOP)
        await e.images([voided(at(5, "09:15"), 199), refund(at(3, "10:00"), 199)])
        asked = await e.queue()
        assert [x["occurred_at"] for x in asked] == [at(5, "12:00")] and await e.total() == 199


async def test_removing_a_refunded_bill_does_not_release_its_double():
    async with env() as e:
        await e.manual(88, at(3, "09:00"), merchant=SHOP)
        await e.images([bill(at(3, "10:00"), 88, SHOP)])
        assert await e.total() == 88 and len(await e.queue()) == 1
        await e.images([voided(at(3, "10:00"), 88)])
        asked = next(x for x in await e.queue() if x["review_kind"] == "refund")
        assert asked["source"] == "manual" and await e.total() == 0
        await e.resolve(asked["id"], "discard")
        assert await e.total() == 0, "退掉的钱不能因为放行疑似重复的那条又算回来"
        assert [x["review_kind"] for x in await e.queue()] == ["refund"]


async def test_refund_said_in_words_looks_further_back():
    async with env() as e:
        await e.manual(200, at(20, "12:00"), merchant=SHOP)
        await e.text([bill(at(0, "09:00"), 200, SHOP, tx_type="refund", raw_excerpt="那件衣服全额退款了")])
        assert await e.total() == 0 and (await e.queue())[0]["review_kind"] == "refund"


# === 识别记录 ===


async def test_every_skipped_row_can_be_looked_up_and_recorded():
    async with env() as e:
        await e.images([bill(at(1, "08:00"), 5, "早餐铺")])
        job = await e.images([
            bill(at(1, "12:00"), 300, "某某信用卡还款", tx_type="repayment"),
            bill(at(1, "11:00"), 88, "转账给老婆", tx_type="transfer"),
            bill(at(1, "10:00"), 66, "某人", tx_type="income"),
            bill(at(1, "09:00"), 20, "菜市场", note="买菜"),
            bill(at(1, "08:00"), 5, "早餐铺"),
        ])
        got = await rows(e, job)
        assert [r["outcome"] for r in got] == ["repayment", "family", "income", "recorded", "overlap"]
        assert [r["action"] for r in got] == ["record", "record", "record", "", "record"]
        assert got[4]["expense"]["merchant"] == "早餐铺" and "没有重复记" in got[4]["outcome_text"]
        listed = (await e.req("GET", "/inbox", 200))["jobs"][0]
        assert (listed["parsed_count"], listed["summary"]["skipped_overlap"], listed["summary"]["skipped_non_expense"]) == (1, 1, 3)

        r = await e.req("POST", f"/inbox/rows/{got[0]['id']}/resolve", 200, json={"action": "record"})
        assert r["expense"]["amount_yuan"] == 300 and r["expense"]["image_url"] and await e.total() == 325
        assert (await outcomes(e, job))[0] == "recorded"
        await e.req("POST", f"/activity/{r['batch']}/undo", 200)
        assert await e.total() == 25 and (await outcomes(e, job))[0] == "repayment"

        # 记过又被删掉的，不另记一笔，而是恢复原来那笔
        await e.req("DELETE", f"/expenses/{got[4]['expense']['id']}", 200)
        assert (await rows(e, job))[4]["action"] == "restore"
        await e.req("POST", f"/inbox/rows/{got[4]['id']}/resolve", 409, json={"action": "record"})


async def recheck(e: Env, job: dict[str, Any], items: Any, index: int = 0, expect: int = 200) -> dict[str, Any]:
    answer = {"side_effect": items} if isinstance(items, Exception) else {"return_value": {"items": items}}
    with patch("app.ai._call_gemini", **answer):
        return await e.req("POST", f"/inbox/{job['job_id']}/recheck", expect, json={"file_index": index})


async def test_recognizing_again_only_fills_the_gaps():
    async with env() as e:
        job = await e.images([bill(at(2, "08:00"), 5, "早餐铺"), bill(at(2, "09:00"), 88, "超市"), bill(at(2, "10:00"), 7, "幻觉店")])
        first = {x["merchant"]: x for x in await bills(e)}
        await e.req("PATCH", f"/expenses/{first['早餐铺']['id']}", 200, json={"amount_yuan": 4, "category_name": "孩子", "note": "豆浆"})
        r = await recheck(e, job, [
            bill(at(2, "08:00"), 5, "早餐铺", note="包子"), bill(at(2, "09:00"), 38, "超市"),
            bill(at(2, "11:00"), 12, "药店"), bill(at(2, "12:00"), 9, "某人", tx_type="income"),
        ])
        assert r["status"] == "done" and r["inserted_count"] == 1
        now = {x["merchant"]: x for x in await bills(e)}
        assert (now["早餐铺"]["amount_yuan"], now["早餐铺"]["note"]) == (4, "豆浆"), "人改过的不动"
        assert now["药店"]["amount_yuan"] == 12 and now["超市"]["amount_yuan"] == 88, "金额不一样的不直接改"
        got = {x["merchant"]: x for x in await rows(e, job)}
        assert {m: x["outcome"] for m, x in got.items()} == {
            "早餐铺": "recorded", "超市": "differs", "药店": "recorded", "幻觉店": "missing", "某人": "income",
        }
        fixed = await e.req("POST", f"/inbox/rows/{got['超市']['id']}/resolve", 200, json={"action": "correct"})
        assert fixed["expense"]["amount_yuan"] == 38
        # 改过之后，别的截图再拍到 38 的这一行，认得是同一笔
        assert (await e.images([bill(at(2, "09:00"), 38, "超市")]))["skipped_overlap"] == 1
        # 再来一遍，结果一样就什么都不变
        total = await e.total()
        r = await recheck(e, job, [bill(at(2, "08:00"), 5, "早餐铺"), bill(at(2, "09:00"), 38, "超市"), bill(at(2, "11:00"), 12, "药店")])
        assert r["inserted_count"] == 0 and await e.total() == total
        # 什么都没认出来，多半是这次没看清
        await recheck(e, job, [])
        assert (await outcomes(e, job)).count("missing") == 1 and await e.total() == total


async def test_recognizing_again_never_doubles_rows_without_a_clock():
    async with env() as e:
        day = at(2, "00:00")[:10]
        image = [bill(day, 60, "体检中心"), bill(day, 60, "体检中心", note="加项"), bill(day, 8, "停车场")]
        job = await e.images(image)
        assert await e.total() == 128
        r = await recheck(e, job, image)
        assert r["inserted_count"] == 0 and await e.total() == 128 and len(await rows(e, job)) == 3
        # 误记的删掉以后，重新识别也不会让它回来
        parking = next(x for x in await bills(e) if x["merchant"] == "停车场")
        await e.req("DELETE", f"/expenses/{parking['id']}", 200)
        assert (await recheck(e, job, image))["inserted_count"] == 0 and await e.total() == 120
        assert next(x for x in await rows(e, job) if x["merchant"] == "停车场")["action"] == "restore"


async def test_recognizing_again_does_not_repeat_refunds():
    async with env() as e:
        await e.images([bill(at(9, "10:00"), 100, SHOP)])
        image = [refund(at(2, "15:00"), 30), bill(at(2, "16:00"), 6, "店")]
        job = await e.images(image)
        await recheck(e, job, image)
        assert await e.total() == 76 and await outcomes(e, job) == ["recorded", "refund_matched"]
        # 上次把标着“已全额退款”的行当成普通消费记了，这次认出来了
        job = await e.images([bill(at(1, "10:00"), 45, "网店")])
        await recheck(e, job, [voided(at(1, "10:00"), 45, "网店")])
        assert await e.total() == 76 and await outcomes(e, job) == ["refund_matched"]


async def test_emptying_the_trash_does_not_bring_bills_back():
    """回收站清空之后，重传有重叠的截图、重新识别，删掉的账都不能自己冒出来；想要的话可以一行行重新记。"""
    async with env() as e:
        image = [bill(at(2, "08:00"), 5, "早餐铺"), bill(at(2, "09:00"), 30, "超市")]
        job = await e.images(image)
        gone = next(b for b in await bills(e) if b["merchant"] == "超市")
        await e.req("DELETE", f"/expenses/{gone['id']}", 200)
        assert (await e.req("POST", "/storage/cleanup", 200, json={"older_than_days": 0}))["purged_bills"] == 1

        again = await e.images(image)
        assert again["skipped_overlap"] == 2 and await e.total() == 5
        await recheck(e, job, image)
        assert await e.total() == 5 and await outcomes(e, job) == ["recorded", "recorded"]

        row = next(r for r in await rows(e, job) if r["merchant"] == "超市")
        assert row["action"] == "record", "已经清掉的恢复不了，给的是重新记"
        done = await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "record"})
        assert await e.total() == 35 and done["expense"]["id"] != gone["id"]
        assert next(r for r in await rows(e, job) if r["merchant"] == "超市")["action"] == ""


async def test_rows_whose_bill_was_wiped_can_be_recognized_again():
    """早先的一版清理时把账单整条删掉了，那些行没有账单可对照，重新识别时不能出错。"""
    async with env() as e:
        image = [bill(at(2, "08:00"), 5, "早餐铺"), bill(at(2, "09:00"), 30, "超市")]
        job = await e.images(image)
        with e.db.session() as c:
            c.execute("DELETE FROM expenses WHERE merchant = '超市'")
        assert [r["action"] for r in await rows(e, job) if r["merchant"] == "超市"] == ["record"]
        await recheck(e, job, image)
        assert await e.total() == 35 and await outcomes(e, job) == ["recorded", "recorded"]


async def test_failed_recheck_leaves_the_results_alone():
    async with env() as e:
        job = await e.images([bill(at(1, "10:00"), 10, "店")], [bill(at(1, "11:00"), 20, "店二")])
        r = await recheck(e, job, RuntimeError("down"), index=1)
        assert r["status"] == "waiting_retry" and await e.total() == 30
        await recheck(e, job, [], expect=409)
        assert (await e.req("POST", f"/inbox/{job['job_id']}/discard", 200))["status"] == "done", "不等了，就回到原来的样子"
        assert (await e.req("GET", f"/inbox/{job['job_id']}"))["job"]["status"] == "done"
        await recheck(e, job, [], index=5, expect=400)
        for path in e.cfg.uploads_dir.rglob("*.jpg"):
            path.unlink()
        await recheck(e, job, [], expect=409)


async def test_assistant_rechecks_one_image_of_a_batch():
    async with env(ai_models=[]) as e:
        files = [("files", (f"{i}.jpg", f"pic-{i}".encode(), "image/jpeg")) for i in range(2)]
        job = await e.req("POST", "/inbox", 202, files=files, data={})
        path = f"/inbox/{job['job_id']}"
        both = [{**bill(at(1, "10:00"), 10, "甲"), "file_index": 0}, {**bill(at(1, "11:00"), 20, "乙"), "file_index": 1}]
        await e.req("POST", f"{path}/complete", 200, headers=e.assistant, json={"items": both})
        assert (await e.req("POST", f"{path}/recheck", 200, json={"file_index": 1}))["status"] == "queued"
        waiting = (await e.req("GET", "/inbox/pending", headers=e.assistant))["pending_jobs"][0]
        assert [f["done"] for f in waiting["files"]] == [True, False]
        # 只剩一张没认，不写 file_index 也知道是哪张
        again = [bill(at(1, "11:00"), 20, "乙"), bill(at(1, "12:00"), 30, "丙")]
        r = await e.req("POST", f"{path}/complete", 200, headers=e.assistant, json={"items": again})
        assert r["inserted_count"] == 1 and await e.total() == 60
        assert [(x["merchant"], x["file_index"]) for x in await rows(e, job)] == [("甲", 0), ("丙", 1), ("乙", 1)]


async def test_rows_completed_without_file_index_find_their_image_later():
    async with env(ai_models=[]) as e:
        files = [("files", (f"{i}.jpg", f"pic-{i}".encode(), "image/jpeg")) for i in range(2)]
        job = await e.req("POST", "/inbox", 202, files=files, data={})
        path = f"/inbox/{job['job_id']}"
        items = [bill(at(1, "10:00"), 10, "甲"), bill(at(1, "11:00"), 20, "乙")]
        await e.req("POST", f"{path}/complete", 200, headers=e.assistant, json={"items": items})
        await e.req("POST", f"{path}/recheck", 200, json={"file_index": 1})
        await e.req("POST", f"{path}/complete", 200, headers=e.assistant, json={"items": items[1:]})
        assert await e.total() == 30
        assert [(x["merchant"], x["file_index"], x["outcome"]) for x in await rows(e, job)] == [
            ("乙", 1, "recorded"), ("甲", None, "recorded"),
        ]


# === 漏记提示 ===


@contextmanager
def ledger() -> Iterator[Connection]:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "jizhang.db")
        db.init_and_seed(["Alice", "小波"], [])
        with db.session() as conn:
            yield conn


def put(conn: Connection, day: date, note: str, yuan: float = 20, category_id: int = 2, **extra: Any) -> None:
    row = {
        "user_id": 1, "amount_cents": round(yuan * 100), "occurred_at": f"{day} 12:00:00", "category_id": category_id,
        "note": note, "created_at": "", "updated_at": "", **extra,
    }
    conn.execute(f"INSERT INTO expenses ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def every_day(conn: Connection, first: date, last: date, step: int = 1, **extra: Any) -> None:
    for n in range(0, (last - first).days + 1, step):
        put(conn, first + timedelta(days=n), "买菜", **extra)


def test_days_without_a_record():
    today = date(2026, 12, 20)
    with ledger() as conn:
        every_day(conn, date(2026, 11, 1), date(2026, 12, 8))
        every_day(conn, date(2026, 12, 14), date(2026, 12, 17))
        assert find_gaps(conn, 1, today) == [(date(2026, 12, 9), date(2026, 12, 13))], "18、19 号两天很平常，不提"
        assert find_gaps(conn, 1, date(2026, 12, 21))[0] == (date(2026, 12, 18), date(2026, 12, 20))
        put(conn, date(2026, 12, 11), "退掉了", status="deleted")
        assert find_gaps(conn, 1, today) == [], "删掉的也说明那天看过了，剩下的都只有两天"

        assert find_gaps(conn, 2, today) == [], "没怎么记过账的人不提"
        # 四天记一次的人，空三天是常事
        every_day(conn, date(2026, 10, 3), date(2026, 12, 2), step=4, user_id=2)
        assert find_gaps(conn, 2, date(2026, 12, 6)) == []
        assert find_gaps(conn, 2, date(2026, 12, 8)) == [(date(2026, 12, 3), date(2026, 12, 7))]
        # 停了一个多月：回来那天提一次，重新开始记之后就不再翻旧账，也不把这么久的空当当成习惯
        assert find_gaps(conn, 2, date(2027, 2, 1)) == [(date(2026, 12, 3), date(2027, 1, 31))]
        every_day(conn, date(2027, 2, 1), date(2027, 2, 9), step=4, user_id=2)
        assert find_gaps(conn, 2, date(2027, 2, 10)) == []
        recent = [(date(2027, 2, 10), date(2027, 2, 14))]
        assert find_gaps(conn, 2, date(2027, 2, 15)) == recent
        put(conn, date(2027, 2, 15), "买菜", user_id=2)
        assert find_gaps(conn, 2, date(2027, 2, 18)) == recent
        assert find_gaps(conn, 2, date(2027, 3, 1)) == [(date(2027, 2, 16), date(2027, 2, 28))], "过了两周还没补的，不再提"


def missing(conn: Connection, today: date) -> list[str]:
    return [f"{b['label']} {b['month']}" for b in missing_bills(conn, today)]


def test_regular_bills_that_did_not_show_up():
    with ledger() as conn:
        every_day(conn, date(2026, 1, 1), date(2026, 12, 20))
        for month in range(1, 12):
            put(conn, date(2026, month, 4 + month % 7), f"{month}月电费", 200 + month, 4)
            put(conn, date(2026, month, 6 + month % 5), "车充电费", 80, 3)
            put(conn, date(2026, month, 28) + timedelta(days=month % 5), "房租", 3000, 4)  # 有时拖到下个月一两号
            for day in (3, 9, 15, 21):
                put(conn, date(2026, month, day), "停车费", 10, 3)
            if month % 2:
                put(conn, date(2026, month, 11), "", 60, 4, merchant="某某燃气公司")
        put(conn, date(2026, 12, 7), "车充电费", 80, 3)
        assert missing(conn, date(2026, 12, 13)) == [], "往常最晚 10 号，多等三天再提"
        [hint] = missing_bills(conn, date(2026, 12, 14))
        assert (hint["label"], hint["month"], hint["category_name"]) == ("电费", "2026-12", "固定账单"), "记了车充电费不等于记了电费"
        assert hint["text"] == "12月的电费还没记" and hint["usual"] == "往常每月 4 号到 10 号，¥201–211"
        assert "2026-12-04" <= hint["date"] <= "2026-12-10"
        put(conn, date(2026, 12, 12), "十二月水电费", 300, 4)
        assert missing(conn, date(2026, 12, 14)) == [], "换个写法记了，也算记了"

        # 月底交的，跨到下个月初几天也还是同一期；两个月一次的按两个月算
        every_day(conn, date(2026, 12, 21), date(2027, 1, 20))
        assert missing(conn, date(2027, 1, 4)) == [] and missing(conn, date(2027, 1, 5)) == ["房租 2026-12"]
        put(conn, date(2027, 1, 1), "房租", 3000, 4)
        put(conn, date(2027, 1, 7), "电费", 200, 4)
        put(conn, date(2027, 1, 8), "车充电费", 80, 3)
        assert missing(conn, date(2027, 1, 14)) == []
        [gas] = missing_bills(conn, date(2027, 1, 15))
        assert (gas["label"], gas["month"], gas["usual"]) == ("某某燃气公司", "2027-01", "往常每 2 个月 11 号，¥60")


def test_regular_bills_know_when_to_be_quiet():
    with ledger() as conn:
        for month in (1, 2, 3, 6, 7, 8, 9):  # 四五月全家都没记账，七月只漏了宽带费
            every_day(conn, date(2026, month, 1), date(2026, month, 28))
            if month != 7:
                put(conn, date(2026, month, 10), "宽带费", 100, 4)
        assert missing(conn, date(2026, 5, 20)) == [], "大家都没记账的时候，提这一笔没有用"
        assert missing(conn, date(2026, 9, 8)) == ["宽带费 2026-07"], "中间漏了一次的也提"
        assert missing(conn, date(2026, 9, 20)) == [], "过去很久的不翻旧账"
        for month in (10, 11, 12):
            every_day(conn, date(2026, month, 1), date(2026, month, 28))
        assert missing(conn, date(2026, 11, 20)) == ["宽带费 2026-11", "宽带费 2026-10"]
        conn.execute("INSERT INTO skipped_bills (label, month) VALUES ('宽带费', '2026-11')")
        assert missing(conn, date(2026, 11, 20)) == ["宽带费 2026-10"]
        assert missing(conn, date(2026, 12, 20)) == [], "连着三期都没有，多半是停掉了"
        conn.execute("INSERT INTO skipped_bills (label, month) VALUES ('宽带费', '')")
        assert missing(conn, date(2026, 11, 20)) == []


async def test_answering_the_hints():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        for days_ago in (*range(8, 20), 0):
            await e.manual(20, at(days_ago, "12:00"), note="买菜", user_name="小波")
        assert (await e.req("GET", "/hints", 200))["gaps"] == [], "别人的断档不提给我"
        [gap] = (await e.req("GET", "/hints", 200, headers=bob))["gaps"]
        assert (gap["from"], gap["to"]) == (at(7, "")[:10], at(1, "")[:10]) and "连着 7 天" in gap["usual"]
        [seen] = (await e.req("GET", "/hints", 200, headers=e.assistant))["gaps"]
        assert seen["user_name"] == "小波", "助理看得到是谁的"

        body = {"from": gap["from"], "to": gap["to"]}
        await e.req("POST", "/hints/days", 200, json={**body, "user_name": "小波"}, headers=e.assistant)
        assert (await e.req("GET", "/hints", headers=bob))["gaps"] == []
        await e.req("POST", "/hints/days", 200, json={**body, "quiet": False}, headers=bob)
        assert len((await e.req("GET", "/hints", headers=bob))["gaps"]) == 1
        await e.req("POST", "/hints/days", 400, json={"from": gap["to"], "to": gap["from"]})
        await e.req("POST", "/hints/days", 400, json={"from": "昨天"})

        await e.req("POST", "/hints/bills", 200, json={"label": "电费"})
        await e.req("POST", "/hints/bills", 200, json={"label": "水费", "month": "2026-12"})
        assert (await e.req("GET", "/hints"))["muted"] == ["电费"]
        await e.req("POST", "/hints/bills", 200, json={"label": "电费", "skip": False})
        assert (await e.req("GET", "/hints"))["muted"] == []


# === 批量整理 ===


async def test_many_bills_at_once():
    async with env() as e:
        made = [await e.manual(10 + n, at(n, "12:00")) for n in range(4)]
        ids = [x["id"] for x in made]
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        await e.text([bill(at(5, "09:00"), 7, "某某小店", confidence="low")])
        await e.text([bill(at(3, "20:00"), 13, "某某小店")])
        unsure, twin = sorted(await e.queue(), key=lambda x: x["amount_yuan"])
        chosen = [*ids[:3], unsure["id"], twin["id"]]
        r = await e.req("POST", "/expenses/batch", 200, json={"ids": chosen, "category_id": cats["孩子"]})
        assert r["changed"] == 5 and [x["id"] for x in await e.queue()] == [twin["id"]], "只有分类不用再问了，是不是重复还得问"
        assert {x["category_name"] for x in await bills(e)} == {"孩子", "日常吃喝"}
        await e.req("POST", f"/activity/{r['batch']}/undo", 200)
        assert {x["category_name"] for x in await bills(e)} == {"日常吃喝"} and len(await e.queue()) == 2
        await e.req("DELETE", f"/expenses/{twin['id']}", 200)
        r = await e.req("POST", "/expenses/batch", 200, json={"ids": ids, "category_id": cats["日常吃喝"]})
        assert r == {"changed": 0, "batch": None}

        r = await e.req("POST", "/expenses/batch", 200, json={"ids": ids, "action": "delete"})
        assert r["changed"] == 4 and await e.total() == 7
        titles = [x["title"] for x in (await e.req("GET", "/activity"))["items"]]
        assert titles[0] == "删除了 4 笔，共 ¥46.00"
        await e.req("POST", f"/activity/{r['batch']}/undo", 200)
        assert await e.total() == 53
        for wrong in ({}, {"ids": []}, {"ids": ids}, {"ids": ["x"], "action": "delete"}):
            await e.req("POST", "/expenses/batch", 400, json=wrong)

        # 几百笔的账本，流水一直往下翻，再点「全选」
        everything = {"ids": [*ids, *range(10_000, 11_000)], "category_id": cats["孩子"]}
        assert (await e.req("POST", "/expenses/batch", 200, json=everything))["changed"] == 4
        r = await e.req("POST", "/expenses/batch", 400, json={"ids": list(range(MAX_BATCH + 1)), "action": "delete"})
        assert "分几次" in r["error"] and await e.total() == 53


async def test_recycle_bin_lists_the_latest_first():
    async with env() as e:
        old, new = await e.manual(1, at(1, "12:00")), await e.manual(2, at(9, "12:00"))
        for x in (old, new):
            await e.req("DELETE", f"/expenses/{x['id']}", 200)
        with e.db.session() as c:
            c.execute("UPDATE expenses SET updated_at = ? WHERE id = ?", (at(0, "11:00"), new["id"]))
            c.execute("UPDATE expenses SET updated_at = ? WHERE id = ?", (at(0, "10:00"), old["id"]))
        got = (await e.req("GET", "/expenses?status=deleted&sort=updated", 200))["expenses"]
        assert [x["id"] for x in got] == [new["id"], old["id"]], "按删除的先后，不按消费日期"


async def test_merging_categories_can_be_undone():
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        kept = await e.manual(10, at(1, "12:00"), category_name="聚餐玩乐")
        gone = await e.manual(20, at(1, "13:00"), category_name="聚餐玩乐")
        await e.req("DELETE", f"/expenses/{gone['id']}", 200)
        with e.db.session() as c:
            c.execute("UPDATE expenses SET updated_at = '2026-01-01 00:00:00' WHERE id = ?", (gone["id"],))
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "某某影城", "category_id": cats["聚餐玩乐"]})
        await e.req("PATCH", f"/categories/{cats['服饰美妆']}", 200, json={"is_active": False})

        async def state() -> tuple[Any, ...]:
            meta = await e.req("GET", "/meta")
            rule = next(r for r in (await e.req("GET", "/merchant-rules"))["rules"] if r["pattern"] == "某某影城")
            names = {x["category_name"] for s in ("active", "deleted") for x in await bills(e, s)}
            return names, rule["category_name"], next(c["is_active"] for c in meta["categories"] if c["name"] == "聚餐玩乐")

        path = f"/categories/{cats['聚餐玩乐']}/merge"
        for wrong in (cats["聚餐玩乐"], cats["服饰美妆"], 999):
            await e.req("POST", path, 400, json={"into_category_id": wrong})
        r = await e.req("POST", path, 200, json={"into_category_id": cats["日常吃喝"]})
        assert r["changed"] == 2 and await state() == ({"日常吃喝"}, "日常吃喝", False)
        assert (await bills(e, "deleted"))[0]["updated_at"][:10] == "2026-01-01", "回收站还是按删除的先后排"
        undone = await e.req("POST", f"/activity/{r['batch']}/undo", 200)
        assert undone["ok"] and await state() == ({"聚餐玩乐"}, "聚餐玩乐", True)

        # 搬过去之后又改过其中一笔：整个拒绝，不能只搬回来一半
        r = await e.req("POST", path, 200, json={"into_category_id": cats["日常吃喝"]})
        await e.req("PATCH", f"/expenses/{kept['id']}", 200, json={"amount_yuan": 11})
        await e.req("POST", f"/activity/{r['batch']}/undo", 409)
        assert (await state())[2] is False


# === 升级与备份 ===


async def test_backup_brings_back_records_and_answers():
    async with env() as e:
        job = await e.images([bill(at(2, "10:00"), 100, SHOP, refunded_yuan=30), bill(at(2, "12:00"), 7, "某人", tx_type="income")])
        days = {"from": at(5, "")[:10], "to": at(4, "")[:10]}
        await e.req("POST", "/hints/days", 200, json=days)
        await e.req("POST", "/hints/bills", 200, json={"label": "电费"})
        before = await rows(e, job)
        name = (await e.req("POST", "/backups", 201))["files"][0]["name"]

        income = next(r for r in before if r["outcome"] == "income")
        await e.req("POST", f"/inbox/rows/{income['id']}/resolve", 200, json={"action": "record"})
        await e.req("POST", "/hints/days", 200, json={**days, "quiet": False})
        await e.req("POST", "/hints/bills", 200, json={"label": "电费", "skip": False})
        assert await e.total() == 77 and await rows(e, job) != before
        await e.req("POST", f"/backups/{name}/restore", 200)
        assert await e.total() == 70 and await rows(e, job) == before, "哪一行怎么处理的也回到当时"
        assert (await e.req("GET", "/hints"))["muted"] == ["电费"]
        with e.db.session() as c:
            assert c.execute("SELECT COUNT(*) FROM quiet_days").fetchone()[0] == 2


def make_it_version_two(path: Path) -> None:
    """把账本退回第二期的结构：没有退款这一项，也没有逐行的识别记录。"""
    conn = sqlite3.connect(path)
    for obj in ("TRIGGER trg_expense_created", "TRIGGER trg_expense_changed", "INDEX idx_expenses_user_paid",
                "TABLE inbox_rows", "TABLE quiet_days", "TABLE skipped_bills"):
        conn.execute(f"DROP {obj}")
    conn.execute("ALTER TABLE expenses DROP COLUMN refunded_cents")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()


async def test_upgrade_makes_up_rows_for_bills_already_recorded():
    async with env() as e:
        job = await e.images([bill(at(2, "10:00"), 100, SHOP), bill(at(2, "00:00")[:10], 8, "停车场"), bill(at(2, "12:00"), 7, "某人", tx_type="income")])
        said = await e.text([bill(at(2, "13:00"), 15, note="早餐")])
        first = next(x for x in await bills(e) if x["merchant"] == SHOP)
        await e.req("PATCH", f"/expenses/{first['id']}", 200, json={"amount_yuan": 90, "merchant": "改过名的店"})
        e.drop_background_work()
        make_it_version_two(e.db.db_path)
        old = e.cfg.data_dir / "old.db"
        shutil.copy(e.db.db_path, old)
        e.restart()
        got = await rows(e, job)
        assert [(r["merchant"], r["amount_yuan"], r["file_index"], r["outcome"]) for r in got] == [
            (SHOP, 100, 0, "recorded"), ("停车场", 8, 0, "recorded"),
        ], "记的是截图上原来的样子"
        assert got[0]["expense"]["merchant"] == "改过名的店" and await outcomes(e, said) == ["recorded"]
        assert (await e.req("GET", f"/inbox/{job['job_id']}"))["job"]["summary"]["skipped_non_expense"] == 1
        r = await recheck(e, job, [bill(at(2, "10:00"), 100, SHOP), bill(at(2, "00:00")[:10], 8, "停车场")])
        assert r["inserted_count"] == 0 and await e.total() == 113

        # 第二期留下的备份，现在也能恢复
        with old.open("rb") as f:
            name = (await e.req("POST", "/backups/upload", 201, content=f.read()))["name"]
        await e.manual(1000, at(0, "10:00"))
        await e.req("POST", f"/backups/{name}/restore", 200)
        assert await e.total() == 113 and len(await rows(e, job)) == 2


if __name__ == "__main__":
    run_tests(dict(globals()))
