"""账号接口：首次设置、登录、通行密钥与密码开关、设备、邀请成员、访问密钥。规则与存储在 auth.py / webauthn.py。"""
from __future__ import annotations

import hmac
import json
import secrets
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app import admin_prefs
from app.activity import log
from app.api_common import as_int, json_body, require_actor, require_admin
from app.auth import (
    COOKIE_NAME,
    KEY_SCOPES,
    SESSION_DAYS,
    Actor,
    accept_invite,
    accept_invite_passkey,
    add_passkey,
    check_new_password,
    clean_aliases,
    clean_member_name,
    clear_all_passwords,
    client_source,
    count_passkeys,
    create_invite,
    create_key,
    create_member,
    create_session,
    describe_device,
    find_member,
    find_stored_passkey,
    get_invite,
    get_key,
    get_member,
    has_admin,
    hash_password,
    in_password_thread,
    list_devices,
    list_keys,
    list_passkeys,
    member_webauthn_handle,
    rename_member,
    resolve_actor,
    revoke_passkeys,
    revoke_sessions,
    set_aliases,
    set_disabled,
    set_password,
    touch_passkey,
    user_credential_ids,
    verify_password,
)
from app.db import now_cst_str
from app.webauthn import (
    ChallengeStore,
    OriginInfo,
    StoredPasskey,
    WebAuthnError,
    b64u_decode,
    b64u_encode,
    build_authentication_options,
    build_registration_options,
    extract_challenge,
    inspect_origin,
    verify_authentication,
    verify_registration,
)

ROLE_NAMES = {"admin": "管理员", "member": "成员"}


# === 登录、密码与通行密钥 ===


def _start_session(conn: Any, request: Request, body: dict[str, Any], user_id: int) -> str:
    device = describe_device(request.headers.get("User-Agent", ""), home_screen=bool(body.get("home_screen")))
    return create_session(conn, user_id, device)


def _signed_in(request: Request, token: str, member: Any) -> JSONResponse:
    """登录凭证只放在 HttpOnly Cookie 里，网页脚本读不到。"""
    proto = request.headers.get("X-Forwarded-Proto", request.url.scheme).split(",")[0].strip().lower()
    is_https = proto == "https" or request.headers.get("Origin", "").lower().startswith("https://")
    resp = JSONResponse({"user": {"id": member["id"], "name": member["name"], "role": member["role"]}})
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )
    return resp


def _require_password_enabled(request: Request, action_hint: str) -> None:
    if not request.app.state.settings.password_login_enabled:
        raise HTTPException(status_code=403, detail=f"已关闭密码登录，{action_hint}")


def _require_webauthn_origin(request: Request) -> OriginInfo:
    info = inspect_origin(request, request.app.state.settings)
    if not info.available:
        raise HTTPException(status_code=400, detail=info.reason or "当前访问地址不支持通行密钥")
    return info


async def _new_password_hash(password: Any, name: str) -> str:
    return await in_password_thread(hash_password, check_new_password(password, name))


async def api_auth_status(request: Request) -> JSONResponse:
    """登录页据此决定先显示首次设置还是登录，以及是否展示密码框和通行密钥。不透露成员名字。"""
    settings = request.app.state.settings
    info = inspect_origin(request, settings)
    with request.app.state.db.session() as conn:
        return JSONResponse(
            {
                "needs_setup": not has_admin(conn, password_login_enabled=settings.password_login_enabled),
                "password_login": settings.password_login_enabled,
                "has_passkeys": count_passkeys(conn) > 0,
                "webauthn": info.as_dict(),
            }
        )


def _check_setup_code_and_claim(request: Request, body: dict[str, Any]) -> tuple[str, int | None, bytes, list[str]]:
    """首次设置前置核对：还没有能登录的管理员、口令正确、成员名不与旧库冲突。返回 (名字, 已有成员ID, user_handle, 已有凭证ID)。"""
    db, settings, throttle = request.app.state.db, request.app.state.settings, request.app.state.login_throttle
    done = HTTPException(status_code=409, detail="已经有管理员了，请直接登录")
    with db.session() as conn:
        if has_admin(conn, password_login_enabled=settings.password_login_enabled):
            raise done
    source = client_source(request)
    throttle.begin(source)
    code = str(body.get("code") or "").strip().upper()
    if not hmac.compare_digest(code.encode(), settings.setup_code.encode()):
        raise HTTPException(status_code=403, detail="口令不对，请看服务启动日志里最新的那一条")
    throttle.success(source)

    name = clean_member_name(body.get("name"))
    with db.session() as conn:
        member = find_member(conn, name)
        others = [r["name"] for r in conn.execute("SELECT name FROM users ORDER BY id")]
        if not member and others:
            raise HTTPException(status_code=400, detail=f"账本里没有叫「{name}」的成员，已有：{'、'.join(others)}")
        if member:
            handle = b64u_decode(member["webauthn_id"]) if member["webauthn_id"] else secrets.token_bytes(16)
            return member["name"], member["id"], handle, user_credential_ids(conn, member["id"])
        return name, None, secrets.token_bytes(16), []


