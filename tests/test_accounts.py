"""
账号、权限、操作记录与备份的回归测试。
运行：.venv/bin/python tests/test_accounts.py
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from starlette.exceptions import HTTPException
from starlette.routing import Route
from test_business_rules import PASSWORD, at, bill, env, run_tests

from app import backup, manage
from app.auth import check_new_password, client_source, describe_device, hash_token
from app.backup import BackupError, BackupKeeper, open_database
from app.config import Settings
from app.db import CST, Database

BOB = "another-pass-9"  # Env.join() 设的密码
WEB = Path(__file__).resolve().parent.parent / "web"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def names(e: Any) -> dict[str, int]:
    return {u["name"]: u["id"] for u in (await e.req("GET", "/meta"))["users"]}


# === 首次设置与登录 ===


async def test_first_setup_needs_the_code_and_happens_only_once():
    async with env() as e:
        assert await e.req("GET", "/auth/status", 200, headers={}) == {"needs_setup": False}
        with e.db.session() as c:
            c.execute("UPDATE users SET password_hash = '', role = 'member'")
        assert (await e.req("GET", "/auth/status", headers={}))["needs_setup"], "没有能登录的管理员时才开放"
        await e.sign_in("setup", 403, code="WRONG", name="Alice", password=PASSWORD)
        r = await e.client.post("/api/v1/auth/setup", json={"code": "SETUP246", "name": "爱丽丝", "password": PASSWORD})
        assert r.status_code == 400 and "Alice、小波" in r.json()["error"], "名字打错时不能多出一个人"
        me = await e.sign_in("setup", code="setup246", name="小波", password=BOB)
        assert (await e.req("GET", "/meta", headers=me))["actor"]["role"] == "admin"
        await e.sign_in("setup", 409, code="SETUP246", name="Alice", password=PASSWORD)


async def test_empty_ledger_creates_its_first_member():
    with tempfile.TemporaryDirectory() as tmp:
        from app.main import create_app

        cfg = Settings(data_dir=Path(tmp), setup_code="SETUP246", family_members=[], assistant_api_token="", ai_models=[])
        cfg.ensure_dirs()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cfg)), base_url="http://t") as client:
            r = await client.post("/api/v1/auth/setup", json={"code": "SETUP246", "name": " 小  明 ", "password": PASSWORD})
            assert r.json()["user"] == {"id": 1, "name": "小 明", "role": "admin"}
            assert (await client.get("/api/v1/meta")).status_code == 200, "登录后浏览器靠 Cookie 就能用"


async def test_login_is_forgiving_about_names_but_never_reveals_them():
    async with env() as e:
        for name, password in (("alice", PASSWORD), (" ＡＬＩＣＥ ", PASSWORD), ("Alice", "ｃorrect-horse-1")):
            await e.sign_in("login", name=name, password=password)
        errors = set()
        for name in ("Alice", "小波", "没有这个人"):  # 密码错、没设过密码、不存在：对外看起来都一样
            r = await e.client.post("/api/v1/auth/login", json={"name": name, "password": "wrong-password"})
            errors.add((r.status_code, r.json()["error"]))
        assert len(errors) == 1 and errors.pop()[0] == 403
        await e.sign_in("login", 403, name="小波", password="")
        for path in ("/auth/members", "/auth/pair"):
            assert (await e.client.post(f"/api/v1{path}", json={"pair_code": "8888"})).status_code in (404, 405)


async def test_guessing_locks_only_the_guesser():
    async with env() as e:
        async def attempt(ip: str, password: str = "wrong-password") -> int:
            r = await e.client.post(
                "/api/v1/auth/login", json={"name": "Alice", "password": password}, headers={"X-Forwarded-For": ip}
            )
            e.client.cookies.clear()
            return r.status_code

        # 同时发很多个也只能试 5 次
        codes = await asyncio.gather(*(attempt("203.0.113.7") for _ in range(12)))
        assert sorted(codes) == [403] * 5 + [429] * 7
        assert await attempt("203.0.113.7", PASSWORD) == 429, "锁定期间猜对了也不放行"
        assert await attempt("198.51.100.1", PASSWORD) == 200, "别处的家人照常登录"
        await e.req("GET", "/meta", 200, headers={**e.hdr, "X-Forwarded-For": "203.0.113.7"})
        # 自己填的 X-Forwarded-For 只有最右边由代理追加的那段可信
        assert await attempt("1.2.3.4, 203.0.113.7", PASSWORD) == 429


async def test_credentials_in_the_url_do_not_work():
    """网址会留在浏览器历史和服务器日志里，所以凭证只认 Cookie 和请求头。"""
    async with env() as e:
        session = e.hdr["Authorization"].removeprefix("Bearer ")
        for path in ("/meta", "/export/csv", "/admin/backup"):
            for name in ("token", "access_token", "jz_token"):
                await e.req("GET", f"{path}?{name}={session}", 401, headers={})


def test_request_source():
    def source(peer: str, forwarded: str = "") -> str:
        class Fake:
            client = type("C", (), {"host": peer})
            headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        return client_source(Fake())  # type: ignore[arg-type]

    assert source("8.8.8.8", "1.1.1.1") == "8.8.8.8", "公网直连时对方填什么都不信"
    assert source("172.17.0.1", "1.1.1.1, 9.9.9.9") == "9.9.9.9"
    assert source("192.168.1.5") == "192.168.1.5"
    assert source("127.0.0.1", "2001:4860:1:2:aaaa::1") == source("127.0.0.1", "2001:4860:1:2:bbbb::2")


def test_weak_passwords_are_rejected():
    for weak in ("1234567", "12345678", "87654321", "88888888", "password", "alice1234", "AliceAlice", "", None, 12345678):
        try:
            check_new_password(weak, "Alice")
        except HTTPException:
            continue
        raise AssertionError(f"应当拒绝 {weak!r}")
    for fine in ("correct-horse-1", "今天天气真不错呀", "alice-rides-a-bike"):
        assert check_new_password(fine, "Alice") == fine


# === 密码、链接、设备 ===


async def test_changing_password_signs_out_other_devices():
    async with env() as e:
        phone = await e.sign_in("login", name="Alice", password=PASSWORD, home_screen=True)
        await e.req("POST", "/auth/password", 403, json={"current_password": "nope", "new_password": "brand-new-pass"})
        r = await e.req("POST", "/auth/password", 200, json={"current_password": PASSWORD, "new_password": "brand-new-pass"})
        assert r["signed_out_devices"] == 1
        await e.req("GET", "/meta", 200)
        await e.req("GET", "/meta", 401, headers=phone)
        await e.sign_in("login", 403, name="Alice", password=PASSWORD)


async def test_invite_link_works_once_and_only_the_latest():
    async with env() as e:
        old = await e.req("POST", "/members/invites", 201, json={"name": "奶奶"})
        new = await e.req("POST", "/members/invites", 201, json={"name": "奶奶"})
        assert "奶奶" not in await names(e), "对方设好密码之前不算成员"
        info = {"json": {"token": new["token"]}, "headers": {}}
        await e.req("POST", "/auth/invite", 410, json={"token": old["token"]}, headers={})
        assert (await e.req("POST", "/auth/invite", 200, **info))["name"] == "奶奶", "只是打开看看不会用掉"
        await e.sign_in("invite/accept", 400, token=new["token"], password="12345678")
        granny = await e.sign_in("invite/accept", token=new["token"], password=BOB)
        assert (await e.req("GET", "/meta", headers=granny))["actor"]["role"] == "member"
        await e.sign_in("invite/accept", 410, token=new["token"], password=BOB)
        await e.req("POST", "/members/invites", 409, json={"name": "奶奶"})

        gone = await e.req("POST", "/members/invites", 201, json={"name": "爷爷"})
        pending = (await e.req("GET", "/members"))["invites"]
        assert [i["name"] for i in pending] == ["爷爷"]
        await e.req("DELETE", f"/members/invites/{pending[0]['id']}", 200)
        await e.sign_in("invite/accept", 410, token=gone["token"], password=BOB)
        late = await e.req("POST", "/members/invites", 201, json={"name": "爷爷"})
        with e.db.session() as c:
            c.execute("UPDATE invites SET expires_at = '2020-01-01 00:00:00'")
        await e.sign_in("invite/accept", 410, token=late["token"], password=BOB)


async def test_reset_link_takes_effect_only_when_used():
    async with env() as e:
        bob_id = (await names(e))["小波"]
        bob = await e.join(user_id=bob_id)
        link = await e.req("POST", "/members/invites", 201, json={"user_id": bob_id})
        await e.sign_in("login", name="小波", password=BOB)
        await e.req("GET", "/meta", 200, headers=bob)
        await e.sign_in("invite/accept", token=link["token"], password="yet-another-pass")
        await e.req("GET", "/meta", 401, headers=bob)
        await e.sign_in("login", 403, name="小波", password=BOB)


async def test_devices_can_be_signed_out_one_by_one():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        phone = await e.sign_in("login", name="小波", password=BOB, home_screen=True)
        mine = (await e.req("GET", "/devices", headers=bob))["devices"]
        assert len(mine) == 2 and sum(d["current"] for d in mine) == 1
        await e.req("GET", "/devices?all=1", 403, headers=bob)
        everyone = (await e.req("GET", "/devices?all=1"))["devices"]
        alices = next(d for d in everyone if d["user_name"] == "Alice")
        await e.req("DELETE", f"/devices/{alices['id']}", 404, headers=bob)
        other = next(d for d in mine if not d["current"])
        await e.req("DELETE", f"/devices/{other['id']}", 200, headers=bob)
        await e.req("GET", "/meta", 401, headers=phone)
        await e.req("DELETE", f"/devices/{next(d for d in mine if d['current'])['id']}", 200)
        await e.req("GET", "/meta", 401, headers=bob)
        await e.req("POST", "/auth/logout", 200)
        await e.req("GET", "/meta", 401)


def test_device_names():
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)"
    assert describe_device(f"{iphone} Version/18.0 Mobile/15E148 Safari/604.1") == "iPhone · Safari"
    assert describe_device(f"{iphone} Mobile/15E148", home_screen=True) == "iPhone · 主屏幕"
    assert describe_device(f"{iphone} Mobile/15E148 MicroMessenger/8.0") == "iPhone · 微信"
    assert describe_device("") == "未知设备"


# === 谁能做什么 ===

ASSISTANT_MAY = {
    "GET /meta", "POST /inbox", "GET /inbox", "GET /inbox/1", "GET /inbox/recent", "GET /inbox/pending",
    "POST /inbox/1/complete", "GET /hints", "POST /hints/days", "POST /hints/bills",
    "GET /expenses", "POST /expenses", "PATCH /expenses/1", "DELETE /expenses/1",
    "POST /expenses/1/restore", "POST /expenses/1/resolve", "GET /review-queue", "GET /stats/monthly", "GET /uploads/1",
    "GET /assistant-skill",
}
PUBLIC = {
    "GET /health", "GET /auth/status", "POST /auth/setup", "POST /auth/login", "POST /auth/logout",
    "POST /auth/invite", "POST /auth/invite/accept",
}
ADMIN_ONLY = {
    "GET /admin/stats",
    "GET /preferences", "PUT /preferences",
    "POST /storage/cleanup",
    "GET /flow", "GET /flow/news",
    "GET /members", "POST /members/invites", "DELETE /members/invites/1", "PATCH /members/1",
    "GET /keys", "POST /keys", "PATCH /keys/1", "DELETE /keys/1",
    "GET /ai", "DELETE /ai", "PUT /ai/1", "DELETE /ai/1", "POST /ai/1/test",
    "GET /backups", "POST /backups", "PUT /backups/schedule", "POST /backups/upload",
    "GET /backups/1/download", "GET /backups/1", "DELETE /backups/1", "POST /backups/1/restore",
    "GET /admin/backup", "POST /import/preview", "POST /import",
    "POST /categories", "PATCH /categories/1", "POST /categories/1/merge", "POST /categories/reclassify",
    "GET /merchant-rules", "POST /merchant-rules", "PATCH /merchant-rules/1", "DELETE /merchant-rules/1",
    "GET /export/csv",
}


async def test_every_endpoint_has_the_intended_audience():
    """遍历全部接口：以后新加的接口如果忘了限制权限，这里会失败。"""
    async with env() as e:
        backup_key = bearer((await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"}))["key"])
        bob = await e.join(user_id=(await names(e))["小波"])
        endpoints = {
            f"{method} {re.sub(r'{[^}]+}', '1', r.path).removeprefix('/api/v1')}"
            for r in e.app.routes if isinstance(r, Route) and r.path.startswith("/api/") for method in r.methods - {"HEAD"}
        }
        assert ASSISTANT_MAY | PUBLIC | ADMIN_ONLY <= endpoints
        for endpoint in sorted(endpoints - PUBLIC):
            method, path = endpoint.split()

            async def status(headers: dict[str, str]) -> int:
                return (await e.client.request(method, f"/api/v1{path}", headers=headers, json={})).status_code

            assert await status({}) == 401, endpoint
            assert (await status(e.assistant) != 403) == (endpoint in ASSISTANT_MAY), f"助理 {endpoint}"
            assert (await status(backup_key) != 403) == (endpoint == "GET /admin/backup"), f"备份密钥 {endpoint}"
            if endpoint in ADMIN_ONLY or endpoint == "GET /assistant-skill":
                assert await status(bob) == 403, f"普通成员 {endpoint}"


async def test_there_is_always_an_admin_who_can_sign_in():
    async with env() as e:
        ids = await names(e)
        await e.req("PATCH", f"/members/{ids['Alice']}", 409, json={"role": "member"})
        await e.req("PATCH", f"/members/{ids['小波']}", 200, json={"role": "admin"})
        await e.req("PATCH", f"/members/{ids['Alice']}", 409, json={"role": "member"})  # 小波还没设密码
        bob = await e.join(user_id=ids["小波"])
        await e.req("PATCH", f"/members/{ids['Alice']}", 200, json={"role": "member"}, headers=bob)
        await e.req("GET", "/members", 403)


async def test_assistant_keys_record_for_the_chosen_member():
    async with env() as e:
        ids, coffee = await names(e), {"amount_yuan": 9, "category_name": "日常吃喝"}

        async def recorded_for(headers: dict[str, str], **extra: Any) -> str:
            return (await e.req("POST", "/expenses", 201, headers=headers, json={**coffee, **extra}))["expense"]["user_name"]

        made = await e.req("POST", "/keys", 201, json={"name": "小管家", "user_id": ids["小波"]})
        assert await recorded_for(bearer(made["key"])) == "小波"
        assert await recorded_for(bearer(made["key"]), user_name="Alice") == "Alice"
        # .env 里的旧密钥继续能用，也能在设置里指定成员；换了密钥这个设置还在
        assert await recorded_for(e.assistant) == "Alice"
        old = next(k for k in (await e.req("GET", "/keys"))["keys"] if k["origin"] == "env")
        await e.req("PATCH", f"/keys/{old['id']}", 200, json={"user_id": ids["小波"]})
        e.cfg.assistant_api_token = "replaced-token"
        e.restart()
        await e.req("GET", "/meta", 401, headers=e.assistant)
        assert await recorded_for(bearer("replaced-token")) == "小波"
        # 在设置里停用过的，重启不会又活过来
        await e.req("DELETE", f"/keys/{old['id']}", 200)
        e.restart()
        await e.req("GET", "/meta", 401, headers=bearer("replaced-token"))
        with e.db.session() as c:
            stored = "".join(str(tuple(r)) for t in ("access_keys", "auth_tokens", "users") for r in c.execute(f"SELECT * FROM {t}"))
        assert made["key"] not in stored and PASSWORD not in stored, "库里不能出现任何凭证原文"


# === 操作记录与恢复 ===


async def test_changes_are_recorded_and_can_be_restored():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        exp = await e.manual(35, at(0, "12:00"), note="午饭")
        await e.req("PATCH", f"/expenses/{exp['id']}", 200, headers=bob, json={"amount_yuan": 3.5, "category_name": "孩子"})
        await e.req("DELETE", f"/expenses/{exp['id']}", 200, headers=bob)
        deleted, edited = (await e.req("GET", "/activity", 200))["items"][:2]
        assert deleted["title"] == "删除 午饭 ¥3.50" and deleted["actor_name"] == "小波"
        assert edited["lines"] == ["金额 ¥35.00 → ¥3.50", "分类 日常吃喝 → 孩子"]
        everything = (await e.req("GET", "/activity?all=1"))["items"]
        assert "记了 午饭 ¥35.00" in [i["title"] for i in everything]

        r = await e.req("POST", f"/activity/{edited['id']}/undo", 409)
        assert "午饭" in r["error"] and await e.total() == 0, "之后又被改过就不能直接盖掉"
        await e.req("POST", f"/activity/{deleted['id']}/undo", 200)
        await e.req("POST", f"/activity/{edited['id']}/undo", 200)
        assert await e.total() == 35
        await e.req("POST", f"/activity/{edited['id']}/undo", 409)
        latest = (await e.req("GET", "/changes"))["items"][0]
        assert latest["title"].startswith("恢复了 小波") and latest["can_undo"]
        await e.req("POST", f"/changes/{latest['id']}/undo", 200)
        assert await e.total() == 3.5, "恢复本身也能再撤回"


async def test_restoring_covers_side_effects():
    async with env() as e:
        orig = await e.manual(88, at(1, "10:00"), note="童鞋")
        await e.images([bill(at(1, "10:20"), 88, "童装店"), bill(at(1, "11:00"), 12, "早餐铺")])
        assert await e.total() == 100
        # 删掉手记那笔会顺带放行疑似重复的截图；恢复时两笔都要回到原样
        await e.req("DELETE", f"/expenses/{orig['id']}", 200)
        top = (await e.req("GET", "/activity"))["items"][0]
        assert top["title"] == "改动了 2 笔" and await e.total() == 100
        await e.req("POST", f"/activity/{top['id']}/undo", 200)
        held = (await e.queue())[0]
        assert await e.total() == 100 and held["review_kind"] == "duplicate" and held["status"] == "pending_confirm"
        # 整批撤掉一次识别
        batch = next(i for i in (await e.req("GET", "/activity?all=1"))["items"] if i["actor_name"] == "自动识别")
        assert batch["title"] == "记了 2 笔，共 ¥100.00"
        await e.req("POST", f"/activity/{batch['id']}/undo", 200)
        assert await e.total() == 88 and not await e.queue()
        # 撤掉手记的同时放行它的重复项，不能两头落空
        await e.images([bill(at(1, "10:25"), 88, "另一家童装店")])
        mine = next(i for i in (await e.req("GET", "/activity?all=1"))["items"] if i["title"].startswith("记了 童鞋"))
        await e.req("POST", f"/activity/{mine['id']}/undo", 200)
        assert await e.total() == 88


async def test_history_is_complete_paged_and_private():
    async with env() as e:
        bob = await e.join(user_id=(await names(e))["小波"])
        exp = await e.manual(10, at(0, "10:00"))
        for n in range(35):
            await e.req("PATCH", f"/expenses/{exp['id']}", 200, json={"note": f"第{n}次"})
        await e.req("POST", "/merchant-rules", 201, json={"pattern": "李老师", "category_name": "孩子"})
        await e.req("PATCH", "/categories/2", 200, json={"is_active": False})
        first = await e.req("GET", "/activity")
        second = await e.req("GET", f"/activity?before={first['items'][-1]['id']}")
        titles = [i["title"] for i in first["items"] + second["items"]]
        assert first["has_more"] and titles[:2] == ["停用分类「日常吃喝」", "记住「李老师」归到「孩子」"]
        assert sum(t.startswith("修改 第") for t in titles) == 35 and any("发了设密码链接" in t for t in titles)
        bobs = await e.req("GET", "/activity", headers=bob)
        bobs_more = await e.req("GET", f"/activity?before={bobs['items'][-1]['id']}", headers=bob)
        assert not any("链接" in i["title"] or "加入" in i["title"] for i in bobs["items"] + bobs_more["items"])
        with e.db.session() as c:
            assert not c.execute("SELECT 1 FROM activity WHERE batch IS NULL OR actor_name = ''").fetchone(), "每条都要知道是谁"


# === 备份 ===


def _keeper(tmp: str) -> BackupKeeper:
    cfg = Settings(data_dir=Path(tmp), family_members=["Alice"])
    cfg.ensure_dirs()
    return BackupKeeper(open_database(cfg), cfg)


def test_daily_backup_runs_once_a_day_and_copies_new_images():
    with tempfile.TemporaryDirectory() as tmp:
        keeper = _keeper(tmp)
        photo = keeper.settings.uploads_dir / "2026-01" / "a.jpg"
        photo.parent.mkdir()
        photo.write_bytes(b"photo")

        def at_clock(text: str) -> bool:
            now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
            with patch.object(backup, "datetime", wraps=datetime) as fake:
                fake.now.return_value = now
                return keeper.run_if_due()

        runs = [at_clock(t) for t in ("2026-01-05 02:59", "2026-01-05 03:01", "2026-01-05 23:00", "2026-01-06 02:00", "2026-01-06 15:00")]
        assert runs == [False, True, False, False, True], "凌晨 3 点后一次；那会儿关机了，开机后补上"
        status = keeper.status()
        assert (status["last_at"], status["count"], status["error"]) == ("2026-01-06 15:00:00", 2, "")
        copy = keeper.settings.backup_dir / "uploads" / "2026-01" / "a.jpg"
        assert copy.read_bytes() == b"photo"
        stamp = copy.stat().st_ino
        keeper.run()
        assert copy.stat().st_ino == stamp, "备份过的截图不重复复制"


def test_old_backups_thin_out_to_one_per_month():
    now = datetime(2026, 12, 26, 3, 0, tzinfo=CST)
    taken = [now - timedelta(days=d) for d in range(400)]
    kept = sorted(set(taken) - set(backup._expired(taken, now)))
    assert [t for t in kept if t >= now - timedelta(days=30)] == sorted(taken)[-31:]
    older = [t for t in kept if t < now - timedelta(days=30)]
    assert len({(t.year, t.month) for t in older}) == len(older) == 13


def test_failed_backup_is_reported_and_keeps_the_good_ones():
    with tempfile.TemporaryDirectory() as tmp:
        keeper = _keeper(tmp)
        keeper.run()
        good = keeper.status()
        with patch.object(backup.shutil, "copy2", side_effect=OSError("磁盘满了")):
            (keeper.settings.uploads_dir / "b.jpg").write_bytes(b"x")
            for _ in range(2):
                try:
                    keeper.run()
                    raise AssertionError("应当失败")
                except BackupError:
                    pass
        assert "磁盘满了" in keeper.status()["error"] and keeper.status()["count"] >= good["count"]
        assert not list(keeper.settings.backup_dir.glob("*.partial"))
        keeper.run()
        assert keeper.status()["error"] == ""


async def test_downloaded_backup_restores_into_a_working_ledger():
    from app.main import create_app

    async with env() as e:
        await e.images([bill(at(1, "10:00"), 66, "书店")])
        nas = bearer((await e.req("POST", "/keys", 201, json={"scope": "backup", "name": "NAS"}))["key"])
        full = (await e.client.get("/api/v1/admin/backup", headers=nas)).content
        slim = (await e.client.get("/api/v1/admin/backup?images=0", headers=nas)).content
        assert zipfile.ZipFile(io.BytesIO(slim)).namelist() == ["jizhang.db"]
        with tempfile.TemporaryDirectory() as other:
            zipfile.ZipFile(io.BytesIO(full)).extractall(other)
            app = create_app(Settings(data_dir=Path(other), family_members=[], assistant_api_token="", ai_models=[]))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                r = await client.post("/api/v1/auth/login", json={"name": "Alice", "password": PASSWORD})
                assert r.status_code == 200
                row = (await client.get("/api/v1/expenses")).json()["expenses"][0]
                assert row["amount_yuan"] == 66
                assert (await client.get(row["image_url"])).content.startswith(b"image-")
        assert (await e.req("POST", "/backups", 201))["count"] == 1


# === 从旧版升级 ===


def test_only_a_real_start_opens_the_ledger():
    """在放着真账本的文件夹里跑测试，不能把它打开、顺手升级掉。"""
    with tempfile.TemporaryDirectory() as tmp:
        def python(code: str) -> None:
            there = {**os.environ, "DATA_DIR": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent.parent, env=there, check=True)

        python("import app.main")
        assert os.listdir(tmp) == []
        python("import app.main as m; assert m.app is m.app")  # uvicorn app.main:app 就是这样取的
        assert (Path(tmp) / "jizhang.db").is_file()


def _old_ledger(path: Path) -> None:
    """旧版结构的账本：没有角色、密码、操作记录这些，只有配对得到的登录凭证。"""
    Database(path).init_and_seed(["小波", "Alice"], [])
    conn = sqlite3.connect(path)
    for sql in (
        "DROP TRIGGER trg_expense_created", "DROP TRIGGER trg_expense_changed",
        "DROP TABLE activity", "DROP TABLE invites", "DROP TABLE access_keys",
        "ALTER TABLE users DROP COLUMN role", "ALTER TABLE users DROP COLUMN password_hash",
        "ALTER TABLE users DROP COLUMN disabled_at",
        "ALTER TABLE auth_tokens DROP COLUMN last_seen_at", "PRAGMA user_version = 0",
    ):
        conn.execute(sql)
    soon = (datetime.now(CST) + timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S")
    for uid, token in ((1, "bobs-phone"), (1, "bobs-ipad"), (2, "alices-phone")):
        conn.execute(
            "INSERT INTO auth_tokens VALUES (?, ?, 'Mozilla/5.0 (iPhone; x) Safari/604.1', ?, '2026-01-01 00:00:00')",
            (hash_token(token), uid, soon),
        )
    conn.execute(
        "INSERT INTO expenses (user_id, amount_cents, occurred_at, category_id, created_at, updated_at)"
        " VALUES (1, 1234, '2026-01-01 08:00:00', 1, 'x', 'x')"
    )
    conn.commit()
    conn.close()


async def test_upgrade_keeps_everyone_signed_in_and_voids_the_pair_code():
    from app.main import create_app

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FAMILY_PAIR_CODE": "246810"}):
        _old_ledger(Path(tmp) / "jizhang.db")
        # 成员在 .env 里改过名：旧版会因此多出一个人
        cfg = Settings(
            data_dir=Path(tmp), family_members=["波波", "Alice"], assistant_api_token="old-assistant", ai_models=[]
        )
        assert cfg.setup_code != "246810" and "FAMILY_PAIR_CODE" in cfg.config_warnings()[0]
        app = create_app(cfg)
        copies = list(cfg.backup_dir.glob("jizhang-before-upgrade-*.db"))
        assert len(copies) == 1
        before = sqlite3.connect(copies[0])
        assert "role" not in [r[1] for r in before.execute("PRAGMA table_info(users)")], "留的是升级前的原样"
        assert before.execute("SELECT amount_cents FROM expenses").fetchall() == [(1234,)]
        before.close()
        create_app(cfg)
        assert len(list(cfg.backup_dir.glob("*.db"))) == 1, "升级过就不再重复备份"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
            async def call(method: str, path: str, token: str = "", **body: Any) -> Any:
                return await client.request(method, path, headers=bearer(token) if token else {}, json=body or None)

            me = (await call("GET", "/meta", "bobs-phone")).json()
            assert me["actor"] == {"kind": "user", "user_id": 1, "user_name": "小波", "role": "admin", "has_password": False}
            assert [u["name"] for u in me["users"]] == ["小波", "Alice"]
            assert (await call("GET", "/meta", "alices-phone")).json()["actor"]["role"] == "member"
            assert (await call("GET", "/meta", "old-assistant")).status_code == 200, "接好的助理不用重新配置"
            assert (await call("POST", "/auth/setup", code="246810", name="小波", password=PASSWORD)).status_code == 403
            # 第一次设密码不用填旧密码，也不会把自己的其他设备踢下线
            r = await call("POST", "/auth/password", "bobs-phone", new_password=PASSWORD)
            assert r.json()["signed_out_devices"] == 0
            assert (await call("GET", "/meta", "bobs-ipad")).status_code == 200
            assert not (await call("GET", "/auth/status")).json()["needs_setup"]
            devices = (await call("GET", "/devices", "bobs-phone")).json()["devices"]
            assert [d["device"] for d in devices] == ["iPhone · Safari"] * 2


def test_upgrade_is_refused_when_it_cannot_be_backed_up():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "jizhang.db"
        _old_ledger(path)
        cfg = Settings(data_dir=Path(tmp))
        with patch.object(backup.os, "replace", side_effect=OSError("磁盘满了")):
            try:
                open_database(cfg)
                raise AssertionError("应当拒绝升级")
            except RuntimeError as exc:
                assert "没有动你的账本" in str(exc)
        assert Database(path).needs_upgrade()
        for _ in range(5):  # 升级一直失败、容器反复重启时，备份不能把磁盘塞满
            with patch.object(Database, "init_and_seed", side_effect=RuntimeError("boom")):
                try:
                    open_database(cfg)
                except RuntimeError:
                    pass
        assert len(list(cfg.backup_dir.glob("jizhang-before-upgrade-*.db"))) == 3


async def test_password_can_be_reset_from_the_server():
    async with env() as e:
        answers = iter(["12345678", "from-the-server", "typo", "from-the-server", "from-the-server"])
        with patch.object(manage, "get_settings", return_value=e.cfg), patch("builtins.input", return_value="1"), patch.object(
            manage, "getpass", side_effect=lambda _p: next(answers)
        ), patch("builtins.print"):
            assert manage.reset_password() == 0
        await e.req("GET", "/meta", 401)
        await e.sign_in("login", name="Alice", password="from-the-server")


# === 网页 ===


async def test_phones_always_check_for_a_new_version_of_the_page():
    async with env() as e:
        assert (await e.client.get("/admin/")).content == (WEB / "admin.html").read_bytes(), "多打一个斜杠也能打开"
        pages = {p: (await e.client.get(p)).text for p in ("/", "/admin")}
        linked = {f for html in pages.values() for f in re.findall(r'(?:src|href)="(/[\w./-]+\.\w+)', html)}
        assert {"/app.js", "/admin.js", "/admin.css"} <= linked
        for path in (*pages, *linked, "/core.js", "/parts.js", "/account.js"):
            r = await e.client.get(path)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path
            again = await e.client.get(path, headers={"If-None-Match": r.headers["etag"]})
            assert again.status_code == 304 or path == "/admin", "没变就不重复下载"


IMPORT = re.compile(r'import \{([^}]+)\} from "\./([\w.-]+)"')


def page_sources(page: str) -> dict[str, str]:
    """一个页面和它用到的全部脚本：文件名 -> 内容。"""
    sources, todo = {}, [page]
    while todo:
        name = todo.pop()
        if name in sources:
            continue
        text = sources[name] = (WEB / name).read_text(encoding="utf-8")
        todo += re.findall(r'<script type="module" src="/([\w.-]+)', text) + [m for _, m in IMPORT.findall(text)]
    return sources


async def test_pages_only_run_our_own_scripts():
    """漏了转义，混进来的脚本也不能执行。代价是自己也不能把脚本写在标签上，写了不会跑。"""
    async with env() as e:
        for path in ("/", "/admin", "/app.js", "/api/v1/health", "/api/v1/expenses", "/没有这一页"):
            headers = (await e.client.get(path)).headers
            assert "default-src 'self'" in headers["content-security-policy"], path
            assert "script-src" not in headers["content-security-policy"] and headers["x-content-type-options"] == "nosniff"
    for name, text in {**page_sources("index.html"), **page_sources("admin.html")}.items():
        inline = re.findall(r"""<[a-z][^<>]*\son[a-z]+=["'][^<>]*|<script(?![^>]*\ssrc=)[^>]*>|javascript:""", text)
        assert not inline, f"{name}：{inline}"


