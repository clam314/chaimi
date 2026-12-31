"""
助理用 MCP 连进来：协议新旧两代、每个工具、参数写错时怎么说，以及 Gemini 这类助理用的登录授权。
运行：.venv/bin/python tests/test_mcp.py
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, urlsplit

from test_business_rules import at, bill, env, run_tests

from app import mcp, oauth
from app.auth import hash_token, time_after

SITE = "https://jz.example.com"
GOOGLE = "https://oauth-redirect.googleusercontent.com/r/family-ledger"
NEW = "2026-07-28"
_REAL_TOOLS = {t.name for t in mcp.TOOLS}
_used: set[str] = set()


# === 帮手 ===


async def rpc(e: Any, method: str, params: Any = None, *, headers: Any = None, status: int = 200, id: Any = 1) -> Any:
    """按旧一代的方式发一条。"""
    body = {"jsonrpc": "2.0", "id": id, "method": method, **({} if params is None else {"params": params})}
    r = await e.client.post("/mcp", json=body, headers=headers or e.assistant)
    assert r.status_code == status, f"{method} -> {r.status_code}: {r.text}"
    return r.json()


async def modern(e: Any, method: str, params: Any = None, *, status: int = 200, **changed: Any) -> Any:
    """按新一代的方式发一条。changed 是故意写错的请求头，None 是不带。"""
    params = {**(params or {}), "_meta": {"io.modelcontextprotocol/protocolVersion": NEW}}
    headers = {**e.assistant, "MCP-Protocol-Version": NEW, "Mcp-Method": method}
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    headers = {k: v for k, v in {**headers, **{k.replace("_", "-"): v for k, v in changed.items()}}.items() if v is not None}
    r = await e.client.post("/mcp", json={"jsonrpc": "2.0", "id": "a", "method": method, "params": params}, headers=headers)
    assert r.status_code == status, f"{method} -> {r.status_code}: {r.text}"
    return r.json()


async def raw_tool(e: Any, name: str, headers: Any = None, **args: Any) -> dict[str, Any]:
    _used.add(name)
    return (await rpc(e, "tools/call", {"name": name, "arguments": args}, headers=headers))["result"]


async def tool(e: Any, name: str, headers: Any = None, **args: Any) -> Any:
    got = await raw_tool(e, name, headers, **args)
    assert not got["isError"], f"{name} -> {got['content']}"
    return json.loads(got["content"][0]["text"])


async def refused(e: Any, name: str, **args: Any) -> str:
    got = await raw_tool(e, name, **args)
    assert got["isError"], f"{name} 应该办不成：{got['content']}"
    return json.loads(got["content"][0]["text"])["error"]


def new_bill(request_id: str, yuan: float, category: str = "日常吃喝", **extra: Any) -> dict[str, Any]:
    return {"request_id": request_id, "amount_yuan": yuan, "category_name": category, **extra}


# === 谁能连 ===


async def test_only_an_assistant_key_in_the_header_gets_in():
    async with env() as e:
        backup = await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"})
        ask = f'Bearer resource_metadata="{SITE}/.well-known/oauth-protected-resource/mcp"'
        behind = {"Host": "jz.example.com", "X-Forwarded-Proto": "https"}
        for method in ("GET", "HEAD", "POST"):
            r = await e.client.request(method, "/mcp", headers=behind)
            assert r.status_code == 401 and r.headers["www-authenticate"] == ask, f"{method}：Gemini 靠这个找到授权页"
            assert r.headers["cache-control"] == "no-store"
        for wrong in ({"Authorization": "Bearer jz_a_nope"}, e.hdr, {"Authorization": f"Bearer {backup['key']}"}):
            r = await e.client.post("/mcp", headers={**behind, **wrong}, json={})
            assert r.status_code == 401 and r.headers["www-authenticate"] == ask + ', error="invalid_token"'
        cookie = {"Cookie": f"jz_token={e.assistant['Authorization'][7:]}"}
        assert (await e.client.post("/mcp", headers=cookie, json={})).status_code == 401, "浏览器自己带上的不算"

        for path in ("/mcp", "/mcp/"):
            for method in ("GET", "HEAD", "DELETE"):
                r = await e.client.request(method, path, headers=e.assistant)
                assert r.status_code == 405 and r.headers["allow"] == "POST"
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for came, status in (
            ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Sec-Fetch-Site": "same-site"}, 403), ({"Sec-Fetch-Site": "none"}, 200),
            ({"Origin": "https://gemini.google.com"}, 200),  # 助理的服务器可能带着自己网站的 Origin，不能拦
        ):
            r = await e.client.post("/mcp", headers={**e.assistant, **came}, json=ping)
            assert r.status_code == status, came


# === 协议 ===


async def test_older_assistants_shake_hands_first():
    async with env() as e:
        for asked, given in (("2025-11-25",) * 2, ("2025-03-26",) * 2, ("2024-11-05",) * 2, (NEW, "2025-11-25"), ("1999", "2025-11-25")):
            hello = (await rpc(e, "initialize", {"protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t"}}))["result"]
            assert hello["protocolVersion"] == given and hello["capabilities"] == {"tools": {}}
        assert hello["serverInfo"]["name"] == "chaimi" and "北京时间" in hello["instructions"]
        note = await e.client.post("/mcp", headers=e.assistant, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code == 202 and note.content == b""
        assert (await rpc(e, "ping", id="p")) == {"jsonrpc": "2.0", "id": "p", "result": {}}
        listed = (await rpc(e, "tools/list", headers={**e.assistant, "MCP-Protocol-Version": "2025-06-18"}))["result"]
        assert {t["name"] for t in listed["tools"]} == _REAL_TOOLS and set(listed) == {"tools"}
        assert (await rpc(e, "resources/list"))["error"]["code"] == -32601, "状态码不是 200，旧的助理会当成连不上"
        assert (await rpc(e, "tools/call", {"name": "nope"}))["error"]["code"] == -32602

        batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in (1, 2)] + [{"jsonrpc": "2.0", "method": "notifications/x"}]
        r = await e.client.post("/mcp", headers=e.assistant, json=batch)
        assert [x["id"] for x in r.json()] == [1, 2]
        assert (await e.client.post("/mcp", headers=e.assistant, json=batch[2:])).status_code == 202


async def test_newer_assistants_say_the_version_every_time():
    async with env() as e:
        found = (await modern(e, "server/discover"))["result"]
        assert NEW in found["supportedVersions"] and found["instructions"] and found["resultType"] == "complete"
        assert found["ttlMs"] > 0 and found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "chaimi"
        listed = (await modern(e, "tools/list"))["result"]
        assert len(listed["tools"]) == len(_REAL_TOOLS) and listed["cacheScope"] == "public"
        said = (await modern(e, "tools/call", {"name": "get_ledger_info", "arguments": {}}))["result"]
        assert said["resultType"] == "complete" and not said["isError"]
        coded = f"=?base64?{base64.b64encode(b'get_ledger_info').decode()}?="
        await modern(e, "tools/call", {"name": "get_ledger_info"}, Mcp_Name=coded)

        for wrong in ({"Mcp_Method": "tools/call"}, {"Mcp_Method": None}, {"MCP_Protocol_Version": None}, {"MCP_Protocol_Version": "2025-11-25"}):
            assert (await modern(e, "tools/list", status=400, **wrong))["error"]["code"] == -32020, wrong
        for name in ("delete_expense", None, "=?base64?!!?="):
            got = await modern(e, "tools/call", {"name": "get_ledger_info"}, status=400, Mcp_Name=name)
            assert got["error"]["code"] == -32020, name
        assert (await modern(e, "initialize", status=404))["error"]["code"] == -32601
        later = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}}
        got = await rpc(e, "tools/list", later, headers={**e.assistant, "MCP-Protocol-Version": "2099-01-01"}, status=400)
        assert got["error"]["code"] == -32022 and NEW in got["error"]["data"]["supported"]


async def test_broken_messages_are_answered_not_crashed_on():
    async with env() as e:
        async def send(content: bytes) -> tuple[int, Any]:
            r = await e.client.post("/mcp", headers=e.assistant, content=content)
            return r.status_code, r.json()["error"]["code"]

        assert await send(b"{") == (400, -32700) and await send(b"\xff") == (400, -32700)
        assert await send(b"[" * 200_000) == (400, -32700)
        for wrong in (b"[]", b"1", b"{}", b'{"jsonrpc":"2.0","id":1}', b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}',
                      b'{"jsonrpc":"2.0","id":null,"method":"ping"}', b'{"jsonrpc":"2.0","id":true,"method":"ping"}'):
            assert await send(wrong) == (400, -32600), wrong
        r = await e.client.post("/mcp", headers=e.assistant, content=b" " * (mcp.MAX_BODY_BYTES + 1))
        assert r.status_code == 413


# === 工具 ===


def _walk(schema: dict[str, Any], where: str) -> None:
    """各家助理都认得的写法就这几样，花哨的 Gemini 会整个工具都不要。"""
    assert set(schema) <= {"type", "description", "enum", "items", "properties", "required"}, where
    assert schema["type"] in ("object", "array", "string", "integer", "number", "boolean"), where
    if schema["type"] == "object":
        assert set(schema.get("required", ())) <= set(schema["properties"]), where
        for name, inner in schema["properties"].items():
            _walk(inner, f"{where}.{name}")
    if schema["type"] == "array":
        _walk(schema["items"], f"{where}[]")


def test_tool_descriptions_hold_together():
    fields = {f for t in mcp.TOOLS for f in t.fields} | set(mcp.RECOGNIZED["properties"]) | set(mcp.NEW_BILL["properties"])
    for t in mcp.TOOLS:
        assert re.fullmatch(r"[a-z_]{1,64}", t.name) and t.title and t.about
        _walk(t.describe()["inputSchema"], t.name)
        assert not (t.reads and t.destroys)
        for word in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", t.about):
            if word.split("_")[0] in ("get", "list", "add", "search", "update", "delete", "restore", "resolve", "submit", "mark", "skip"):
                assert word in _REAL_TOOLS, f"{t.name} 的说明里提到了不存在的工具 {word}"
    # MCP 接进来的助理看不到 Skill，每晚复核要做什么得在这里说全
    review = next(t.about for t in mcp.TOOLS if t.name == "list_review_queue")
    assert "21:30" in mcp.INSTRUCTIONS and "list_review_queue" in mcp.INSTRUCTIONS and "update_expense" in review
    assert "nightly_review" in mcp.INSTRUCTIONS and all(by in review for by in ("nightly_review", "assistant", "model", "off"))
    for word in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", mcp.INSTRUCTIONS):
        assert word in _REAL_TOOLS | fields | {"nightly_review"}, word


async def test_keeping_the_books():
    async with env() as e:
        info = await tool(e, "get_ledger_info")
        assert [m["name"] for m in info["members"]] == ["Alice", "小波"] and info["default_user_name"] == "Alice"
        assert {"name", "ai_hint"} >= set(info["categories"][0]) and info["recognizer"] == "model"
        assert not re.search(r"password|rp_id|host", json.dumps(info)), "用不上的不给"

        made = await tool(e, "add_expenses", items=[new_bill("a-1", 60, "车与交通", note="充电", user_name="小波"), new_bill("a-2", "19.9", merchant="山姆")])
        one, two = made["expenses"]
        assert made["count"] == 2 and one["user_name"] == "小波" and two["amount_yuan"] == 19.9 and "possible_duplicates" not in two
        assert "note" not in two and "refunded_yuan" not in two, "空的不列"
        again = await tool(e, "add_expenses", items=[new_bill("a-1", 60, "车与交通", note="充电", user_name="小波")])
        assert again["expenses"][0]["id"] == one["id"] and await e.total() == 79.9, "没收到回复重发，不会记成两笔"
        twin = (await tool(e, "add_expenses", items=[new_bill("a-3", 60, user_name="小波")]))["expenses"][0]
        assert twin["possible_duplicates"][0]["id"] == one["id"]
        await tool(e, "delete_expense", id=twin["id"])

        found = await tool(e, "search_expenses", keyword="山姆", date_from=at(0, "00:00")[:10], date_to=at(0, "00:00")[:10])
        assert found["total_count"] == 1 and found["active_sum_yuan"] == 19.9 and "next_offset" not in found
        page = await tool(e, "search_expenses", limit=1)
        assert page["next_offset"] == 1 and (await tool(e, "search_expenses", limit=1, offset=1))["expenses"][0]["id"] != page["expenses"][0]["id"]
        assert (await tool(e, "search_expenses", status="deleted"))["expenses"][0]["id"] == twin["id"]
        assert (await tool(e, "restore_expense", id=twin["id"]))["expense"]["status"] == "active"
        await tool(e, "delete_expense", id=float(twin["id"]))

        changed = await tool(e, "update_expense", id=two["id"], refunded_yuan=9.9, category_name="居家百货", save_merchant_rule=True)
        assert changed["remembered"] is True and changed["expense"]["paid_yuan"] == 19.9 and changed["expense"]["amount_yuan"] == 10
        changed = await tool(e, "update_expense", id=one["id"], note="家里充电", save_merchant_rule=True)
        assert changed["remembered"] is False, "没写商户的记不住，要让助理知道"
        assert (await tool(e, "update_expense", id=two["id"], refunded_yuan=0))["expense"]["amount_yuan"] == 19.9

        stats = await tool(e, "get_spending_stats")
        assert stats["total_yuan"] == 79.9 and stats["is_partial"] and list(stats["trend"].values()) == [79.9]
        assert stats["by_category"][0]["category_name"] == "车与交通" and "icon" not in stats["by_category"][0]
        assert (await tool(e, "get_spending_stats", period="2020"))["total_count"] == 0

        with e.db.session() as conn:
            who = {tuple(r) for r in conn.execute("SELECT actor_kind, actor_name FROM activity WHERE topic = 'expense'")}
        assert who == {("assistant", "AI 助理")}, "改动都记在助理名下"
        as_bob = {**e.assistant, "X-User-Name": "小波".encode()}
        assert (await tool(e, "get_ledger_info", as_bob))["default_user_name"] == "小波"


async def test_mistakes_are_told_apart_from_answers():
    """写错的参数要说出来。悄悄忽略的话，按人查账会变成查全家的。"""
    async with env() as e:
        one = (await tool(e, "add_expenses", items=[new_bill("b-1", 5)]))["expenses"][0]
        # 有的助理会把不用的参数填成空的或 0，当作没写；备注写成空的，是真的要清空
        found = await tool(e, "search_expenses", status="", limit=0, offset=0, keyword="", month="")
        assert found["total_count"] == len(found["expenses"]) == 1
        assert (await tool(e, "update_expense", id=one["id"], note="早饭", amount_yuan=""))["expense"] == {**one, "note": "早饭"}
        assert "note" not in (await tool(e, "update_expense", id=one["id"], note=""))["expense"]
        for name, args, said in (
            ("search_expenses", {"user": "小波"}, "没有 user 这一项"),
            ("search_expenses", {"user_name": "Carol"}, "Alice"),
            ("search_expenses", {"category_name": "吃饭"}, "日常吃喝"),
            ("search_expenses", {"status": "gone"}, "pending_confirm"),
            ("search_expenses", {"limit": "many"}, "整数"),
            ("search_expenses", {"date_from": "昨天"}, "2026-11-01"),
            ("add_expenses", {}, "缺少 items"),
            ("add_expenses", {"items": []}, "items"),
            ("add_expenses", {"items": {}}, "数组"),
            ("add_expenses", {"items": [{"amount_yuan": 1, "category_name": "孩子"}]}, "缺少 items[0].request_id"),
            ("add_expenses", {"items": [new_bill("b-2", 5), new_bill("b-3", 5, "没有这类")]}, "日常吃喝"),
            ("add_expenses", {"items": [new_bill("b-2", True)]}, "类型"),
            ("add_expenses", {"items": [new_bill("b-2", "十块")]}, "数字"),
            ("add_expenses", {"items": [new_bill("b-2", -3)]}, ""),
            ("add_expenses", {"items": [new_bill("b-1", 99)]}, "已经用过"),
            ("update_expense", {"id": one["id"]}, "没说要改什么"),
            ("update_expense", {"id": 999, "note": "x"}, ""),
            ("update_expense", {"id": one["id"], "refunded_yuan": 5}, "直接删除"),
            ("update_expense", {"id": 10**15 - 1, "note": "x"}, ""),
            ("delete_expense", {"id": 1.5}, "整数"),
            ("resolve_expense", {"id": one["id"], "action": "merge_into_existing"}, "target_expense_id"),
            ("skip_fixed_bill", {"label": "电费"}, "month"),
            ("mark_no_spending_days", {"user_name": "小波", "date_from": "11月3日", "date_to": "2026-11-06"}, "YYYY-MM-DD"),
            ("get_inbox_job", {"job_id": 999}, "不存在"),
        ):
            why = await refused(e, name, **args)
            assert why and said in why, f"{name} {args} -> {why}"
        for args in (b'{"id":1,"note":"\\ud83d"}', b'{"id":1,"merchant":"a\\udc00"}'):
            asked = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"update_expense","arguments":%s}}' % args
            got = (await e.client.post("/mcp", headers=e.assistant, content=asked)).json()["result"]
            assert got["isError"] and "坏掉的字符" in got["content"][0]["text"]
        assert await e.total() == 5, "一笔都没多记"
        assert (await tool(e, "search_expenses", user_name=None, limit="1"))["total_count"] == 1, "空着的当没写，写成文字的数字也认"


async def test_nightly_review_and_hints():
    async with env() as e:
        await e.images([bill(at(1, "10:00"), 900, "转账给李某", tx_type="transfer"), bill(at(1, "12:00"), 89, "拼多多", confidence="low")])
        await e.manual(35, at(0, "12:10"), note="午饭")
        await e.images([bill(at(0, "12:12"), 35, "面馆")])
        queue = await tool(e, "list_review_queue", recent_days=2)
        kinds = {i["review_kind"]: i for i in queue["items"]}
        assert queue["count"] == 3 and set(kinds) == {"transfer", "category", "duplicate"}
        assert kinds["duplicate"]["duplicate_target"]["note"] == "午饭" and kinds["transfer"]["status"] == "pending_confirm"
        assert len(queue["recent_active_expenses"]) == 2 and "recent_active_expenses" not in await tool(e, "list_review_queue")

        # 说明里让助理做的：明显归错的直接改，还能记住这家店。改完不该再问，别的待核对也不受影响
        noodles = next(b for b in queue["recent_active_expenses"] if b.get("note") == "午饭")
        fixed = await tool(e, "update_expense", id=noodles["id"], category_name="孩子")
        assert fixed["expense"]["category_name"] == "孩子" and (await tool(e, "list_review_queue"))["count"] == 3

        await tool(e, "resolve_expense", id=kinds["transfer"]["id"], action="discard")
        await tool(e, "resolve_expense", id=kinds["duplicate"]["id"], action="merge_into_existing")
        done = await tool(e, "resolve_expense", id=kinds["category"]["id"], action="update", category_name="居家百货", note="插排")
        assert done["expense"]["status"] == "active" and done["expense"]["note"] == "插排" and "needs_review" not in done["expense"]
        assert (await tool(e, "list_review_queue"))["count"] == 0 and await e.total() == 124
        assert "处理过" in await refused(e, "resolve_expense", id=kinds["transfer"]["id"], action="confirm")

        assert queue["nightly_review"] == "assistant"
        await e.req("PUT", "/review", 200, json={"by": "off"})
        assert (await tool(e, "list_review_queue", recent_days=2))["nightly_review"] == "off", "关掉了要让它知道"

        assert set(await tool(e, "list_missing_hints")) == {"gaps", "bills", "muted"}
        days = {"user_name": "小波", "date_from": "2026-11-03", "date_to": "2026-11-05"}
        count = "SELECT (SELECT COUNT(*) FROM quiet_days), (SELECT COUNT(*) FROM skipped_bills)"
        for undo, left in ((False, (3, 2)), (True, (0, 0))):
            await tool(e, "mark_no_spending_days", **days, undo=undo)
            await tool(e, "skip_fixed_bill", label="电费", month="2026-11", undo=undo)
            await tool(e, "skip_fixed_bill", label="水费", forever=True, undo=undo)
            with e.db.session() as conn:
                assert tuple(conn.execute(count).fetchone()) == left


async def test_recognizing_screenshots_for_the_ledger():
    async with env(ai_models=[]) as e:
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
        files = [("files", ("1.png", png, "image/png")), ("files", ("2.png", png + b"2", "image/png"))]
        job_id = (await e.req("POST", "/inbox", files=files))["job_id"]
        for i in range(mcp.JOBS_AT_ONCE):
            await e.req("POST", "/inbox", json={"text": f"停车 {i + 10}"})
        waiting = await tool(e, "list_pending_recognition")
        assert waiting["recognizer"] == "assistant" and waiting["pending_count"] == 4 and len(waiting["jobs"]) == mcp.JOBS_AT_ONCE
        assert waiting["has_more"]
        rest = await tool(e, "list_pending_recognition", after_id=waiting["jobs"][-1]["id"])
        assert [j["raw_text_input"] for j in rest["jobs"]] == ["停车 12"] and not rest["has_more"], "前面的认不了，也取得到后面的"
        job = waiting["jobs"][0]
        assert job["id"] == job_id and [f["file_index"] for f in job["files"]] == [0, 1] and "goods" in job["instructions"]
        got = await raw_tool(e, "get_inbox_file", job_id=job_id, file_index=1)
        [image] = got["content"]
        assert image["type"] == "image" and image["mimeType"] == "image/png" and base64.b64decode(image["data"]) == png + b"2"
        assert "file_index" in await refused(e, "get_inbox_file", job_id=job_id, file_index=7)

        row = {**bill(at(0, "09:00"), 12, "早餐店"), "file_index": 0, "has_clock_time": True, "refunded_yuan": 0, "goods": []}
        assert "缺少" in await refused(e, "submit_recognition", job_id=job_id, items=[{"amount_yuan": 1}])
        sent = await tool(e, "submit_recognition", job_id=job_id, items=[row, {**row, "file_index": 1}])
        assert sent["status"] == "done" and sent["inserted_count"] == 1 and sent["skipped_overlap"] == 1
        seen = await tool(e, "get_inbox_job", job_id=job_id)
        assert [r["file_index"] for r in seen["rows"]] == [0, 1] and seen["rows"][0]["expense"]["amount_yuan"] == 12
        assert all(r["outcome_text"] for r in seen["rows"])
        listed = await tool(e, "list_inbox")
        assert len(listed["jobs"]) == 4 and not listed["has_more"]
        assert [j["id"] for j in (await tool(e, "list_inbox", before_id=listed["jobs"][-2]["id"]))["jobs"]] == [job_id]
        assert (await tool(e, "list_inbox", before_id=0)) == listed, "有的助理会把不用的参数填成 0"


# === 登录授权 ===


def pkce() -> tuple[str, str]:
    verifier = "v" * 50
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class Connector:
    """扮演一个会登录授权的助理，加上替它点“允许”的管理员的浏览器。"""

    def __init__(self, e: Any, redirect: str = GOOGLE, method: str = "none", name: str = "Google"):
        self.e, self.redirect, self.method, self.name = e, redirect, method, name
        self.at = {"Host": "jz.example.com", "X-Forwarded-Proto": "https"}  # 反向代理后面
        self.browser = {**self.at, **e.hdr, "Origin": SITE, "Sec-Fetch-Site": "same-origin"}

    async def register(self) -> Connector:
        body = {"client_name": self.name, "redirect_uris": [self.redirect], "token_endpoint_auth_method": self.method}
        r = await self.e.client.post("/oauth/register", json=body, headers=self.at)
        assert r.status_code == 201 and r.headers["cache-control"] == "no-store", r.text
        self.client = r.json()
        assert ("client_secret" in self.client) == (self.method != "none")
        return self

    def query(self, **changed: str) -> dict[str, str]:
        return {
            "client_id": self.client["client_id"], "redirect_uri": self.redirect, "response_type": "code", "state": "s&1",
            "code_challenge": pkce()[1], "code_challenge_method": "S256", "resource": f"{SITE}/mcp", **changed,
        }

    async def open(self, headers: Any = None, **changed: str) -> Any:
        return await self.e.client.get("/oauth/authorize", params=self.query(**changed), headers=headers or self.browser)

    async def decide(self, decision: str = "allow", headers: Any = None, form: Any = None, **changed: str) -> Any:
        form = {**self.query(**changed), "name": "Gemini", "user_id": "2", "decision": decision, **(form or {})}
        return await self.e.client.post("/oauth/authorize", data=form, headers=headers or self.browser)

    def handed_back(self, r: Any) -> dict[str, str]:
        """授权页把什么交回了助理。谷歌收到后还要再跳一次，所以不能是 303。"""
        assert r.status_code == 200 and "location" not in r.headers, r.text
        url = html.unescape(re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', r.text)[1])
        assert url.startswith(self.redirect), url
        got = dict(parse_qsl(urlsplit(url).query))
        assert got.pop("iss") == SITE
        return got

    async def token(self, expect: int = 200, **form: str) -> dict[str, Any]:
        auth = {}
        if self.method == "client_secret_basic":
            pair = f"{quote(self.client['client_id'])}:{quote(self.client['client_secret'])}"
            auth = {"Authorization": f"Basic {base64.b64encode(pair.encode()).decode()}"}
        else:
            form = {"client_id": self.client["client_id"], **({"client_secret": self.client["client_secret"]} if self.method != "none" else {}), **form}
        r = await self.e.client.post("/oauth/token", data=form, headers={**self.at, **auth})
        assert r.status_code == expect and r.headers["cache-control"] == "no-store", r.text
        return r.json()

    async def code(self, **changed: Any) -> str:
        return self.handed_back(await self.decide(**changed))["code"]

    async def redeem(self, code: str, expect: int = 200, **changed: str) -> dict[str, Any]:
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect, "code_verifier": pkce()[0]}
        return await self.token(expect, **{**form, **changed})


async def works(e: Any, access: str) -> bool:
    r = await e.client.post("/mcp", headers={"Authorization": f"Bearer {access}"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code in (200, 401), r.text
    return r.status_code == 200


async def test_an_assistant_finds_its_way_from_the_address_alone():
    async with env() as e:
        for method, redirect in (("none", "http://127.0.0.1:5123/cb"), ("client_secret_post", GOOGLE), ("client_secret_basic", "https://claude.ai/api/mcp/auth_callback?x=1")):
            c = await Connector(e, redirect, method).register()
            r = await e.client.get("/mcp", headers=c.at)
            where = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"])[1]
            about = await e.client.get(urlsplit(where).path, headers=c.at)
            assert about.json()["resource"] == f"{SITE}/mcp" and about.headers["access-control-allow-origin"] == "*"
            assert about.headers["cache-control"] == "no-cache", "内容跟着访问的网址变，存着旧的会连错"
            [issuer] = about.json()["authorization_servers"]
            server = (await e.client.get("/.well-known/oauth-authorization-server", headers=c.at)).json()
            assert server["issuer"] == issuer == SITE and "S256" in server["code_challenge_methods_supported"]
            paths = {urlsplit(server[k]).path for k in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint")}
            assert paths == {r.path for r in oauth.ROUTES if r.path.startswith("/oauth/")}

            page = await c.open()
            assert page.status_code == 200 and "没说是谁花的" in page.text and page.headers["cache-control"] == "no-store"
            got = c.handed_back(await c.decide(form={"name": f"助理{method[-5:]}"}))
            assert got["state"] == "s&1"
            tokens = await c.redeem(got["code"])
            assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 86400
            info = await tool(e, "get_ledger_info", {"Authorization": f"Bearer {tokens['access_token']}"})
            assert info["default_user_name"] == "小波", "没说是谁花的，记给授权时选的人"
            fresh = await c.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
            assert fresh["refresh_token"] == tokens["refresh_token"], "谷歌要求续期时不换新的"
            assert await works(e, fresh["access_token"]) and await works(e, tokens["access_token"])
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server/mcp"):
            assert (await e.client.get(path, headers=c.at)).status_code == 200, "有的助理从这里找"


async def test_the_consent_page_is_only_for_admins_on_our_own_page():
    async with env() as e:
        c = await Connector(e, "https://bad.example/cb", name="<script>x</script>").register()
        r = await c.open(c.at, state="长" * 900)
        assert r.status_code == 303 and r.headers["location"].startswith("/?next=%2Foauth%2Fauthorize%3F")
        back = parse_qs(urlsplit(r.headers["location"]).query)["next"][0]
        r = await e.client.get(back, headers=c.browser)
        assert r.status_code == 200 and "长" * 900 in r.text, "登录完回来，助理带的话一个字都不能少"
        assert "<script>" not in r.text and "&lt;script&gt;" in r.text and "可能是冒充的" in r.text and "bad.example" in r.text
        assert "谷歌 Gemini" in (await (await Connector(e).register()).open()).text
        assert "冒充" in (await (await Connector(e, "https://script.googleusercontent.com/x").register()).open()).text

        bob = await e.join(user_id=2)
        r = await c.open({**c.browser, **bob})
        assert r.status_code == 403 and "管理员" in r.text
        assert (await c.decide(headers={**c.browser, **bob})).status_code == 403
        assert (await c.decide(headers=c.at)).status_code == 401
        assert (await c.decide(headers={**c.browser, **e.assistant})).status_code == 401, "助理不能自己允许自己"
        for forged in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "", "Origin": "https://evil.example"}, {"Sec-Fetch-Site": "", "Origin": ""}):
            assert (await c.decide(headers={**c.browser, **forged})).status_code == 403, forged
        assert c.handed_back(await c.decide(headers={**c.browser, "Sec-Fetch-Site": ""}))["code"], "局域网 http 没有 Sec-Fetch-Site"

        # 返回地址对不上，绝不能跳过去
        for wrong in ({"client_id": "nope"}, {"redirect_uri": "https://evil.example/cb"}, {"redirect_uri": "https://bad.example/cb2"}, {"redirect_uri": ""}):
            for r in (await c.open(**wrong), await c.decide(**wrong)):
                assert r.status_code == 400 and "http-equiv" not in r.text, wrong
        for wrong, error in (
            ({"response_type": "token"}, "unsupported_response_type"), ({"code_challenge": ""}, "invalid_request"),
            ({"code_challenge_method": "plain"}, "invalid_request"), ({"resource": "https://other.example/mcp"}, "invalid_target"),
        ):
            assert c.handed_back(await c.open(**wrong))["error"] == error
            assert c.handed_back(await c.decide(**wrong))["error"] == error
        assert c.handed_back(await c.decide("deny")) == {"error": "access_denied", "state": "s&1"}
        r = await c.decide(form={"name": " "})
        assert r.status_code == 400 and "名字" in r.text and "http-equiv" not in r.text
        assert [k["name"] for k in (await e.req("GET", "/keys"))["keys"]] == ["AI 助理", "Gemini"], "没点允许的不会冒出来"


async def test_codes_and_tokens_cannot_be_borrowed():
    async with env() as e:
        c = await Connector(e).register()
        other = await Connector(e).register()
        code = await c.code()
        for wrong in ({"code_verifier": "w" * 50}, {"code_verifier": ""}, {"redirect_uri": GOOGLE + "2"}):
            assert (await c.redeem(code, 400, **wrong))["error"] == "invalid_grant", wrong
        assert (await c.redeem("nope", 400))["error"] == "invalid_grant"
        assert (await other.redeem(code, 400))["error"] == "invalid_grant"
        assert (await c.redeem(code, 400, resource="https://other.example"))["error"] == "invalid_target"
        assert (await c.redeem(code, 400, grant_type="password"))["error"] == "unsupported_grant_type"
        tokens = await c.redeem(code, resource=SITE)
        assert (await other.token(400, grant_type="refresh_token", refresh_token=tokens["refresh_token"]))["error"] == "invalid_grant"
        assert not await works(e, tokens["refresh_token"]), "只能拿来续期，不能直接用"
        assert (await c.token(400, grant_type="refresh_token", refresh_token=tokens["access_token"]))["error"] == "invalid_grant"
        await c.redeem(code, 400)
        assert not await works(e, tokens["access_token"]), "同一个码来第二次，说明漏了，第一次的也作废"
        await c.token(400, grant_type="refresh_token", refresh_token=tokens["refresh_token"])

        # 过期
        code = await c.code()
        with e.db.session() as conn:
            conn.execute("UPDATE oauth_codes SET expires_at = ?", (time_after(minutes=-1),))
        await c.redeem(code, 400)
        code = await c.code()
        tokens = await c.redeem(code)
        with e.db.session() as conn:
            conn.execute("UPDATE oauth_codes SET expires_at = ?", (time_after(minutes=-1),))
        await c.redeem(code, 400)
        assert not await works(e, tokens["access_token"]), "过了几分钟才被人拿来用，一样要认出来"
        tokens = await c.redeem(await c.code())
        with e.db.session() as conn:
            conn.execute("UPDATE oauth_tokens SET expires_at = ? WHERE token_hash = ?", (time_after(minutes=-1), hash_token(tokens["access_token"])))
        assert not await works(e, tokens["access_token"])
        assert await works(e, (await c.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]))["access_token"])

        # 登记时给过密钥的，每次都要出示
        s = await Connector(e, method="client_secret_post").register()
        code = await s.code()
        s.client["client_secret"] += "x"
        assert (await s.redeem(code, 401))["error"] == "invalid_client"
        s.method = "none"
        assert (await s.redeem(code, 401))["error"] == "invalid_client"


async def test_admins_can_see_and_cut_off_a_connected_assistant():
    async with env() as e:
        c = await Connector(e).register()

        async def gemini() -> dict[str, Any]:
            [key] = [k for k in (await e.req("GET", "/keys"))["keys"] if k["origin"] == "oauth"]
            return key

        first = await c.redeem(await c.code())
        hdr = {"Authorization": f"Bearer {first['access_token']}"}
        await tool(e, "add_expenses", hdr, items=[new_bill("g-1", 8)])
        key = await gemini()
        assert key["name"] == "Gemini" and key["user_id"] == 2 and key["last_used_at"] and key["connected"]
        assert (await e.req("GET", "/expenses", 200, headers=hdr))["total_count"] == 1
        await e.req("GET", "/members", 403, headers=hdr)
        await e.req("GET", "/keys", 403, headers=hdr)

        again = await c.redeem(await c.code(form={"user_id": "1"}))
        assert (await gemini())["id"] == key["id"] and (await gemini())["user_id"] == 1, "同一个名字是重新连接，不会多出一个"
        r = await e.client.post("/oauth/revoke", data={"client_id": c.client["client_id"], "token": again["refresh_token"]})
        assert r.status_code == 200 and not await works(e, again["access_token"]) and await works(e, first["access_token"])

        await e.req("DELETE", f"/keys/{key['id']}", 200)
        assert not await works(e, first["access_token"]), "停用后立刻连不上"
        await c.token(400, grant_type="refresh_token", refresh_token=first["refresh_token"])
        with e.db.session() as conn:
            said = [r["detail"] for r in conn.execute("SELECT detail FROM activity WHERE topic = 'account' ORDER BY id")]
            assert not conn.execute("SELECT 1 FROM oauth_tokens WHERE token_hash LIKE 'jz_%'").fetchone(), "只存哈希"
        assert "允许助理「Gemini」用登录授权接入" in said and "停用了登录授权接入的助理「Gemini」（AI 助理）" in said

        # 重新连接是新的一个；授权都过期了，后台看得出来
        await c.redeem(await c.code())
        assert (await gemini())["id"] != key["id"]
        with e.db.session() as conn:
            conn.execute("UPDATE oauth_tokens SET expires_at = ?", (time_after(days=-1),))
        assert not (await gemini())["connected"]


async def test_a_lapsed_assistant_is_not_waited_for():
    """没配模型，授权又断开了：截图不能收下来一直等它认。"""
    async with env(ai_models=[]) as e:
        for k in (await e.req("GET", "/keys"))["keys"]:
            await e.req("DELETE", f"/keys/{k['id']}", 200)
        c = await Connector(e).register()
        await c.redeem(await c.code())
        meta = await e.req("GET", "/meta")
        assert meta["ai"]["recognizer"] == "assistant"
        with e.db.session() as conn:
            conn.execute("UPDATE oauth_tokens SET expires_at = ?", (time_after(days=-1),))
        assert (await e.req("GET", "/meta"))["ai"]["recognizer"] == "none"
        await e.req("POST", "/inbox", 409, json={"text": "停车 10"})
        # 重新连接时，默认还是记给原来选的人
        assert '<option value="2" selected>' in (await c.open()).text
        await c.redeem(await c.code())
        assert (await e.req("GET", "/meta"))["ai"]["recognizer"] == "assistant"


async def test_registration_is_open_but_bounded():
    async with env() as e:
        async def register(expect: int, **body: Any) -> dict[str, Any]:
            oauth._registered_at.clear()
            r = await e.client.post("/oauth/register", json=body)
            assert r.status_code == expect, r.text
            return r.json()

        for wrong in ("http://a.example/cb", "javascript:alert(1)", "https://a.example/#x", "https://me@a.example/", "https://a.example/\"x", "https://", 5, "https://a.example/" + "x" * 500):
            assert (await register(400, redirect_uris=[wrong]))["error"] == "invalid_redirect_uri", wrong
        for wrong in ({}, {"redirect_uris": []}, {"redirect_uris": [GOOGLE] * 21}):
            await register(400, **wrong)
        await register(400, redirect_uris=[GOOGLE], token_endpoint_auth_method="private_key_jwt")
        plain = await register(201, redirect_uris=[GOOGLE], client_name="\u202eevil\n" + "长" * 99)
        assert plain["token_endpoint_auth_method"] == "client_secret_basic" and plain["client_name"].startswith("evil长") and len(plain["client_name"]) == 60
        assert (await e.client.post("/oauth/register", content=b"x" * 70_000)).status_code == 413
        assert (await e.client.post("/oauth/register", content=b"[" * 60_000)).status_code == 400, "谁都能来，写成什么样都不能出错"

        c = await Connector(e).register()
        await c.code()
        with e.db.session() as conn:
            conn.executemany(
                "INSERT INTO oauth_clients (id, name, redirect_uris, created_at) VALUES (?, 'x', '[]', ?)",
                [(f"c{i}", time_after(minutes=-1)) for i in range(oauth.MAX_WAITING_CLIENTS + 9)] + [("old", time_after(days=-2))],
            )
        await register(201, redirect_uris=[GOOGLE])
        with e.db.session() as conn:
            left = {r["id"]: r["approved_at"] for r in conn.execute("SELECT id, approved_at FROM oauth_clients")}
        assert len(left) == oauth.MAX_WAITING_CLIENTS + 1 and "old" not in left and left[c.client["client_id"]], "点过允许的一直留着"

        for _ in range(oauth.MAX_REGISTRATIONS_PER_MINUTE):
            r = await e.client.post("/oauth/register", json={"redirect_uris": [GOOGLE]})
        assert r.status_code == 429 and r.headers["retry-after"]
        oauth._registered_at.clear()


async def test_the_address_survives_a_careless_proxy():
    async with env(webauthn_origin=SITE) as e:
        async def seen(**headers: str) -> str:
            r = await e.client.get("/.well-known/oauth-protected-resource", headers={k.replace("_", "-"): v for k, v in headers.items()})
            return r.json()["resource"]

        assert await seen(Host="jz.example.com") == f"{SITE}/mcp", "没说是 https 的，看 .env 里写的"
        assert await seen(Host="192.168.1.10:8000") == "http://192.168.1.10:8000/mcp"
        assert await seen(Host="10.0.0.2:8000", X_Forwarded_Host="b.example.com", X_Forwarded_Proto="https, http") == "https://b.example.com/mcp"


def test_every_tool_was_tried():
    assert _used == _REAL_TOOLS, _REAL_TOOLS - _used


if __name__ == "__main__":
    run_tests(dict(globals()))
