"""
账号、权限、操作记录与备份的回归测试。
运行：.venv/bin/python tests/test_accounts.py
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.exceptions import HTTPException
from starlette.routing import Route
from test_business_rules import PASSWORD, at, bill, env, run_tests

from app import admin_prefs, backup, manage, restore
from app.auth import check_new_password, client_source, describe_device, hash_token
from app.backup import BackupError, BackupKeeper, open_database
from app.config import Settings
from app.db import CST, Database
from app.web import WebFiles
from app.webauthn import b64u_decode, b64u_encode

BOB = "another-pass-9"  # Env.join() 设的密码
WEB = Path(__file__).resolve().parent.parent / "web"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def names(e: Any) -> dict[str, int]:
    return {u["name"]: u["id"] for u in (await e.req("GET", "/meta"))["users"]}


# === 首次设置与登录 ===


async def test_first_setup_needs_the_code_and_happens_only_once():
    async with env() as e:
        status = await e.req("GET", "/auth/status", 200, headers={})
        assert not status["needs_setup"] and status["password_login"] is True and status["has_passkeys"] is False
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
    "POST /auth/passkey/register/begin", "POST /auth/passkey/register/finish",
    "POST /auth/passkey/login/begin", "POST /auth/passkey/login/finish",
}
ADMIN_ONLY = {
    "GET /admin/stats",
    "GET /preferences", "PUT /preferences",
    "PUT /auth/policy",
    "POST /storage/cleanup",
    "GET /review", "PUT /review", "POST /review/run",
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
            assert me["actor"] == {
                "kind": "user", "user_id": 1, "user_name": "小波", "role": "admin", "has_password": False, "voice_mode": "direct",
            }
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
    """网页每次都确认有没有新版；脚本和样式的网址跟着内容变，存下来就不用再问。"""
    async with env() as e:
        pages = {p: await e.client.get(p) for p in ("/", "/admin", "/admin/")}
        assert pages["/admin/"].text == pages["/admin"].text, "多打一个斜杠也能打开"
        linked = set()
        for path, r in pages.items():
            assert r.status_code == 200 and r.headers["cache-control"] == "private, no-cache", path
            for etag in (r.headers["etag"], f"W/{r.headers['etag']}"):  # Cloudflare 压缩以后会加上 W/
                again = await e.client.get(path, headers={"If-None-Match": etag})
                assert again.status_code == 304 and again.headers["cache-control"] == "private, no-cache", "没变就不重复下载"
            linked |= set(re.findall(r'(?:src|href)="(/[\w./-]+\.\w+)', r.text))
        scripts = {f for f in linked if f.endswith((".js", ".css"))}
        version = pages["/"].headers["x-web-version"]
        assert {f"/s/{version}/{name}" for name in ("app.js", "core.js", "admin.js", "admin.css", "styles.css")} <= scripts
        for path in scripts:
            r = await e.client.get(path)
            assert r.status_code == 200 and "immutable" in r.headers["cache-control"] and "private" in r.headers["cache-control"], path
            assert r.content == (WEB / path.rsplit("/", 1)[1]).read_bytes() and r.headers["x-web-version"] == version, path
        for path in (*(linked - scripts), "/app.js", "/core.js", "/styles.css", "/sw.js"):  # 网址不会变的，每次都确认
            r = await e.client.get(path)
            assert r.status_code == 200 and r.headers["cache-control"] == "private, no-cache", path

        # 正好在更新的当口打开：拿着上一版的网址来，给现在的，但不许留下，否则以后一直是错的
        late = await e.client.get("/s/0123456789abcdef/app.js")
        assert late.status_code == 200 and late.headers["cache-control"] == "private, no-cache"
        assert late.headers["x-web-version"] == version
        for path in ("没有.js", "index.html", "icon-192.png", "..%2Fapp%2Fmain.py", "%2e%2e/app/main.py", "%2Fetc%2Fhosts"):
            assert (await e.client.get(f"/s/{version}/{path}")).status_code == 404, path


async def test_a_changed_file_is_a_new_version():
    """版本号不用手改：哪个文件动了都算新版，没动就不变。"""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "web"
        shutil.copytree(WEB, folder)
        site = WebFiles(folder)
        before = site.version()
        assert before == site.version() == WebFiles(folder).version()
        for name in ("core.js", "index.html", "styles.css", "sw.js"):
            with (folder / name).open("a") as f:
                f.write("\n")
            assert site.version() != before, name
            before = site.version()


async def test_the_page_kept_on_the_phone_is_complete():
    """存在手机上的那一份少了哪个文件，打开时就又要等网络；混进别的版本，就可能打不开。"""
    async with env() as e:
        r = await e.client.get("/sw.js")
        assert r.headers["content-type"].startswith("text/javascript")
        version = re.match(r'const VERSION = "(\w+)";\nconst FILES = (\[.*\]);\n', r.text)
        files = json.loads(version[2])
        for path in files:
            got = await e.client.get(path)
            assert got.status_code == 200 and got.headers["x-web-version"] == version[1], path
        used = page_sources("index.html")
        used.pop("index.html")
        assert sorted(files) == sorted(["/", *(f"/s/{version[1]}/{name}" for name in ("styles.css", *used))]), (
            "index.html 里的 modulepreload 要和实际用到的模块一致"
        )
        assert not any("import(" in text for text in used.values()), "用到时才下载的模块，换了新版以后会对不上"


def test_iphone_launch_images_fit_their_screens():
    """尺寸差一个像素，iPhone 就不用这张图，打开时还是白屏。"""
    media = re.compile(
        r'<link rel="apple-touch-startup-image" media="screen and \(device-width: (\d+)px\) and \(device-height: (\d+)px\) '
        r'and \(-webkit-device-pixel-ratio: (\d)\) and \(orientation: portrait\)" href="/([\w.-]+)" />'
    )
    html = (WEB / "index.html").read_text(encoding="utf-8")
    links = media.findall(html)
    assert len(links) == html.count("apple-touch-startup-image") == len({link[:3] for link in links}) > 10
    for w, h, scale, name in links:
        png = (WEB / name).read_bytes()
        assert struct.unpack("!II", png[16:24]) == (int(w) * int(scale), int(h) * int(scale)), name
    assert {link[3] for link in links} == {p.name for p in WEB.glob("launch-*.png")}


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


# === 通行密钥（Passkey）与关闭密码登录开关 ===


def _cbor_encode(val: Any) -> bytes:
    """测试软验证器用的最小 CBOR 编码器，严格生成 WebAuthn 规范的二进制结构。"""
    def head(major: int, n: int) -> bytes:
        tag = major << 5
        if n < 24:
            return bytes([tag | n])
        if n < 256:
            return bytes([tag | 24, n])
        if n < 65536:
            return bytes([tag | 25]) + n.to_bytes(2, "big")
        return bytes([tag | 26]) + n.to_bytes(4, "big")

    if isinstance(val, bool):
        return bytes([0xF5 if val else 0xF4])
    if isinstance(val, int):
        return head(0, val) if val >= 0 else head(1, -1 - val)
    if isinstance(val, bytes):
        return head(2, len(val)) + val
    if isinstance(val, str):
        raw = val.encode("utf-8")
        return head(3, len(raw)) + raw
    if isinstance(val, list):
        return head(4, len(val)) + b"".join(_cbor_encode(x) for x in val)
    if isinstance(val, dict):
        return head(5, len(val)) + b"".join(_cbor_encode(k) + _cbor_encode(v) for k, v in val.items())
    raise TypeError(f"unsupported cbor type: {type(val)}")


class SoftPasskey:
    """模拟一台手机或电脑里的硬件/钥匙串通行密钥（P-256 ECDSA）。"""

    def __init__(
        self,
        *,
        aaguid: str = "fbfc3007-154e-4ecc-8c0b-6e020557d7bd",  # iCloud 钥匙串
        synced: bool = True,
        with_extensions: bool = False,
    ) -> None:
        self.priv = ec.generate_private_key(ec.SECP256R1())
        nums = self.priv.public_key().public_numbers()
        self.x = nums.x.to_bytes(32, "big")
        self.y = nums.y.to_bytes(32, "big")
        self.cred_id = secrets.token_bytes(24)
        self.aaguid = uuid.UUID(aaguid).bytes
        self.synced = synced
        self.with_extensions = with_extensions
        self.sign_count = 0
        self.user_handle = b""

    def create(self, options: dict[str, Any], origin: str, *, rp_id: str | None = None, flags: int | None = None) -> dict[str, Any]:
        self.user_handle = b64u_decode(options["user"]["id"])
        rp = rp_id or options["rp"]["id"]
        if flags is None:
            # UP(0x01) | UV(0x04) | AT(0x40)，云同步时加 BE(0x08)|BS(0x10)，带扩展时加 ED(0x80)
            flags = 0x01 | 0x04 | 0x40 | (0x18 if self.synced else 0) | (0x80 if self.with_extensions else 0)
        cose_key = {1: 2, 3: -7, -1: 1, -2: self.x, -3: self.y}
        ext_bytes = _cbor_encode({"credProps": {"rk": True}}) if (flags & 0x80) else b""
        count = 0 if self.synced else 1
        self.sign_count = count
        auth_data = (
            hashlib.sha256(rp.encode("utf-8")).digest()
            + bytes([flags])
            + count.to_bytes(4, "big")
            + self.aaguid
            + len(self.cred_id).to_bytes(2, "big")
            + self.cred_id
            + _cbor_encode(cose_key)
            + ext_bytes
        )
        att_obj = _cbor_encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data = json.dumps(
            {"type": "webauthn.create", "challenge": options["challenge"], "origin": origin, "crossOrigin": False}
        ).encode("utf-8")
        cid = b64u_encode(self.cred_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64u_encode(client_data),
                "attestationObject": b64u_encode(att_obj),
                "transports": ["internal", "hybrid"] if self.synced else ["internal"],
            },
        }

    def assert_login(
        self,
        options: dict[str, Any],
        origin: str,
        *,
        rp_id: str | None = None,
        flags: int | None = None,
        sign_count: int | None = None,
    ) -> dict[str, Any]:
        rp = rp_id or options["rpId"]
        if flags is None:
            flags = 0x01 | 0x04 | (0x18 if self.synced else 0)
        if sign_count is None:
            if not self.synced:
                self.sign_count += 1
            count = self.sign_count
        else:
            count = sign_count
        auth_data = hashlib.sha256(rp.encode("utf-8")).digest() + bytes([flags]) + count.to_bytes(4, "big")
        client_data = json.dumps(
            {"type": "webauthn.get", "challenge": options["challenge"], "origin": origin, "crossOrigin": False}
        ).encode("utf-8")
        sig = self.priv.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        cid = b64u_encode(self.cred_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": b64u_encode(client_data),
                "authenticatorData": b64u_encode(auth_data),
                "signature": b64u_encode(sig),
                "userHandle": b64u_encode(self.user_handle) if self.user_handle else "",
            },
        }


def _https_headers(origin: str = "https://jz.example.com:8443", extra: dict[str, str] | None = None) -> dict[str, str]:
    """模拟反代在非 443 端口（如 :8443）上转发的请求，甚至 Nginx Host 漏掉端口号也能靠 Origin 正常校验。"""
    return {
        "Host": "jz.example.com",
        "X-Forwarded-Proto": "https",
        "Origin": origin,
        **(extra or {}),
    }


async def test_pure_passkey_lifecycle_on_custom_port():
    """从零开始不设一个密码：非 443 端口 HTTPS 首次设置、邀请家人、免用户名登录、给第二台电脑发链接加绑密钥。"""
    from app.main import create_app

    origin = "https://jz.example.com:8443"
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Settings(
            data_dir=Path(tmp),
            setup_code="SETUP246",
            family_members=[],
            assistant_api_token="",
            ai_models=[],
            password_login_enabled=False,
        )
        cfg.ensure_dirs()
        app = create_app(cfg)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
            hdrs = _https_headers(origin)
            st = (await client.get("/api/v1/auth/status", headers=hdrs)).json()
            assert st["needs_setup"] and not st["password_login"] and st["webauthn"]["available"]
            assert st["webauthn"]["rp_id"] == "jz.example.com"

            # 关闭密码登录时，所有密码接口一律拒绝
            assert (
                await client.post("/api/v1/auth/setup", headers=hdrs, json={"code": "SETUP246", "name": "Alice", "password": PASSWORD})
            ).status_code == 403
            assert (
                await client.post("/api/v1/auth/login", headers=hdrs, json={"name": "Alice", "password": PASSWORD})
            ).status_code == 403

            # 首次设置：口令错则 403，对了拿到 challenge，刷脸（带 Safari credProps 扩展）成为管理员
            assert (
                await client.post("/api/v1/auth/passkey/register/begin", headers=hdrs, json={"code": "WRONG", "name": "Alice"})
            ).status_code == 403
            alice_iphone = SoftPasskey(with_extensions=True)
            begin = await client.post("/api/v1/auth/passkey/register/begin", headers=hdrs, json={"code": "setup246", "name": "Alice"})
            assert begin.status_code == 200
            cred = alice_iphone.create(begin.json()["options"], origin)
            fin = await client.post("/api/v1/auth/passkey/register/finish", headers=hdrs, json={"mode": "setup", "credential": cred})
            assert fin.status_code == 200 and fin.json()["user"] == {"id": 1, "name": "Alice", "role": "admin"}
            alice_hdr = _https_headers(origin, bearer(fin.cookies["jz_token"]))
            client.cookies.clear()

            # 第一次注册后域名自动固化到 preferences.json，换别的域名访问会被拦下
            assert cfg.effective_rp_id == "jz.example.com"
            other_domain = _https_headers("https://other.example.com", {"Host": "other.example.com"})
            assert not (await client.get("/api/v1/auth/status", headers=other_domain)).json()["webauthn"]["available"]

            # 管理员邀请家人：打开链接预览不消耗，绑定通行密钥后入账本
            inv = (await client.post("/api/v1/members/invites", headers=alice_hdr, json={"name": "小波"})).json()
            assert (await client.post("/api/v1/auth/invite/accept", headers=hdrs, json={"token": inv["token"], "password": BOB})).status_code == 403
            preview = (await client.post("/api/v1/auth/invite", headers=hdrs, json={"token": inv["token"]})).json()
            assert preview["name"] == "小波" and not preview["password_login"]
            bob_phone = SoftPasskey()
            b_begin = (await client.post("/api/v1/auth/passkey/register/begin", headers=hdrs, json={"token": inv["token"]})).json()
            b_fin = await client.post(
                "/api/v1/auth/passkey/register/finish",
                headers=hdrs,
                json={"mode": "invite", "token": inv["token"], "credential": bob_phone.create(b_begin["options"], origin)},
            )
            assert b_fin.status_code == 200 and b_fin.json()["user"]["name"] == "小波"
            bob_hdr = _https_headers(origin, bearer(b_fin.cookies["jz_token"]))
            client.cookies.clear()
            # 一次性链接已核销，不能再用第二次
            assert (await client.post("/api/v1/auth/passkey/register/begin", headers=hdrs, json={"token": inv["token"]})).status_code == 410

            # 日常免用户名、免密码登录：后端按 credential_id 自动识别是谁
            for key, expected_name in ((alice_iphone, "Alice"), (bob_phone, "小波")):
                l_begin = (await client.post("/api/v1/auth/passkey/login/begin", headers=hdrs)).json()
                l_fin = await client.post(
                    "/api/v1/auth/passkey/login/finish",
                    headers=hdrs,
                    json={"credential": key.assert_login(l_begin["options"], origin)},
                )
                assert l_fin.status_code == 200 and l_fin.json()["user"]["name"] == expected_name
                client.cookies.clear()

            # 给自己的另一台电脑（如没蓝牙的 Windows 台式机）生成绑定链接加绑第 2 把密钥，原手机会话与原密钥都保留
            self_link = (await client.post("/api/v1/passkeys/link", headers=bob_hdr)).json()
            bob_pc = SoftPasskey(aaguid="08987058-cadc-4b81-b6e1-30de50dcbe96", synced=False)  # Windows Hello
            pc_begin = (await client.post("/api/v1/auth/passkey/register/begin", headers=hdrs, json={"token": self_link["token"]})).json()
            pc_fin = await client.post(
                "/api/v1/auth/passkey/register/finish",
                headers=hdrs,
                json={"mode": "invite", "credential": bob_pc.create(pc_begin["options"], origin)},
            )
            assert pc_fin.status_code == 200
            client.cookies.clear()
            assert (await client.get("/api/v1/meta", headers=bob_hdr)).status_code == 200, "加绑新电脑不会把原手机踢下线"
            pks = (await client.get("/api/v1/passkeys", headers=bob_hdr)).json()["passkeys"]
            assert {p["label"] for p in pks} == {"iCloud 钥匙串", "Windows Hello"}


async def test_switching_off_password_login_and_admin_lockout_guards():
    """后台动态开关密码登录：没绑密钥或裸 IP 下不准关；关闭后可清空旧密码，且禁止删掉管理员最后一把密钥。"""
    origin = "https://jz.example.com:8443"
    async with env() as e:
        admin_https = _https_headers(origin, e.hdr)

        # 1. 管理员还没绑通行密钥时，不能关闭密码登录
        r = await e.req("PUT", "/auth/policy", 409, headers=admin_https, json={"password_login_enabled": False})
        assert "绑定" in r["error"]

        # 2. 用局域网裸 IP 访问时，即使想绑密钥或关密码也会被友好拦下
        lan_hdr = {**e.hdr, "Host": "192.168.1.50:8000", "Origin": "http://192.168.1.50:8000"}
        assert (await e.req("POST", "/passkeys/register/begin", 400, headers=lan_hdr))["error"].startswith("当前通过 IP")

        # 3. 管理员绑好通行密钥，重复绑定同一把会被拒绝
        alice_pk = SoftPasskey()
        opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=admin_https))["options"]
        cred = alice_pk.create(opts, origin)
        added = await e.req("POST", "/passkeys/register/finish", 201, headers=admin_https, json={"credential": cred})
        pk_id = added["passkey"]["id"]

        opts2 = (await e.req("POST", "/passkeys/register/begin", 200, headers=admin_https))["options"]
        assert alice_pk.create(opts2, origin)["id"] in [x["id"] for x in opts2["excludeCredentials"]]
        await e.req("POST", "/passkeys/register/finish", 409, headers=admin_https, json={"credential": alice_pk.create(opts2, origin)})

        # 4. 关闭密码登录并清除旧密码
        res = await e.req(
            "PUT", "/auth/policy", 200, headers=admin_https,
            json={"password_login_enabled": False, "clear_passwords": True},
        )
        assert not res["password_login"] and res["cleared_passwords"] == 1
        meta = await e.req("GET", "/meta", 200, headers=admin_https)
        assert not meta["actor"]["has_password"] and not meta["auth"]["password_login"] and meta["auth"]["passkey_count"] == 1
        members = await e.req("GET", "/members", 200, headers=admin_https)
        assert not members["auth"]["password_login"] and all(not m["has_password"] for m in members["members"])

        # 密码登录与改密接口全部封死
        await e.req("POST", "/auth/login", 403, headers=_https_headers(origin), json={"name": "Alice", "password": PASSWORD})
        await e.req("POST", "/auth/password", 403, headers=admin_https, json={"new_password": "new-password-9"})

        # 5. 防锁死：唯一管理员不能删掉自己最后一把通行密钥，也不能把没绑通行密钥的成员立为唯一管理员
        await e.req("DELETE", f"/passkeys/{pk_id}", 409, headers=admin_https)
        bob_id = next(m["id"] for m in members["members"] if m["name"] == "小波")
        await e.req("PATCH", f"/members/{bob_id}", 200, headers=admin_https, json={"role": "admin"})
        await e.req("PATCH", f"/members/{meta['actor']['user_id']}", 409, headers=admin_https, json={"role": "member"})

        # 6. 恢复旧账本备份不会冲掉已绑定的通行密钥和登录开关
        await e.req("POST", "/backups", 201, headers=admin_https)
        snap = (await e.req("GET", "/backups", 200, headers=admin_https))["files"][0]["name"]
        await e.manual(25, at(0, "11:00"), note="备份后的午饭")
        restore.restore(e.db, e.cfg, snap, e.app.state.db and manage.Actor("user", "Alice", 1, 1, "Alice", "admin"))
        assert (await e.req("GET", "/passkeys", 200, headers=admin_https))["passkeys"][0]["id"] == pk_id
        assert not e.cfg.password_login_enabled


async def test_webauthn_security_checks_and_csrf_guard():
    """防重放、防错域名、防缺少面容/指纹验证标志、防硬件密钥克隆计数回退，以及拦截跨站 Cookie 写请求。"""
    origin = "https://jz.example.com"
    async with env() as e:
        admin_https = _https_headers(origin, e.hdr)
        hw_key = SoftPasskey(synced=False)
        opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=admin_https))["options"]

        # 缺 UV（未刷脸/按指纹，只有 UP=0x01）在注册时拒绝
        no_uv = hw_key.create(opts, origin, flags=0x01 | 0x40)
        await e.req("POST", "/passkeys/register/finish", 400, headers=admin_https, json={"credential": no_uv})

        # 挑战是一次性的，上面失败后同一个 challenge 重放必须失败
        await e.req("POST", "/passkeys/register/finish", 400, headers=admin_https, json={"credential": hw_key.create(opts, origin)})

        # 正常绑定硬件密钥（初始 sign_count = 1）
        opts2 = (await e.req("POST", "/passkeys/register/begin", 200, headers=admin_https))["options"]
        await e.req("POST", "/passkeys/register/finish", 201, headers=admin_https, json={"credential": hw_key.create(opts2, origin)})

        # 正常登录一次（sign_count 升到 2）
        pub_https = _https_headers(origin)
        l1 = (await e.req("POST", "/auth/passkey/login/begin", 200, headers=pub_https))["options"]
        good_assertion = hw_key.assert_login(l1, origin, sign_count=2)
        r = await e.client.post("/api/v1/auth/passkey/login/finish", headers=pub_https, json={"credential": good_assertion})
        assert r.status_code == 200
        cookie_val = r.cookies["jz_token"]
        e.client.cookies.clear()

        # 重放刚才通过的签名 -> 挑战已销毁，拒绝
        assert (
            await e.client.post("/api/v1/auth/passkey/login/finish", headers=pub_https, json={"credential": good_assertion})
        ).status_code == 403

        # 硬件密钥 sign_count 停在 2 或倒退到 1（疑似克隆） -> 拒绝
        l2 = (await e.req("POST", "/auth/passkey/login/begin", 200, headers=pub_https))["options"]
        cloned = hw_key.assert_login(l2, origin, sign_count=2)
        assert (
            await e.client.post("/api/v1/auth/passkey/login/finish", headers=pub_https, json={"credential": cloned})
        ).status_code == 403

        # 伪造错的 rpIdHash -> 拒绝
        l3 = (await e.req("POST", "/auth/passkey/login/begin", 200, headers=pub_https))["options"]
        wrong_rp = hw_key.assert_login(l3, origin, rp_id="evil.example.com", sign_count=3)
        assert (
            await e.client.post("/api/v1/auth/passkey/login/finish", headers=pub_https, json={"credential": wrong_rp})
        ).status_code == 403

        # 外站带着浏览器 Cookie 发起跨站写请求（Sec-Fetch-Site: cross-site） -> 403 拦截
        csrf = await e.client.post(
            "/api/v1/expenses",
            headers={"Cookie": f"jz_token={cookie_val}", "Sec-Fetch-Site": "cross-site"},
            json={"amount_yuan": 99, "category_name": "日常吃喝"},
        )
        assert csrf.status_code == 403 and "跨站" in csrf.json()["error"]


async def test_cli_login_link_and_reset_password_reopens_password_mode():
    """服务器命令行：login-link 生成新域名通行密钥链接（不打开密码）；reset-password 重设密码时自动恢复密码登录。"""
    origin = "https://jz.example.com"
    async with env() as e:
        admin_https = _https_headers(origin, e.hdr)
        pk = SoftPasskey()
        opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=admin_https))["options"]
        await e.req("POST", "/passkeys/register/finish", 201, headers=admin_https, json={"credential": pk.create(opts, origin)})
        await e.req("PUT", "/auth/policy", 200, headers=admin_https, json={"password_login_enabled": False, "clear_passwords": True})

        # 1. login-link：模拟换到新域名（即使管理员粘贴了完整网址 https://new.example.com:8443/ 也能自动提纯域名），
        #    且运行中的 e.app 不重启就能立刻从磁盘感知到新域名
        printed: list[str] = []
        inputs = iter(["1", "https://new.example.com:8443/", "y", "y"])
        with patch.object(manage, "get_settings", return_value=Settings(data_dir=e.cfg.data_dir)), patch(
            "builtins.input", side_effect=lambda _p="": next(inputs)
        ), patch("builtins.print", side_effect=lambda *a: printed.append(" ".join(map(str, a)))):
            assert manage.login_link() == 0

        match = re.search(r"https://new\.example\.com:8443/#invite=([\w-]+)", "\n".join(printed))
        assert match, "链接要带上填的端口"
        new_hdr = _https_headers("https://new.example.com:8443", {"Host": "new.example.com"})
        new_pk = SoftPasskey()
        # 注意：这里没有手动调 load_saved，也没有重启 e.app，直接发请求即可热加载生效
        b_res = await e.req("POST", "/auth/passkey/register/begin", 200, headers=new_hdr, json={"token": match.group(1)})
        assert not e.cfg.password_login_enabled and e.cfg.effective_rp_id == "new.example.com"
        f_res = await e.client.post(
            "/api/v1/auth/passkey/register/finish",
            headers=new_hdr,
            json={"mode": "invite", "credential": new_pk.create(b_res["options"], "https://new.example.com:8443")},
        )
        assert f_res.status_code == 200
        e.client.cookies.clear()

        # 2. reset-password：不重启容器重设密码，运行中的服务立刻自动恢复开启 password_login_enabled
        pw_answers = iter(["emergency-pass-1", "emergency-pass-1"])
        with patch.object(manage, "get_settings", return_value=Settings(data_dir=e.cfg.data_dir)), patch(
            "builtins.input", return_value="1"
        ), patch.object(manage, "getpass", side_effect=lambda _p: next(pw_answers)), patch("builtins.print"):
            assert manage.reset_password() == 0

        await e.sign_in("login", name="Alice", password="emergency-pass-1")
        assert e.cfg.password_login_enabled is True


async def test_proxy_referer_fallback_untrusted_forwarded_headers_and_cbor_variants():
    """反代漏配 X-Forwarded-Proto 时靠同域 Referer 识别 HTTPS；公网直连不信伪造转发头；兼容不定长与带标签 CBOR。"""
    from app.webauthn import cbor_decode_from, inspect_origin

    # 1. 不定长 map (0xBF..0xFF)、不定长 array (0x9F..0xFF) 与语义标签 (major 6: 0xC1) 解码
    indef = bytes([0xBF, 0x61]) + b"a" + bytes([0x9F, 0xC1, 0x1A, 0x00, 0x00, 0x00, 0x01, 0xFF, 0xFF])
    decoded, end = cbor_decode_from(indef, 0)
    assert decoded == {"a": [1]} and end == len(indef)

    # 2. 公网 IP 直连时伪造 X-Forwarded-Proto / X-Forwarded-Host 不被采信
    cfg = Settings()
    fake_public_req = type(
        "FakeReq",
        (),
        {
            "client": type("C", (), {"host": "8.8.8.8"})(),
            "url": type("U", (), {"scheme": "http", "netloc": "8.8.8.8:8000"})(),
            "headers": {"Host": "8.8.8.8:8000", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "jz.example.com"},
        },
    )()
    assert not inspect_origin(fake_public_req, cfg).available  # type: ignore[arg-type]

    # 3. 内网 Nginx 反代漏配 X-Forwarded-Proto 且吃掉 :8443 端口时，同源 GET 凭 Referer 仍能识别 HTTPS 域名
    async with env() as e:
        st = await e.req(
            "GET",
            "/auth/status",
            200,
            headers={"Host": "jz.example.com", "Referer": "https://jz.example.com:8443/"},
        )
        assert st["webauthn"]["available"] and st["webauthn"]["rp_id"] == "jz.example.com"

        # 4. 本机 localhost 试绑通行密钥后删空全部密钥（仍开着密码登录时），自动解除 localhost 域名锁定，迁移到正式域名直接可用
        local_hdr = {**e.hdr, "Host": "localhost:8000", "Origin": "http://localhost:8000"}
        local_pk = SoftPasskey()
        l_opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=local_hdr))["options"]
        added = await e.req(
            "POST", "/passkeys/register/finish", 201, headers=local_hdr,
            json={"credential": local_pk.create(l_opts, "http://localhost:8000")},
        )
        assert e.cfg.effective_rp_id == "localhost"
        await e.req("DELETE", f"/passkeys/{added['passkey']['id']}", 200, headers=local_hdr)
        assert e.cfg.effective_rp_id == "", "删空测试密钥后自动解除旧域名锁定"
        prod_hdr = _https_headers("https://jz.example.com:8443", e.hdr)
        p_opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=prod_hdr))["options"]
        assert p_opts["rp"]["id"] == "jz.example.com"

        # 5. 畸形请求体发到 finish 接口一律返回 400 / 403，绝不触发 500
        for bad in ({}, {"credential": None}, {"credential": {"type": "public-key", "response": {"clientDataJSON": "!!!"}}}):
            assert (await e.client.post("/api/v1/auth/passkey/register/finish", json=bad)).status_code == 400
            assert (await e.client.post("/api/v1/auth/passkey/login/finish", json=bad)).status_code == 403


SITE = "https://jz.example.com"


async def _bind(e: Any, key: SoftPasskey, headers: dict[str, str], origin: str = SITE) -> dict[str, Any]:
    opts = (await e.req("POST", "/passkeys/register/begin", 200, headers=headers))["options"]
    return (await e.req("POST", "/passkeys/register/finish", 201, headers=headers, json={"credential": key.create(opts, origin)}))["passkey"]


async def _passkey_login(e: Any, key: SoftPasskey) -> httpx.Response:
    opts = (await e.req("POST", "/auth/passkey/login/begin", 200, headers=_https_headers(SITE)))["options"]
    resp = await e.client.post(
        "/api/v1/auth/passkey/login/finish", headers=_https_headers(SITE), json={"credential": key.assert_login(opts, SITE)}
    )
    e.client.cookies.clear()
    return resp


async def test_link_for_my_own_device_cannot_set_a_password():
    """拿到一台登录着的手机，不能靠给自己发链接绕过旧密码；管理员给自己发的也一样，给别人发的照旧能设密码。"""
    async with env() as e:
        admin, public = _https_headers(SITE, e.hdr), _https_headers(SITE)
        me = (await e.req("GET", "/meta", 200, headers=admin))["actor"]["user_id"]
        for path, body in (("/passkeys/link", None), ("/members/invites", {"user_id": me})):
            token = (await e.req("POST", path, 201, headers=admin, json=body or {}))["token"]
            preview = await e.req("POST", "/auth/invite", 200, headers=public, json={"token": token})
            assert preview["password_login"] is False, "页面上只给绑定通行密钥"
            refused = await e.req("POST", "/auth/invite/accept", 403, headers=public, json={"token": token, "password": "thief-pass-77"})
            assert "只能用来绑定通行密钥" in refused["error"]
            await e.req("GET", "/meta", 200, headers=admin)
            listed = (await e.req("GET", "/members", 200, headers=admin))["invites"]
            assert [i["passkey_only"] for i in listed] == [True]

        # 被拒绝不会用掉链接，拿它绑通行密钥照常
        pc = SoftPasskey()
        opts = (await e.req("POST", "/auth/passkey/register/begin", 200, headers=public, json={"token": token}))["options"]
        done = {"mode": "invite", "credential": pc.create(opts, SITE)}
        assert (await e.client.post("/api/v1/auth/passkey/register/finish", headers=public, json=done)).status_code == 200
        e.client.cookies.clear()
        await e.sign_in("login", name="Alice", password=PASSWORD)

        bob = (await names(e))["小波"]
        token = (await e.req("POST", "/members/invites", 201, headers=admin, json={"user_id": bob}))["token"]
        assert (await e.req("POST", "/auth/invite", 200, headers=public, json={"token": token}))["password_login"] is True

        # 当前地址用不了通行密钥时，发出去的链接也绑不了，直接说明原因
        lan = {**e.hdr, "Host": "192.168.1.50:8000", "Origin": "http://192.168.1.50:8000"}
        assert "IP" in (await e.req("POST", "/passkeys/link", 400, headers=lan))["error"]


async def test_wrong_passwords_and_floods_do_not_block_passkeys():
    """家里有人输错密码、外人不停地领登录挑战，都不能让别人刷脸登不上。"""
    async with env() as e:
        phone = SoftPasskey(synced=False)
        await _bind(e, phone, _https_headers(SITE, e.hdr))
        for _ in range(6):
            await e.req("POST", "/auth/login", headers=_https_headers(SITE), json={"name": "Alice", "password": "wrong-pass-1"})
        await e.req("POST", "/auth/login", 429, headers=_https_headers(SITE), json={"name": "Alice", "password": PASSWORD})
        assert (await _passkey_login(e, phone)).status_code == 200
        await e.req("POST", "/auth/login", 429, headers=_https_headers(SITE), json={"name": "Alice", "password": PASSWORD})

        store = e.app.state.challenges
        mine = store.issue("login", rp_id="jz.example.com", origin=SITE, source="203.0.113.5")
        for _ in range(store.MAX_TRACKED + 10):
            store.issue("login", rp_id="jz.example.com", origin=SITE, source="198.51.100.9")
        assert store.consume(mine, "login").source == "203.0.113.5", "被挤掉的只能是他自己的"
        assert len(store._items) <= store.MAX_PER_SOURCE

        # 刚绑时还没同步到云端的，登录时知道同步好了就改过来
        phone.synced, phone.sign_count = True, 9
        assert (await _passkey_login(e, phone)).status_code == 200
        assert (await e.req("GET", "/passkeys", 200, headers=e.hdr))["passkeys"][0]["backed_up"] is True


async def test_changing_domain_on_the_server_never_leaves_dead_passkeys():
    """换域名：旧密钥一起清空，免得后台以为还登得上、放行关密码登录；填错或反悔时什么都不改。"""
    async with env() as e:
        await _bind(e, SoftPasskey(), _https_headers(SITE, e.hdr))

        def run(*answers: str) -> tuple[int, str]:
            left, out = iter(answers), []
            with patch.object(manage, "get_settings", return_value=Settings(data_dir=e.cfg.data_dir)), patch(
                "builtins.input", side_effect=lambda _p="": next(left)
            ), patch("builtins.print", side_effect=lambda *a: out.append(" ".join(map(str, a)))):
                code = manage.login_link()
            assert next(left, None) is None, "每个回答都要问到"
            return code, "\n".join(out)

        async def state() -> tuple[str, int]:
            count = len((await e.req("GET", "/passkeys", 200, headers=e.hdr))["passkeys"])
            return e.cfg.effective_rp_id, count

        code, out = run("1", "new.example.com", "n")
        assert code == 1 and "什么都没改" in out and await state() == ("jz.example.com", 1)
        code, out = run("1", "https://", "192.168.1.5", "nas", "", "n")
        assert code == 0 and out.count("请重新输入") == 3 and "https://jz.example.com/#invite=" in out
        assert await state() == ("jz.example.com", 1)
        code, out = run("1", "new.example.com", "y", "n")
        assert code == 0 and "其他家人也要重新绑定" in out and await state() == ("new.example.com", 0)

        moved = _https_headers("https://new.example.com", {**e.hdr, "Host": "new.example.com"})
        await e.req("PUT", "/auth/policy", 409, headers=moved, json={"password_login_enabled": False})


async def test_passkey_problems_are_explained():
    """反向代理没传域名、.env 填错、设备算法不支持：都要说清是哪里的问题，不能让人去查 HTTPS。"""
    from app.webauthn import WebAuthnError, _cose_to_spki

    async with env() as e:
        # Nginx 默认把 Host 换成上游地址
        for upstream in ("127.0.0.1:8000", "jizhang:8000"):
            nginx = {"Host": upstream, "X-Forwarded-Proto": "https"}
            st = await e.req("GET", "/auth/status", 200, headers={**nginx, "Referer": f"{SITE}/"})
            assert "proxy_set_header Host" in st["webauthn"]["reason"]
            r = await e.req("POST", "/passkeys/register/begin", 400, headers={**e.hdr, **nginx, "Origin": SITE})
            assert "proxy_set_header Host" in r["error"]
        cross = {**e.hdr, "Host": "jz.example.com", "Origin": "https://evil.example.net"}
        assert "不一致" in (await e.req("POST", "/passkeys/register/begin", 400, headers=cross))["error"]

        # .env 里写明了完整地址，就不依赖反向代理传来的域名；别的地址仍然不行
        e.cfg.webauthn_origin = SITE
        assert (await e.req("GET", "/auth/status", 200, headers={**nginx, "Referer": f"{SITE}/"}))["webauthn"]["available"]
        await e.req("POST", "/passkeys/register/begin", 200, headers={**e.hdr, **nginx, "Origin": SITE})
        await e.req("POST", "/passkeys/register/begin", 400, headers=cross)

    for rp_id, origin, word in (
        ("192.168.1.5", "", "WEBAUTHN_RP_ID 要填域名"),
        ("", "jz.example.com", "WEBAUTHN_ORIGIN 要填 https://"),
        ("", "http://jz.example.com", "WEBAUTHN_ORIGIN 要填 https://"),
        ("jz.example.com", "https://other.example.net", "不在通行密钥绑定的域名"),
    ):
        cfg = Settings(env_rp_id=rp_id, webauthn_origin=origin)
        assert any(word in w for w in cfg.config_warnings()), (rp_id, origin)
    fine = Settings(env_rp_id="jz.example.com", webauthn_origin="https://jz.example.com:8443")
    assert not any("WEBAUTHN" in w for w in fine.config_warnings())
    with patch.dict(os.environ, {"WEBAUTHN_RP_ID": "https://JZ.example.com:8443/"}):
        assert Settings().env_rp_id == "jz.example.com", "整个网址粘进来也认得"

    try:
        _cose_to_spki({1: 2, 3: -35, -1: 2, -2: b"", -3: b""})
        raise AssertionError("不支持的算法应该拒绝")
    except WebAuthnError as exc:
        assert "不支持的通行密钥算法" in str(exc)


async def test_disabled_member_does_not_hold_the_old_domain():
    """停用的人的通行密钥在页面上看不到，不能因为它让全家一直换不了域名。"""
    async with env() as e:
        admin = _https_headers(SITE, e.hdr)
        bob = (await names(e))["小波"]
        token = (await e.req("POST", "/members/invites", 201, headers=admin, json={"user_id": bob}))["token"]
        opts = (await e.req("POST", "/auth/passkey/register/begin", 200, headers=_https_headers(SITE), json={"token": token}))["options"]
        done = {"mode": "invite", "credential": SoftPasskey().create(opts, SITE)}
        assert (await e.client.post("/api/v1/auth/passkey/register/finish", headers=_https_headers(SITE), json=done)).status_code == 200
        e.client.cookies.clear()
        mine = await _bind(e, SoftPasskey(), admin)
        await e.req("PATCH", f"/members/{bob}", 200, headers=admin, json={"disabled": True})
        assert e.cfg.effective_rp_id == "jz.example.com"
        await e.req("DELETE", f"/passkeys/{mine['id']}", 200, headers=admin)
        assert e.cfg.effective_rp_id == ""


async def test_per_member_voice_mode_setting():
    """管理后台可按成员单独设置语音记账是直接入账还是先确认再入账。"""
    async with env() as e:
        ids = await names(e)
        bob = await e.join(user_id=ids["小波"])
        assert (await e.req("GET", "/meta"))["actor"]["voice_mode"] == "direct"
        assert (await e.req("GET", "/meta", headers=bob))["actor"]["voice_mode"] == "direct"
        await e.req("PATCH", f"/members/{ids['小波']}", 403, headers=bob, json={"voice_mode": "confirm"})
        await e.req("PATCH", f"/members/{ids['小波']}", 400, json={"voice_mode": "auto"})
        await e.req("PATCH", f"/members/{ids['小波']}", 200, json={"voice_mode": "confirm"})

        members = {m["name"]: m["voice_mode"] for m in (await e.req("GET", "/members"))["members"]}
        assert members == {"Alice": "direct", "小波": "confirm"}
        assert (await e.req("GET", "/meta", headers=bob))["actor"]["voice_mode"] == "confirm"
        assert (await e.req("GET", "/meta"))["actor"]["voice_mode"] == "direct"
        logs = (await e.req("GET", "/changes?topic=account"))["items"]
        assert "先确认再入账" in logs[0]["title"]


if __name__ == "__main__":
    run_tests(dict(globals()))
