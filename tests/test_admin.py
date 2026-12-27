"""
管理后台的回归测试：成员、AI 模型、备份与恢复、操作记录的筛选。
运行：.venv/bin/python tests/test_admin.py
"""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from test_accounts import BOB, _old_ledger, bearer, names
from test_ai_setup import chat_reply, fake_provider
from test_business_rules import PASSWORD, at, bill, env, run_tests

from app import ai, backup
from app.db import SCHEMA_VERSION, Database

COFFEE = {"amount_yuan": 9, "category_name": "日常吃喝"}


# === 成员 ===


async def test_renaming_keeps_bills_devices_and_the_old_name_working():
    async with env() as e:
        bob_id = (await names(e))["小波"]
        bob = await e.join(user_id=bob_id)
        await e.req("POST", "/expenses", 201, headers=bob, json=COFFEE)
        await e.req("PATCH", f"/members/{bob_id}", 200, json={"name": " 波  波 "})
        assert (await e.req("GET", "/meta", headers=bob))["actor"]["user_name"] == "波 波", "改名不会让设备下线"
        await e.sign_in("login", 403, name="小波", password=BOB)
        await e.sign_in("login", name="波 波", password=BOB)
        assert (await e.req("GET", "/expenses"))["expenses"][0]["user_name"] == "波 波"
        # 助理的说明里还写着旧名字，也得记到同一个人名下
        r = await e.req("POST", "/expenses", 201, headers=e.assistant, json={**COFFEE, "user_name": "小波"})
        assert r["expense"]["user_id"] == bob_id
        await e.req("GET", "/meta", 200, headers={**e.assistant, "X-User-Name": "小波".encode()})
        # 两个人都有的昵称分不清是谁，不能瞎记
        await e.req("POST", "/expenses", 400, json={**COFFEE, "user_name": "老婆"})
        await e.req("PATCH", f"/members/{bob_id}", 409, json={"name": "alice"})
        await e.req("PATCH", f"/members/{bob_id}", 400, json={"name": ""})
        await e.req("PATCH", f"/members/{(await names(e))['Alice']}", 200, json={"name": "ALICE"})
        assert "「小波」改名为「波 波」" in [i["title"] for i in (await e.req("GET", "/activity"))["items"]]


async def test_disabled_member_is_locked_out_but_the_bills_stay():
    async with env() as e:
        bob_id = (await names(e))["小波"]
        bob = await e.join(user_id=bob_id)
        old = (await e.req("POST", "/expenses", 201, headers=bob, json=COFFEE))["expense"]
        link = await e.req("POST", "/members/invites", 201, json={"user_id": bob_id})
        key = await e.req("POST", "/keys", 201, json={"name": "小管家", "user_id": bob_id})
        await e.req("PATCH", f"/members/{(await names(e))['Alice']}", 409, json={"disabled": True})
        await e.req("PATCH", f"/members/{bob_id}", 200, json={"disabled": True})

        await e.req("GET", "/meta", 401, headers=bob)
        r = await e.client.post("/api/v1/auth/login", json={"name": "小波", "password": BOB})
        assert r.status_code == 403 and "停用" in r.json()["error"]
        r = await e.client.post("/api/v1/auth/login", json={"name": "小波", "password": "wrong-password"})
        assert "停用" not in r.json()["error"], "密码不对的人不该知道谁被停用了"
        await e.sign_in("invite/accept", 410, token=link["token"], password="yet-another-pass")
        await e.req("POST", "/members/invites", 409, json={"user_id": bob_id})

        assert await e.total() == 9, "已经记的账照旧算"
        assert "小波" in [u["user_name"] for u in (await e.req("GET", "/stats/monthly"))["by_user"]]
        await e.req("POST", "/expenses", 400, json={**COFFEE, "user_id": bob_id})
        await e.req("GET", "/meta", 400, headers={**e.assistant, "X-User-Name": "小波".encode()})
        mine = await e.req("POST", "/expenses", 201, headers=bearer(key["key"]), json=COFFEE)
        assert mine["expense"]["user_name"] == "Alice", "原来默认记给 TA 的助理，改为记给在用的人"
        # TA 的旧账照样能改；编辑框会把原来的记账人一起传回来
        await e.req("PATCH", f"/expenses/{old['id']}", 200, json={"note": "咖啡", "user_id": bob_id})
        await e.req("PATCH", f"/expenses/{mine['expense']['id']}", 400, json={"user_id": bob_id})

        await e.req("PATCH", f"/members/{bob_id}", 200, json={"disabled": False})
        await e.sign_in("login", name="小波", password=BOB)


