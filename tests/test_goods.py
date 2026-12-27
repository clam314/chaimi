"""
一单里有几类商品的回归测试：按商品类别拆成几笔，各归各的分类，总额始终等于实付的钱，也不会和别的截图、手记、退款算重。
运行：.venv/bin/python tests/test_goods.py
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

from test_business_rules import at, bill, env, run_tests
from test_import import csv_of, qianji, upload

from app.ai import build_extraction_prompt, normalize_parsed_items
from app.ledger import share_out, split_amounts

KID, HOME, FOOD = "孩子", "居家百货", "日常吃喝"
SHOP = "某某旗舰店"


def goods(*items: tuple[str, float, str]) -> list[dict[str, Any]]:
    return [{"name": n, "amount_yuan": y, "category_name": c} for n, y, c in items]


MIXED = goods(("儿童牙膏", 30, KID), ("抽纸", 50, HOME), ("洗衣液", 40, HOME))  # 标价 120


def order(when: str, yuan: float = 100, items: Any = None, merchant: str = SHOP, **extra: Any) -> dict[str, Any]:
    """订单详情页：标价 120，默认实付 100。"""
    return bill(when, yuan, merchant, note="抽纸等", category_name=HOME, goods=MIXED if items is None else items, **extra)


async def shown(e: Any, status: str = "active") -> dict[str, float]:
    """分类 -> 金额。同一分类有几笔的加在一起。"""
    out: dict[str, float] = {}
    for b in (await e.req("GET", f"/expenses?status={status}"))["expenses"]:
        out[b["category_name"]] = round(out.get(b["category_name"], 0) + b["amount_yuan"], 2)
    return out


async def bill_ids(e: Any) -> list[int]:
    return sorted(b["id"] for b in (await e.req("GET", "/expenses"))["expenses"])


async def rows(e: Any, job_id: int) -> list[dict[str, Any]]:
    return (await e.req("GET", f"/inbox/{job_id}", 200))["job"]["rows"]


# === 怎么拆 ===


def read(goods_: Any, total: float = 100, **extra: Any) -> Any:
    raw = order(at(0, "10:00"), total, goods_, **extra)
    return normalize_parsed_items([raw], at(0, "12:00"), {KID, HOME, FOOD}, FOOD)[0]


def test_discount_is_shared_and_adds_up_to_what_was_paid():
    item = read(MIXED)
    assert [(p["category_name"], p["amount_cents"], p["note"]) for p in item.parts] == [
        (HOME, 7500, "抽纸、洗衣液"), (KID, 2500, "儿童牙膏"),
    ]
    for total in (99.99, 0.03, 33.34, 131.07):  # 运费也一样，摊到各类里
        assert sum(p["amount_cents"] for p in read(MIXED, total).parts) == round(total * 100)
    assert share_out(100, [1, 1, 1]) in ([34, 33, 33], [33, 34, 33], [33, 33, 34])
    assert split_amounts([{"amount_cents": 50}, {"amount_cents": 50}], 99) == [], "退得只剩一分钱，不够分"


def test_only_splits_when_it_is_clear_what_each_kind_cost():
    assert read(goods(("抽纸", 50, HOME), ("洗衣液", 40, HOME))).parts == [], "都是一类的，记一笔就够了"
    for unclear in (
        goods(("儿童牙膏", 0, KID), ("抽纸", 50, HOME)),  # 看不清价格
        goods(("儿童牙膏", 10, KID), ("抽纸", 20, HOME)),  # 付了 100 只看到 30 的东西，没显示全
    ):
        item = read(unclear)
        assert item.parts == [] and item.confidence == "low" and KID in item.low_confidence_reason, "拿不准就不拆，让人看一眼"
    odd = read(goods(("儿童牙膏", 50, KID), ("说不清", 50, "没有这个分类")))
    assert {p["category_name"] for p in odd.parts} == {KID, FOOD} and odd.confidence == "low"
    for junk in ("抽纸", [None, 3], {"name": "抽纸"}, []):
        assert read(junk).parts == []


def test_prompt_asks_for_goods_and_follows_the_threshold():
    text = build_extraction_prompt(at(0, "12:00"), [{"name": FOOD}], [], large_transfer_yuan=350)
    assert "goods" in text and "350 元" in text and "200 元" not in text


# === 记账 ===


async def test_one_order_becomes_one_bill_per_kind():
    async with env() as e:
        r = await e.images([order(at(0, "10:00")), bill(at(0, "11:00"), 12, "面馆")])
        assert r["inserted_count"] == 2 and r["split_orders"] == 1 and len(await bill_ids(e)) == 3
        assert await shown(e) == {HOME: 75, KID: 25, FOOD: 12} and await e.total() == 112
        parts = [b for b in (await e.req("GET", "/expenses"))["expenses"] if b["split_of_id"]]
        assert {b["order_yuan"] for b in parts} == {100} and len({b["split_of_id"] for b in parts}) == 1
        assert all(b["merchant"] == SHOP and b["image_url"] and not b["needs_review"] for b in parts)
        row = next(x for x in await rows(e, r["job_id"]) if x["merchant"] == SHOP)
        assert row["amount_yuan"] == 100 and row["action"] == "" and len(row["split_into"]) == 2
        assert (await e.req("GET", "/activity?topic=expense"))["items"] == [], "新记的账不该混进“修改和删除”"
        months = (await e.req("GET", "/stats/monthly"))["by_category"]
        assert sum(c["amount_yuan"] for c in months) in (112, 100, 12)  # 跨月时只数得到一部分


async def test_goods_win_over_the_shop_rule():
    async with env() as e:
        await e.req("POST", "/merchant-rules", 201, json={"pattern": SHOP, "category_name": FOOD})
        await e.images([order(at(0, "10:00"))])
        assert await shown(e) == {HOME: 75, KID: 25}
        await e.images([bill(at(0, "11:00"), 20, SHOP, category_name=HOME)])
        assert (await shown(e))[FOOD] == 20, "看不出几类东西的，照旧按记住的商户归类"


# === 不和别的记录算重 ===


async def test_the_same_order_seen_again_is_not_counted_twice():
    async with env() as e:
        await e.images([order(at(1, "10:00"))])
        r = await e.images([order(at(1, "10:00"))])  # 又截了一次
        assert r["skipped_overlap"] == 1 and r["inserted_count"] == 0
        r = await e.images([order(at(1, "10:00"), items=[])])  # 这次没看出有几类
        assert r["skipped_overlap"] == 1
        await e.images([bill(at(1, "10:03"), 100, "拼多多平台商户")])  # 微信账单里只有一个总额
        dup = (await e.queue())[0]
        assert dup["review_kind"] == "duplicate" and dup["duplicate_target"]["split_of_id"] and await e.total() == 100
        await e.resolve(dup["id"], "merge_into_existing")
        assert await shown(e) == {HOME: 75, KID: 25} and await e.queue() == []
        r = await e.images([bill(at(1, "10:03"), 100, "拼多多平台商户")])
        assert r["skipped_overlap"] == 1 and await e.total() == 100
        # 正好和其中一样的价钱相同的，是另一笔消费
        r = await e.images([bill(at(1, "10:05"), 25, "拼多多平台商户")])
        assert r["flagged_review"] == 0 and await e.total() == 125


async def test_deleting_one_part_does_not_release_the_held_total():
    async with env() as e:
        await e.images([order(at(1, "10:00"))])
        ids = await bill_ids(e)
        await e.images([bill(at(1, "10:03"), 100, "拼多多平台商户")])
        await e.req("DELETE", f"/expenses/{ids[0]}", 200)  # 第一笔不想记
        assert await shown(e) == {KID: 25} and len(await e.queue()) == 1, "整单的那条还得挂着"
        r = await e.images([order(at(1, "10:00"))], [bill(at(1, "10:04"), 100, "淘宝")])
        assert r["skipped_overlap"] == 1 and r["flagged_review"] == 1 and await e.total() == 25
        for q in await e.queue():
            await e.resolve(q["id"], "discard")
        await e.req("DELETE", f"/expenses/{ids[1]}", 200)
        assert await e.total() == 0


async def test_list_row_first_then_the_order_page_explains_it():
    """最常见的顺序：先传微信账单，只看得到“拼多多 100”；再补一张订单详情。"""
    async with env() as e:
        await e.images([bill(at(1, "10:03"), 100, "拼多多平台商户", confidence="low")])
        await e.images([order(at(1, "10:00"))])
        held = next(q for q in await e.queue() if q["status"] == "pending_confirm")
        assert "2 类" in held["review_reason"] and await e.total() == 100
        await e.resolve(held["id"], "merge_into_existing")
        assert await shown(e) == {HOME: 75, KID: 25} and await e.queue() == []


async def test_hand_record_blocks_double_counting_and_can_be_split_later():
    async with env() as e:
        await e.manual(100, at(1, "09:50"), note="网购")
        r = await e.images([order(at(1, "10:00"))])
        held = (await e.queue())[0]
        await e.resolve(held["id"], "merge_into_existing")
        assert await shown(e) == {FOOD: 100}, "手记时人已经定了分类，不擅自拆"
        row = (await rows(e, r["job_id"]))[0]
        assert row["action"] == "split" and [g["amount_yuan"] for g in row["goods"]] == [75, 25]
        done = await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "split"})
        assert await shown(e) == {HOME: 75, KID: 25}
        assert (await rows(e, r["job_id"]))[0]["action"] == ""
        await e.req("POST", f"/activity/{done['batch']}/undo", 200)
        assert await shown(e) == {FOOD: 100}, "拆错了能一步撤销"
        assert await shown(e, "deleted") == {HOME: 100}, "回收站里只有并掉的那条，不能留着拆出来的"
        assert (await rows(e, r["job_id"]))[0]["action"] == "split"
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "split"})
        assert await shown(e) == {HOME: 75, KID: 25} and await e.total() == 100
        # 拆开之后又手记了一遍整单
        again = await e.manual(100, at(1, "20:00"))
        assert [d["order_yuan"] for d in again["possible_duplicates"]] == [100]


async def test_held_order_splits_when_confirmed_unless_someone_picked_a_category():
    async with env() as e:
        for day, answer in ((1, {"action": "confirm"}), (3, {"action": "update", "category_name": FOOD})):
            await e.manual(100, at(day, "09:50"))
            await e.images([order(at(day, "10:00"))])
            held = (await e.queue())[0]
            await e.req("POST", f"/expenses/{held['id']}/resolve", 200, json=answer)
        assert await shown(e) == {HOME: 75, KID: 25, FOOD: 300} and await e.queue() == []


async def test_skipped_order_can_still_be_recorded_split():
    async with env() as e:
        r = await e.images([order(at(1, "10:00"))])
        r = await e.images([order(at(1, "10:00"))])
        row = (await rows(e, r["job_id"]))[0]
        assert row["outcome"] == "overlap" and row["action"] == "record"
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "record"})
        assert await shown(e) == {HOME: 150, KID: 50}


async def test_deleted_order_comes_back_whole():
    async with env() as e:
        r = await e.images([order(at(1, "10:00"))])
        for i in await bill_ids(e):
            await e.req("DELETE", f"/expenses/{i}", 200)
        row = (await rows(e, r["job_id"]))[0]
        assert row["action"] == "restore" and [b["status"] for b in row["split_into"]] == ["deleted"] * 2
        assert (await e.images([order(at(1, "10:00"))]))["skipped_overlap"] == 1 and await e.total() == 0
        for b in row["split_into"]:
            await e.req("POST", f"/expenses/{b['id']}/restore", 200)
        assert await shown(e) == {HOME: 75, KID: 25}


async def test_remembering_a_shop_leaves_split_orders_alone():
    async with env() as e:
        await e.images([order(at(2, "10:00"), confidence="low")])
        await e.images([bill(at(1, "10:00"), 20, SHOP, confidence="low")])
        single = next(q for q in await e.queue() if q["amount_yuan"] == 20)
        await e.req("POST", f"/expenses/{single['id']}/resolve", 200, json={
            "action": "update", "category_name": FOOD, "save_merchant_rule": True,
        })
        assert (await e.req("GET", "/merchant-rules"))["rules"] and await shown(e) == {HOME: 75, KID: 25, FOOD: 20}


async def test_saying_it_again_in_words_is_pointed_out():
    async with env() as e:
        await e.images([order(at(0, "10:00"))])
        r = await e.text([bill(at(0, "11:00"), 100, "", note="网购", category_name=HOME, goods=MIXED)])
        assert r["flagged_review"] == 1 and r["split_orders"] == 0


async def test_imported_file_with_the_whole_order_is_seen_as_recorded():
    async with env() as e:
        await e.images([order(at(1, "10:00"))])
        old = csv_of(qianji(1, at(1, "10:00"), "购物", 100), qianji(2, at(1, "12:00"), "购物", 66))
        p = await upload(e, old)
        assert p["twins"]["count"] == 1 and "100.00" in p["twins"]["lines"][0] and p["count"] == 1


async def test_assistant_can_send_goods_too():
    async with env(ai_models=[]) as e:
        job = await e.req("POST", "/inbox", files=[("files", ("a.jpg", b"img", "image/jpeg"))])
        pending = (await e.req("GET", "/inbox/pending", headers=e.assistant))["pending_jobs"][0]
        assert "goods" in pending["instructions"]
        r = await e.req("POST", f"/inbox/{job['job_id']}/complete", 200, headers=e.assistant, json={"items": [order(at(0, "10:00"))]})
        assert r["split_orders"] == 1 and await shown(e) == {HOME: 75, KID: 25}


async def test_recognizing_again_offers_to_split_old_orders():
    async with env() as e:
        r = await e.images([order(at(1, "10:00"), items=[])])  # 旧版识别的，当时没看商品
        with_goods = [order(at(1, "10:00"))]
        with patch("app.ai._call_gemini", return_value={"items": with_goods}):
            await e.req("POST", f"/inbox/{r['job_id']}/recheck", 200, json={"file_index": 0})
        row = (await rows(e, r["job_id"]))[0]
        assert row["action"] == "split" and await shown(e) == {HOME: 100}, "记过的不擅自改，由人决定"
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "split"})
        with patch("app.ai._call_gemini", return_value={"items": with_goods}):
            await e.req("POST", f"/inbox/{r['job_id']}/recheck", 200, json={"file_index": 0})
        row = (await rows(e, r["job_id"]))[0]
        assert row["outcome"] == "recorded" and await shown(e) == {HOME: 75, KID: 25}


# === 退款 ===


async def test_whole_order_refunded():
    async with env() as e:
        await e.images([order(at(2, "10:00"))])
        await e.images([bill(at(2, "10:00"), 100, SHOP, raw_excerpt="已全额退款", tx_type="refund", refunded_yuan=100)])
        q = await e.queue()
        assert len(q) == 2 and {x["review_kind"] for x in q} == {"refund"} and await e.total() == 0
        await e.images([bill(at(1, "09:00"), 100, SHOP, tx_type="refund")])  # 退款到账的那行，说的是同一件事
        for x in q:
            await e.resolve(x["id"], "discard")
        assert await e.total() == 0 and await e.queue() == []

    async with env() as e:
        await e.images([order(at(2, "10:00"))])
        await e.images([bill(at(1, "09:00"), 100, SHOP, tx_type="refund")])
        assert await e.total() == 0 and len(await e.queue()) == 2


async def test_one_item_refunded_comes_off_that_kind():
    async with env() as e:
        await e.images([order(at(2, "10:00"))])
        await e.images([bill(at(1, "09:00"), 25, SHOP, tx_type="refund")])
        q = await e.queue()
        assert len(q) == 1 and q[0]["category_name"] == KID and await shown(e) == {HOME: 75}
        # 原消费行上也标着“已退款(¥25)”，说的是同一笔
        await e.images([bill(at(2, "10:00"), 100, SHOP, refunded_yuan=25)])
        assert await e.total() == 75
        await e.resolve(q[0]["id"], "discard")
        await e.images([bill(at(2, "10:00"), 100, SHOP, refunded_yuan=25, note="又截一次")])
        assert await e.total() == 75 and await e.queue() == []


async def test_vague_partial_refund_is_shared_and_asked_once():
    async with env() as e:
        await e.images([order(at(2, "10:00"))])
        await e.images([bill(at(2, "10:00"), 100, SHOP, refunded_yuan=40)])
        assert await shown(e) == {HOME: 45, KID: 15}
        q = await e.queue()
        assert len(q) == 1 and q[0]["review_kind"] == "partial_refund" and q[0]["order_yuan"] == 100
        await e.images([bill(at(1, "09:00"), 40, SHOP, tx_type="refund")])
        assert await e.total() == 60, "退款到账那行和标记说的是同一笔，不能再扣一次"

    async with env() as e:  # 订单页上自己就标着退了多少
        r = await e.images([order(at(2, "10:00"), refunded_yuan=40)])
        assert await shown(e) == {HOME: 45, KID: 15} and r["flagged_review"] == 1
        await e.images([bill(at(1, "09:00"), 40, SHOP, tx_type="refund")])
        assert await e.total() == 60


async def test_pointing_out_a_refund_bigger_than_any_single_part():
    async with env() as e:
        await e.images([order(at(2, "10:00"), merchant="拼多多")])
        ids = await bill_ids(e)
        r = await e.images([bill(at(1, "09:00"), 90, "拼多多", tx_type="refund")])
        row = (await rows(e, r["job_id"]))[0]
        assert row["action"] == "refund" and {c["id"] for c in row["candidates"]} == set(ids)
        await e.req("POST", f"/inbox/rows/{row['id']}/resolve", 200, json={"action": "refund", "expense_id": ids[1]})
        assert await e.total() == 10 and sum((await shown(e)).values()) == 10


if __name__ == "__main__":
    run_tests(dict(globals()))
