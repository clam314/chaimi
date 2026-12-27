"""账号接口：首次设置、登录、密码、设备、邀请成员、访问密钥。规则与存储在 auth.py。"""
from __future__ import annotations

import hmac
import json
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.activity import log
from app.api_common import as_int, json_body, require_actor, require_admin
from app.auth import (
    COOKIE_NAME,
    KEY_SCOPES,
    SESSION_DAYS,
    Actor,
    accept_invite,
    check_new_password,
    clean_aliases,
    clean_member_name,
    client_source,
    create_invite,
    create_key,
    create_member,
    create_session,
    describe_device,
    find_member,
    get_invite,
    get_key,
    get_member,
    has_admin,
    hash_password,
    in_password_thread,
    list_devices,
    list_keys,
    rename_member,
    resolve_actor,
    revoke_sessions,
    set_aliases,
    set_disabled,
    set_password,
    verify_password,
)
from app.db import now_cst_str

ROLE_NAMES = {"admin": "管理员", "member": "成员"}


# === 登录与密码 ===


def _start_session(conn: Any, request: Request, body: dict[str, Any], user_id: int) -> str:
    device = describe_device(request.headers.get("User-Agent", ""), home_screen=bool(body.get("home_screen")))
    return create_session(conn, user_id, device)


def _signed_in(request: Request, token: str, member: Any) -> JSONResponse:
    """登录凭证只放在 HttpOnly Cookie 里，网页脚本读不到。"""
    resp = JSONResponse({"user": {"id": member["id"], "name": member["name"], "role": member["role"]}})
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        secure=request.headers.get("X-Forwarded-Proto", request.url.scheme) == "https",
        samesite="lax",
        path="/",
    )
    return resp


async def _new_password_hash(password: Any, name: str) -> str:
    return await in_password_thread(hash_password, check_new_password(password, name))


async def api_auth_status(request: Request) -> JSONResponse:
    """登录页据此决定先显示首次设置还是登录。不透露成员名字。"""
    with request.app.state.db.session() as conn:
        return JSONResponse({"needs_setup": not has_admin(conn)})


async def api_auth_setup(request: Request) -> JSONResponse:
    """
    还没有能登录的管理员时，凭启动日志里的口令设置第一位管理员：全新安装，或旧版升级后没有一台设备还登录着。
    账本里已经有成员就从中认领，免得名字打错多出一个人。
    """
    body = await json_body(request)
    db, throttle = request.app.state.db, request.app.state.login_throttle
    done = HTTPException(status_code=409, detail="已经有管理员了，请直接用名字和密码登录")
    with db.session() as conn:
        if has_admin(conn):
            raise done
    source = client_source(request)
    throttle.begin(source)
    code = str(body.get("code") or "").strip().upper()
    if not hmac.compare_digest(code.encode(), request.app.state.settings.setup_code.encode()):
        raise HTTPException(status_code=403, detail="口令不对，请看服务启动日志里最新的那一条")
    throttle.success(source)

    name = clean_member_name(body.get("name"))
    password_hash = await _new_password_hash(body.get("password"), name)
    with db.session(Actor("system", "首次设置")) as conn:
        if has_admin(conn):
            raise done
        member = find_member(conn, name)
        others = [r["name"] for r in conn.execute("SELECT name FROM users ORDER BY id")]
        if not member and others:
            raise HTTPException(status_code=400, detail=f"账本里没有叫「{name}」的成员，已有：{'、'.join(others)}")
        user_id = member["id"] if member else create_member(conn, name)
        conn.execute("UPDATE users SET role = 'admin', disabled_at = '' WHERE id = ?", (user_id,))
        set_password(conn, user_id, password_hash)
        member = get_member(conn, user_id)
        token = _start_session(conn, request, body, user_id)
        log(conn, "account", f"「{member['name']}」成为管理员")
    return _signed_in(request, token, member)


async def api_auth_login(request: Request) -> JSONResponse:
    body = await json_body(request)
    db, throttle, source = request.app.state.db, request.app.state.login_throttle, client_source(request)
    throttle.begin(source)
    with db.session() as conn:
        member = find_member(conn, body.get("name"))
    password_ok = await in_password_thread(
        verify_password, str(body.get("password") or ""), member["password_hash"] if member else ""
    )
    if not member or not password_ok:
        raise HTTPException(status_code=403, detail="名字或密码不对")
    throttle.success(source)
    if member["disabled_at"]:  # 密码对了才说，外人试不出谁被停用了
        raise HTTPException(status_code=403, detail="这个账号已经停用，需要的话请管理员恢复")
    with db.session() as conn:
        token = _start_session(conn, request, body, member["id"])
    return _signed_in(request, token, member)