async def api_auth_setup(request: Request) -> JSONResponse:
    """
    还没有能登录的管理员时，凭启动日志里的口令设置第一位管理员：全新安装，或旧版升级后没有一台设备还登录着。
    账本里已经有成员就从中认领，免得名字打错多出一个人。
    """
    _require_password_enabled(request, "请使用通行密钥完成首次设置")
    body = await json_body(request)
    name, _, _, _ = _check_setup_code_and_claim(request, body)
    password_hash = await _new_password_hash(body.get("password"), name)
    db, settings = request.app.state.db, request.app.state.settings
    done = HTTPException(status_code=409, detail="已经有管理员了，请直接登录")
    with db.session(Actor("system", "首次设置")) as conn:
        if has_admin(conn, password_login_enabled=settings.password_login_enabled):
            raise done
        member = find_member(conn, name)
        user_id = member["id"] if member else create_member(conn, name)
        conn.execute("UPDATE users SET role = 'admin', disabled_at = '' WHERE id = ?", (user_id,))
        set_password(conn, user_id, password_hash)
        member = get_member(conn, user_id)
        token = _start_session(conn, request, body, user_id)
        log(conn, "account", f"「{member['name']}」成为管理员")
    return _signed_in(request, token, member)


async def api_auth_login(request: Request) -> JSONResponse:
    _require_password_enabled(request, "请使用通行密钥登录")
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
    _require_password_enabled(request, "不能设置或修改密码")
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
    """打开一次性链接时先看看它是给谁的。只看不消耗，聊天软件预览链接或微信内点开不会把它浪费掉。"""
    body = await json_body(request)
    settings = request.app.state.settings
    with request.app.state.db.session() as conn:
        invite = get_invite(conn, body.get("token"))
    return JSONResponse(
        {
            "name": invite["name"],
            "is_new": invite["user_id"] is None,
            "expires_at": invite["expires_at"],
            "password_login": settings.password_login_enabled and not invite["passkey_only"],
            "webauthn": inspect_origin(request, settings).as_dict(),
        }
    )


async def api_auth_invite_accept(request: Request) -> JSONResponse:
    _require_password_enabled(request, "请使用通行密钥加入")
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


# === 通行密钥：首次设置、链接加入、一键登录、个人增删 ===


async def api_auth_passkey_register_begin(request: Request) -> JSONResponse:
    """未登录状态下注册通行密钥的第一步：凭邀请链接（token）或首次设置口令（code + name）领取一次性挑战。"""
    body = await json_body(request)
    info = _require_webauthn_origin(request)
    challenges: ChallengeStore = request.app.state.challenges
    invite_token = str(body.get("token") or "").strip()

    if invite_token:
        with request.app.state.db.session() as conn:
            invite = get_invite(conn, invite_token)
            if invite["user_id"]:
                member = get_member(conn, invite["user_id"])
                if member["disabled_at"]:
                    raise HTTPException(status_code=403, detail="这个账号已经停用，需要的话请管理员恢复")
                handle = b64u_decode(member["webauthn_id"]) if member["webauthn_id"] else secrets.token_bytes(16)
                exclude = user_credential_ids(conn, member["id"])
            else:
                handle, exclude = secrets.token_bytes(16), []
        challenge = challenges.issue(
            "invite",
            rp_id=info.rp_id,
            origin=info.origin,
            user_id=invite["user_id"],
            user_name=invite["name"],
            user_handle=handle,
            invite_token=invite_token,
            source=client_source(request),
        )
        options = build_registration_options(
            rp_id=info.rp_id, user_handle=handle, user_name=invite["name"], challenge=challenge, exclude_credential_ids=exclude
        )
        return JSONResponse({"options": options})

    user_name, user_id, handle, exclude = _check_setup_code_and_claim(request, body)
    challenge = challenges.issue(
        "setup",
        rp_id=info.rp_id,
        origin=info.origin,
        user_id=user_id,
        user_name=user_name,
        user_handle=handle,
        source=client_source(request),
    )
    options = build_registration_options(
        rp_id=info.rp_id, user_handle=handle, user_name=user_name, challenge=challenge, exclude_credential_ids=exclude
    )
    return JSONResponse({"options": options})


