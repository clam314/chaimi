"""
身份与凭证：通行密钥、成员密码、设备登录、一次性链接、访问密钥，以及登录防爆破。

所有凭证只在生成的那一刻能看到原文，库里一律只存哈希。接口在 api_accounts.py，权限检查在 api_common.py，助理的登录授权在 oauth.py。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import unquote

from starlette.exceptions import HTTPException
from starlette.requests import Request

from app.config import Settings
from app.db import CST, Database, now_cst_str
from app.ledger import is_generic_merchant
from app.webauthn import StoredPasskey, VerifiedRegistration, b64u_decode, b64u_encode

COOKIE_NAME = "jz_token"
SESSION_DAYS = 400
INVITE_HOURS = 24
# “最近使用时间”精确到这个程度就够用，没必要每个请求都写一次库
SEEN_INTERVAL_MINUTES = 10

KEY_SCOPES = {"assistant": "AI 助理", "backup": "备份下载"}


@dataclass(frozen=True)
class Actor:
    """一次操作的发起者：成员本人、拿着访问密钥的程序，或后台任务与脚本。"""

    kind: str  # user | assistant | backup | system
    name: str  # 操作记录里显示的名字：成员名或密钥名
    ref_id: int | None = None  # 成员 ID 或密钥 ID
    user_id: int = 0  # 记账时没指明成员，就记在谁名下
    user_name: str = ""
    role: str = "member"  # admin | member，只对 user 有意义
    session_id: str = ""  # 当前这台设备的编号

    @property
    def is_admin(self) -> bool:
        return self.kind == "user" and self.role == "admin"


def time_after(**delta: int) -> str:
    return (datetime.now(CST) + timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# === 密码 ===

# OWASP 给出的等效强度组合之一。选它是因为单次只占 16MB 内存，小 NAS 也跑得动
_SCRYPT_COST = (2**14, 8, 5)
# 每次约 0.1 秒纯计算。放在单独的线程里，且最多同时算两个：有人狂试密码时，家人记账不受影响
_password_threads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="password")

MIN_PASSWORD_LENGTH = 8
_COMMON_PASSWORDS = {
    "password", "passw0rd", "password1", "qwertyui", "qwertyuiop", "qwer1234", "1q2w3e4r", "1qaz2wsx", "abc12345",
    "abcd1234", "a1234567", "a12345678", "aa123456", "asdfghjkl", "iloveyou", "woaini1314", "woaini520", "5201314520",
    "11223344", "12341234", "123123123", "1234567890", "0987654321", "88886666", "66668888",
}


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # 中文输入法容易打出全角字母数字，统一成半角再算，免得“明明没错却登不上”
    text = unicodedata.normalize("NFKC", password).encode("utf-8")
    return hashlib.scrypt(text, salt=salt, n=n, r=r, p=p, dklen=32)


def _encode_hash(salt: bytes, digest: bytes) -> str:
    n, r, p = _SCRYPT_COST
    return "$".join(["scrypt", str(n), str(r), str(p), *(base64.b64encode(x).decode() for x in (salt, digest))])


# 名字不存在或没设密码时也照样算一遍，否则从响应快慢就能试出家里有谁
_NO_PASSWORD = _encode_hash(bytes(16), bytes(32))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return _encode_hash(salt, _scrypt(password, salt, *_SCRYPT_COST))


def verify_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = (stored or _NO_PASSWORD).split("$")
    actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
    return hmac.compare_digest(actual, base64.b64decode(digest))


async def in_password_thread(fn: Any, *args: str) -> Any:
    return await asyncio.get_running_loop().run_in_executor(_password_threads, fn, *args)


def check_new_password(password: Any, name: str) -> str:
    """登录页暴露在公网，太好猜的密码等于没有。返回可用的密码，不合格抛 400。"""
    text = password if isinstance(password, str) else ""
    plain = unicodedata.normalize("NFKC", text).casefold()
    if len(plain) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"密码至少 {MIN_PASSWORD_LENGTH} 位")
    if len(plain) > 128:
        raise HTTPException(status_code=400, detail="密码太长了，请控制在 128 位以内")
    steps = {ord(b) - ord(a) for a, b in zip(plain, plain[1:])}
    if steps in ({0}, {1}, {-1}) or plain in _COMMON_PASSWORDS:
        raise HTTPException(status_code=400, detail="这个密码太常见，很容易被猜到，请换一个")
    if len(plain.replace(name.casefold(), "")) < 6:
        raise HTTPException(status_code=400, detail="密码不要只在名字后面加几位数字，请换一个")
    return text


# === 登录防爆破 ===


def _parse_ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(text.strip().split("%")[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def client_source(request: Request) -> str:
    """
    请求来自哪里，用于只限制连续输错的那一方。

    直连方是内网地址时，多半是同机的反向代理或 Docker 网关，真实来源取它们追加在最右边的那个地址；
    直连方是公网地址时，X-Forwarded-For 由对方随便填，不能信。
    IPv6 一户人家分到的是一整段地址，按 /64 归为同一来源，否则换个尾号就能绕过。
    """
    peer = _parse_ip(request.client.host if request.client else "")
    if peer is None or not peer.is_global:
        peer = _parse_ip(request.headers.get("X-Forwarded-For", "").rsplit(",", 1)[-1]) or peer
    if peer is None:
        return "unknown"
    return str(ipaddress.ip_network(f"{peer}/64", strict=False)) if peer.version == 6 else str(peer)


class LoginThrottle:
    """
    按来源限制：同一来源连续错 5 次后锁定，每再错一次锁定时间翻倍，最长 6 小时；24 小时没有失败则清零。

    别处的家人不受影响；已经登录的设备不走这里，任何时候都不会被锁在外面。
    """

    FREE_ATTEMPTS = 5
    MAX_LOCK_SECONDS = 6 * 3600
    RESET_AFTER_SECONDS = 24 * 3600
    MAX_TRACKED = 5000

    def __init__(self) -> None:
        self._attempts: dict[str, tuple[int, float]] = {}  # 来源 -> (连续失败次数, 最近一次的时间)

    def begin(self, source: str) -> None:
        """每次验证之前调用：先记一次失败，验证通过再清零，否则同时发一百个请求就能绕过次数限制。"""
        now = time.monotonic()
        count, last = self._attempts.pop(source, (0, now))
        if now - last > self.RESET_AFTER_SECONDS:
            count = 0
        wait = 0.0
        if count >= self.FREE_ATTEMPTS:
            wait = last + min(60 * 2 ** min(count - self.FREE_ATTEMPTS, 20), self.MAX_LOCK_SECONDS) - now
        self._attempts[source] = (count, last) if wait > 0 else (count + 1, now)
        while len(self._attempts) > self.MAX_TRACKED:
            self._attempts.pop(next(iter(self._attempts)))  # 最久没动静的先丢
        if wait > 0:
            raise HTTPException(status_code=429, detail=f"输错次数过多，请 {max(1, round(wait / 60))} 分钟后再试")

    def success(self, source: str) -> None:
        self._attempts.pop(source, None)


# === 成员 ===


def _same_name(a: Any, b: Any) -> bool:
    """忽略大小写、全半角与首尾空格，登录时不用纠结这些。"""
    x, y = (unicodedata.normalize("NFKC", str(v or "")).strip().casefold() for v in (a, b))
    return x == y


def clean_member_name(raw: Any) -> str:
    name = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(raw or ""))).strip()
    if not 1 <= len(name) <= 20:
        raise HTTPException(status_code=400, detail="名字请填 1 到 20 个字")
    return name


def find_member(conn: sqlite3.Connection, name: Any, by_alias: bool = False) -> sqlite3.Row | None:
    """
    by_alias：名字对不上时再看支付昵称。改名后旧名字留在昵称里，助理和旧账单文件说旧名字也认得。
    几个人共有的昵称（如“老婆”）分不清是谁，不算数。登录只认名字，不用这个。
    """
    rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    found = next((r for r in rows if _same_name(r["name"], name)), None)
    if found or not by_alias:
        return found
    hits = [r for r in rows if any(_same_name(a, name) for a in json.loads(r["payment_aliases"] or "[]"))]
    return hits[0] if len(hits) == 1 else None


def get_member(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="成员不存在")
    return row


def create_member(conn: sqlite3.Connection, name: str, webauthn_handle: bytes = b"") -> int:
    if find_member(conn, name):
        raise HTTPException(status_code=409, detail=f"已经有叫「{name}」的成员了")
    handle = b64u_encode(webauthn_handle or secrets.token_bytes(16))
    return conn.execute(
        "INSERT INTO users (name, payment_aliases, webauthn_id, created_at) VALUES (?, ?, ?, ?)",
        (name, json.dumps([name], ensure_ascii=False), handle, now_cst_str()),
    ).lastrowid


def member_webauthn_handle(conn: sqlite3.Connection, user_id: int) -> bytes:
    """每个成员固定不变的随机二进制标识，放进设备钥匙串的 userHandle，改名也不会变。"""
    row = get_member(conn, user_id)
    if row["webauthn_id"]:
        return b64u_decode(row["webauthn_id"])
    raw = secrets.token_bytes(16)
    conn.execute("UPDATE users SET webauthn_id = ? WHERE id = ?", (b64u_encode(raw), user_id))
    return raw


def clean_aliases(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="payment_aliases 必须是数组")
    names = [re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(x))).strip() for x in raw]
    names = list(dict.fromkeys(n for n in names if n))
    if len(names) > 20 or any(len(n) > 30 for n in names):
        raise HTTPException(status_code=400, detail="支付昵称最多 20 个，每个不超过 30 字")
    for n in names:
        if is_generic_merchant(n):
            raise HTTPException(status_code=400, detail=f"「{n}」是平台或支付方式，不是人的昵称")
    return names


def set_aliases(conn: sqlite3.Connection, user_id: int, aliases: list[str]) -> None:
    conn.execute(
        "UPDATE users SET payment_aliases = ? WHERE id = ?", (json.dumps(aliases, ensure_ascii=False), user_id)
    )


def rename_member(conn: sqlite3.Connection, user_id: int, name: str) -> None:
    """改名。账单和登录设备都跟着人走，不受影响；旧名字留作支付昵称。"""
    member, other = get_member(conn, user_id), find_member(conn, name)
    if other and other["id"] != user_id:
        raise HTTPException(status_code=409, detail=f"已经有叫「{name}」的成员了")
    conn.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))
    conn.execute("UPDATE invites SET name = ? WHERE user_id = ?", (name, user_id))
    set_aliases(conn, user_id, list(dict.fromkeys([*json.loads(member["payment_aliases"] or "[]"), member["name"]])))


def set_disabled(conn: sqlite3.Connection, user_id: int, disabled: bool) -> None:
    """停用后登录不了、不能再记到 TA 名下，已经记的账照旧。密码留着，恢复后还能用。"""
    conn.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (now_cst_str() if disabled else "", user_id))
    if disabled:
        conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
        conn.execute("UPDATE access_keys SET user_id = NULL WHERE user_id = ?", (user_id,))


def set_password(conn: sqlite3.Connection, user_id: int, password_hash: str, keep_session: str = "") -> int:
    """
    写入新密码，返回因此下线的设备数。

    改密码会让其他设备全部退出；第一次设密码不会，那些设备本来就是升级前登录好的。
    """
    had_password = get_member(conn, user_id)["password_hash"] != ""
    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))
    conn.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
    return revoke_sessions(conn, user_id, keep=keep_session) if had_password else 0


def has_admin(conn: sqlite3.Connection, except_user_id: int = 0, *, password_login_enabled: bool = True) -> bool:
    """有没有能登录的管理员（通行密钥始终有效；密码仅在开启密码登录时算数）。没有时才开放首次设置。"""
    row = conn.execute(
        """
        SELECT 1 FROM users u
        WHERE u.role = 'admin' AND u.disabled_at = '' AND u.id != ?
          AND (
              (? AND u.password_hash != '')
              OR EXISTS (SELECT 1 FROM passkeys p WHERE p.user_id = u.id)
          )
        """,
        (except_user_id, 1 if password_login_enabled else 0),
    ).fetchone()
    return row is not None


def clear_all_passwords(conn: sqlite3.Connection) -> int:
    return conn.execute("UPDATE users SET password_hash = '' WHERE password_hash != ''").rowcount


# === 通行密钥（Passkey） ===


def count_passkeys(conn: sqlite3.Connection, user_id: int | None = None) -> int:
    if user_id is None:
        return conn.execute(
            "SELECT COUNT(*) FROM passkeys p JOIN users u ON u.id = p.user_id WHERE u.disabled_at = ''"
        ).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM passkeys WHERE user_id = ?", (user_id,)).fetchone()[0]


def user_credential_ids(conn: sqlite3.Connection, user_id: int) -> list[str]:
    rows = conn.execute("SELECT credential_id FROM passkeys WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    return [r["credential_id"] for r in rows]


def add_passkey(conn: sqlite3.Connection, user_id: int, reg: VerifiedRegistration) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM passkeys WHERE credential_id = ?", (reg.credential_id,)).fetchone():
        raise HTTPException(status_code=409, detail="这把通行密钥已经绑定过了")
    now = now_cst_str()
    cur = conn.execute(
        """
        INSERT INTO passkeys (user_id, credential_id, public_key, alg, sign_count, transports, label, backed_up, last_used_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            reg.credential_id,
            reg.public_key,
            reg.alg,
            reg.sign_count,
            json.dumps(reg.transports, ensure_ascii=False),
            reg.label[:60],
            1 if reg.backed_up else 0,
            now,
            now,
        ),
    )
    return {
        "id": cur.lastrowid,
        "user_id": user_id,
        "label": reg.label[:60],
        "backed_up": reg.backed_up,
        "last_used_at": now,
        "created_at": now,
    }