async def api_auth_logout(request: Request) -> JSONResponse:
    actor = resolve_actor(request, request.app.state.db)
    if actor and actor.kind == "user":
        with request.app.state.db.session() as conn:
            revoke_sessions(conn, actor.user_id, only=actor.session_id)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


async def api_auth_password(request: Request) -> JSONResponse:
    """设置或修改自己的密码。改密码会让其他设备全部退出；升级上来第一次设密码不会。"""
    actor = require_actor(request)
    body = await json_body(request)
    db, throttle, source = request.app.state.db, request.app.state.login_throttle, client_source(request)
    with db.session() as conn:
        current = get_member(conn, actor.user_id)["password_hash"]
    if current:
        throttle.begin(source)
        if not await in_password_thread(verify_password, str(body.get("current_password") or ""), current):
            raise HTTPException(status_code=403, detail="原来的密码不对。忘了的话，请让管理员发一个重置链接")
        throttle.success(source)
    password_hash = await _new_password_hash(body.get("new_password"), actor.name)
    with db.session(actor) as conn:
        signed_out = set_password(conn, actor.user_id, password_hash, keep_session=actor.session_id)
        log(conn, "account", "修改了自己的密码" if current else "设置了自己的密码")
    return JSONResponse({"ok": True, "signed_out_devices": signed_out})


async def api_auth_invite(request: Request) -> JSONResponse:
    """打开设密码链接时先看看它是给谁的。只看不消耗，聊天软件预览链接不会把它用掉。"""
    body = await json_body(request)
    with request.app.state.db.session() as conn:
        invite = get_invite(conn, body.get("token"))
    return JSONResponse(
        {"name": invite["name"], "is_new": invite["user_id"] is None, "expires_at": invite["expires_at"]}
    )


async def api_auth_invite_accept(request: Request) -> JSONResponse:
    body = await json_body(request)
    db = request.app.state.db
    with db.session() as conn:
        invite = get_invite(conn, body.get("token"))
    password_hash = await _new_password_hash(body.get("password"), invite["name"])
    with db.session(Actor("user", invite["name"], invite["user_id"])) as conn:
        member = accept_invite(conn, body.get("token"), password_hash)
        token = _start_session(conn, request, body, member["id"])
        log(conn, "account", "通过链接设置了密码" if invite["user_id"] else "加入了账本")
    return _signed_in(request, token, member)


# === 设备 ===


async def api_devices_list(request: Request) -> JSONResponse:
    """自己登录着的设备；管理员加 ?all=1 可以看全家的。"""
    everyone = request.query_params.get("all") == "1"
    actor = require_admin(request) if everyone else require_actor(request)
    with request.app.state.db.session() as conn:
        devices = list_devices(conn, None if everyone else actor.user_id)
    return JSONResponse({"devices": [{**d, "current": d["id"] == actor.session_id} for d in devices]})


async def api_device_revoke(request: Request) -> JSONResponse:
    actor = require_actor(request)
    with request.app.state.db.session(actor) as conn:
        mine = list_devices(conn, None if actor.is_admin else actor.user_id)
        device = next((d for d in mine if d["id"] == request.path_params["device_id"]), None)
        if not device:
            raise HTTPException(status_code=404, detail="这台设备已经不在登录列表里了")
        revoke_sessions(conn, device["user_id"], only=device["id"])
        log(conn, "account", f"让「{device['user_name']}」的 {device['device']} 下线")
    return JSONResponse({"ok": True})


# === 成员（管理员） ===