async def api_auth_passkey_register_finish(request: Request) -> JSONResponse:
    """未登录状态下完成通行密钥注册：核销挑战与公钥签名，落库并签发登录 Cookie。"""
    body = await json_body(request)
    credential = body.get("credential")
    purpose = "invite" if body.get("mode") == "invite" or body.get("token") else "setup"
    fallback = describe_device(request.headers.get("User-Agent", ""), home_screen=bool(body.get("home_screen")))
    try:
        challenge = extract_challenge(credential)
        record = request.app.state.challenges.consume(challenge, purpose)
        reg = verify_registration(
            credential,
            expected_challenge=challenge,
            expected_rp_id=record.rp_id,
            expected_origin=record.origin,
            fallback_label=fallback,
        )
    except WebAuthnError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    db, settings = request.app.state.db, request.app.state.settings
    if purpose == "invite":
        with db.session(Actor("user", record.user_name, record.user_id)) as conn:
            member, pk, is_new = accept_invite_passkey(
                conn, record.invite_token, reg, new_user_handle=record.user_handle
            )
            if member["disabled_at"]:
                raise HTTPException(status_code=403, detail="这个账号已经停用，需要的话请管理员恢复")
            token = _start_session(conn, request, body, member["id"])
            log(
                conn,
                "account",
                f"加入了账本（通行密钥：{pk['label']}）" if is_new else f"通过链接绑定了通行密钥（{pk['label']}）",
            )
    else:
        done = HTTPException(status_code=409, detail="已经有管理员了，请直接登录")
        with db.session(Actor("system", "首次设置")) as conn:
            if has_admin(conn, password_login_enabled=settings.password_login_enabled):
                raise done
            member = find_member(conn, record.user_name)
            user_id = (
                member["id"]
                if member
                else create_member(conn, record.user_name, webauthn_handle=record.user_handle)
            )
            if member and not member["webauthn_id"]:
                conn.execute("UPDATE users SET webauthn_id = ? WHERE id = ?", (b64u_encode(record.user_handle), user_id))
            conn.execute("UPDATE users SET role = 'admin', disabled_at = '' WHERE id = ?", (user_id,))
            conn.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
            pk = add_passkey(conn, user_id, reg)
            member = get_member(conn, user_id)
            token = _start_session(conn, request, body, user_id)
            log(conn, "account", f"「{member['name']}」成为管理员（通行密钥：{pk['label']}）")

    admin_prefs.lock_rp_id(settings, record.rp_id)
    return _signed_in(request, token, member)


async def api_auth_passkey_login_begin(request: Request) -> JSONResponse:
    """通行密钥免用户名登录第一步：下发随机挑战，由设备钥匙串自己弹出这个域名下绑定过的成员。"""
    info = _require_webauthn_origin(request)
    with request.app.state.db.session() as conn:
        if count_passkeys(conn) == 0:
            raise HTTPException(status_code=400, detail="账本里还没有绑定过通行密钥")
    challenge = request.app.state.challenges.issue(
        "login", rp_id=info.rp_id, origin=info.origin, source=client_source(request)
    )
    return JSONResponse({"options": build_authentication_options(rp_id=info.rp_id, challenge=challenge)})


async def api_auth_passkey_login_finish(request: Request) -> JSONResponse:
    """不走密码的限次：签名没法靠猜，而家里有人输错几次密码，不该连累别人刷脸也登不上。"""
    body = await json_body(request)
    credential = body.get("credential")
    db = request.app.state.db
    matched_member: Any = None
    try:
        challenge = extract_challenge(credential)
        record = request.app.state.challenges.consume(challenge, "login")
        with db.session() as conn:

            def lookup(cred_id: str) -> StoredPasskey | None:
                nonlocal matched_member
                found = find_stored_passkey(conn, cred_id)
                if not found:
                    return None
                matched_member = found[1]
                return found[0]

            verified = verify_authentication(
                credential,
                expected_challenge=challenge,
                expected_rp_id=record.rp_id,
                expected_origin=record.origin,
                lookup_credential=lookup,
            )
    except WebAuthnError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    if matched_member["disabled_at"]:
        raise HTTPException(status_code=403, detail="这个账号已经停用，需要的话请管理员恢复")
    with db.session() as conn:
        touch_passkey(conn, verified.passkey_id, verified.new_sign_count, verified.backed_up)
        token = _start_session(conn, request, body, verified.user_id)
    return _signed_in(request, token, matched_member)


