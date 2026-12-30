"""
登录授权（OAuth 2.1）：给 Gemini 这类填不了密钥、只会“登录后点允许”的助理用。

助理的服务器先来 /oauth/register 登记，再把人带到 /oauth/authorize；管理员点了允许，助理拿授权码去 /oauth/token 换通行证。
通行证能做的事和助理密钥一样多，见 auth.resolve_actor；助理带着它去 /mcp，见 mcp.py。在后台「AI 与助理」里停用后立刻失效。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from html import escape
from typing import Any
from urllib.parse import parse_qsl, quote, unquote_plus, urlencode, urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from app.activity import log
from app.api_common import key_owner
from app.auth import clean_member_name, create_key, hash_token, resolve_actor, time_after
from app.db import now_cst_str
from app.webauthn import public_origin

CODE_MINUTES = 5
ACCESS_HOURS = 24
# 每次续期都从头算，一直在用的助理不会断。续期时不换新的 refresh token：谷歌会同时用同一个来换，换掉就断了
REFRESH_DAYS = 90
MAX_REGISTRATIONS_PER_MINUTE = 60
MAX_WAITING_CLIENTS = 500
MAX_BODY_BYTES = 64 * 1024

AUTH_METHODS = ["none", "client_secret_post", "client_secret_basic"]
# 授权页要原样带着、点了允许再交回来的参数
AUTHORIZE_FIELDS = (
    "client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state", "scope", "resource",
)
NO_STORE = {"Cache-Control": "no-store"}

# 授权码会交给哪个网站。认得的写出来，让人一眼看出是不是自己刚才点的那个
KNOWN_SITES = (
    # googleusercontent.com 下面谁都能放网页，只认谷歌公布的这几个
    (re.compile(r"^(oauth-redirect(-sandbox|-test)?\.googleusercontent|vertexaisearch\.cloud\.google)\.com$"), "谷歌 Gemini", "Gemini"),
    (re.compile(r"(^|\.)(claude\.ai|claude\.com|anthropic\.com)$"), "Claude", "Claude"),
    (re.compile(r"(^|\.)(chatgpt|openai)\.com$"), "ChatGPT", "ChatGPT"),
    (re.compile(r"(^|\.)(grok\.com|x\.ai)$"), "Grok", "Grok"),
)
LOOPBACK = ("localhost", "127.0.0.1", "::1")


# === 告诉助理去哪儿登记、授权 ===


def resource_metadata_url(request: Request) -> str:
    """没带通行证来 /mcp 时，要在 401 里告诉它这个网址。"""
    return f"{public_origin(request, request.app.state.settings)}/.well-known/oauth-protected-resource/mcp"


def _well_known(info: dict[str, Any]) -> JSONResponse:
    # 里面没有家里的任何信息，网页版的助理也要能读。内容跟着访问的网址变，不能让浏览器和 CDN 存着旧的
    return JSONResponse(info, headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"})


async def resource_metadata(request: Request) -> JSONResponse:
    origin = public_origin(request, request.app.state.settings)
    return _well_known(
        {
            "resource": f"{origin}/mcp",
            "authorization_servers": [origin],
            "bearer_methods_supported": ["header"],
            "resource_name": "柴米家庭账本",
        }
    )


async def server_metadata(request: Request) -> JSONResponse:
    origin = public_origin(request, request.app.state.settings)
    return _well_known(
        {
            "issuer": origin,
            "authorization_endpoint": f"{origin}/oauth/authorize",
            "token_endpoint": f"{origin}/oauth/token",
            "registration_endpoint": f"{origin}/oauth/register",
            "revocation_endpoint": f"{origin}/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": AUTH_METHODS,
            "revocation_endpoint_auth_methods_supported": AUTH_METHODS,
            "authorization_response_iss_parameter_supported": True,
        }
    )


# === 读请求 ===


async def read_body(request: Request, limit: int) -> bytes:
    """边收边数，超过就不收了：这几个地址不用登录就能访问，不能让人塞个几百兆进来。"""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(status_code=413, detail="内容太大了")
    return bytes(data)


async def _read_form(request: Request) -> dict[str, str]:
    raw = await read_body(request, MAX_BODY_BYTES)
    return dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))


def _refuse(status: int, error: str, why: str, **headers: str) -> JSONResponse:
    """这几个地址是助理的程序来访问的，出错要按 OAuth 规定的写法说。"""
    return JSONResponse({"error": error, "error_description": why}, status_code=status, headers={**NO_STORE, **headers})


# === 登记 ===

_registered_at: list[float] = []


def _is_loopback(url: Any) -> bool:
    return url.scheme == "http" and url.hostname in LOOPBACK


def _is_redirect_uri(value: Any) -> bool:
    """只收 https 网址和本机程序的地址。"""
    if not isinstance(value, str) or len(value) > 500 or not re.fullmatch(r"[!-~]+", value) or re.search(r"[\"'<>\\#]", value):
        return False
    try:
        url = urlsplit(value)
        _ = url.port
    except ValueError:
        return False
    return bool(url.hostname) and url.username is None and (url.scheme == "https" or _is_loopback(url))


def _redirect_matches(client: sqlite3.Row, value: str) -> bool:
    """必须和登记的一模一样。本机程序每次用的端口不同，不比端口。"""
    registered = json.loads(client["redirect_uris"])
    if value in registered:
        return True
    if not _is_redirect_uri(value) or not _is_loopback(urlsplit(value)):
        return False

    def without_port(text: str) -> tuple[str | None, str, str]:
        url = urlsplit(text)
        return url.hostname, url.path, url.query

    return any(_is_loopback(urlsplit(r)) and without_port(r) == without_port(value) for r in registered)


async def register(request: Request) -> JSONResponse:
    now = time.monotonic()
    _registered_at[:] = [t for t in _registered_at if t > now - 60]
    if len(_registered_at) >= MAX_REGISTRATIONS_PER_MINUTE:
        return _refuse(429, "temporarily_unavailable", "登记得太频繁了，请稍后再试", **{"Retry-After": "60"})
    _registered_at.append(now)
    try:
        body = json.loads(await read_body(request, MAX_BODY_BYTES))
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        return _refuse(400, "invalid_client_metadata", "请求体要是 JSON 对象")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= 20 or not all(_is_redirect_uri(u) for u in uris):
        return _refuse(400, "invalid_redirect_uri", "redirect_uris 要是 https 网址或本机地址")
    method = body.get("token_endpoint_auth_method") or "client_secret_basic"
    if method not in AUTH_METHODS:
        return _refuse(400, "invalid_client_metadata", "不支持这种 token_endpoint_auth_method")
    name = "".join(c for c in str(body.get("client_name") or "") if c.isprintable()).strip()[:60] or "没有写名字的助理"
    client_id = secrets.token_urlsafe(18)
    secret = "" if method == "none" else secrets.token_urlsafe(32)
    with request.app.state.db.session() as conn:
        # 谁都能来登记，没有人点过允许的不能一直攒着
        conn.execute("DELETE FROM oauth_clients WHERE approved_at = '' AND created_at < ?", (time_after(days=-1),))
        conn.execute(
            """
            DELETE FROM oauth_clients WHERE approved_at = '' AND rowid NOT IN (
                SELECT rowid FROM oauth_clients WHERE approved_at = '' ORDER BY rowid DESC LIMIT ?
            )
            """,
            (MAX_WAITING_CLIENTS - 1,),
        )
        conn.execute(
            "INSERT INTO oauth_clients (id, name, secret_hash, redirect_uris, created_at) VALUES (?, ?, ?, ?, ?)",
            (client_id, name, hash_token(secret) if secret else "", json.dumps(uris), now_cst_str()),
        )
    return JSONResponse(
        {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            **({"client_secret": secret, "client_secret_expires_at": 0} if secret else {}),
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": method,
        },
        status_code=201,
        headers=NO_STORE,
    )


# === 授权页 ===


def _page(title: str, body: str, status: int = 200, goto: str = "") -> HTMLResponse:
    """用登录页的样式。goto 是打开后马上自动去的网址。填进来的文字都要先 escape。"""
    refresh = f'<meta http-equiv="refresh" content="0;url={escape(goto)}" />' if goto else ""
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="robots" content="noindex" />
  {refresh}
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <title>{escape(title)} · 柴米</title>
  <link rel="stylesheet" href="/styles.css" />
</head>
<body>
  <main class="auth-screen">
    <div class="auth-card">
      <div class="auth-brand-mark"><img src="/icon-192.png" alt="" width="56" height="56" /></div>
      <div class="auth-eyebrow">CHAIMI · 接入助理</div>
      <h1>{escape(title)}</h1>
      {body}
    </div>
  </main>
</body>
</html>""",
        status_code=status,
        headers=NO_STORE,
    )