def test_scripts_only_use_elements_and_imports_that_exist():
    """页面删了一个元素、脚本忘了改，整页就是白屏。前端没有编译步骤，只能在这里发现。"""
    pages = [page_sources("index.html"), page_sources("admin.html")]
    ids = [set(re.findall(r'\bid="([\w-]+)"', "".join(p.values()))) for p in pages]
    for sources, known in zip(pages, ids):
        for name, text in sources.items():
            shared = all(name in p for p in pages)  # 两个页面共用的脚本，元素在其中一个页面上有就行
            unknown = set(re.findall(r'\$\("([\w-]+)"\)', text)) - (ids[0] | ids[1] if shared else known)
            assert not unknown, f"{name} 用到了不存在的元素：{unknown}"
            for imported, module in IMPORT.findall(text):
                exported = set(re.findall(r"export (?:async )?(?:const|function|class) ([\w$]+)", sources[module]))
                missing = {n.strip() for n in imported.split(",") if n.strip()} - exported
                assert not missing, f"{name} 从 {module} 导入了不存在的：{missing}"
    assert "app.js" in pages[0] and "admin.js" in pages[1] and "app.js" not in pages[1]
    assert min(map(len, ids)) > 20, "确认上面真的检查到了东西"


def test_every_admin_button_does_something():
    """后台的按钮靠名字找到要做的事，名字写错了点下去没反应。"""
    sources = page_sources("admin.html")
    text = "".join(sources[n] for n in ("admin.html", "admin.js", "parts.js"))
    used = set(re.findall(r'data-(?:do|change)="([\w-]+)"', text))
    used |= set(re.findall(r'\bbutton\(.*?, "([a-z][a-z-]*)"', text)) | set(re.findall(r'\bselect\("[^"]+", "([\w-]+)"', text))
    actions = re.search(r"^const ACTIONS = \{\n(.*?)^\};", sources["admin.js"], re.S | re.M).group(1)
    defined = set(re.findall(r'^  (?:async )?"?([\w-]+)"?[(:]', actions, re.M))
    assert used == defined, f"没有对应的动作：{used - defined}；没有按钮会用到：{defined - used}"

    for mod_name, export_name in (("admin-stats.js", "STATS_ACTIONS"), ("admin-rules.js", "RULES_ACTIONS")):
        mod_src = sources[mod_name]
        mod_used = set(re.findall(r'data-(?:do|change|input)="([\w-]+)"', mod_src)) - {"close"}
        mod_block = re.search(rf"^export const {export_name} = \{{\n(.*?)^\}};", mod_src, re.S | re.M).group(1)
        mod_defined = set(re.findall(r'^  (?:async )?"?([\w-]+)"?[(:]', mod_block, re.M))
        assert mod_used == mod_defined, f"{mod_name} 没有对应的动作：{mod_used - mod_defined}；多余：{mod_defined - mod_used}"


if __name__ == "__main__":
    run_tests(dict(globals()))