async def api_passkeys_list(request: Request) -> JSONResponse:
    """自己绑定的通行密钥；管理员加 ?all=1 可以看全家的。"""
    everyone = request.query_params.get("all") == "1"
    actor = require_admin(request) if everyone else require_actor(request)
    with request.app.state.db.session() as conn:
        items = list_passkeys(conn, None if everyone else actor.user_id)
    return JSONResponse({"passkeys": items})


async def api_passkeys_add_begin(request: Request) -> JSONResponse:
    """已登录成员给当前设备加绑一把通行密钥。"""
    actor = require_actor(request)
    info = _require_webauthn_origin(request)
    with request.app.state.db.session() as conn:
        handle = member_webauthn_handle(conn, actor.user_id)
        exclude = user_credential_ids(conn, actor.user_id)
    challenge = request.app.state.challenges.issue(
        "add",
        rp_id=info.rp_id,
        origin=info.origin,
        user_id=actor.user_id,
        user_name=actor.name,
        user_handle=handle,
        source=client_source(request),
    )
    options = build_registration_options(
        rp_id=info.rp_id, user_handle=handle, user_name=actor.name, challenge=challenge, exclude_credential_ids=exclude
    )
    return JSONResponse({"options": options})


async def api_passkeys_add_finish(request: Request) -> JSONResponse:
    actor = require_actor(request)
    body = await json_body(request)
    credential = body.get("credential")
    fallback = describe_device(request.headers.get("User-Agent", ""), home_screen=bool(body.get("home_screen")))
    try:
        challenge = extract_challenge(credential)
        record = request.app.state.challenges.consume(challenge, "add")
        if record.user_id != actor.user_id:
            raise WebAuthnError("验证身份与当前登录账号不一致")
        reg = verify_registration(
            credential,
            expected_challenge=challenge,
            expected_rp_id=record.rp_id,
            expected_origin=record.origin,
            fallback_label=fallback,
        )
    except WebAuthnError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with request.app.state.db.session(actor) as conn:
        pk = add_passkey(conn, actor.user_id, reg)
        log(conn, "account", f"绑定了通行密钥（{pk['label']}）")
    admin_prefs.lock_rp_id(request.app.state.settings, record.rp_id)
    return JSONResponse({"ok": True, "passkey": pk}, status_code=201)


async def api_passkeys_link(request: Request) -> JSONResponse:
    """已登录成员给自己的另一台设备（如没蓝牙的台式机）生成一条一次性绑定链接，只能绑通行密钥，不能设密码。"""
    actor = require_actor(request)
    _require_webauthn_origin(request)  # 链接就用当前地址，这里绑不了的话，发出去也绑不了
    with request.app.state.db.session(actor) as conn:
        token, expires_at = create_invite(conn, actor.name, actor.user_id, passkey_only=True)
        log(conn, "account", "生成了新设备绑定链接")
    return JSONResponse({"token": token, "name": actor.name, "expires_at": expires_at}, status_code=201)