def list_passkeys(conn: sqlite3.Connection, user_id: int | None = None) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.id, p.user_id, p.label, p.backed_up, p.last_used_at, p.created_at, u.name AS user_name
        FROM passkeys p JOIN users u ON u.id = p.user_id
        WHERE ? IS NULL OR p.user_id = ?
        ORDER BY MAX(p.last_used_at, p.created_at) DESC, p.id DESC
        """,
        (user_id, user_id),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "user_id": r["user_id"],
            "user_name": r["user_name"],
            "label": r["label"] or "通行密钥",
            "backed_up": bool(r["backed_up"]),
            "last_used_at": r["last_used_at"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def find_stored_passkey(conn: sqlite3.Connection, credential_id: str) -> tuple[StoredPasskey, sqlite3.Row] | None:
    row = conn.execute("SELECT * FROM passkeys WHERE credential_id = ?", (credential_id,)).fetchone()
    if not row:
        return None
    member = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
    if not member:
        return None
    handle = b64u_decode(member["webauthn_id"]) if member["webauthn_id"] else b""
    stored = StoredPasskey(
        id=row["id"],
        user_id=row["user_id"],
        credential_id=row["credential_id"],
        public_key=bytes(row["public_key"]),
        alg=row["alg"],
        sign_count=row["sign_count"],
        user_handle=handle,
    )
    return stored, member


def touch_passkey(conn: sqlite3.Connection, passkey_id: int, new_sign_count: int, backed_up: bool) -> None:
    conn.execute(
        "UPDATE passkeys SET sign_count = ?, backed_up = ?, last_used_at = ? WHERE id = ?",
        (new_sign_count, 1 if backed_up else 0, now_cst_str(), passkey_id),
    )


def revoke_passkeys(conn: sqlite3.Connection, user_id: int, only_id: int = 0) -> int:
    return conn.execute(
        "DELETE FROM passkeys WHERE user_id = ? AND (? = 0 OR id = ?)",
        (user_id, only_id, only_id),
    ).rowcount


# === 设备 ===


def describe_device(user_agent: str, home_screen: bool = False) -> str:
    """把 User-Agent 变成人能认出来的设备名，如“iPhone · 主屏幕”。"""

    def first(*pairs: tuple[str, str]) -> str:
        return next((name for mark, name in pairs if mark in user_agent), "")

    platform = first(
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "安卓手机"), ("Macintosh", "Mac"),
        ("Windows", "Windows 电脑"), ("Linux", "Linux 电脑"),
    )
    browser = first(
        ("MicroMessenger", "微信"), ("Edg", "Edge"), ("FxiOS", "Firefox"), ("Firefox", "Firefox"),
        ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari/", "Safari"),
    )
    return " · ".join(x for x in (platform or "未知设备", "主屏幕" if home_screen else browser) if x)


def create_session(conn: sqlite3.Connection, user_id: int, device: str) -> str:
    raw, now = "jz_u_" + secrets.token_urlsafe(32), now_cst_str()
    conn.execute(
        """
        INSERT INTO auth_tokens (token_hash, user_id, device_label, last_seen_at, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (hash_token(raw), user_id, device[:60], now, time_after(days=SESSION_DAYS), now),
    )
    return raw