async def api_members_list(request: Request) -> JSONResponse:
    require_admin(request)
    now = now_cst_str()
    with request.app.state.db.session() as conn:
        members = conn.execute(
            """
            SELECT u.id, u.name, u.role, u.payment_aliases, u.password_hash != '' AS has_password, u.disabled_at,
                   COUNT(t.token_hash) AS device_count, COALESCE(MAX(t.last_seen_at), '') AS last_seen_at
            FROM users u LEFT JOIN auth_tokens t ON t.user_id = u.id AND t.expires_at > ?
            GROUP BY u.id ORDER BY u.id
            """,
            (now,),
        ).fetchall()
        invites = conn.execute(
            "SELECT substr(token_hash, 1, 16) AS id, user_id, name, expires_at FROM invites WHERE expires_at > ?", (now,)
        ).fetchall()
    return JSONResponse(
        {
            "members": [
                {
                    **dict(m),
                    "has_password": bool(m["has_password"]),
                    "payment_aliases": json.loads(m["payment_aliases"] or "[]"),
                }
                for m in members
            ],
            "invites": [dict(i) for i in invites],
        }
    )


async def api_members_invite(request: Request) -> JSONResponse:
    """
    生成设密码链接：传 name 邀请新成员，传 user_id 给已有成员（第一次设密码，或忘了密码要重置）。
    重置链接被用掉之前，原来的密码和登录都不受影响。
    """
    actor = require_admin(request)
    body = await json_body(request)
    with request.app.state.db.session(actor) as conn:
        if body.get("user_id") is not None:
            member = get_member(conn, as_int(body["user_id"], "user_id"))
            if member["disabled_at"]:
                raise HTTPException(status_code=409, detail=f"「{member['name']}」已停用，请先恢复再发链接")
            name, user_id = member["name"], member["id"]
        else:
            name, user_id = clean_member_name(body.get("name")), None
            if find_member(conn, name):
                raise HTTPException(status_code=409, detail=f"已经有叫「{name}」的成员了")
        token, expires_at = create_invite(conn, name, user_id)
        log(conn, "account", f"给「{name}」发了设密码链接" if user_id else f"邀请「{name}」加入")
    return JSONResponse({"token": token, "name": name, "expires_at": expires_at}, status_code=201)


async def api_members_invite_cancel(request: Request) -> JSONResponse:
    actor = require_admin(request)
    invite_id = request.path_params["invite_id"]
    with request.app.state.db.session(actor) as conn:
        invite = conn.execute("SELECT * FROM invites WHERE substr(token_hash, 1, 16) = ?", (invite_id,)).fetchone()
        if not invite:
            raise HTTPException(status_code=404, detail="这个链接已经用过或失效了")
        conn.execute("DELETE FROM invites WHERE token_hash = ?", (invite["token_hash"],))
        log(conn, "account", f"撤回了发给「{invite['name']}」的链接")
    return JSONResponse({"ok": True})


async def api_member_update(request: Request) -> JSONResponse:
    """改名字、支付昵称、身份，或者停用、恢复。只传要改的那几项。"""
    actor = require_admin(request)
    user_id = int(request.path_params["user_id"])
    body = await json_body(request)
    with request.app.state.db.session(actor) as conn:
        member = get_member(conn, user_id)
        name = member["name"]
        others_can_manage = has_admin(conn, except_user_id=user_id)

        if "payment_aliases" in body:
            aliases = clean_aliases(body["payment_aliases"])
            if aliases != json.loads(member["payment_aliases"] or "[]"):
                set_aliases(conn, user_id, aliases)
                log(conn, "account", f"「{name}」的支付昵称改为：{'、'.join(aliases) or '（空）'}")

        if "role" in body and body["role"] != member["role"]:
            if body["role"] not in ROLE_NAMES:
                raise HTTPException(status_code=400, detail="role 只能是 admin 或 member")
            if body["role"] != "admin" and not others_can_manage:
                raise HTTPException(status_code=409, detail="至少要留一位设好密码的管理员")
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (body["role"], user_id))
            log(conn, "account", f"把「{name}」设为{ROLE_NAMES[body['role']]}")

        if "disabled" in body and bool(body["disabled"]) != bool(member["disabled_at"]):
            if body["disabled"] and user_id == actor.user_id:
                raise HTTPException(status_code=409, detail="不能停用自己，请让另一位管理员来操作")
            if body["disabled"] and member["role"] == "admin" and not others_can_manage:
                raise HTTPException(status_code=409, detail="至少要留一位设好密码的管理员")
            set_disabled(conn, user_id, bool(body["disabled"]))
            log(conn, "account", f"停用了「{name}」" if body["disabled"] else f"恢复了「{name}」的账号")

        if "name" in body and (new_name := clean_member_name(body["name"])) != name:
            rename_member(conn, user_id, new_name)
            log(conn, "account", f"「{name}」改名为「{new_name}」")
    return JSONResponse({"ok": True, "id": user_id})