async def test_payment_aliases_are_used_when_recognizing():
    async with env() as e:
        bob_id = (await names(e))["小波"]
        for bad in (["微信"], ["x" * 31], "波波"):
            await e.req("PATCH", f"/members/{bob_id}", 400, json={"payment_aliases": bad})
        await e.req("PATCH", f"/members/{bob_id}", 200, json={"payment_aliases": [" 乘风破浪 ", "乘风破浪", ""]})
        assert next(m for m in (await e.req("GET", "/members"))["members"] if m["id"] == bob_id)["payment_aliases"] == ["乘风破浪"]
        prompts = []

        async def model(_model: Any, _timeout: float, prompt: str, *_: Any) -> Any:
            prompts.append(prompt)
            return {"items": [bill(at(0, "10:00"), 300, "转账-转给乘风破浪", tx_type="transfer")]}

        with patch("app.ai._call_gemini", side_effect=model):
            r = await e.req("POST", "/inbox", json={"text": "一句话", "sync": True})
        assert "乘风破浪" in prompts[0] and r["skipped_non_expense"] == 1, "转给家里人不算支出"
        e.cfg.ai_models = []
        await e.req("POST", "/inbox", json={"text": "停车 10 块"})
        job = (await e.req("GET", "/inbox/pending", headers=e.assistant))["pending_jobs"][0]
        assert "乘风破浪" in job["instructions"], "助理识别时用的要求也一样"


# === AI 模型 ===

SECRET = "sk-this-is-a-secret-9876"


def reading(yuan: float = 12.34) -> Any:
    return lambda _body: (200, chat_reply(json.dumps({"items": [bill(at(0, "08:30"), yuan, "测试超市")]})))


async def test_model_can_be_changed_without_restarting():
    async with fake_provider(reading()) as (url, seen), env(ai_models=[]) as e:
        await e.req("POST", "/inbox", 202, json={"text": "早餐"})  # 还没有模型，先排着队
        form = {"protocol": "openai", "base_url": f"{url}/v1/chat/completions", "model": "vision-1"}
        saved = await e.req("PUT", "/ai/main", 200, json={**form, "api_key": SECRET})
        assert saved["slots"]["main"] == {
            "protocol": "openai", "base_url": f"{url}/v1", "model": "vision-1", "host": "127.0.0.1",
            "has_key": True, "key_hint": "9876",
        }
        for _ in range(100):  # 保存完，排队的素材立刻就识别
            if await e.total():
                break
            await asyncio.sleep(0.02)
        assert await e.total() == 12.34 and seen[0]["headers"]["authorization"] == f"Bearer {SECRET}"

        # 密钥只出现在 ai.json 里，这个文件只有运行服务的账号能读，也不进备份
        assert stat.S_IMODE(e.cfg.ai_config_path.stat().st_mode) == 0o600
        bundle = zipfile.ZipFile(io.BytesIO((await e.client.get("/api/v1/admin/backup", headers=e.hdr)).content))
        assert not any("ai" in name for name in bundle.namelist())
        assert SECRET.encode() not in bundle.read("jizhang.db")
        shown = [await e.req("GET", path) for path in ("/ai", "/meta", "/activity")]
        assert SECRET not in json.dumps(shown)
        assert "主模型换成 vision-1（127.0.0.1）" in [i["title"] for i in shown[2]["items"]]

        # 只换模型名，密钥沿用；重启后还在
        await e.req("PUT", "/ai/main", 200, json={**form, "model": "vision-2"})
        await e.req("PUT", "/ai/fallback", 200, json={"protocol": "gemini", "base_url": "", "model": "g", "api_key": "k"})
        e.cfg.ai_models = []
        e.restart()
        assert [(m.role, m.model, m.api_key) for m in e.cfg.ai_models] == [("主模型", "vision-2", SECRET), ("备用模型", "g", "k")]
        await e.req("DELETE", "/ai/main", 200)
        assert [m["role"] for m in (await e.req("GET", "/meta"))["ai"]["models"]] == ["备用模型"]
        r = await e.req("DELETE", "/ai", 200)
        assert not r["saved"] and not e.cfg.ai_config_path.exists() and not e.cfg.ai_models, "改回用 .env"