async def api_passkey_delete(request: Request) -> JSONResponse:
    actor = require_actor(request)
    passkey_id = int(request.path_params["passkey_id"])
    settings = request.app.state.settings
    with request.app.state.db.session(actor) as conn:
        mine = list_passkeys(conn, None if actor.is_admin else actor.user_id)
        pk = next((p for p in mine if p["id"] == passkey_id), None)
        if not pk:
            raise HTTPException(status_code=404, detail="这把通行密钥已经不在列表里了")
        target = get_member(conn, pk["user_id"])
        remaining_pks = count_passkeys(conn, target["id"]) - 1
        still_can_login = remaining_pks > 0 or (settings.password_login_enabled and bool(target["password_hash"]))
        if (
            target["role"] == "admin"
            and not target["disabled_at"]
            and not still_can_login
            and not has_admin(conn, except_user_id=target["id"], password_login_enabled=settings.password_login_enabled)
        ):
            raise HTTPException(
                status_code=409,
                detail="至少要留一位能登录的管理员；如需更换通行密钥，请先添加新的再删掉旧的",
            )
        revoke_passkeys(conn, target["id"], only_id=passkey_id)
        total_left = count_passkeys(conn)  # 停用的成员不算：他们的密钥在页面上看不到，也就删不掉
        if pk["user_id"] == actor.user_id:
            log(conn, "account", f"删除了自己的通行密钥（{pk['label']}）")
        else:
            log(conn, "account", f"删除了「{pk['user_name']}」的通行密钥（{pk['label']}）")
    # 账本里一把通行密钥都不剩且仍开着密码登录时，自动解除旧域名锁定（例如本机 localhost 试完迁移到正式域名）
    if total_left == 0 and settings.password_login_enabled and settings.saved_rp_id and not settings.env_rp_id:
        try:
            admin_prefs.save_auth_prefs(settings, {"rp_id": ""})
        except OSError:
            pass
    return JSONResponse({"ok": True})


async def api_auth_policy(request: Request) -> JSONResponse:
    """管理员开关密码登录：关闭前要求当前管理员已绑有通行密钥且正从可用域名访问，避免把自己锁在门外。"""
    actor = require_admin(request)
    body = await json_body(request)
    enable_pw = body.get("password_login_enabled")
    if not isinstance(enable_pw, bool):
        raise HTTPException(status_code=400, detail="password_login_enabled 必须是布尔值")

    settings = request.app.state.settings
    info = inspect_origin(request, settings)
    if not enable_pw and not info.available:
        raise HTTPException(status_code=400, detail=info.reason or "当前访问地址不支持通行密钥，不能关闭密码登录")

    updates: dict[str, Any] = {"password_login_enabled": enable_pw}
    if not enable_pw and not settings.effective_rp_id and info.rp_id:
        updates["rp_id"] = info.rp_id

    clear_pw = bool(body.get("clear_passwords")) and not enable_pw
    with request.app.state.db.session(actor) as conn:
        if not enable_pw and count_passkeys(conn, actor.user_id) == 0:
            raise HTTPException(status_code=409, detail="请先为你自己的账号绑定至少一把通行密钥，再关闭密码登录")
        try:
            admin_prefs.save_auth_prefs(settings, updates)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"配置没能保存：{exc.strerror or exc}")
        cleared = clear_all_passwords(conn) if clear_pw else 0
        if enable_pw:
            log(conn, "account", "开启了密码登录")
        elif cleared:
            log(conn, "account", f"关闭了密码登录，并清除了 {cleared} 位成员的旧密码")
        else:
            log(conn, "account", "关闭了密码登录（仅允许通行密钥）")
    return JSONResponse(
        {
            "password_login": settings.password_login_enabled,
            "rp_id": settings.effective_rp_id,
            "cleared_passwords": cleared,
        }
    )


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

VOICE_MODES = {"direct": "直接入账", "confirm": "先确认再入账"}


async def api_members_list(request: Request) -> JSONResponse:
    require_admin(request)
    now = now_cst_str()
    settings = request.app.state.settings
    pw_on = settings.password_login_enabled
    with request.app.state.db.session() as conn:
        members = conn.execute(
            """
            SELECT u.id, u.name, u.role, u.voice_mode, u.payment_aliases, u.password_hash != '' AS has_password, u.disabled_at,
                   COUNT(DISTINCT t.token_hash) AS device_count, COALESCE(MAX(t.last_seen_at), '') AS last_seen_at,
                   (SELECT COUNT(*) FROM passkeys p WHERE p.user_id = u.id) AS passkey_count
            FROM users u LEFT JOIN auth_tokens t ON t.user_id = u.id AND t.expires_at > ?
            GROUP BY u.id ORDER BY u.id
            """,
            (now,),
        ).fetchall()
        invites = conn.execute(
            """
            SELECT substr(token_hash, 1, 16) AS id, user_id, name, passkey_only, expires_at FROM invites
            WHERE expires_at > ?
            """,
            (now,),
        ).fetchall()
    return JSONResponse(
        {
            "members": [
                {
                    **dict(m),
                    "has_password": bool(pw_on and m["has_password"]),
                    "passkey_count": m["passkey_count"],
                    "payment_aliases": json.loads(m["payment_aliases"] or "[]"),
                }
                for m in members
            ],
            "invites": [{**dict(i), "passkey_only": bool(i["passkey_only"])} for i in invites],
            "auth": {
                "password_login": pw_on,
                "rp_id": settings.effective_rp_id,
                "webauthn": inspect_origin(request, settings).as_dict(),
            },
        }
    )


