"""
运转全景的回归测试：图上的数字和账本对得上，每一行去了哪说得清，新动静不漏也不重复。
运行：.venv/bin/python tests/test_flow.py
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

from test_accounts import names
from test_business_rules import Env, at, bill, env, run_tests
from test_import import csv_of, qianji, upload
from test_review import bills, by_model, run_now

from app import flow
from app.ai import AIUnavailableError, ParsedBillItem


async def panorama(e: Env, period: str = "all") -> dict[str, Any]:
    return await e.req("GET", f"/flow?period={period}", 200)


async def news(e: Env, cursor: str) -> dict[str, Any]:
    return await e.req("GET", f"/flow/news?after={cursor}", 200)


def went(story: dict[str, Any]) -> dict[str, Any]:
    """一次记账里每一行最后去了哪"""
    return {r["name"]: r["to"] for r in story["rows"]}


# === 整张图 ===


async def test_numbers_match_the_ledger():
    async with env() as e:
        await e.manual(40, at(3, "12:00"), note="午饭")
        await e.manual(460, at(2, "18:00"), note="电费", category_name="固定账单")
        await e.req(
            "POST", "/expenses", 201, headers=e.assistant,
            json={"amount_yuan": 9.5, "category_name": "日常吃喝", "note": "咖啡", "user_name": "小波"},
        )
        await e.images(
            [
                bill(at(1, "10:00"), 20, "甲店"),
                bill(at(1, "11:00"), 500, "转账给老婆", tx_type="transfer"),
                bill(at(1, "12:00"), 9000, "公司", tx_type="income"),
                bill(at(1, "13:00"), 800, "信用卡还款", tx_type="repayment"),
            ],
            [bill(at(2, "18:05"), 460, "南方电网", category_name="固定账单")],  # 手记过了，挂起等人点头
        )
        await e.text([bill(at(0, "09:00"), 6, note="早餐")])
        m4a = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00flow"
        await e.req(
            "POST", "/inbox/voice-confirm", 201,
            files=[("audio", ("v.m4a", m4a, "audio/mp4"))],
            data={"transcript": "买水3块", "items": '[{"amount_yuan": 3, "category_name": "日常吃喝", "note": "买水"}]'},
        )
        gone = await e.manual(1, at(0, "08:00"))
        await e.req("DELETE", f"/expenses/{gone['id']}", 200)

        f = await panorama(e)
        assert f["total"] == {"count": 6, "yuan": 538.5} and await e.total() == 538.5
        assert {s["key"]: s["count"] for s in f["sources"]} == {
            "manual": 2, "assistant": 1, "csv_import": 0, "ai_image": 1, "ai_voice": 1, "ai_text": 1,
        }
        assert [(c["name"], c["count"], c["yuan"]) for c in f["categories"]] == [("固定账单", 1, 460), ("日常吃喝", 5, 78.5)]
        assert sorted(f["links"]) == [[0, 0, 1], [0, 1, 1], [1, 1, 1], [3, 1, 1], [4, 1, 1], [5, 1, 1]], "每条线连着哪个入口和哪一类"
        assert f["per_dot"] == 1 and [b[4] for b in f["bills"]] == ["午饭", "电费", "咖啡", "甲店", "早餐", "买水"], "按记进来的先后"
        assert sum(b[2] for b in f["bills"]) == 538.5
        assert f["held"] == {"count": 1, "yuan": 460} and f["asked"] == 0
        assert f["seen"] == {"jobs": 3, "images": 2, "voices": 1, "rows": 7}, "语音录音文件不计入截图张数"
        assert f["skipped"] == [["ai_image", "family", 1], ["ai_image", "income", 1], ["ai_image", "repayment", 1]]


async def test_month_and_year_go_by_the_day_it_was_spent():
    async with env() as e:
        await e.manual(10, "2025-12-31 20:00:00", note="去年的")
        await e.manual(20, "2026-01-31 20:00:00", note="上个月的", category_name="孩子")
        await e.manual(40, "2026-02-01 08:00:00", note="今天的")
        await e.images([
            bill("2026-01-31 21:00:00", 500, "转账给老婆", tx_type="transfer"),
            bill("2026-02-01 07:00:00", 5, note="早饭"), bill("2026-02-01 07:10:00", 900, "公司", tx_type="income"),
        ])
        with e.db.session() as conn:  # 都是 2 月 1 日这天记的，晚一天记的也要算在花钱的那个月
            for table in ("expenses", "inbox_jobs", "inbox_rows"):
                conn.execute(f"UPDATE {table} SET created_at = '2026-02-01 09:00:00'")
        with patch.object(flow, "_today", return_value="2026-02-01"):
            month, year, every = [await panorama(e, period) for period in ("month", "year", "all")]
            assert (await news(e, every["cursor"]))["today"] == "2026-02-01", "开着过了月底，网页要知道换月了"
        assert [(f["dates"], f["total"]["count"], f["total"]["yuan"]) for f in (month, year, every)] == [
            ("2026-02", 2, 45), ("2026", 3, 65), ("", 4, 75),
        ]
        stats = await e.req("GET", "/stats/monthly", 200, params={"month": "2026-02"})
        assert stats["total_yuan"] == month["total"]["yuan"], "和手机首页的本月是同一个数"
        assert [(c["name"], c["count"]) for c in month["categories"]] == [("日常吃喝", 2), ("孩子", 0)], "这个月还没有的也列着，排在最后"
        assert month["skipped"] == [["ai_image", "income", 1]] and month["seen"]["rows"] == 2 and month["seen"]["jobs"] == 1
        assert [s["kind"] for s in month["stories"]] == ["manual", "ai_image"] and len(every["stories"]) == 4, "没有这个月的账就不重演"
        [shots] = [s for s in month["stories"] if s["job"]]
        assert {r["name"]: r["day"] for r in shots["rows"]}["转账给老婆"] == "2026-01-31", "同一张图里上个月的那行，网页认得出来"
        assert every["from"] == "2025-12-31" and [b[3] for b in every["bills"]] == [0, 31, 32, 32]
        assert {b[5] for b in every["bills"]} == {32}, "哪天记进来的另外给"
        assert month["today"] == "2026-02-01"
        for bad in ("days", "", "2026"):
            await e.req("GET", f"/flow?period={bad}", 400)


async def test_catching_up_on_old_bills_does_not_disturb_this_month():
    async with env() as e:
        await e.manual(10, "2026-02-01 08:00:00", note="本月的")
        await e.images([bill("2026-02-01 09:00:00", 20, note="本月的图")])
        with patch.object(flow, "_today", return_value="2026-02-01"):
            before = await panorama(e, "month")
            for n in range(flow.RECENT_STORIES + 1):
                await e.manual(5 + n, "2026-01-05 08:00:00", note=f"补记{n}")
                await e.images([bill(f"2026-01-06 1{n}:00:00", 30 + n, note=f"补交{n}")])
            month, every = await panorama(e, "month"), await panorama(e)
        assert month["stories"] == before["stories"] and len(month["stories"]) == 2, "补记再多旧账，本月的也还看得到"
        assert {r["day"][:7] for s in every["stories"] for r in s["rows"]} == {"2026-01"}
        assert month["bills"] == before["bills"]
        assert [b[4] for b in every["bills"]][:2] == ["本月的", "本月的图"], "后补的排在后面，原来的光点不用挪地方"
        assert every["from"] == "2026-01-05"


async def test_empty_ledger_and_too_many_bills():
    async with env() as e:
        empty = await panorama(e)
        assert empty["total"] == {"count": 0, "yuan": 0} and empty["categories"] == empty["bills"] == empty["stories"] == []
        for n in range(7):
            await e.manual(10 + n, at(0, "10:00"), note=str(n))
        with patch.object(flow, "MAX_DOTS", 3):
            f = await panorama(e)
        assert f["per_dot"] == 3 and [b[4] for b in f["bills"]] == ["0", "3", "6"] and f["total"]["count"] == 7


# === 每次记账走过的路 ===


async def test_stories_tell_where_each_row_went():
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "丁丁托育", "category_id": cats["孩子"]})
        await e.images([
            bill(at(1, "10:00"), 20, "丁丁托育", category_name="孩子"),
            bill(at(1, "11:00"), 26, "向(*强)付款", confidence="low"),
            bill(at(1, "12:00"), 500, "转账给老婆", tx_type="transfer"),
            bill(at(1, "13:00"), 800, "转账给某人", tx_type="transfer"),
        ])
        await e.text([bill(at(0, "09:00"), 6, note="早餐")])
        await e.text([])  # 什么也没认出来的，没有可演的
        await e.manual(12, at(0, "12:00"), note="午饭")

        stories = (await panorama(e))["stories"]
        shots, said = [s for s in stories if s["job"]]
        [hand] = [s for s in stories if not s["job"]]
        assert (shots["kind"], shots["who"], shots["images"], shots["said"]) == ("ai_image", "Alice", 1, "")
        assert went(shots) == {"丁丁托育": cats["孩子"], "向(*强)付款": cats["日常吃喝"], "转账给老婆": "family", "转账给某人": "held"}
        by_name = {r["name"]: r for r in shots["rows"]}
        assert by_name["丁丁托育"]["shop"] == "丁丁托育" and not by_name["丁丁托育"]["why"], "照记忆归的类"
        assert by_name["向(*强)付款"]["why"] == "category" and not by_name["向(*强)付款"]["shop"]
        assert (said["kind"], said["said"], said["images"]) == ("ai_text", "一句话", 0)
        assert (hand["kind"], hand["job"], hand["count"]) == ("manual", None, 1)

        breakfast = next(b for b in (await e.req("GET", "/expenses"))["expenses"] if b["note"] == "早餐")
        await e.req("DELETE", f"/expenses/{breakfast['id']}", 200)
        assert {s["kind"] for s in (await panorama(e))["stories"]} == {"ai_image", "manual"}, "删掉的不再演"


# === 新动静 ===


async def test_news_comes_once_and_groups_one_person_at_a_time():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        await e.manual(1, at(0, "08:00"), note="打开之前记的")
        cursor = (await panorama(e))["cursor"]
        await e.manual(2, at(0, "09:00"), note="牛奶")
        coffee = {"amount_yuan": 9, "category_name": "日常吃喝", "note": "咖啡", "user_name": "小波"}
        await e.req("POST", "/expenses", 201, headers=e.assistant, json=coffee)
        await e.req("POST", "/expenses", 201, headers=bob, json={**coffee, "note": "包子"})
        bread = await e.manual(3, at(0, "09:01"), note="面包")

        got = await news(e, cursor)
        assert [(s["kind"], s["who"], [r["name"] for r in s["rows"]]) for s in got["stories"]] == [
            ("manual", "Alice", ["牛奶", "面包"]), ("assistant", "小波", ["咖啡"]), ("manual", "小波", ["包子"]),
        ], "一个人连着记的几笔算一次"
        assert got["arrived"] == [] and (await news(e, got["cursor"]))["stories"] == [], "说过的不再说"

        await e.req("PATCH", f"/expenses/{bread['id']}", 200, json={"note": "吐司"})
        assert (await news(e, got["cursor"]))["stories"] == [], "改账不是新记的账"
        for bad in ("", "1-2", "a-b-c"):
            await e.req("GET", f"/flow/news?after={bad}", 400)


async def test_screenshots_show_up_as_they_are_read():
    async with env() as e:
        cursor = (await panorama(e))["cursor"]
        r = await e.images([bill(at(1, "10:00"), 10, "甲店")], RuntimeError("boom"))
        first = await news(e, cursor)
        assert first["arrived"] == [{"job": r["job_id"], "kind": "ai_image", "who": "Alice", "images": 2, "said": ""}]
        assert [list(went(s)) for s in first["stories"]] == [["甲店"]]
        assert (first["retrying"], first["waiting"], first["working"], first["failed"]) == (1, 0, 0, 0)

        with patch("app.ai._call_gemini", return_value={"items": [bill(at(1, "11:00"), 20, "乙店")]}):
            await e.req("POST", f"/inbox/{r['job_id']}/retry", 200)
        later = await news(e, first["cursor"])
        assert later["arrived"] == [] and [(s["job"], list(went(s))) for s in later["stories"]] == [(r["job_id"], ["乙店"])]
        assert later["retrying"] == 0
        [whole] = (await panorama(e))["stories"]
        assert list(went(whole)) == ["甲店", "乙店"], "回头再看，还是完整的一次"


async def test_voice_has_its_own_way_in():
    def recording(name: str) -> list[Any]:
        return [("audio", (f"{name}.m4a", b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00" + name.encode(), "audio/mp4"))]

    def hears(words: str, *items: ParsedBillItem) -> Any:
        return patch("app.pipeline.parse_voice_with_ai", return_value=(words, list(items), "fake"))

    def heard(yuan: int, note: str, tx_type: str = "expense") -> ParsedBillItem:
        return ParsedBillItem(at(0, "09:00"), yuan * 100, tx_type, "", note, "", "日常吃喝", "high", has_clock=False)

    async with env() as e:
        cursor = (await panorama(e))["cursor"]
        # 直接入账：先看到录音交上来，听完了才知道说了什么
        with patch("app.pipeline.parse_voice_with_ai", side_effect=AIUnavailableError("没连上")):
            job = (await e.req("POST", "/inbox", files=recording("a"), data={"sync": "1"}))["job_id"]
        first = await news(e, cursor)
        assert first["arrived"] == [{"job": job, "kind": "ai_voice", "who": "Alice", "images": 0, "said": ""}]
        assert first["stories"] == [] and first["retrying"] == 1
        with hears("买菜38，收了20红包", heard(38, "买菜"), heard(20, "红包", "income")):
            await e.req("POST", f"/inbox/{job}/retry", 200)
        [story] = (await news(e, first["cursor"]))["stories"]
        assert (story["kind"], story["said"], story["images"], story["checked"]) == ("ai_voice", "买菜38，收了20红包", 0, False)
        assert set(went(story)) == {"买菜", "红包"} and went(story)["红包"] == "income"
        assert (await panorama(e))["skipped"] == [["ai_voice", "income", 1]]

        # 先核对再入账：重新识别时多听出来的那笔不会记，图上也要看得到它被拦下
        confirmed = await e.req(
            "POST", "/inbox/voice-confirm", 201, files=recording("b"),
            data={"transcript": "停车10", "items": '[{"amount_yuan": 10, "category_name": "车与交通", "note": "停车"}]'},
        )
        assert (await panorama(e))["stories"][-1]["checked"] is True
        with hears("停车10，洗车30", heard(10, "停车"), heard(30, "洗车")):
            await e.req("POST", f"/inbox/{confirmed['job_id']}/recheck", 200, json={})
        f = await panorama(e)
        assert went(f["stories"][-1])["洗车"] == "overlap" and ["ai_voice", "overlap", 1] in f["skipped"]
        assert [s["count"] for s in f["sources"] if s["key"] == "ai_voice"] == [2] and f["seen"]["voices"] == 2


async def test_waiting_for_the_assistant_and_giving_up():
    async with env(ai_models=[]) as e:
        cursor = (await panorama(e))["cursor"]
        job = (await e.req("POST", "/inbox", 202, json={"text": "停车 10"}))["job_id"]
        got = await news(e, cursor)
        assert got["arrived"][0]["said"] == "停车 10" and got["waiting"] == 1 and got["stories"] == []
        await e.req("POST", f"/inbox/{job}/discard", 200)
        assert (await news(e, cursor))["arrived"] == [] and (await panorama(e))["waiting"] == 0


async def test_an_import_is_one_story():
    async with env() as e:
        await e.join(user_id=(await names(e))["小波"])
        cursor = (await panorama(e))["cursor"]
        rows = [
            qianji(n, f"2025-03-{n % 28 + 1:02d} 12:{n % 60:02d}:00", "三餐", n + 1, 记账者=("Alice", "小波")[n % 2])
            for n in range(70)
        ]
        await upload(e, csv_of(*rows), really=True)
        [story] = (await news(e, cursor))["stories"]
        assert (story["kind"], story["count"], len(story["rows"])) == ("csv_import", 70, flow.MAX_STORY_ROWS)
        f = await panorama(e)
        assert f["sources"][2]["count"] == 70 and f["stories"] == [], "导入的旧账在光点里，不逐批重演"


# === 每晚复核 ===


def moved(review: dict[str, Any]) -> dict[str, Any]:
    """复核的每一笔从哪一类到哪一类，和要问人的原因"""
    return {r["name"]: (r["from"], r["to"], r["why"]) for r in review["rows"]}


async def test_the_nightly_review_is_a_story_too():
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        food, kid = cats["日常吃喝"], cats["孩子"]
        await e.images([bill(at(0, "08:00"), 268, note="奶粉"), bill(at(0, "08:10"), 45, note="绘本"), bill(at(0, "08:20"), 12, note="早饭")])
        await by_model(e)
        f = await panorama(e)
        assert f["review"] is None and f["reviewing"] is False and len(f["stories"]) == 1, "还没复核过"

        have = await bills(e)
        await run_now(
            e, {"id": have["奶粉"]["id"], "verdict": "fix", "category_name": "孩子"},
            {"id": have["绘本"]["id"], "verdict": "ask", "category_name": "孩子"},
        )
        n = await news(e, f["cursor"])
        assert n["stories"] == [] and n["review"]["count"] == 2, "复核不是新记的账，单独给出来"
        f = await panorama(e)
        assert f["review"] == n["review"] and f["stories"][-1] == f["review"], "也排进最近几次里轮流演"
        assert (f["review"]["kind"], f["review"]["who"], f["review"]["looked"]) == ("review", "识别模型", 3)
        assert {r["day"] for r in f["review"]["rows"]} == {at(0, "08:00")[:10]}
        assert moved(f["review"]) == {"奶粉": (food, kid, ""), "绘本": (food, food, "category")}, "打了问号的没改账，也要看得到"

        # 人回答过的、撤销了的，都不再是现在的样子
        await e.resolve(have["绘本"]["id"], "confirm")
        assert list(moved((await panorama(e))["review"])) == ["奶粉"]
        [change] = [i for i in (await e.req("GET", "/changes"))["items"] if i["actor_name"] == "每晚复核"]
        await e.req("POST", f"/activity/{change['id']}/undo", 200)
        assert (await panorama(e))["review"]["rows"] == []

        with e.db.session() as conn:
            conn.execute("UPDATE expenses SET created_at = ?", (at(9, "08:00"),))
        await run_now(e)
        f = await panorama(e)
        assert f["review"]["looked"] == 0 and {s["kind"] for s in f["stories"]} == {"ai_image"}, "一笔都没看的不用演"
        await e.req("PUT", "/review", 200, json={"by": "off"})
        assert (await panorama(e))["review"] is None, "关掉了"


async def test_what_the_assistant_did_on_its_visit():
    async with env() as e:
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        food, kid = cats["日常吃喝"], cats["孩子"]
        await e.images([
            bill(at(0, "08:00"), 268, note="奶粉"), bill(at(0, "08:10"), 9, note="早饭"), bill(at(0, "08:20"), 5, note="多记的"),
            bill(at(0, "08:30"), 800, "转账给某人", tx_type="transfer"), bill(at(0, "08:40"), 7, note="后来删掉"),
        ])
        have = {**await bills(e), "转账给某人": (await e.queue())[0]}

        async def patch_as_assistant(name: str, **body: Any) -> None:
            await e.req("PATCH", f"/expenses/{have[name]['id']}", 200, headers=e.assistant, json=body)

        await patch_as_assistant("早饭", note="早餐")
        assert (await panorama(e))["review"] is None, "平时帮着改账不算复核"
        with e.db.session() as conn:  # 上面这次改动是来复核以前的事
            conn.execute("UPDATE activity SET at = ?", (at(1, "08:00"),))
        await e.req("GET", "/review-queue", 200, params={"recent_days": 2}, headers=e.assistant)
        f = await panorama(e)
        assert (f["review"]["who"], f["review"]["looked"], f["review"]["rows"]) == ("AI 助理", None, []) and f["stories"][-1]["kind"] == "review"

        await patch_as_assistant("奶粉", category_name="固定账单")
        await patch_as_assistant("奶粉", category_name="孩子")
        await patch_as_assistant("后来删掉", category_name="孩子")
        await e.resolve(have["多记的"]["id"], "discard", headers=e.assistant)
        await e.resolve(have["转账给某人"]["id"], "confirm", headers=e.assistant)
        await e.req("PATCH", f"/expenses/{have['早饭']['id']}", 200, json={"category_name": "孩子"})
        await e.req("DELETE", f"/expenses/{have['后来删掉']['id']}", 200)
        review = (await news(e, f["cursor"]))["review"]
        assert review["at"] == f["review"]["at"] and moved(review) == {
            "奶粉": (food, kid, ""), "多记的": (food, "gone", ""), "转账给某人": ("held", food, ""),
        }, "改了两次的只看最初和最后；自己改的、后来删掉的不算"


if __name__ == "__main__":
    run_tests(dict(globals()))
