"""
管理后台的回归测试：成员、AI 模型、备份与恢复、操作记录的筛选。
运行：.venv/bin/python tests/test_admin.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import patch

import httpx
from test_accounts import BOB, _old_ledger, bearer, names
from test_ai_setup import chat_reply, fake_provider
from test_business_rules import PASSWORD, at, bill, env, run_tests

from app import admin_prefs, admin_stats, ai, backup
from app.config import Settings
from app.db import CST, SCHEMA_VERSION, Database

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


async def test_backup_command_needs_no_network_port():
    """隔着 SSH 取备份：标准输出里只有压缩包；取坏了、没取成，退出码都不能是 0。"""
    root = Path(__file__).resolve().parent.parent

    def take(data_dir: Path, *more: str, out: Any = subprocess.PIPE) -> subprocess.CompletedProcess[bytes]:
        there = {**os.environ, "DATA_DIR": str(data_dir), "PYTHONDONTWRITEBYTECODE": "1"}
        command = [sys.executable, "-m", "app.manage", "backup", *more]
        return subprocess.run(command, cwd=root, env=there, stdout=out, stderr=subprocess.PIPE)

    async with env() as e:
        await e.req("POST", "/expenses", 201, json=COFFEE)
        image = os.urandom(300_000)
        (e.cfg.uploads_dir / "2026-12").mkdir(parents=True)
        (e.cfg.uploads_dir / "2026-12" / "a.jpg").write_bytes(image)
        assert (await e.req("GET", "/backups"))["copied_at"] == ""

        got = await asyncio.to_thread(take, e.cfg.data_dir)
        assert got.returncode == 0 and "打包完成" in got.stderr.decode()
        with zipfile.ZipFile(io.BytesIO(got.stdout)) as z, tempfile.TemporaryDirectory() as tmp:
            assert z.testzip() is None and z.read("uploads/2026-12/a.jpg") == image
            with sqlite3.connect(z.extract("jizhang.db", tmp)) as c:
                assert c.execute("SELECT amount_cents FROM expenses").fetchall() == [(900,)]
        assert (await e.req("GET", "/backups"))["copied_at"], "后台要知道备份已经存到别处，不再提醒"

        got = await asyncio.to_thread(take, e.cfg.data_dir, "--db-only")
        assert got.returncode == 0 and zipfile.ZipFile(io.BytesIO(got.stdout)).namelist() == ["jizhang.db"]
        assert (await asyncio.to_thread(take, e.cfg.data_dir, "--images")).returncode == 2

        # 对方中途断开
        reader, writer = os.pipe()
        os.close(reader)
        got = await asyncio.to_thread(take, e.cfg.data_dir, out=writer)
        os.close(writer)
        assert got.returncode == 1 and "不完整" in got.stderr.decode() and "Traceback" not in got.stderr.decode()

        nowhere = e.cfg.data_dir / "nowhere"
        got = await asyncio.to_thread(take, nowhere)
        assert got.returncode == 1 and got.stdout == b"" and not (nowhere / "jizhang.db").exists(), "没有账本就说没有，不能建个空的交差"


async def test_bills_and_screenshots_are_never_kept_by_a_cdn():
    """Cloudflare 默认按扩展名缓存图片，不标 private 的话，别人不登录也能打开看过的截图。"""
    async with env() as e:
        e.cfg.uploads_dir.mkdir(parents=True, exist_ok=True)
        (e.cfg.uploads_dir / "a.jpg").write_bytes(b"\xff\xd8\xff")
        for path, status, who in (
            ("/uploads/a.jpg", 200, e.hdr), ("/uploads/none.jpg", 404, e.hdr), ("/uploads/a.jpg", 401, {}),
            ("/meta", 200, e.hdr), ("/export/csv", 200, e.hdr), ("/admin/backup", 200, e.hdr), ("/nothing", 404, {}),
        ):
            e.client.cookies.clear()
            r = await e.client.get(f"/api/v1{path}", headers=who)
            assert r.status_code == status, (path, r.status_code)
            assert "private" in r.headers["cache-control"], path
        for path in ("/", "/admin", "/app.js"):  # 网页文件不含账目，标 private 是免得 CDN 把“每次确认”改成缓存几小时
            assert (await e.client.get(path)).headers["cache-control"] == "private, no-cache", path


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
        await e.req("POST", "/expenses/batch", 200, headers=bob, json={"ids": mine, "category_id": 1})
        await e.req("PATCH", f"/expenses/{mine[0]}", 200, headers=e.assistant, json={"note": "助理改的"})
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "李老师", "category_name": "孩子"})

        async def titles(query: str, headers: Any = None) -> list[str]:
            r = await e.req("GET", f"/activity?{query}", 200, headers=headers or e.hdr)
            return [i["title"] for i in r["items"]]

        assert await titles(f"by=user:{bob_id}&topic=expense") == ["把 10 笔改到「孩子」"]
        assert await titles("by=assistant") == ["修改 助理改的 ¥1.00"]
        assert await titles("topic=ledger") == ["记住「李老师」归到「孩子」", "把 10 笔改到「孩子」"]
        assert all("链接" in t or "设置" in t or "管理员" in t for t in await titles("topic=account"))
        assert await titles("topic=account", bob) == []

        big = next(i for i in (await e.req("GET", "/activity"))["items"] if "10 笔" in i["title"])
        assert len(big["lines"]) == 6 and big["more_lines"] == 4
        full = (await e.req("GET", f"/activity/{big['id']}", 200, headers=bob))["item"]
        assert len(full["lines"]) == 10 and full["more_lines"] == 0
        secret = (await e.req("GET", "/activity?topic=account"))["items"][0]
        await e.req("GET", f"/activity/{secret['id']}", 404, headers=bob)
        await e.req("GET", "/activity/99999", 404)


@asynccontextmanager
async def today_is(day: str) -> AsyncIterator[None]:
    """后台统计以为今天是这一天，免得真过了年测试就不成立。"""
    with patch.object(admin_stats, "datetime", wraps=datetime) as fake:
        fake.now.return_value = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=CST)
        yield


async def test_admin_stats_matrix_and_structure():
    """后台跨月统计：分类×月份矩阵、热力异常高亮、固定/日常/大额三层切分，且不把启用前的空白月算进月均。"""
    async with env() as e, today_is("2026-12-27"):
        bob_id = (await names(e))["小波"]
        bob = await e.join(user_id=bob_id)

        # 连续 3 个月记账：日常吃喝平稳，孩子在最后一个月明显高于前两月触发热力高亮，另有一笔固定账单和大额家电
        await e.manual(200, "2026-10-12 12:00:00", category_name="日常吃喝", note="买菜")
        await e.manual(100, "2026-10-15 12:00:00", category_name="孩子", note="绘本")
        await e.manual(180, "2026-10-20 09:00:00", category_name="固定账单", note="电费")

        await e.manual(220, "2026-11-10 12:00:00", category_name="日常吃喝", note="水果")
        await e.manual(100, "2026-11-14 12:00:00", category_name="孩子", note="玩具")
        await e.req(
            "POST", "/expenses", 201, headers=bob,
            json={"amount_yuan": 1200, "occurred_at": "2026-11-18 15:00:00", "category_name": "居家百货", "note": "洗衣机"},
        )

        await e.manual(210, "2026-12-05 12:00:00", category_name="日常吃喝", note="超市")
        await e.manual(700, "2026-12-08 12:00:00", category_name="孩子", note="早教课")

        # 挂起待确认和已删除的不能混进统计
        with e.db.session() as c:
            c.execute(
                "INSERT INTO expenses (user_id, amount_cents, occurred_at, category_id, status, created_at, updated_at)"
                " VALUES (1, 99900, '2026-12-09 10:00:00', 1, 'pending_confirm', '2026-12-09 10:00:00', '2026-12-09 10:00:00')"
            )

        res = await e.req("GET", "/admin/stats?window=6m")
        assert len(res["months"]) == 6 and res["effective_months"] == 3, "10月才开始记账，月均按 3 个月算而非 6 个月"
        s = res["summary"]
        assert s["total_yuan"] == 2910.0 and s["total_count"] == 8
        assert s["monthly_avg_yuan"] == 970.0
        # 固定账单 180；非固定且 >=300 的大额：1200 + 700 = 1900；其余日常高频：200+100+220+100+210 = 830
        assert (s["fixed_total_yuan"], s["everyday_total_yuan"], s["major_total_yuan"]) == (180.0, 830.0, 1900.0)
        assert s["baseline_total_yuan"] == 1010.0

        kid = next(c for c in res["categories"] if c["category_name"] == "孩子")
        assert kid["total_yuan"] == 900.0 and kid["monthly_avg_yuan"] == 300.0
        dec_cell = next(m for m in kid["by_month"] if m["ym"] == "2026-12")
        assert dec_cell["amount_yuan"] == 700.0 and dec_cell["heat"] == 2, "700 >= 300*1.75 且超出 400 元，标深色热力"

        only_bob = await e.req("GET", f"/admin/stats?window=2026&user_id={bob_id}")
        assert len(only_bob["months"]) == 12 and only_bob["summary"]["total_yuan"] == 1200.0
        assert only_bob["effective_months"] == 2, "TA 11 月才开始记账，月均不能连 10 月也算进来"

        # 日期填到明年的一笔，不能把整张表推到明年去；只看明年时，按记了账的月份算平均
        await e.manual(50, "2027-08-01 12:00:00", note="预付的营地")
        shifted = await e.req("GET", "/admin/stats?window=6m")
        assert shifted["months"][-1]["ym"] == "2026-12" and shifted["summary"]["total_yuan"] == 2910.0
        assert (await e.req("GET", "/admin/stats?window=2027"))["summary"]["monthly_avg_yuan"] == 50

        # 导出的和页面上看的是同一批账
        async def exported(query: str) -> int:
            r = await e.client.get(f"/api/v1/export/csv?{query}", headers=e.hdr)
            assert r.status_code == 200, r.text
            return len(r.text.strip().splitlines()) - 1

        assert await exported("") == 9 and await exported("from=2026-07-01&to=2026-12-31") == 8
        assert await exported(f"from=2026-07-01&to=2026-12-31&user_id={bob_id}") == 1
        assert await exported("from=2026-12-05&to=2026-12-05") == 1, "起止两天都算在内"
        await e.req("GET", "/admin/stats?window=bad", 400)
        await e.req("GET", "/admin/stats?user_id=9999", 400)


def run_at(keeper: Any, text: str) -> bool:
    """到了这个时间，会不会自动备份。"""
    with patch.object(backup, "datetime", wraps=datetime) as fake:
        fake.now.return_value = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
        return keeper.run_if_due()


async def test_backup_schedule_and_snapshot_actions():
    """自动备份策略动态调整，单份历史快照下载与删除。"""
    async with env() as e:
        # 每 3 天 22:00 后运行，保留 14 天
        plan = {"enabled": True, "interval_days": 3, "hour": 22, "keep_days": 14}
        assert (await e.req("PUT", "/backups/schedule", 200, json=plan))["schedule"] == plan
        await e.req("PUT", "/backups/schedule", 400, json={**plan, "interval_days": 5})

        keeper = e.app.state.backups
        assert not run_at(keeper, "2026-06-01 21:50"), "没到 22:00 不触发"
        assert run_at(keeper, "2026-06-01 22:05"), "到了 22:00 触发首次自动备份"
        assert not run_at(keeper, "2026-06-02 22:30"), "间隔 3 天，第 2 天不触发"
        assert not run_at(keeper, "2026-06-03 23:00"), "第 3 天仍差 1 天"
        assert run_at(keeper, "2026-06-04 22:10"), "满 3 天再次触发"

        await e.req("PUT", "/backups/schedule", 200, json={"enabled": False})
        assert not run_at(keeper, "2026-06-10 23:00"), "关闭自动备份后不再定时触发"
        assert (await e.req("PUT", "/backups/schedule", 200, json={"keep_days": 14}))["schedule"] == {
            **plan, "enabled": False,
        }, "没提到的保持不变，不能顺带又打开"

        # 重启后策略仍然保留
        fresh = Settings(data_dir=e.cfg.data_dir)
        admin_prefs.load_saved(fresh)
        assert admin_prefs.describe(fresh)["backup"] == {**plan, "enabled": False}

        # 单份快照下载与删除。拿走一份旧的，不算把现在的账本存到了别处
        latest, older = [f["name"] for f in (await e.req("GET", "/backups"))["files"]]
        for name, counts in ((older, False), (latest, True)):
            dl = await e.client.get(f"/api/v1/backups/{name}/download", headers=e.hdr)
            assert dl.status_code == 200 and dl.content[:16] == b"SQLite format 3\x00"
            assert bool((await e.req("GET", "/backups"))["copied_at"]) == counts
        assert len((await e.req("DELETE", f"/backups/{latest}", 200))["files"]) == 1


async def test_backup_missed_overnight_is_made_up_the_next_morning():
    """设在深夜、到点时总是关着机的，第二天开机就要补上，不能永远等不到。"""
    async with env() as e:
        keeper, cfg = e.app.state.backups, e.cfg
        cfg.backup_hour = 22
        assert not run_at(keeper, "2026-06-02 08:00"), "刚装好，还没到过点，没有错过什么"
        with e.db.session() as c:
            c.execute("UPDATE users SET created_at = '2026-06-01 10:00:00'")
        assert run_at(keeper, "2026-06-02 08:00"), "昨晚 22 点关着机，今天早上补"
        assert not run_at(keeper, "2026-06-02 21:00"), "补过了，到今晚之前不再备份"
        assert run_at(keeper, "2026-06-03 07:30") and not run_at(keeper, "2026-06-03 12:00")

        cfg.backup_interval_days = 3
        assert not run_at(keeper, "2026-06-05 21:59"), "上次补的是 2 号那一次，下一次该是 5 号 22 点"
        assert run_at(keeper, "2026-06-05 22:00")


async def test_storage_cleanup_keeps_what_dedup_and_records_need():
    """清空回收站：看不到也恢复不了，但那几行还在，识别记录也还在；只删真正用不着的截图。"""
    async with env() as e:
        kept = await e.manual(60, at(1, "10:00"), note="保留的")
        trashed = await e.manual(45, at(1, "11:00"), note="删掉的")
        await e.req("DELETE", f"/expenses/{trashed['id']}", 200)

        uploads = e.cfg.uploads_dir / "2026-01"
        uploads.mkdir(parents=True)
        for name in ("orphan.jpg", "kept.jpg", "just-uploaded.jpg"):
            (uploads / name).write_bytes(b"0123456789")
            if name != "just-uploaded.jpg":
                os.utime(uploads / name, (1_700_000_000, 1_700_000_000))
        with e.db.session() as c:
            c.execute("UPDATE expenses SET image_path = '2026-01/kept.jpg' WHERE id = ?", (kept["id"],))
            # 并到别的账单上的，在回收站里也看得到，要一起清掉
            c.execute(
                "INSERT INTO expenses (user_id, amount_cents, occurred_at, category_id, status, duplicate_of_id, created_at, updated_at)"
                " VALUES (1, 6000, '2026-01-01 10:00:00', 2, 'deleted', ?, '2026-01-01 10:00:00', '2026-01-01 10:00:00')",
                (kept["id"],),
            )
            # 放弃的任务：一条什么都没认出来，一条已经扣过一笔退款
            for n in (1, 2):
                c.execute(
                    "INSERT INTO inbox_jobs (id, user_id, input_type, status, created_at, updated_at)"
                    " VALUES (?, 1, 'images', 'discarded', '2026-01-01 10:00:00', '2026-01-01 10:00:00')", (n,)
                )
            c.execute(
                "INSERT INTO inbox_rows (inbox_job_id, bill_key, item_json, outcome, created_at)"
                " VALUES (2, '1|2026-01-01|100|x', '{}', 'refund_matched', '2026-01-01 10:00:00')"
            )

        before = (await e.req("GET", "/backups"))["storage"]
        assert (before["trash_count"], before["discarded_jobs_count"], before["orphan_images_count"]) == (2, 1, 1)
        await e.req("POST", "/storage/cleanup", 400, json={"older_than_days": -1})
        month = await e.req("POST", "/storage/cleanup", 200, json={"older_than_days": 30})
        assert (month["purged_bills"], month["purged_jobs"], month["purged_images"]) == (1, 1, 1), "刚删的那笔先留着"
        assert month["freed_bytes"] == 10
        assert sorted(p.name for p in uploads.iterdir()) == ["just-uploaded.jpg", "kept.jpg"], "可能正在上传的不能删"

        rest = await e.req("POST", "/storage/cleanup", 200, json={"older_than_days": 0})
        assert rest["purged_bills"] == 1 and rest["backup"]["storage"]["trash_count"] == 0
        assert (await e.req("GET", "/expenses?status=deleted"))["total_count"] == 0
        assert (await e.req("GET", "/expenses?status=all"))["total_count"] == 1
        with e.db.session() as c:
            assert c.execute("SELECT COUNT(*) FROM expenses WHERE status = 'deleted'").fetchone()[0] == 2
            assert c.execute("SELECT id FROM inbox_jobs").fetchall()[0][0] == 2
        assert await e.total() == 60

        assert "清掉" in (await e.req("POST", f"/expenses/{trashed['id']}/restore", 409))["error"]
        deletion = next(i for i in (await e.req("GET", "/activity?topic=expense"))["items"] if "删掉的" in i["title"])
        assert not deletion["can_undo"], "恢复不了的就不要给按钮"
        assert "清掉" in (await e.req("POST", f"/activity/{deletion['id']}/undo", 409))["error"]
        assert await e.total() == 60


async def test_preferences_are_saved_one_section_at_a_time():
    """只改备份计划，不能把 .env 里的家人称呼也定死；文件写坏了一项，只丢那一项。"""
    async with env() as e:
        path = e.cfg.prefs_path
        await e.req("PUT", "/backups/schedule", 200, json={"hour": 5})
        assert set(json.loads(path.read_text(encoding="utf-8"))) == {"backup"}
        fresh = Settings(data_dir=e.cfg.data_dir, couple_aliases=["孩他爸"])
        admin_prefs.load_saved(fresh)
        assert fresh.couple_aliases == ["孩他爸"] and fresh.backup_hour == 5

        with patch.object(admin_prefs.os, "replace", side_effect=OSError(28, "No space left on device")):
            await e.req("PUT", "/preferences", 500, json={"major_expense_yuan": 800})
        assert (await e.req("GET", "/preferences"))["rules"]["major_expense_yuan"] == 300, "没存下来的不能先生效"
        for bad in ({"major_expense_yuan": "很多"}, {"major_expense_yuan": 300.5}, {"review_expire_hours": 5}):
            await e.req("PUT", "/preferences", 400, json=bad)

        path.write_text(json.dumps({
            "backup": {"hour": 99, "keep_days": 90},
            "rules": {"couple_aliases": ["微信支付"], "large_transfer_yuan": 500},
        }), encoding="utf-8")
        fresh = Settings(data_dir=e.cfg.data_dir)
        admin_prefs.load_saved(fresh)
        assert (fresh.backup_hour, fresh.backup_keep_days, fresh.large_transfer_yuan) == (3, 90, 500)
        path.write_text("不是 JSON", encoding="utf-8")
        admin_prefs.load_saved(Settings(data_dir=e.cfg.data_dir))


async def test_rule_preferences_and_merchant_rule_editing():
    """动态调整个人转账核对线、大额支出分界线、公共互转称呼，以及原地编辑带金额条件的商户规则。"""
    async with env() as e:
        await e.manual(400, "2026-12-10 12:00:00", category_name="日常吃喝", note="山姆生鲜")
        # 默认大额线 300 元：400 元算大额
        s1 = await e.req("GET", "/stats/monthly?month=2026-12")
        assert s1["structure"]["major_threshold_yuan"] == 300 and s1["structure"]["major_yuan"] == 400

        # 调高大额分界线到 500 元：400 元立即变为日常开销
        prefs = await e.req(
            "PUT", "/preferences", 200,
            json={
                "large_transfer_yuan": 500,
                "major_expense_yuan": 500,
                "review_expire_hours": 48,
                "couple_aliases": ["孩他爸", "孩他妈"],
            },
        )
        assert prefs["rules"]["major_expense_yuan"] == 500 and prefs["rules"]["couple_aliases"] == ["孩他爸", "孩他妈"]
        s2 = await e.req("GET", "/stats/monthly?month=2026-12")
        assert s2["structure"]["major_threshold_yuan"] == 500 and s2["structure"]["everyday_yuan"] == 400
        a2 = await e.req("GET", "/admin/stats?window=6m")
        assert a2["summary"]["major_threshold_yuan"] == 500 and a2["summary"]["everyday_total_yuan"] == 400

        # 编辑商户记忆规则（含金额上限）
        cats = {c["name"]: c["id"] for c in (await e.req("GET", "/meta"))["categories"]}
        made = await e.req("POST", "/merchant-rules", 201, json={"pattern": "新天地物业", "category_id": cats["固定账单"]})
        await e.req(
            "PATCH", f"/merchant-rules/{made['id']}", 200,
            json={
                "pattern": "新天地物业",
                "category_id": cats["车与交通"],
                "default_note": "临时停车",
                "max_amount_yuan": 50,
            },
        )
        rules = (await e.req("GET", "/merchant-rules"))["rules"]
        edited = next(r for r in rules if r["id"] == made["id"])
        assert edited["category_name"] == "车与交通" and edited["max_amount_cents"] == 5000 and edited["default_note"] == "临时停车"

        # 新建和修改对金额条件的看法要一样：最低填 0 就是不限，最高填 0 没有意义
        for method, path, ok in (("POST", "/merchant-rules", 201), ("PATCH", f"/merchant-rules/{made['id']}", 200)):
            body = {"pattern": f"金额条件{method}", "category_id": cats["孩子"]}
            await e.req(method, path, 400, json={**body, "max_amount_yuan": 0})
            await e.req(method, path, 400, json={**body, "min_amount_yuan": 9, "max_amount_yuan": 8})
            await e.req(method, path, ok, json={**body, "min_amount_yuan": 0, "max_amount_yuan": ""})
            rule = next(r for r in (await e.req("GET", "/merchant-rules"))["rules"] if r["pattern"] == body["pattern"])
            assert (rule["min_amount_cents"], rule["max_amount_cents"]) == (None, None)


if __name__ == "__main__":
    run_tests(dict(globals()))
