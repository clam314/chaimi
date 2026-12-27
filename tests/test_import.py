"""
导入 CSV 的回归测试：认列、归类、查重、撤销，以及看不懂的不能悄悄导进去。
运行：.venv/bin/python tests/test_import.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_accounts import bearer, names
from test_business_rules import Env, at, env, run_tests

from app.config import Settings
from app.ledger import LedgerError

QIANJI_HEAD = "ID,时间,分类,二级分类,类型,金额,币种,账户1,账户2,备注,已报销,手续费,优惠券,记账者,账单标记,标签,账单图片,关联账单"


def qianji(n: int, when: str, category: str, yuan: Any, **extra: str) -> str:
    row = {
        "ID": f"qj17000000000000{n:05d}", "时间": when, "分类": category, "类型": "支出", "金额": str(yuan), "币种": "CNY",
        "记账者": "Alice", **extra,
    }
    return ",".join(row.get(h, "") for h in QIANJI_HEAD.split(","))


def csv_of(*rows: str, head: str = QIANJI_HEAD) -> bytes:
    return "\n".join([head, *rows]).encode("utf-8-sig")


async def upload(e: Env, data: bytes, expect: int = 200, really: bool = False, **choices: Any) -> dict[str, Any]:
    return await e.req(
        "POST", "/import" if really else "/import/preview", 201 if really and expect == 200 else expect,
        files={"file": ("旧账本.csv", data, "text/csv")}, data={"choices": json.dumps(choices)},
    )


async def active(e: Env, **query: str) -> list[dict[str, Any]]:
    params = {"status": "active", "limit": "500", **query}
    return (await e.req("GET", "/expenses", 200, params=params))["expenses"]


def where(p: dict[str, Any], kind: str = "categories") -> dict[str, Any]:
    return {x["name"]: x["to"] for x in p[kind]}


async def test_import_from_qianji():
    data = csv_of(
        qianji(1, "2025-03-01 12:10:00", "三餐", 25.5, 二级分类="外卖"),
        qianji(2, "2025-03-02 18:00:00", "水果", "1200.00", 记账者="小波"),
        qianji(3, "2025-03-03 08:00:00", "医疗", 30, 备注="体温计"),
        qianji(4, "2025-03-04 09:00:00", "工资", 9999, 类型="收入"),
        qianji(5, "2025-03-05 09:00:00", "转账", 500, 类型="转账"),
        qianji(6, "2025-03-06 21:00:00", "零食", 8, 二级分类="其他"),
        qianji(7, "2025-03-06 21:00:09", "零食", 8, 二级分类="其他"),
    )
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        p = await upload(e, data)
        assert (p["count"], p["total_yuan"], p["skipped"], p["known"]) == (5, 1271.5, 2, 0)
        assert (p["first"], p["last"]) == ("2025-03-01", "2025-03-06")
        assert where(p) == {
            "三餐": cats["日常吃喝"], "水果": cats["日常吃喝"], "零食": cats["日常吃喝"], "医疗": cats["医疗健康"],
        }
        assert where(p, "members") == {"Alice": 1, "小波": 2} and not await active(e), "预览不能写进账本"

        done = await upload(e, data, really=True, categories={"水果": cats["孩子"]})
        assert (done["count"], done["total_yuan"], done["to_review"]) == (5, 1271.5, 1)
        got = [(b["note"], b["category_name"], b["user_name"], b["amount_yuan"]) for b in await active(e)]
        assert got == [
            ("零食", "日常吃喝", "Alice", 8), ("零食", "日常吃喝", "Alice", 8), ("体温计", "医疗健康", "Alice", 30),
            ("水果", "孩子", "小波", 1200), ("外卖", "日常吃喝", "Alice", 25.5),
        ], "原来更细的叫法留在备注里"
        [tapped] = await e.queue()
        assert "只隔了 9 秒" in tapped["review_reason"] and tapped["status"] == "active"
        nightly = await e.req("GET", "/review-queue?recent_days=2", headers=e.assistant)
        assert nightly["recent_active_expenses"] == [], "几年前的旧账不用助理当晚复核"

        # 同一个文件再导一次，什么都不会多出来；删掉过的也不会跑回来
        await e.req("DELETE", f"/expenses/{tapped['id']}", 200)
        extra = "\n" + qianji(8, "2025-03-07 08:00:00", "三餐", 6)
        again = await upload(e, data + (extra * 2).encode())
        assert (again["known"], again["count"], again["total_yuan"]) == (6, 1, 6), "文件里重复的行也只算一次"
        assert (await upload(e, data + (extra * 2).encode(), really=True))["count"] == 1
        await upload(e, data, 400, really=True)


async def test_undoing_an_import_leaves_no_trace():
    async with env() as e:
        mine = await e.manual(20, "2025-03-01 12:00:00", note="自己记的")
        data = csv_of(
            qianji(1, "2025-03-01 12:10:00", "三餐", 25), qianji(2, "2025-03-02 12:10:00", "猫咪", 60, 记账者="小明"),
        )
        done = await upload(e, data, really=True, categories={"猫咪": "new"}, members={"小明": "new"})
        [entry] = [x for x in (await e.req("GET", "/activity"))["items"] if x["id"] == done["batch"]]
        assert entry["title"] == "导入 2 笔历史账单，计入 ¥85.00（旧账本.csv）" and entry["can_undo"]
        assert "小明" in await names(e)

        changed = next(b for b in await active(e) if b["user_name"] == "小明")
        await e.req("PATCH", f"/expenses/{changed['id']}", 200, json={"note": "猫粮"})
        await e.req("POST", f"/activity/{done['batch']}/undo", 409)
        assert len(await active(e)) == 3, "后来有人改过其中一笔，就整个拒绝，不能只撤一半"
        fixed = (await e.req("GET", "/activity"))["items"][0]
        await e.req("POST", f"/activity/{fixed['id']}/undo", 200)

        await e.req("POST", f"/activity/{done['batch']}/undo", 200)
        assert [b["id"] for b in await active(e)] == [mine["id"]] and not await active(e, status="deleted")
        meta = await e.req("GET", "/meta")
        assert not next(c for c in meta["categories"] if c["name"] == "猫咪")["is_active"], "跟着新建的分类也停用"
        p = await upload(e, data)
        assert p["count"] == 2 and p["known"] == 0, "撤销之后，同一个文件还能再导"
        assert where(p)["猫咪"] is None
        await upload(e, data, really=True, categories={"猫咪": "new"})
        meta = await e.req("GET", "/meta")
        assert [c["is_active"] for c in meta["categories"] if c["name"] == "猫咪"] == [True], "重新启用，不会建出两个"


async def test_what_cannot_be_recognized_must_be_chosen():
    async with env() as e:
        data = csv_of(
            qianji(1, "2025-03-01 12:10:00", "🍜 餐饮", 25), qianji(2, "2025-03-02 12:10:00", "手工材料", 60, 记账者="小明"),
        )
        p = await upload(e, data)
        assert where(p)["手工材料"] is None and where(p, "members")["小明"] is None
        assert where(p)["🍜 餐饮"], "名字前面带表情的也认得"
        assert [x["name"] for x in p["categories"]][0] == "手工材料", "要选的排在前面"
        assert [(s["member"], s["category"]) for s in p["samples"]] == [("", ""), ("Alice", "日常吃喝")]
        chosen = await upload(e, data, categories={"手工材料": "new"}, members={"小明": 2})
        shown = [(s["member"], s["category"]) for s in chosen["samples"]]
        assert shown[0] == ("小波", "手工材料"), "给人看的是导入以后的样子"
        r = await upload(e, data, 400, really=True)
        assert "手工材料" in r["error"] and "小明" in r["error"] and not await active(e)
        # 选了不存在的，等于没选
        await upload(e, data, 400, really=True, categories={"手工材料": 999}, members={"小明": 1})
        await upload(e, data, really=True, categories={"手工材料": 1}, members={"小明": 2})
        assert {b["user_name"] for b in await active(e)} == {"Alice", "小波"}


async def test_already_recorded_bills_are_not_counted_twice():
    async with env() as e:
        lunch = await e.manual(30, "2025-03-01 12:00:00", note="午饭")
        await e.manual(50, "2025-03-02 12:00:00", note="退过款", paid_yuan=50, amount_yuan=38)
        data = csv_of(
            qianji(1, "2025-03-01 13:20:00", "三餐", 30), qianji(2, "2025-03-01 19:00:00", "三餐", 30),
            qianji(3, "2025-03-02 13:20:00", "三餐", 50), qianji(4, "2025-03-03 13:20:00", "三餐", 30),
            qianji(5, "2025-03-01 13:20:00", "三餐", 30, 记账者="小波"),
        )
        p = await upload(e, data)
        assert p["twins"] == {"count": 2, "lines": ["2025-03-01 三餐 ¥30.00", "2025-03-02 三餐 ¥50.00"]}
        assert p["count"] == 3, "账本里的一笔只抵一笔；别人的、别的日子的不算重复"
        await upload(e, data, really=True)
        assert await e.total() == 30 + 38 + 90

        # 上次没导的，想要的话放进待核对，逐笔看
        p = await upload(e, data)
        assert (p["known"], p["count"], p["twins"]["count"]) == (3, 0, 2)
        await upload(e, data, 400, really=True)
        done = await upload(e, data, really=True, twins=True)
        assert (done["count"], done["total_yuan"], done["to_review"]) == (2, 0, 2) and await e.total() == 158
        first = next(b for b in await e.queue() if b["duplicate_target"]["id"] == lunch["id"])
        await e.resolve(first["id"], "confirm")
        assert await e.total() == 188


async def test_second_bill_of_the_day_is_not_taken_for_the_first():
    async with env() as e:
        first = qianji(1, "2025-03-01 08:00:00", "交通", 4)
        await upload(e, csv_of(first), really=True)
        p = await upload(e, csv_of(first, qianji(2, "2025-03-01 18:00:00", "交通", 4)))
        assert (p["known"], p["count"], p["twins"]["count"]) == (1, 1, 0)


async def test_unclear_rows_are_listed_not_guessed():
    async with env() as e:
        p = await upload(e, csv_of(
            qianji(1, "2025-03-01 12:10:00", "三餐", 25),
            qianji(2, "昨天", "三餐", 25),
            qianji(3, "2025-03-01 12:10:00", "三餐", "二十五"),
            qianji(4, "2025-03-01 12:10:00", "旅行", 30, 币种="USD", 备注="纪念品"),
            qianji(5, "2025-03-01 12:10:00", "三餐", -12),
            qianji(6, "2025-03-01 12:10:00", "三餐", 12, 类型="退款"),
            qianji(7, "2025-02-30 12:10:00", "三餐", 12),
            qianji(8, "2025-03-01 12:10:00", "三餐", 0),
            qianji(9, "2025-03-01 12:10:00", "三餐", "1" * 30),
            qianji(10, "2025-03-01 12:10:00", "三餐", 13800138000),
            "", "合计,,,,,99",
        ))
        assert (p["count"], p["total_yuan"], p["skipped"]) == (1, 25, 2)
        lines = p["problems"]["lines"]
        assert [l.split(" ")[1] for l in lines] == ["3", "4", "5", "6", "7", "8", "10", "11"], "行号和表格软件里看到的一样"
        assert lines[2] == "第 5 行 2025-03-01 12:10 纪念品 30：币种是 USD，请换算成人民币后手动补记"
        for part, line in zip(("时间", "金额", "币种", "正负", "退款", "时间", "看不懂金额", "大得离谱"), lines, strict=True):
            assert part in line

        for wrong, why in (
            (b"PK\x03\x04rest", "另存为 CSV"), ("姓名,电话\n甲,1".encode(), "表头"), (b"", "表头"), (b"\x81\xff\x00", "编码"),
        ):
            assert why in (await upload(e, wrong, 400))["error"]
        await e.req("POST", "/import/preview", 400)
        await e.req("POST", "/import/preview", 400, files={"file": ("a.csv", b"x")}, data={"choices": "[1]"})
        big = await e.req("POST", "/import/preview", 413, files={"file": ("a.csv", b"x" * (10 * 1024**2 + 1))})
        assert "太大" in big["error"]


async def test_payment_platform_statement():
    """微信导出的样子：开头一大段说明，支付方式和状态都写在行里，没有分类。"""
    head = "交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号,商户单号,备注"
    rows = [
        "2025-03-01 12:10:33,商户消费,星巴克,拿铁,支出,¥32.00,零钱,支付成功,1000000000000000000000000001\t,x,/",
        "2025-03-01 13:10:33,商户消费,某某书店,绘本,支出,¥50.00,零钱,已退款(￥20.00),1000000000000000000000000002\t,x,/",
        "2025-03-02 13:10:33,商户消费,某某书店,字典,支出,¥66.00,零钱,已全额退款,1000000000000000000000000003\t,x,/",
        "2025-03-03 13:10:33,某某书店-退款,某某书店,字典,收入,¥66.00,零钱,已全额退款,1000000000000000000000000004\t,x,/",
        "2025-03-04 13:10:33,转账,老婆,转账备注:微信转账,支出,¥500.00,零钱,朋友已收钱,1000000000000000000000000005\t,x,/",
        "2025-03-05 13:10:33,零钱提现,招商银行,/,/,¥900.00,招商银行,提现已到账,1000000000000000000000000006\t,x,/",
    ]
    text = "微信支付账单明细,,,\n微信昵称：[某某],,,\n\n----------------------微信支付账单明细列表--------------------,,\n"
    data = (text + "\n".join([head, *rows])).encode("gb18030")
    async with env() as e:
        p = await upload(e, data)
        assert (p["count"], p["total_yuan"], p["skipped"], p["problems"]["count"]) == (2, 62, 4, 0)
        assert where(p, "members") == {"": 1}, "没写是谁的，先算导入的人的"
        assert [(x["name"], x["count"], x["to"]) for x in p["categories"]] == [("", 1, None)], "认得的商户直接归好了"
        await upload(e, data, really=True, categories={"": 1}, members={"": 2})
        got = [(b["merchant"], b["note"], b["category_name"], b["paid_yuan"], b["amount_yuan"], b["user_name"]) for b in await active(e)]
        assert got == [("某某书店", "绘本", "孩子", 50, 30, "小波"), ("星巴克", "拿铁", "日常吃喝", 32, 32, "小波")]


async def test_signs_dates_and_separators_of_other_apps():
    async with env() as e:
        text = "日期\t时间\t类别\t金额\t说明\n2025/3/1\t8:05\t餐饮\t-12.50\t\n2025年3月2日\t\t餐饮\t\"-1,000\"\t\n2025.3.3\t9:00\t工资\t8000\t\n"
        for data in (text.encode("utf-16"), text.encode("gb18030")):
            p = await upload(e, data)
            assert (p["count"], p["total_yuan"], p["skipped"]) == (2, 1012.5, 1), "负数是支出，正数是收入"
        await upload(e, data, really=True)
        assert [b["occurred_at"] for b in await active(e)] == ["2025-03-02 12:00:00", "2025-03-01 08:05:00"]
        assert (await upload(e, data))["known"] == 2, "没有编号的，靠内容认出导入过"

        # 没有编号又完全一样的两行是两笔；短编号哪家都有，不能当真
        twice = "ID,日期,金额,分类\n1,2025-04-01,2,交通\n2,2025-04-01,2,交通\n".encode()
        assert (await upload(e, twice))["count"] == 2
        await upload(e, twice, really=True)
        assert (await upload(e, twice))["known"] == 2 and not await e.queue(), "只有日期，看不出是不是手抖"
        assert (await upload(e, "ID,日期,金额,分类\n1,2025-05-01,9,交通\n".encode()))["count"] == 1


async def test_own_export_can_be_imported_elsewhere():
    async with env() as e:
        await e.manual(50, at(1, "08:30"), note="带孩子看病", category_name="孩子", merchant="某某医院", paid_yuan=80, amount_yuan=50)
        await e.manual(12, at(2, "08:30"), note="早餐")
        data = (await e.client.get("/api/v1/export/csv", headers=e.hdr)).content
        bills = [(b["occurred_at"], b["paid_yuan"], b["note"], b["merchant"], b["category_name"]) for b in await active(e)]
        p = await upload(e, data)
        assert (p["count"], p["twins"]["count"]) == (0, 2), "导回原来的账本里，不会多出一份"
    async with env() as other:
        await upload(other, data, really=True)
        assert [(b["occurred_at"], b["paid_yuan"], b["note"], b["merchant"], b["category_name"]) for b in await active(other)] == bills
        assert await other.total() == 62


async def test_only_admins_can_import():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        key = await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"})
        for headers in (bob, e.assistant, bearer(key["key"])):
            for path in ("/import", "/import/preview"):
                await e.req("POST", path, 403, headers=headers, files={"file": ("a.csv", csv_of())})


async def test_import_from_the_command_line():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("import_qianji", root / "scripts" / "import_qianji.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    async with env() as e:
        path = e.cfg.data_dir / "QianJi_old.csv"
        path.write_bytes(csv_of(
            qianji(1, "2025-03-01 12:10:00", "三餐", 25), qianji(2, "2025-03-02 12:10:00", "手工材料", 60, 记账者="小明"),
        ))
        with patch.object(script, "get_settings", return_value=e.cfg), contextlib.redirect_stdout(io.StringIO()):
            done = script.import_csv(path)
            assert (done["导入"], done["金额"], done["认不出、归到居家百货的分类"]) == (2, 85, ["手工材料"])
            empty = Settings(data_dir=e.cfg.data_dir / "empty", ai_models=[], ai_problems=[], family_members=[])
            empty.data_dir.mkdir()
            with patch.object(script, "get_settings", return_value=empty):
                assert script.import_csv(path)["导入"] == 2, "还没有成员的新账本，照着账单里写的建"
                path.write_bytes("日期,金额,分类\n2025-03-01,2,交通\n".encode())
                assert script.import_csv(path)["导入"] == 1, "没写是谁的，记给第一位成员"
            nobody = Settings(data_dir=e.cfg.data_dir / "nobody", ai_models=[], ai_problems=[], family_members=[])
            nobody.data_dir.mkdir()
            with patch.object(script, "get_settings", return_value=nobody):
                try:
                    script.import_csv(path)
                    raise AssertionError("不知道该记给谁，不能导入")
                except LedgerError as exc:
                    assert "首次设置" in str(exc)
        assert {(b["user_name"], b["category_name"]) for b in await active(e)} == {("小明", "居家百货"), ("Alice", "日常吃喝")}


if __name__ == "__main__":
    run_tests(dict(globals()))