# === 访问密钥（管理员） ===


def _key_owner(conn: Any, scope: str, user_id: Any) -> int | None:
    """助理密钥可以指定默认替谁记账；备份密钥和谁都无关。"""
    if scope != "assistant" or user_id in (None, ""):
        return None
    member = get_member(conn, as_int(user_id, "user_id"))
    if member["disabled_at"]:
        raise HTTPException(status_code=409, detail=f"「{member['name']}」已停用，请选别人")
    return member["id"]


async def api_keys_list(request: Request) -> JSONResponse:
    require_admin(request)
    with request.app.state.db.session() as conn:
        return JSONResponse({"keys": list_keys(conn)})


async def api_keys_create(request: Request) -> JSONResponse:
    """密钥原文只在这一次返回，之后谁都看不到，只能停用重发。"""
    actor = require_admin(request)
    body = await json_body(request)
    scope = str(body.get("scope") or "assistant")
    if scope not in KEY_SCOPES:
        raise HTTPException(status_code=400, detail="scope 只能是 assistant 或 backup")
    name = clean_member_name(body.get("name") or KEY_SCOPES[scope])
    with request.app.state.db.session(actor) as conn:
        key_id, raw = create_key(conn, scope, name, _key_owner(conn, scope, body.get("user_id")))
        log(conn, "account", f"生成了密钥「{name}」（{KEY_SCOPES[scope]}）")
    return JSONResponse({"id": key_id, "key": raw}, status_code=201)


async def api_key_update(request: Request) -> JSONResponse:
    """改默认替谁记账。"""
    actor = require_admin(request)
    body = await json_body(request)
    with request.app.state.db.session(actor) as conn:
        key = get_key(conn, int(request.path_params["key_id"]))
        user_id = _key_owner(conn, key["scope"], body.get("user_id"))
        conn.execute("UPDATE access_keys SET user_id = ? WHERE id = ?", (user_id, key["id"]))
        owner = get_member(conn, user_id)["name"] if user_id else "未指定"
        log(conn, "account", f"「{key['name']}」默认记在谁名下改为：{owner}")
    return JSONResponse({"ok": True})


async def api_key_revoke(request: Request) -> JSONResponse:
    actor = require_admin(request)
    with request.app.state.db.session(actor) as conn:
        key = get_key(conn, int(request.path_params["key_id"]))
        conn.execute("UPDATE access_keys SET revoked_at = ? WHERE id = ?", (now_cst_str(), key["id"]))
        log(conn, "account", f"停用了密钥「{key['name']}」（{KEY_SCOPES[key['scope']]}）")
    return JSONResponse({"ok": True})


ROUTES = [
    Route("/api/v1/auth/status", api_auth_status, methods=["GET"]),
    Route("/api/v1/auth/setup", api_auth_setup, methods=["POST"]),
    Route("/api/v1/auth/login", api_auth_login, methods=["POST"]),
    Route("/api/v1/auth/logout", api_auth_logout, methods=["POST"]),
    Route("/api/v1/auth/password", api_auth_password, methods=["POST"]),
    Route("/api/v1/auth/invite", api_auth_invite, methods=["POST"]),
    Route("/api/v1/auth/invite/accept", api_auth_invite_accept, methods=["POST"]),
    Route("/api/v1/devices", api_devices_list, methods=["GET"]),
    Route("/api/v1/devices/{device_id}", api_device_revoke, methods=["DELETE"]),
    Route("/api/v1/members", api_members_list, methods=["GET"]),
    Route("/api/v1/members/invites", api_members_invite, methods=["POST"]),
    Route("/api/v1/members/invites/{invite_id}", api_members_invite_cancel, methods=["DELETE"]),
    Route("/api/v1/members/{user_id:int}", api_member_update, methods=["PATCH"]),
    Route("/api/v1/keys", api_keys_list, methods=["GET"]),
    Route("/api/v1/keys", api_keys_create, methods=["POST"]),
    Route("/api/v1/keys/{key_id:int}", api_key_update, methods=["PATCH"]),
    Route("/api/v1/keys/{key_id:int}", api_key_revoke, methods=["DELETE"]),
]