async def test_saved_key_is_never_sent_to_another_server():
    async with fake_provider(reading()) as (url, seen), env() as e:
        form = {"protocol": "openai", "base_url": "https://real.example/v1", "model": "m"}
        await e.req("PUT", "/ai/main", 200, json={**form, "api_key": SECRET})
        for method, path in (("PUT", "/ai/main"), ("POST", "/ai/main/test")):
            for other in (f"{url}/v1", "http://real.example/v1", "https://real.example:8443/v1"):
                r = await e.req(method, path, 400, json={**form, "base_url": other})
                assert "重新填写密钥" in r["error"]
        assert not seen
        for bad, word in (({"model": ""}, "模型名"), ({"base_url": "real.example"}, "网址"), ({"api_key": "密钥"}, "密钥")):
            assert word in (await e.req("PUT", "/ai/main", 400, json={**form, **bad}))["error"]
        await e.req("PUT", "/ai/third", 404, json=form)


async def test_connection_test_really_reads_a_picture_and_explains_failures():
    replies: list[Any] = []
    async with fake_provider(lambda body: replies[0](body)) as (url, seen), env() as e:
        async def check(reply: Any, **extra: Any) -> dict[str, Any]:
            replies[:] = [reply]
            form = {"protocol": "openai", "base_url": f"{url}/v1", "model": "m", "api_key": SECRET, **extra}
            return await e.req("POST", "/ai/main/test", 200, json=form)

        assert (await check(reading()))["ok"]
        assert seen[0]["body"]["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
        for reply, word in (
            (reading(99), "不能看图"),
            (lambda _: (200, chat_reply('{"items": []}')), "不能看图"),
            (lambda _: (200, {"hello": "world"}), "接口格式"),
            (lambda _: (401, {"error": {"message": f"Incorrect API key: {SECRET}"}}), "密钥无效"),
            (lambda _: (404, {"error": "model not found"}), "model not found"),
            (lambda _: (503, "busy"), "服务异常"),
        ):
            r = await check(reply)
            assert not r["ok"] and word in r["message"] and SECRET not in r["message"], r
        r = await check(reading(), base_url="http://127.0.0.1:1/v1")
        assert not r["ok"] and "网络连接失败" in r["message"]
        assert e.cfg.ai_models[0].model == "fake-model", "只是试试，不会保存"
        assert ai._TEST_IMAGE.stat().st_size < 50_000


async def test_broken_ai_settings_do_not_stop_the_service():
    async with env() as e:
        for content in ("{ 写到一半", "[]", '{"main": {"protocol": "openai"}}'):
            e.cfg.ai_config_path.write_text(content, encoding="utf-8")
            e.restart()
            r = await e.req("GET", "/ai", 200)
            assert r["problems"] and r["slots"]["main"] is None, content
        form = {"protocol": "openai", "base_url": "http://nas.local:11434/v1", "model": "local", "api_key": ""}
        assert not (await e.req("PUT", "/ai/main", 200, json=form))["problems"], "重新填一遍就好了"


# === 备份与恢复 ===


async def files(e: Any, kind: str = "daily") -> list[str]:
    return [f["name"] for f in (await e.req("GET", "/backups", 200))["files"] if f["kind"] == kind]


async def upload(e: Any, content: bytes, expect: int = 201) -> Any:
    return await e.req("POST", "/backups/upload", expect, content=content)


async def test_restore_shows_what_changes_and_can_be_taken_back():
    async with env() as e:
        ids = await names(e)
        kept, edited, deleted = [await e.manual(y, at(3, "10:00"), note=n) for y, n in ((10, "不变"), (20, "改过"), (30, "删过"))]
        await e.req("POST", "/backups", 201)
        [name] = await files(e)
        await e.req("PATCH", f"/expenses/{edited['id']}", 200, json={"amount_yuan": 2, "user_name": "小波"})
        await e.req("DELETE", f"/expenses/{deleted['id']}", 200)
        await e.manual(40, at(0, "09:00"), note="后来记的", request_id="later-1")
        await e.req("POST", "/categories", 201, json={"name": "后来加的"})
        await e.req("PATCH", f"/members/{ids['小波']}", 200, json={"name": "波波"})
        await e.req("POST", "/auth/password", 200, json={"current_password": PASSWORD, "new_password": "brand-new-pass"})
        key = await e.req("POST", "/keys", 201, json={"name": "小管家"})
        assert await e.total() == 52

        p = await e.req("GET", f"/backups/{name}", 200)
        assert (p["now"]["total_yuan"], p["then"]["total_yuan"], p["then"]["count"]) == (52, 60, 3)
        assert p["lost"] == {"count": 1, "lines": [f"{at(0, '09:00')[:10]} 后来记的 ¥40.00"]}
        assert p["returned"]["lines"] == [f"{at(3, '10:00')[:10]} 删过 ¥30.00"] and not p["new_members"]
        assert p["changed"]["lines"][0].endswith("改过 ¥2.00（金额 ¥2.00 → ¥20.00，记账人 波波 → Alice）")
        assert await e.total() == 52, "只是看看，什么都不改"

        r = await e.req("POST", f"/backups/{name}/restore", 200)
        assert r["count"] == 3 and await e.total() == 60
        assert "后来加的" not in [c["name"] for c in (await e.req("GET", "/meta"))["categories"]]
        # 账号这边一概不动：改过的名字和密码、后来发的密钥都还在
        assert set(await names(e)) == {"Alice", "波波"}
        await e.req("GET", "/meta", 200, headers=bearer(key["key"]))
        await e.sign_in("login", name="Alice", password="brand-new-pass")
        top = (await e.req("GET", "/activity"))["items"][0]
        assert top["title"].startswith("把账本恢复到") and "3 笔 → 3 笔" in top["title"] and top["actor_name"] == "Alice"
        # 恢复之后记账、改账照常留下记录；同一个 request_id 也能重新记
        again = await e.manual(40, at(0, "09:00"), note="后来记的", request_id="later-1")
        assert again["id"] > 4, "编号不重复使用，旧的操作记录才不会指到别的账上"
        await e.req("PATCH", f"/expenses/{kept['id']}", 200, json={"note": "又改了"})
        assert (await e.req("GET", "/activity"))["items"][0]["title"] == "修改 又改了 ¥10.00"

        # 恢复错了：用恢复前自动留的那份换回来
        [undo] = await files(e, "before-restore")
        await e.req("POST", f"/backups/{undo}/restore", 200)
        assert await e.total() == 52 and "后来加的" in [c["name"] for c in (await e.req("GET", "/meta"))["categories"]]


async def test_screenshots_after_the_backup_can_be_sent_again():
    async with env() as e:
        first = [bill(at(2, "10:00"), 5, "包子铺")]
        await e.images(first)
        await e.req("POST", "/backups", 201)
        [name] = await files(e)
        await e.images([bill(at(1, "11:00"), 66, "书店")])
        with e.db.session() as c:
            c.execute("UPDATE inbox_jobs SET status = 'processing' WHERE id = 2")
        assert "正在识别" in (await e.req("POST", f"/backups/{name}/restore", 409))["error"]
        assert await e.total() == 71 and not await files(e, "before-restore")
        with e.db.session() as c:
            c.execute("UPDATE inbox_jobs SET status = 'done' WHERE id = 2")
        await e.req("POST", f"/backups/{name}/restore", 200)
        assert await e.total() == 5
        e._img = 0
        with patch("app.ai._call_gemini", return_value={"items": [bill(at(1, "11:00"), 66, "书店")]}):
            sent = [("files", (f"{n}.jpg", f"image-{n}".encode(), "image/jpeg")) for n in (1, 2)]
            r = await e.req("POST", "/inbox", files=sent, data={"sync": "1"})
        assert r["skipped_files"] == ["1.jpg"] and r["inserted_count"] == 1 and await e.total() == 71


async def test_work_in_progress_at_backup_time_is_picked_up_again():
    async with env() as e:
        await e.req("POST", "/inbox", json={"text": "停车 10 块"})
        await asyncio.sleep(0)
        with e.db.session() as c:
            c.execute("UPDATE inbox_jobs SET status = 'processing'")
        await e.req("POST", "/backups", 201)
        with e.db.session() as c:
            c.execute("UPDATE inbox_jobs SET status = 'done'")
        with patch("app.ai._call_gemini", return_value={"items": [bill(at(0, "10:00"), 10, note="停车")]}):
            await e.req("POST", f"/backups/{(await files(e))[0]}/restore", 200)
            for _ in range(100):
                if await e.total():
                    break
                await asyncio.sleep(0.02)
        assert await e.total() == 10


async def test_backup_from_another_server_can_be_uploaded():
    async with env() as old, env(family_members=["小波", "Alice"], couple_aliases=[]) as new:
        granny = await old.join(name="奶奶")
        await old.req("POST", "/expenses", 201, headers=granny, json=COFFEE)
        await old.images([bill(at(1, "10:00"), 66, "书店")])
        await old.req("PATCH", "/expenses/2", 200, json={"user_name": "小波"})
        bundle = (await old.client.get("/api/v1/admin/backup", headers=old.hdr)).content
        await new.manual(1, at(0, "08:00"), note="新服务器上记的")
        with new.db.session() as c:  # 实际中两台服务器不会在同一秒装好、同一秒记下第一笔
            for table in ("users", "expenses"):
                c.execute(f"UPDATE {table} SET created_at = '2020-01-01 00:00:00'")
        name = (await upload(new, bundle))["name"]
        assert await files(new, "uploaded") == [name] and await new.total() == 1, "上传不等于恢复"

        p = await new.req("GET", f"/backups/{name}", 200)
        assert p["lost"]["count"] == 1 and p["returned"]["count"] == 2 and p["changed"]["count"] == 0
        assert p["new_members"] == ["奶奶"]
        await new.req("POST", f"/backups/{name}/restore", 200)
        rows = (await new.req("GET", "/expenses"))["expenses"]
        assert {(r["amount_yuan"], r["user_name"]) for r in rows} == {(9, "奶奶"), (66, "小波")}
        shot = next(r["image_url"] for r in rows if r["image_url"])
        assert (await new.client.get(shot, headers=new.hdr)).content == b"image-1", "截图也一起回来了"
        # 只带回账本，不带回别的服务器上的密码和身份
        await new.sign_in("login", 403, name="奶奶", password=BOB)
        await new.sign_in("login", name="Alice", password=PASSWORD)
        me = next(m for m in (await new.req("GET", "/members"))["members"] if m["name"] == "Alice")
        assert me["payment_aliases"] == ["Alice", "老公", "老婆"], "新服务器上还没填过的支付昵称跟着回来"
        # 那张截图是 Alice 传的，后来改成记在小波名下。Alice 再传一次，仍认得出是同一行
        new._img = 5
        r = await new.images([bill(at(1, "10:00"), 66, "书店")])
        assert r["skipped_overlap"] == 1 and await new.total() == 75
        p = await new.req("GET", f"/backups/{name}", 200)
        assert not any(p[k]["count"] for k in ("lost", "returned", "changed")), "恢复之后和备份一模一样"


async def test_bad_uploads_are_refused_and_leave_nothing_behind():
    def ledger(*statements: str) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.db"
            Database(path).init_and_seed(["Alice"], [])
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT INTO expenses (user_id, amount_cents, occurred_at, category_id, created_at, updated_at)"
                " VALUES (1, 100, '2026-01-01 08:00:00', 1, 'x', 'x')"
            )
            conn.execute("PRAGMA foreign_keys = OFF")
            for sql in statements:
                conn.execute(sql)
            conn.commit()
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.close()
            return path.read_bytes()

    def packed(**entries: bytes) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for entry, content in entries.items():
                z.writestr(entry, content)
        return out.getvalue()

    job = "INSERT INTO inbox_jobs (user_id, input_type, files_json, created_at, updated_at) VALUES (1, 'images', '{}', 'x', 'x')"
    good = ledger()
    async with env() as e:
        for content, word in (
            (b"", "没有柴米的账本"),
            (b"hello" * 1000, "不是柴米的备份"),
            (good[: len(good) // 2], "不是柴米的备份"),
            (packed(readme=b"hi"), "没有账本文件"),
            (packed(**{"jizhang.db": good})[:-200], "不是柴米的备份"),
            (ledger("DROP TABLE expenses"), "没有柴米的账本"),
            (ledger(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"), "更新的版本"),
            (ledger("UPDATE expenses SET amount_cents = -5"), "不是柴米的备份"),
            (ledger("UPDATE expenses SET amount_cents = 'abc'"), "不是柴米的备份"),
            (ledger("UPDATE expenses SET user_id = 99"), "不是柴米的备份"),
            (ledger("UPDATE expenses SET image_path = '../ai.json'"), "不是柴米的备份"),
            (ledger(job.format('[{"rel_path": "../../etc/passwd"}]')), "不是柴米的备份"),
        ):
            r = await upload(e, content, 400)
            assert word in r["error"], (word, r)
        assert not list(e.cfg.backup_dir.glob("*")), "不合格的不留痕迹"

        # 压缩包里的截图只放进截图目录；重新打包过、多套了一层文件夹的也认
        evil = {"data/uploads/../../../evil.jpg": b"x", "data/uploads/2026-01/..": b"x", "data/uploads/x.jpg": b"x"}
        await upload(e, packed(**{"data/jizhang.db": good, "data/uploads/2026-01/a.jpg": b"ok", **evil}))
        inside = [str(p.relative_to(e.cfg.backup_dir)) for p in e.cfg.backup_dir.rglob("*") if p.is_file()]
        assert sorted(inside)[-1] == "uploads/2026-01/a.jpg" and len(inside) == 2
        assert not list(Path(e.cfg.data_dir).parent.glob("evil*"))
        for name in ("..%2Fjizhang.db", "jizhang.db", "jizhang-20200101-000000.db"):
            for method, path in (("GET", f"/backups/{name}"), ("POST", f"/backups/{name}/restore")):
                r = await e.client.request(method, f"/api/v1{path}", headers=e.hdr)
                assert r.status_code in (404, 405), (method, path, r.status_code)


async def test_cancelled_upload_is_cleaned_up_and_not_an_error():
    async with env() as e:
        sent: list[Any] = []
        arriving = iter([{"type": "http.request", "body": b"x" * 100, "more_body": True}, {"type": "http.disconnect"}])

        async def receive() -> Any:
            return next(arriving)

        async def send(message: Any) -> None:
            sent.append(message)

        path = "/api/v1/backups/upload"
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in e.hdr.items()],
            "client": ("127.0.0.1", 1), "server": ("test", 80),
        }
        await e.app(scope, receive, send)  # 当成出错的话，这里会抛异常，日志里就是一长串
        assert sent and not list(e.cfg.backup_dir.glob("*"))


async def test_backup_from_an_old_version_still_works():
    async with env() as e:
        with tempfile.TemporaryDirectory() as tmp:
            _old_ledger(Path(tmp) / "jizhang.db")
            # 直接把运行中的 data 目录打包：最近的改动还在 -wal 里
            live = sqlite3.connect(Path(tmp) / "jizhang.db")
            live.execute("PRAGMA journal_mode = WAL")
            live.execute("UPDATE expenses SET amount_cents = 4321")
            live.commit()
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as z:
                for path in Path(tmp).glob("jizhang.db*"):
                    if not path.name.endswith("-shm"):
                        z.write(path, path.name)
            live.close()
        name = (await upload(e, out.getvalue()))["name"]
        await e.req("POST", f"/backups/{name}/restore", 200)
        assert await e.total() == 43.21


async def test_failed_restore_changes_nothing():
    async with env() as e:
        await e.manual(10, at(1, "10:00"))
        await e.req("POST", "/backups", 201)
        [name] = await files(e)
        await e.manual(20, at(0, "10:00"))
        with patch.object(backup.os, "replace", side_effect=OSError(28, "No space left on device")):
            r = await e.req("POST", f"/backups/{name}/restore")
            assert "error" in r and await e.total() == 30, "留不下恢复前的那份，就不恢复"
        with patch("app.restore.CREATE_TRIGGERS_SQL", ["SELECT no_such_function()"]):
            r = await e.client.post(f"/api/v1/backups/{name}/restore", headers=e.hdr)
            assert r.status_code == 500 and await e.total() == 30
        exp = await e.manual(1, at(0, "11:00"), note="触发器还在")
        assert "触发器还在" in (await e.req("GET", "/activity?all=1"))["items"][0]["title"] and exp


async def test_reminder_knows_when_a_copy_left_the_server():
    async with env() as e:
        assert (await e.req("GET", "/backups"))["copied_at"] == ""
        nas = bearer((await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"}))["key"])
        r = await e.client.get("/api/v1/admin/backup", headers=nas)
        assert 'filename="chaimi-20' in r.headers["content-disposition"], "定时取备份的命令靠它起带日期的文件名"
        by_key = (await e.req("GET", "/backups"))["copied_at"]
        with e.db.session() as c:
            c.execute("UPDATE access_keys SET last_used_at = '2020-01-01 00:00:00' WHERE scope = 'backup'")
        assert by_key and (await e.req("GET", "/backups"))["copied_at"] == "2020-01-01 00:00:00"
        await e.client.get("/api/v1/admin/backup", headers=e.hdr)
        assert (await e.req("GET", "/backups"))["copied_at"] > "2026"


# === 概览 ===


async def test_every_unfinished_job_is_listed():
    """积压再多也要全部列出来，概览里的数字和「重试」才不会漏。"""
    async with env() as e:
        statuses = ["failed"] * 30 + ["done"] * 30 + ["discarded"]
        with e.db.session() as c:
            c.executemany(
                "INSERT INTO inbox_jobs (user_id, input_type, status, created_at, updated_at) VALUES (1, 'text', ?, ?, ?)",
                [(s, at(0, "09:00"), at(0, "09:00")) for s in statuses],
            )
        listed = [j["status"] for j in (await e.req("GET", "/inbox/recent"))["jobs"]]
        assert listed == ["failed"] * 30 + ["discarded"] + ["done"] * 24, "没识别完的都在，其余只列最近的"


# === 操作记录 ===


async def test_history_can_be_filtered_and_expanded():
    async with env() as e:
        bob_id = (await names(e))["小波"]
        bob = await e.join(user_id=bob_id)
        mine = [(await e.manual(n, at(1, "10:00"), note=f"第{n}笔"))["id"] for n in range(1, 11)]
        changes = [{"id": i, "from_category_id": 2, "to_category_id": 1} for i in mine]
        await e.req("POST", "/categories/reclassify", 200, headers=bob, json={"apply": changes})
        await e.req("PATCH", f"/expenses/{mine[0]}", 200, headers=e.assistant, json={"note": "助理改的"})
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "李老师", "category_name": "孩子"})

        async def titles(query: str, headers: Any = None) -> list[str]:
            r = await e.req("GET", f"/activity?{query}", 200, headers=headers or e.hdr)
            return [i["title"] for i in r["items"]]

        assert await titles(f"by=user:{bob_id}&topic=expense") == ["批量调整了 10 笔的分类"]
        assert await titles("by=assistant") == ["修改 助理改的 ¥1.00"]
        assert await titles("topic=ledger") == ["记住「李老师」归到「孩子」", "批量调整了 10 笔的分类"]
        assert all("链接" in t or "设置" in t or "管理员" in t for t in await titles("topic=account"))
        assert await titles("topic=account", bob) == []

        big = next(i for i in (await e.req("GET", "/activity"))["items"] if i["title"].startswith("批量"))
        assert len(big["lines"]) == 6 and big["more_lines"] == 4
        full = (await e.req("GET", f"/activity/{big['id']}", 200, headers=bob))["item"]
        assert len(full["lines"]) == 10 and full["more_lines"] == 0
        secret = (await e.req("GET", "/activity?topic=account"))["items"][0]
        await e.req("GET", f"/activity/{secret['id']}", 404, headers=bob)
        await e.req("GET", "/activity/99999", 404)


async def test_flow_and_enriched_stats_reflect_ledger_state():
    async with env() as e:
        await e.manual(40, "2026-05-10 12:00:00", note="午饭")
        await e.manual(460, "2026-05-20 18:00:00", note="电费")
        await e.manual(100, "2026-04-10 12:00:00", note="上月吃喝")
        await e.images([bill("2026-05-20 18:05:00", 460, "南方电网")])  # 撞车挂起，不计入总额

        month = await e.req("GET", "/stats/monthly?month=2026-05")
        assert month["total_yuan"] == 500 and len(month["series"]) == 31
        assert month["structure"]["everyday_yuan"] == 40 and month["structure"]["major_yuan"] == 460
        assert month["by_category"][0]["diff_yuan"] == 400  # 500 - 100

        year = await e.req("GET", "/stats/monthly?month=2026")
        assert year["total_yuan"] == 600 and len(year["series"]) == 12
        assert [s["amount_yuan"] for s in year["series"][3:5]] == [100, 500]

        flow = await e.req("GET", "/flow")
        assert flow["ledger"]["active_count"] == 3 and flow["ledger"]["by_source"]["manual"]["count"] == 3
        assert flow["review"]["held_count"] == 1 and flow["inbox"]["jobs_done"] == 1


if __name__ == "__main__":
    run_tests(dict(globals()))