def list_devices(conn: sqlite3.Connection, user_id: int | None = None) -> list[dict[str, Any]]:
    """登录着的设备，最近用过的在前。user_id 为空时列出所有人的。"""
    rows = conn.execute(
        """
        SELECT t.*, u.name AS user_name FROM auth_tokens t JOIN users u ON u.id = t.user_id
        WHERE t.expires_at > ? AND (? IS NULL OR t.user_id = ?)
        ORDER BY MAX(t.last_seen_at, t.created_at) DESC
        """,
        (now_cst_str(), user_id, user_id),
    ).fetchall()
    return [
        {
            "id": r["token_hash"][:16],
            "user_id": r["user_id"],
            "user_name": r["user_name"],
            # 旧版直接存了 User-Agent 原文
            "device": describe_device(r["device_label"]) if "/" in r["device_label"] else r["device_label"] or "未知设备",
            "last_seen_at": r["last_seen_at"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def revoke_sessions(conn: sqlite3.Connection, user_id: int, only: str = "", keep: str = "") -> int:
    """让成员的设备下线：only 指定某一台；keep 保留某一台，其余全部退出。"""
    return conn.execute(
        """
        DELETE FROM auth_tokens
        WHERE user_id = ? AND (? = '' OR substr(token_hash, 1, 16) = ?) AND substr(token_hash, 1, 16) != ?
        """,
        (user_id, only, only, keep),
    ).rowcount


# === 一次性链接：邀请新成员、替成员绑定通行密钥或重设密码、给自己的另一台设备绑定，都是同一种链接 ===


def create_invite(
    conn: sqlite3.Connection, name: str, user_id: int | None, passkey_only: bool = False
) -> tuple[str, str]:
    """
    返回 (链接里的一次性口令, 过期时间)。同一个人只有最新的一个有效。

    passkey_only：发给自己的链接只能绑通行密钥，不能设密码。否则拿到一台登录着的手机，不用旧密码就能改密码。
    """
    raw, expires, now = "jz_i_" + secrets.token_urlsafe(24), time_after(hours=INVITE_HOURS), now_cst_str()
    conn.execute("DELETE FROM invites WHERE expires_at <= ? OR name = ? OR user_id = ?", (now, name, user_id))
    conn.execute(
        "INSERT INTO invites (token_hash, user_id, name, passkey_only, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (hash_token(raw), user_id, name, 1 if passkey_only else 0, expires, now),
    )
    return raw, expires


def get_invite(conn: sqlite3.Connection, raw: Any) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM invites WHERE token_hash = ? AND expires_at > ?", (hash_token(str(raw or "")), now_cst_str())
    ).fetchone()
    if not row:
        raise HTTPException(status_code=410, detail="这个链接已经用过或过期了，请让管理员重新发一个")
    return row


def accept_invite(conn: sqlite3.Connection, raw: Any, password_hash: str) -> sqlite3.Row:
    """设好密码并作废链接，返回对应的成员。"""
    invite = get_invite(conn, raw)
    if invite["passkey_only"]:
        raise HTTPException(status_code=403, detail="这个链接只能用来绑定通行密钥。要改密码，请在登录着的设备上改")
    conn.execute("DELETE FROM invites WHERE token_hash = ?", (invite["token_hash"],))
    user_id = invite["user_id"] or create_member(conn, invite["name"])
    set_password(conn, user_id, password_hash)
    return get_member(conn, user_id)


def accept_invite_passkey(
    conn: sqlite3.Connection, raw: Any, reg: VerifiedRegistration, new_user_handle: bytes = b""
) -> tuple[sqlite3.Row, dict[str, Any], bool]:
    """用一次性链接绑定通行密钥并作废链接。给已有成员加绑新设备时，不影响原有的通行密钥和在线手机。"""
    invite = get_invite(conn, raw)
    conn.execute("DELETE FROM invites WHERE token_hash = ?", (invite["token_hash"],))
    is_new = invite["user_id"] is None
    if is_new:
        user_id = create_member(conn, invite["name"], webauthn_handle=new_user_handle)
    else:
        user_id = invite["user_id"]
        member = get_member(conn, user_id)
        if not member["webauthn_id"] and new_user_handle:
            conn.execute("UPDATE users SET webauthn_id = ? WHERE id = ?", (b64u_encode(new_user_handle), user_id))
    pk = add_passkey(conn, user_id, reg)
    return get_member(conn, user_id), pk, is_new


# === 访问密钥（AI 助理、NAS 定时下载备份） ===


def create_key(
    conn: sqlite3.Connection, scope: str, name: str, user_id: int | None, raw: str = "", origin: str = "app"
) -> tuple[int, str]:
    raw = raw or f"jz_{scope[0]}_" + secrets.token_urlsafe(32)
    cur = conn.execute(
        """
        INSERT INTO access_keys (scope, name, key_hash, key_hint, user_id, origin, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (scope, name, hash_token(raw), raw[-4:], user_id, origin, now_cst_str()),
    )
    return cur.lastrowid, raw


def list_keys(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """origin: app（后台生成的密钥）| env（写在 .env 里的）| oauth（登录授权接进来的）。connected 为假的是授权过期了，要重新连。"""
    rows = conn.execute(
        """
        SELECT id, scope, name, key_hint, user_id, origin, last_used_at, created_at,
               origin != 'oauth' OR EXISTS (SELECT 1 FROM oauth_tokens t WHERE t.key_id = k.id AND t.expires_at > ?1)
                   OR EXISTS (SELECT 1 FROM oauth_codes c WHERE c.key_id = k.id AND c.used_at = '' AND c.expires_at > ?1)
                   AS connected
        FROM access_keys k WHERE revoked_at = '' ORDER BY id
        """,
        (now_cst_str(),),
    ).fetchall()
    return [{**dict(r), "connected": bool(r["connected"])} for r in rows]


def get_key(conn: sqlite3.Connection, key_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM access_keys WHERE id = ? AND revoked_at = ''", (key_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="密钥不存在或已经停用")
    return row


def sync_env_assistant(conn: sqlite3.Connection, settings: Settings) -> None:
    """
    把 .env 里的助理密钥导入密钥表，之后它和管理后台里生成的密钥一样受限、可停用。

    .env 换了密钥，旧的立刻失效；在后台停用过的，重启后不会又活过来。
    """
    token = settings.usable_assistant_token
    digest = hash_token(token) if token else ""
    if token and conn.execute("SELECT 1 FROM access_keys WHERE key_hash = ? AND origin = 'app'", (digest,)).fetchone():
        token = ""  # 填的是后台里生成的那个，本来就能用
    old = conn.execute("SELECT * FROM access_keys WHERE origin = 'env'").fetchone()
    if not token:
        conn.execute("DELETE FROM access_keys WHERE origin = 'env'")
    elif not old:
        create_key(conn, "assistant", settings.assistant_name, None, raw=token, origin="env")
    elif old["key_hash"] != digest:
        conn.execute(
            "UPDATE access_keys SET name = ?, key_hash = ?, key_hint = ?, last_used_at = '', revoked_at = '' WHERE id = ?",
            (settings.assistant_name, digest, token[-4:], old["id"]),
        )
    else:
        conn.execute("UPDATE access_keys SET name = ? WHERE id = ?", (settings.assistant_name, old["id"]))


# === 识别请求是谁发的 ===


def extract_raw_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    # 不接受 ?token= 形式：长效凭证会留在代理日志与浏览器历史里
    return request.cookies.get(COOKIE_NAME, "").strip()


def _header_text(raw: str) -> str:
    """HTTP 头按 latin-1 解码，中文成员名需还原为 UTF-8；同时兼容百分号编码。"""
    try:
        raw = raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return unquote(raw).strip()


def resolve_actor(request: Request, db: Database) -> Actor | None:
    raw = extract_raw_token(request)
    if not raw:
        return None
    digest, now, stale = hash_token(raw), now_cst_str(), time_after(minutes=-SEEN_INTERVAL_MINUTES)
    with db.session() as conn:
        user = conn.execute(
            """
            SELECT u.id, u.name, u.role, t.last_seen_at FROM auth_tokens t JOIN users u ON u.id = t.user_id
            WHERE t.token_hash = ? AND t.expires_at > ? AND u.disabled_at = ''
            """,
            (digest, now),
        ).fetchone()
        if user:
            if user["last_seen_at"] < stale:
                conn.execute("UPDATE auth_tokens SET last_seen_at = ? WHERE token_hash = ?", (now, digest))
            return Actor("user", user["name"], user["id"], user["id"], user["name"], user["role"], digest[:16])

        # 助理手里的，可能是密钥，也可能是登录授权换来的通行证
        key = conn.execute(
            """
            SELECT * FROM access_keys WHERE revoked_at = '' AND (
                key_hash = ?1
                OR id = (SELECT key_id FROM oauth_tokens WHERE token_hash = ?1 AND kind = 'access' AND expires_at > ?2)
            )
            """,
            (digest, now),
        ).fetchone()
        if not key:
            return None
        if key["last_used_at"] < stale:
            conn.execute("UPDATE access_keys SET last_used_at = ? WHERE id = ?", (now, key["id"]))
        if key["scope"] != "assistant":
            return Actor(key["scope"], key["name"], key["id"])

        # 助理可用 X-User-Name 指定替谁操作；没指定就用密钥上设好的成员，再没有才是最早的成员
        act_as = _header_text(request.headers.get("X-User-Name", ""))
        if act_as:
            member = find_member(conn, act_as, by_alias=True)
            if not member or member["disabled_at"]:
                raise HTTPException(status_code=400, detail=f"X-User-Name 不是有效的家庭成员: {act_as}")
        else:
            member = conn.execute(
                "SELECT * FROM users WHERE disabled_at = '' ORDER BY id = ? DESC, id LIMIT 1", (key["user_id"],)
            ).fetchone()
        if not member:
            raise HTTPException(status_code=409, detail="账本还没有成员，请先打开网页完成首次设置")
        return Actor("assistant", key["name"], key["id"], member["id"], member["name"])