def _say(title: str, text: str, status: int) -> HTMLResponse:
    return _page(title, f'<p class="auth-sub">{escape(text)}</p><a class="btn-outline full-width" href="/">回到账本</a>', status)


def _hand_back(request: Request, params: dict[str, str], **answer: str) -> HTMLResponse:
    """
    把结果交回助理的网站。

    不能直接用 303：浏览器会拿授权页的 form-action 检查后面的每一跳，谷歌收到后还要再跳到自己的另一个网址，
    会被拦下来，页面停着不动。
    """
    if params["state"]:
        answer["state"] = params["state"]
    answer["iss"] = public_origin(request, request.app.state.settings)
    uri = params["redirect_uri"]
    url = f"{uri}{'&' if '?' in uri else '?'}{urlencode(answer)}"
    body = f'<p class="auth-sub">没有自动跳转的话，<a href="{escape(url)}">点这里继续</a></p>'
    return _page("正在回到助理那边…", body, goto=url)


def _resource_is_mine(request: Request, resource: str) -> bool:
    """助理说明它要访问的是哪儿。有的写全 /mcp，有的只写域名。"""
    mine = urlsplit(public_origin(request, request.app.state.settings))
    try:
        url = urlsplit(resource)
        return (url.hostname, url.path.rstrip("/")) in ((mine.hostname, ""), (mine.hostname, "/mcp"))
    except ValueError:
        return False