async def api_members_invite(request: Request) -> JSONResponse:
    """
    生成一次性登录/绑定链接：传 name 邀请新成员，传 user_id 给已有成员（绑定新通行密钥，或在开启密码登录时设/重置密码）。
    链接被用掉之前，原有的凭证和已登录设备都不受影响。发给自己的只能绑通行密钥：改自己的密码要先输旧密码。
    """
    actor = require_admin(request)
    body = await json_body(request)
    pw_on = request.app.state.settings.password_login_enabled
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
        token, expires_at = create_invite(conn, name, user_id, passkey_only=user_id == actor.user_id)
        if user_id == actor.user_id:
            log(conn, "account", "生成了新设备绑定链接")
        elif user_id:
            log(conn, "account", f"给「{name}」发了设密码链接" if pw_on else f"给「{name}」发了通行密钥绑定链接")
        else:
            log(conn, "account", f"邀请「{name}」加入")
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
    pw_on = request.app.state.settings.password_login_enabled
    admin_guard = "至少要留一位能登录的管理员" if pw_on else "至少要留一位绑好通行密钥的管理员"
    with request.app.state.db.session(actor) as conn:
        member = get_member(conn, user_id)
        name = member["name"]
        others_can_manage = has_admin(conn, except_user_id=user_id, password_login_enabled=pw_on)

        if "payment_aliases" in body:
            aliases = clean_aliases(body["payment_aliases"])
            if aliases != json.loads(member["payment_aliases"] or "[]"):
                set_aliases(conn, user_id, aliases)
                log(conn, "account", f"「{name}」的支付昵称改为：{'、'.join(aliases) or '（空）'}")

        if "role" in body and body["role"] != member["role"]:
            if body["role"] not in ROLE_NAMES:
                raise HTTPException(status_code=400, detail="role 只能是 admin 或 member")
            if body["role"] != "admin" and not others_can_manage:
                raise HTTPException(status_code=409, detail=admin_guard)
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (body["role"], user_id))
            log(conn, "account", f"把「{name}」设为{ROLE_NAMES[body['role']]}")

        if "voice_mode" in body and body["voice_mode"] != member["voice_mode"]:
            if body["voice_mode"] not in VOICE_MODES:
                raise HTTPException(status_code=400, detail="voice_mode 只能是 direct 或 confirm")
            conn.execute("UPDATE users SET voice_mode = ? WHERE id = ?", (body["voice_mode"], user_id))
            log(conn, "account", f"「{name}」的语音记账方式改为：{VOICE_MODES[body['voice_mode']]}")

        if "disabled" in body and bool(body["disabled"]) != bool(member["disabled_at"]):
            if body["disabled"] and user_id == actor.user_id:
                raise HTTPException(status_code=409, detail="不能停用自己，请让另一位管理员来操作")
            if body["disabled"] and member["role"] == "admin" and not others_can_manage:
                raise HTTPException(status_code=409, detail=admin_guard)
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
    Route("/api/v1/auth/passkey/register/begin", api_auth_passkey_register_begin, methods=["POST"]),
    Route("/api/v1/auth/passkey/register/finish", api_auth_passkey_register_finish, methods=["POST"]),
    Route("/api/v1/auth/passkey/login/begin", api_auth_passkey_login_begin, methods=["POST"]),
    Route("/api/v1/auth/passkey/login/finish", api_auth_passkey_login_finish, methods=["POST"]),
    Route("/api/v1/auth/policy", api_auth_policy, methods=["PUT"]),
    Route("/api/v1/passkeys", api_passkeys_list, methods=["GET"]),
    Route("/api/v1/passkeys/register/begin", api_passkeys_add_begin, methods=["POST"]),
    Route("/api/v1/passkeys/register/finish", api_passkeys_add_finish, methods=["POST"]),
    Route("/api/v1/passkeys/link", api_passkeys_link, methods=["POST"]),
    Route("/api/v1/passkeys/{passkey_id:int}", api_passkey_delete, methods=["DELETE"]),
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
