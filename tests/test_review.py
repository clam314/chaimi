"""
每晚复核：由谁来做能换，模型复核只动它该动的，人定过的不动，没做成时账一笔不变。
运行：.venv/bin/python tests/test_review.py
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

from test_business_rules import at, bill, env, run_tests

from app import review
from app.db import CST
from app.ledger import delete_expense

NIGHT = datetime.now(CST).replace(hour=21, minute=35, second=0, microsecond=0)


@contextmanager
def model_says(*findings: dict[str, Any], error: Exception | None = None, meanwhile: Any = None):
    """模型复核时给出的意见。交出去的账单收在返回的列表里，一次调用一份。"""
    asked: list[dict[str, Any]] = []

    async def fake(_model: Any, _timeout: float, prompt: str, *_: Any) -> Any:
        asked.append(json.loads(prompt.split("账单 JSON：\n")[1].split("\n\n严格输出")[0]))
        if meanwhile:
            await meanwhile()
        if error:
            raise error
        return {"findings": [{"reason": "", **f} for f in findings]}

    with patch("app.ai._call_gemini", side_effect=fake):
        yield asked


async def by_model(e: Any) -> Any:
    await e.req("PUT", "/review", 200, json={"by": "model"})
    return e.app.state.reviewer


async def run_now(e: Any, *findings: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with model_says(*findings) as asked:
        done = (await e.req("POST", "/review/run", 200))["done"]
    return done, asked


async def bills(e: Any) -> dict[str, dict[str, Any]]:
    return {b["note"] or b["merchant"]: b for b in (await e.req("GET", "/expenses", params={"limit": 500}))["expenses"]}


async def test_who_does_it_is_a_choice_and_the_assistant_is_the_default():
    async with env() as e:
        status = await e.req("GET", "/review", 200)
        assert (status["by"], status["time"], status["last"], status["error"]) == ("assistant", "21:30", None, "")
        assert (await e.req("GET", "/meta"))["ai"]["nightly_review"] == "assistant"
        for bad in ({"by": "robot"}, {"by": None}, {"by": ["model"]}, {}):
            await e.req("PUT", "/review", 400, json=bad)
        await e.req("POST", "/review/run", 409)

        assert (await e.req("PUT", "/review", 200, json={"by": "model"}))["by"] == "model"
        e.restart()
        assert (await e.req("GET", "/review"))["by"] == "model", "重启后还在"
        assert (await e.req("GET", "/preferences"))["rules"]["large_transfer_yuan"] == 200
        await e.req("PUT", "/review", 200, json={"by": "off"})
        titles = [a["title"] for a in (await e.req("GET", "/changes"))["items"]]
        assert titles[:2] == ["每晚复核设为：关闭", "每晚复核设为：由识别模型来做"]

        reviewer = await by_model(e)
        reviewer._note(switched_at="2020-01-01 00:00:00")
        await by_model(e)
        assert reviewer._read()["switched_at"][:4] == "2020", "又选了一次原来的，不能把今晚这次往后推"
        assert len((await e.req("GET", "/changes"))["items"]) == len(titles) + 1
    async with env(ai_models=[]) as e:
        assert "识别模型" in (await e.req("PUT", "/review", 409, json={"by": "model"}))["error"]
        assert (await e.req("GET", "/review"))["by"] == "assistant"


async def test_assistants_are_told_whether_it_is_their_job():
    async with env() as e:
        async def come(**params: Any) -> str:
            return (await e.req("GET", "/review-queue", 200, params=params, headers=e.assistant))["nightly_review"]

        async def came_at() -> str:
            return (await e.req("GET", "/review"))["assistants"][0]["came_at"]

        assert await come() == "assistant" and await came_at() == "", "平时看一眼不算复核"
        await e.req("GET", "/review-queue", 200, params={"recent_days": 2})
        assert await came_at() == "", "家里人自己看的也不算"
        for by in ("model", "off"):
            await e.req("PUT", "/review", 200, json={"by": by})
            assert await come(recent_days=2) == by
        assert await came_at() == "", "不归它做的时候来了不算"
        await e.req("PUT", "/review", 200, json={"by": "assistant"})
        await come(recent_days=2)
        assert await came_at()


async def test_each_assistant_is_shown_with_what_it_did():
    async with env() as e:
        made = await e.req("POST", "/keys", 201, json={"name": "小管家"})
        butler = {"Authorization": f"Bearer {made['key']}"}
        await e.req("POST", "/keys", 201, json={"name": "音箱"})
        await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"})
        await e.images([bill(at(0, "08:00"), 10, "", "甲"), bill(at(0, "08:10"), 20, "", "乙")])
        have, reviewer = await bills(e), e.app.state.reviewer

        async def seen() -> dict[str, tuple[bool, int]]:
            rows = (await e.req("GET", "/review", 200))["assistants"]
            return {a["name"]: (bool(a["came_at"]), a["changed"]) for a in rows}

        assert await seen() == {"AI 助理": (False, 0), "小管家": (False, 0), "音箱": (False, 0)}, "备份密钥不是助理"
        await e.req("GET", "/review-queue", 200, params={"recent_days": 2}, headers=butler)
        for category in ("孩子", "固定账单"):
            await e.req("PATCH", f"/expenses/{have['甲']['id']}", 200, json={"category_name": category}, headers=butler)
        await e.req("PATCH", f"/expenses/{have['乙']['id']}", 200, json={"note": "乙乙"}, headers=e.assistant)
        new = {"amount_yuan": 5, "category_name": "日常吃喝", "note": "新记的"}
        await e.req("POST", "/expenses", 201, json=new, headers=butler)
        assert await seen() == {"小管家": (True, 1), "AI 助理": (False, 0), "音箱": (False, 0)}, "各算各的，新记的账不算"
        assert list(await seen())[0] == "小管家", "来过的排前面"
        its = (await e.req("GET", "/changes", params={"by": f"assistant:{made['id']}"}))["items"]
        assert len(its) == 2 and {i["actor_name"] for i in its} == {"小管家"}

        # 一趟里看几次还是同一趟；第二天再来，重新算
        first, now = reviewer._visits()[str(made["id"])], datetime.now(CST)
        reviewer.assistant_came(made["id"], now + timedelta(minutes=30))
        assert reviewer._visits()[str(made["id"])] == first and (await seen())["小管家"] == (True, 1)
        reviewer.assistant_came(made["id"], now + timedelta(days=1))
        assert reviewer._visits()[str(made["id"])] > first and (await seen())["小管家"] == (True, 0)
        e.restart()
        assert (await seen())["小管家"] == (True, 0), "重启后还在"
        await e.req("DELETE", f"/keys/{made['id']}", 200)
        assert "小管家" not in await seen(), "停用的不再列"


async def test_nobody_doing_it_is_a_problem():
    async with env() as e:
        reviewer = e.app.state.reviewer

        async def problem() -> str:
            return (await e.req("GET", "/review", 200))["problem"]

        def ago(hours: float) -> str:
            return review._text(datetime.now(CST) - timedelta(hours=hours))

        def connected(hours: float) -> None:
            with e.app.state.db.session() as conn:
                conn.execute("UPDATE access_keys SET created_at = ?", (ago(hours),))

        assert await problem() == "", "刚接上的，先等它一晚"
        connected(31)
        assert await problem() == "每晚复核没有人做：「AI 助理」还没有来过"
        reviewer._note(switched_at=ago(5))
        assert await problem() == "", "刚换过来的，也等一晚"
        reviewer._note(switched_at=ago(50))

        new = (await e.req("POST", "/keys", 201, json={"name": "音箱"}))["id"]
        connected(72)
        assert "「AI 助理」「音箱」都还没有来过" in await problem()
        await e.req("GET", "/review-queue", 200, params={"recent_days": 2}, headers=e.assistant)
        assert await problem() == "", "有一个在做就行"
        main = next(iter(reviewer._visits()))
        reviewer._note(visits={main: ago(29)})
        assert await problem() == "", "晚几个小时来不算漏"
        last = ago(31)
        reviewer._note(visits={main: last, str(new): ago(60)})
        assert await problem() == f"每晚复核停了：「AI 助理」{last[5:16]} 来过以后，没有助理再来", "来过又停了的，说最近的那个"

        for key in (main, new):
            await e.req("DELETE", f"/keys/{key}", 200)
        assert await problem() == "每晚复核没有人做：现在没有接助理"
        reviewer.settings.review_state_path.unlink()
        assert await problem() == "", "从来没接过助理、也没选过的，不用一直提醒"

        await e.images([bill(at(0, "08:00"), 10, "", "甲")])
        await by_model(e)
        assert await problem() == "", "还没到点"
        with model_says(error=ValueError("坏了")):
            await e.req("POST", "/review/run", 503)
        assert (await problem()).startswith("每晚复核上次没做成：")
        await run_now(e)
        assert await problem() == "", "做成了就不提醒了"
        with patch.object(reviewer.settings, "ai_models", []):
            assert "识别模型已经不用了" in await problem()
        reviewer.last_error = "坏了"
        await e.req("PUT", "/review", 200, json={"by": "off"})
        assert await problem() == "", "自己关掉的不提醒"


async def test_the_model_fixes_what_is_clear_and_asks_about_the_rest():
    async with env() as e:
        await e.manual(89, at(0, "11:00"), note="插排", category_name="居家百货")
        await e.images([
            bill(at(0, "10:00"), 268, "山姆会员店", "婴儿奶粉"), bill(at(0, "10:30"), 45, "某某书店", "绘本"),
            bill(at(0, "10:40"), 12, "包子铺", "早饭"),
        ])
        await e.images([bill(at(1, "09:00"), 89.3, "拼多多", "", category_name="居家百货")])
        await by_model(e)
        have = await bills(e)
        total = await e.total()
        done, asked = await run_now(
            e,
            {"id": have["婴儿奶粉"]["id"], "verdict": "fix", "category_name": "孩子", "reason": "买的是奶粉"},
            {"id": have["绘本"]["id"], "verdict": "ask", "category_name": "孩子", "reason": "可能是给孩子的"},
            {"id": have["拼多多"]["id"], "verdict": "same", "same_as": have["插排"]["id"], "reason": "金额只差三毛"},
        )
        assert done["looked"] == 4 and done["fixed"] == 1 and done["asked"] == 2 and done["by"] == "fake-model"
        assert {b["id"] for b in asked[0]["to_check"]} == {have[n]["id"] for n in ("婴儿奶粉", "绘本", "早饭", "拼多多")}
        assert [b["id"] for b in asked[0]["others"]] == [have["插排"]["id"]], "自己记的只用来对照"

        now = await bills(e)
        assert now["婴儿奶粉"]["category_name"] == "孩子" and not now["婴儿奶粉"]["needs_review"]
        assert now["绘本"]["category_name"] == "日常吃喝" and now["早饭"] == have["早饭"]
        assert await e.total() == total, "只是问一问，不能动总额"
        queue = {i["note"] or i["merchant"]: i for i in await e.queue()}
        assert set(queue) == {"绘本", "拼多多"}
        assert queue["绘本"]["review_kind"] == "category" and queue["绘本"]["review_reason"] == "复核时觉得更像「孩子」：可能是给孩子的"
        assert queue["拼多多"]["review_kind"] == "duplicate" and queue["拼多多"]["duplicate_target"]["note"] == "插排"
        assert "两笔都已计入" in queue["拼多多"]["review_reason"]

        # 操作记录里看得到是谁改的，能撤销；撤销以后就是人定的了，再复核也不改回去
        change = (await e.req("GET", "/changes"))["items"][0]
        assert change["actor_name"] == "每晚复核" and "日常吃喝 → 孩子" in str(change["lines"]) and change["can_undo"]
        await e.req("POST", f"/changes/{change['id']}/undo", 200)
        await e.resolve(queue["拼多多"]["id"], "merge_into_existing")
        await e.resolve(queue["绘本"]["id"], "confirm")
        assert await e.total() == round(total - 89, 2), "合并后按平台上的实付 89.3 算"
        done, asked = await run_now(e, {"id": have["婴儿奶粉"]["id"], "verdict": "fix", "category_name": "孩子"})
        assert done["looked"] == 1 and [b["note"] for b in asked[0]["to_check"]] == ["早饭"], "只剩没人看过的"
        assert (await bills(e))["婴儿奶粉"]["category_name"] == "日常吃喝"


async def test_what_people_decided_is_left_alone():
    async with env() as e:
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "老张菜摊", "category_name": "居家百货"})
        await e.images([
            bill(at(0, "08:00"), 10, "老张菜摊", "青菜"), bill(at(0, "08:10"), 60, "某某物业公司", "", category_name="居家百货"),
            bill(at(0, "08:20"), 30, "面馆", "午饭"), bill(at(0, "08:30"), 31, "饭馆", "晚饭"),
            bill(at(0, "08:40"), 32, "拼多多", "", confidence="low"), bill(at(0, "08:50"), 500, "转账给李某", tx_type="transfer"),
        ])
        await e.text([bill(at(0, "09:00"), 7, "", "豆浆")])
        have = await bills(e)
        assert have["青菜"]["category_name"] == "居家百货"
        await e.req("PATCH", f"/expenses/{have['午饭']['id']}", 200, json={"note": "和同事午饭"})
        await e.req("PATCH", f"/expenses/{have['晚饭']['id']}", 200, json={"category_name": "孩子"}, headers=e.assistant)
        await by_model(e)
        done, asked = await run_now(e)
        assert [b["note"] for b in asked[0]["to_check"]] == ["豆浆"], "教过的商户、小额物业、改过的、待核对的都不看"
        assert done == {"by": "fake-model", "looked": 1, "fixed": 0, "asked": 0}


async def test_a_confused_model_cannot_do_damage():
    async with env() as e:
        mine = await e.manual(20, at(0, "12:00"), note="自己记的")
        await e.images([bill(at(0, f"0{i}:00"), 10 + i, "", f"东西{i}") for i in range(8)])
        await by_model(e)
        have = await bills(e)
        ids = [have[f"东西{i}"]["id"] for i in range(8)]
        done, _ = await run_now(
            e,
            {"id": mine["id"], "verdict": "fix", "category_name": "孩子"}, {"id": 9999, "verdict": "fix", "category_name": "孩子"},
            {"id": ids[0], "verdict": "fix", "category_name": "不存在的分类"}, {"id": ids[1], "verdict": "fix", "category_name": "日常吃喝"},
            {"id": ids[2], "verdict": "delete"}, {"id": "x", "verdict": "fix"}, {"verdict": "fix"},
            {"id": ids[3], "verdict": "same", "same_as": ids[4]}, {"id": ids[4], "verdict": "same", "same_as": mine["id"]},
            {"id": ids[5], "verdict": "same", "same_as": ids[5]}, {"id": ids[6], "verdict": "same"},
        )
        assert done["fixed"] == done["asked"] == 0 and await bills(e) == have
        done, _ = await run_now(e, *({"id": i, "verdict": "ask", "category_name": "孩子"} for i in ids))
        assert done["asked"] == review.MAX_ASKS == len(await e.queue()), "不能把待核对塞满"


async def test_bills_touched_while_the_model_thinks_are_skipped():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "甲"), bill(at(0, "08:10"), 20, "", "乙")])
        reviewer, have = await by_model(e), await bills(e)

        async def someone_edits() -> None:
            await e.req("PATCH", f"/expenses/{have['甲']['id']}", 200, json={"category_name": "固定账单"})
            await e.req("DELETE", f"/expenses/{have['乙']['id']}", 200)
            await e.req("POST", "/review/run", 409)

        fixes = [{"id": b["id"], "verdict": "fix", "category_name": "孩子"} for b in have.values()]
        with model_says(*fixes, meanwhile=someone_edits):
            assert (await reviewer.run())["fixed"] == 0
        assert {n: b["category_name"] for n, b in (await bills(e)).items() if b["status"] == "active"} == {"甲": "固定账单"}


async def test_turning_it_off_while_the_model_thinks_stops_it():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "甲")])
        await by_model(e)
        have = await bills(e)

        async def turn_off() -> None:
            await e.req("PUT", "/review", 200, json={"by": "off"})

        with model_says({"id": have["甲"]["id"], "verdict": "fix", "category_name": "孩子"}, meanwhile=turn_off):
            await e.req("POST", "/review/run", 409)
        assert await bills(e) == have
        status = await e.req("GET", "/review")
        assert (status["last"], status["error"], status["running"]) == (None, "", False)


async def test_the_twin_may_have_been_recorded_days_ago():
    async with env() as e:
        await e.manual(89, at(1, "12:00"), note="插排", category_name="居家百货")
        await e.manual(60, at(1, "12:30"), note="花", category_name="居家百货")
        await e.manual(89, at(6, "12:00"), note="上周的", category_name="居家百货")
        await e.images([bill(at(1, "13:00"), 89.3, "拼多多", "", category_name="居家百货")])
        reviewer = await by_model(e)
        with e.db.session() as c:  # 除了今天补传的那张，都是昨晚复核以前记好的
            c.execute("UPDATE expenses SET created_at = ? WHERE source = 'manual'", (at(1, "14:00"),))
        reviewer._note(last={"at": at(1, "21:30"), "by": ""}, switched_at=at(5, "10:00"))
        with model_says() as asked:
            assert await reviewer.run_if_due(NIGHT)
        assert [b["note"] for b in asked[0]["others"]] == ["插排"], "只拿日子挨着、金额相近的来对照"


async def test_a_double_is_still_asked_when_the_other_one_gets_fixed():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 268, "山姆会员店", "婴儿奶粉")])
        await e.images([bill(at(0, "09:30"), 268.5, "微信支付", "奶粉", category_name="居家百货")])
        await by_model(e)
        have = await bills(e)
        milk, twin = have["婴儿奶粉"]["id"], have["奶粉"]["id"]
        done, _ = await run_now(
            e, {"id": milk, "verdict": "fix", "category_name": "孩子"}, {"id": twin, "verdict": "same", "same_as": milk}
        )
        assert (done["fixed"], done["asked"]) == (1, 1) and [i["id"] for i in await e.queue()] == [twin]


async def test_the_question_goes_away_with_the_other_bill():
    async with env() as e:
        await by_model(e)

        async def ask(yuan: float) -> tuple[int, int]:
            hand = (await e.manual(yuan, at(0, "12:00"), note=f"手记{yuan}", category_name="居家百货"))["id"]
            await e.images([bill(at(1, "13:00"), yuan + 0.3, "拼多多", f"截图{yuan}", category_name="居家百货")])
            shot = (await bills(e))[f"截图{yuan}"]["id"]
            await run_now(e, {"id": shot, "verdict": "same", "same_as": hand})
            assert [i["id"] for i in await e.queue()] == [shot]
            return hand, shot

        hand, _ = await ask(89)
        await e.req("DELETE", f"/expenses/{hand}", 200)
        assert not await e.queue() and await e.total() == 89.3, "只剩一笔了，没什么好问的"

        hand, shot = await ask(150)
        with e.db.session() as c:
            delete_expense(c, hand, refund_at=at(0, "18:00"))
        left = (await e.queue())[0]
        assert left["id"] == shot and left["review_kind"] == "refund" and "目前仍计入" in left["review_reason"]


async def test_an_ignored_question_is_not_asked_again():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "甲")])
        await by_model(e)
        await run_now(e, {"id": (await bills(e))["甲"]["id"], "verdict": "ask", "category_name": "孩子"})
        with e.db.session() as c:
            c.execute("UPDATE expenses SET updated_at = ?", (at(4, "08:00"),))
        assert not await e.queue(), "没人理，问号自己消掉"
        assert (await run_now(e))[0]["looked"] == 0


async def test_it_runs_once_every_night():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "甲")])
        reviewer = e.app.state.reviewer
        tomorrow = NIGHT + timedelta(days=1)
        with model_says() as asked:
            assert not await reviewer.run_if_due(tomorrow), "默认是助理做"
            await e.req("PUT", "/review", 200, json={"by": "off"})
            assert not await reviewer.run_if_due(tomorrow)
            await by_model(e)
            before = datetime.now(CST).replace(hour=21, minute=29) + timedelta(days=1)
            if datetime.now(CST) >= NIGHT.replace(minute=30):  # 今晚的已经过了，刚换上的不补做
                assert not await reviewer.run_if_due(before)
            assert await reviewer.run_if_due(tomorrow) and len(asked) == 1
            assert (await e.req("GET", "/review"))["last"]["looked"] == 1

            reviewer._note(last={"at": review._text(tomorrow), "by": ""})
            assert not await reviewer.run_if_due(tomorrow + timedelta(minutes=5)), "一晚只做一次"
            assert not await reviewer.run_if_due(tomorrow.replace(hour=12) + timedelta(days=1))
            missed = tomorrow.replace(hour=9) + timedelta(days=2)
            assert await reviewer.run_if_due(missed), "到点时关着机，开机后补上"
            assert len(asked) == 1, "没有新记的账，不用问模型"
            e.cfg.ai_models = []
            assert not await reviewer.run_if_due(missed + timedelta(days=3))


async def test_switching_does_not_start_it_in_the_middle_of_the_day():
    async with env() as e:
        reviewer = await by_model(e)
        noon = datetime.now(CST).replace(hour=12, minute=0)
        reviewer._note(switched_at=review._text(noon))
        with model_says():
            assert not await reviewer.run_if_due(noon + timedelta(minutes=5))
            assert not await reviewer.run_if_due(noon.replace(hour=21, minute=29))
            assert await reviewer.run_if_due(noon.replace(hour=21, minute=30))


async def test_after_switching_it_does_not_redo_what_the_assistant_looked_at():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "助理看过的"), bill(at(0, "08:10"), 20, "", "后来记的")])
        noon = datetime.now(CST).replace(hour=12, minute=0, second=0, microsecond=0)
        with e.db.session() as c:
            c.execute("UPDATE expenses SET created_at = ? WHERE note = '助理看过的'", (review._text(noon - timedelta(hours=15)),))
            c.execute("UPDATE expenses SET created_at = ? WHERE note = '后来记的'", (review._text(noon),))
        reviewer = await by_model(e)
        reviewer.assistant_came(1, noon - timedelta(hours=14))
        reviewer._note(switched_at=review._text(noon))
        with model_says() as asked:
            assert await reviewer.run_if_due(noon.replace(hour=21, minute=30))
        assert [b["note"] for b in asked[0]["to_check"]] == ["后来记的"]


async def test_when_the_model_is_down_nothing_changes_and_it_tries_again():
    async with env() as e:
        await e.images([bill(at(0, "08:00"), 10, "", "甲")])
        reviewer, have = await by_model(e), await bills(e)
        tomorrow = NIGHT + timedelta(days=1)
        with model_says(error=ValueError("坏了")) as asked:
            failed = await e.req("POST", "/review/run", 503)
            assert "账都没有动" in failed["error"] and await bills(e) == have
            status, tries = await e.req("GET", "/review"), len(asked)
            assert status["error"] and status["last"] is None and not status["running"]
            reviewer._failed_at = tomorrow
            assert not await reviewer.run_if_due(tomorrow + timedelta(minutes=30)), "不能一直去敲"
            assert len(asked) == tries
        with model_says() as asked:
            assert await reviewer.run_if_due(tomorrow + timedelta(minutes=61)) and len(asked) == 1
        status = await e.req("GET", "/review")
        assert status["error"] == "" and status["last"]["looked"] == 1


async def test_a_long_pile_is_split_and_old_bills_stay_out():
    async with env() as e:
        reviewer = await by_model(e)
        await e.images([bill(at(0, "08:00"), 100 + i, "", f"东西{i}") for i in range(review.BILLS_AT_ONCE + 5)])
        with e.db.session() as c:
            c.execute("UPDATE expenses SET created_at = ? WHERE note = '东西0'", (at(30, "08:00"),))
        with model_says() as asked:
            done = await reviewer.run("2020-01-01 00:00:00")
        assert [len(a["to_check"]) for a in asked] == [review.BILLS_AT_ONCE, 4] and done["looked"] == review.BILLS_AT_ONCE + 4


if __name__ == "__main__":
    run_tests(dict(globals()))