def _find_client(conn: sqlite3.Connection, client_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM oauth_clients WHERE id = ?", (client_id,)).fetchone()


def _consent_form(
    client: sqlite3.Row, params: dict[str, str], members: list[sqlite3.Row], owners: dict[str, int | None], name: str,
    user_id: int, problem: str = "",
) -> HTMLResponse:
    host = urlsplit(params["redirect_uri"]).hostname or ""
    site = next(((label, short) for pattern, label, short in KNOWN_SITES if pattern.search(host)), None)
    if site:
        where = f'<p class="hint-text consent-site">授权会交给 <strong>{escape(host)}</strong>（{site[0]}）</p>'
    else:
        who = "这是运行在你这台设备上的程序。" if host in LOOPBACK else "这不是柴米认识的助理网站，名字也可能是冒充的。"
        where = f"""<div class="auth-notice"><strong>授权会交给 {escape(host)}</strong><br />
          {who}如果不是你自己刚刚在助理里点的连接，请选「不允许」。</div>"""
    name = name or (site[1] if site else client["name"][:20])
    if not problem and owners.get(name) in {m["id"] for m in members}:
        user_id = owners[name]  # 多半是重新连接，还记给原来那个人
    again = f'<p class="hint-text">已经接入的有：{escape("、".join(owners))}。填同一个名字，就算它重新连接</p>' if owners else ""
    options = "".join(
        f'<option value="{m["id"]}"{" selected" if m["id"] == user_id else ""}>{escape(m["name"])}</option>' for m in members
    )
    hidden = "".join(f'<input type="hidden" name="{k}" value="{escape(v)}" />' for k, v in params.items())
    alert = f'<div class="form-error" role="alert">{escape(problem)}</div>' if problem else ""
    return _page(
        f"允许「{client['name']}」连接吗",
        f"""
      <p class="auth-sub">允许后，它能记账、改账、查账、核对和识别截图，碰不到成员、密码、备份和设置。随时可以在管理后台停用。</p>
      {where}
      <form method="post" action="/oauth/authorize" class="consent-form">
        {hidden}
        <div class="field-group">
          <label for="name">给它起个名字，操作记录里会用</label>
          <input id="name" name="name" type="text" value="{escape(name)}" maxlength="20" autocomplete="off" required />
          {again}
        </div>
        <div class="field-group">
          <label for="user_id">没说是谁花的，记给</label>
          <select id="user_id" name="user_id">{options}</select>
        </div>
        {alert}
        <button class="btn-primary full-width" name="decision" value="allow">允许</button>
        <button class="btn-outline full-width mt-8" name="decision" value="deny" formnovalidate>不允许</button>
      </form>""",
        400 if problem else 200,
    )


def _from_own_page(request: Request) -> bool:
    """“允许”只能是人在授权页上点的，别的网站替他提交的不算。"""
    if site := request.headers.get("Sec-Fetch-Site"):
        return site == "same-origin"
    return urlsplit(request.headers.get("Origin", "")).netloc == request.headers.get("Host")


async def authorize(request: Request) -> Response:
    """GET 打开授权页，POST 是点了允许或不允许。"""
    deciding = request.method == "POST"
    form = await _read_form(request) if deciding else dict(request.query_params)
    params = {k: form.get(k, "") for k in AUTHORIZE_FIELDS}
    db = request.app.state.db
    with db.session() as conn:
        client = _find_client(conn, params["client_id"])
    # 这两样不对，说明来路不明，绝不能跳到它给的网址去
    if not client:
        return _say("连接不上", "柴米不认识这个助理的登记信息，可能是太久没用过期了。请在助理那边把柴米删掉，重新添加一次。", 400)
    if not _redirect_matches(client, params["redirect_uri"]):
        return _say("连接不上", "助理给的返回地址和它登记的不一样，为安全起见没有继续。请在助理那边把柴米删掉，重新添加一次。", 400)

    actor = resolve_actor(request, db)
    if not actor or actor.kind != "user":
        if deciding:
            return _say("登录已经过期", "请回到助理那边，重新点一次连接。", 401)
        return RedirectResponse(f"/?next={quote(f'/oauth/authorize?{request.url.query}', safe='')}", 303, headers=NO_STORE)
    if not actor.is_admin:
        return _say("要管理员才能接入", f"现在登录的是「{actor.name}」。请管理员在自己的设备上，从助理那边点连接。", 403)
    if deciding and not _from_own_page(request):
        return _say("没有接入", "这次提交不是从柴米的授权页来的，已经拦下。请回到助理那边，重新点一次连接。", 403)

    if params["response_type"] != "code":
        return _hand_back(request, params, error="unsupported_response_type")
    if params["code_challenge_method"] != "S256" or not re.fullmatch(r"[\w-]{43}", params["code_challenge"], re.ASCII):
        return _hand_back(request, params, error="invalid_request", error_description="PKCE with S256 is required")
    if params["resource"] and not _resource_is_mine(request, params["resource"]):
        return _hand_back(request, params, error="invalid_target")
    if deciding and form.get("decision") != "allow":
        return _hand_back(request, params, error="access_denied")

    with db.session() as conn:
        members = conn.execute("SELECT id, name FROM users WHERE disabled_at = '' ORDER BY id").fetchall()
        owners = {
            r["name"]: r["user_id"]
            for r in conn.execute("SELECT name, user_id FROM access_keys WHERE origin = 'oauth' AND revoked_at = '' ORDER BY id")
        }
    if not deciding:
        return _consent_form(client, params, members, owners, "", actor.user_id)

    code = "jz_c_" + secrets.token_urlsafe(32)
    try:
        with db.session(actor) as conn:
            name, user_id = clean_member_name(form.get("name")), key_owner(conn, "assistant", form.get("user_id"))
            key = conn.execute(
                "SELECT id FROM access_keys WHERE origin = 'oauth' AND name = ? AND revoked_at = ''", (name,)
            ).fetchone()
            if key:  # 重新连接，还是原来那个助理
                key_id = key["id"]
                conn.execute("UPDATE access_keys SET user_id = ? WHERE id = ?", (user_id, key_id))
            else:  # 它用通行证，不用密钥，所以密钥原文不要了
                key_id, _ = create_key(conn, "assistant", name, user_id, origin="oauth")
            conn.execute("UPDATE oauth_clients SET approved_at = ? WHERE id = ?", (now_cst_str(), client["id"]))
            conn.execute(
                """
                INSERT INTO oauth_codes (code_hash, client_id, key_id, redirect_uri, challenge, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    hash_token(code), client["id"], key_id, params["redirect_uri"], params["code_challenge"],
                    time_after(minutes=CODE_MINUTES),
                ),
            )
            log(conn, "account", f"允许助理「{name}」用登录授权接入")
    except HTTPException as exc:
        chosen = int(form["user_id"]) if form.get("user_id", "").isdecimal() else actor.user_id
        return _consent_form(client, params, members, owners, form.get("name", ""), chosen, str(exc.detail))
    return _hand_back(request, params, code=code)


# === 换通行证 ===


def _identify(request: Request, form: dict[str, str], conn: sqlite3.Connection) -> sqlite3.Row | None:
    """是哪个登记过的助理。登记时给过密钥的，每次都要出示。"""
    client_id, secret = form.get("client_id", ""), form.get("client_secret", "")
    kind, _, encoded = request.headers.get("Authorization", "").partition(" ")
    if kind.lower() == "basic":
        try:
            client_id, _, secret = base64.b64decode(encoded, validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return None
        client_id, secret = unquote_plus(client_id), unquote_plus(secret)
    client = _find_client(conn, client_id)
    if client and client["secret_hash"] and not hmac.compare_digest(client["secret_hash"], hash_token(secret)):
        return None
    return client


def _add_token(conn: sqlite3.Connection, kind: str, grant: sqlite3.Row, expires_at: str) -> str:
    raw = f"jz_{kind[0]}t_" + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO oauth_tokens (token_hash, kind, client_id, key_id, code_hash, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (hash_token(raw), kind, grant["client_id"], grant["key_id"], grant["code_hash"], expires_at),
    )
    return raw


def _redeem(conn: sqlite3.Connection, client: sqlite3.Row, form: dict[str, str]) -> str:
    """用授权码换 refresh token。换不了返回空的。"""
    code = conn.execute(
        """
        SELECT c.* FROM oauth_codes c JOIN access_keys k ON k.id = c.key_id
        WHERE c.code_hash = ? AND c.client_id = ? AND k.revoked_at = ''
        """,
        (hash_token(form.get("code", "")), client["id"]),
    ).fetchone()
    if not code:
        return ""
    if code["used_at"]:  # 同一个码来第二次，说明漏给了别人：第一次换出去的也一起作废
        conn.execute("DELETE FROM oauth_tokens WHERE code_hash = ?", (code["code_hash"],))
        return ""
    verifier = form.get("code_verifier", "")
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    if (
        code["expires_at"] <= now_cst_str()
        or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
        or not hmac.compare_digest(challenge, code["challenge"])
        or form.get("redirect_uri", "") != code["redirect_uri"]
    ):
        return ""
    conn.execute("UPDATE oauth_codes SET used_at = ? WHERE code_hash = ?", (now_cst_str(), code["code_hash"]))
    return _add_token(conn, "refresh", code, time_after(days=REFRESH_DAYS))


async def token(request: Request) -> JSONResponse:
    form = await _read_form(request)
    grant_type = form.get("grant_type")
    with request.app.state.db.session() as conn:
        client = _identify(request, form, conn)
        if not client:
            return _refuse(401, "invalid_client", "助理的登记信息不对，请重新添加", **{"WWW-Authenticate": "Basic"})
        if form.get("resource") and not _resource_is_mine(request, form["resource"]):
            return _refuse(400, "invalid_target", "resource 不是这里的地址")
        if grant_type not in ("authorization_code", "refresh_token"):
            return _refuse(400, "unsupported_grant_type", "不支持这种 grant_type")
        # 授权码多留一会儿，才认得出是不是被人用了第二次
        conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (time_after(days=-1),))
        conn.execute("DELETE FROM oauth_tokens WHERE expires_at <= ?", (now_cst_str(),))
        refresh = _redeem(conn, client, form) if grant_type == "authorization_code" else form.get("refresh_token", "")
        grant = conn.execute(
            """
            SELECT t.* FROM oauth_tokens t JOIN access_keys k ON k.id = t.key_id
            WHERE t.token_hash = ? AND t.kind = 'refresh' AND t.client_id = ? AND k.revoked_at = ''
            """,
            (hash_token(refresh), client["id"]),
        ).fetchone()
        if not grant:
            return _refuse(400, "invalid_grant", "授权已经失效，请重新连接")
        conn.execute(
            "UPDATE oauth_tokens SET expires_at = ? WHERE token_hash = ?", (time_after(days=REFRESH_DAYS), grant["token_hash"])
        )
        access = _add_token(conn, "access", grant, time_after(hours=ACCESS_HOURS))
    return JSONResponse(
        {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_HOURS * 3600, "refresh_token": refresh},
        headers={**NO_STORE, "Pragma": "no-cache"},
    )


async def revoke(request: Request) -> JSONResponse:
    """人在助理那边断开连接时，助理来说一声。"""
    form = await _read_form(request)
    with request.app.state.db.session() as conn:
        client = _identify(request, form, conn)
        if not client:
            return _refuse(401, "invalid_client", "助理的登记信息不对", **{"WWW-Authenticate": "Basic"})
        conn.execute(
            "DELETE FROM oauth_tokens WHERE code_hash = (SELECT code_hash FROM oauth_tokens WHERE token_hash = ? AND client_id = ?)",
            (hash_token(form.get("token", "")), client["id"]),
        )
    return JSONResponse({}, headers=NO_STORE)


ROUTES = [
    # 有的助理把 /mcp 接在后面找，两处都放一份
    *(Route(f"/.well-known/oauth-protected-resource{p}", resource_metadata, methods=["GET"]) for p in ("", "/mcp")),
    *(Route(f"/.well-known/oauth-authorization-server{p}", server_metadata, methods=["GET"]) for p in ("", "/mcp")),
    Route("/oauth/register", register, methods=["POST"]),
    Route("/oauth/authorize", authorize, methods=["GET", "POST"]),
    Route("/oauth/token", token, methods=["POST"]),
    Route("/oauth/revoke", revoke, methods=["POST"]),
]
