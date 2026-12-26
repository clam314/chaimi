from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import unquote

from starlette.exceptions import HTTPException
from starlette.requests import Request

from app.config import Settings
from app.db import CST, Database, now_cst_str

COOKIE_NAME = "jz_token"


@dataclass
class Actor:
    kind: str  # "user" | "assistant"
    user_id: int
    user_name: str


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_user_session(db: Database, user_id: int, device_label: str = "") -> str:
    raw = "jz_u_" + secrets.token_urlsafe(32)
    th = hash_token(raw)
    now = datetime.now(CST)
    expires = (now + timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    with db.session() as conn:
        conn.execute(
            """
            INSERT INTO auth_tokens (token_hash, user_id, device_label, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (th, user_id, device_label[:120], expires, now_cst_str()),
        )
    return raw


def extract_raw_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    cookie_tok = request.cookies.get(COOKIE_NAME, "").strip()
    # 不接受 ?token= 形式：长效凭证会留在代理日志与浏览器历史里
    return cookie_tok


def _header_text(raw: str) -> str:
    """HTTP 头按 latin-1 解码，中文成员名需还原为 UTF-8；同时兼容百分号编码。"""
    try:
        raw = raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return unquote(raw).strip()


def resolve_actor(request: Request, db: Database, settings: Settings) -> Actor | None:
    raw = extract_raw_token(request)
    if not raw:
        return None

    # Check the external assistant's static API token first
    if settings.assistant_enabled and hmac.compare_digest(raw.encode(), settings.assistant_api_token.encode()):
        # The assistant can optionally specify acting user via X-User-Name or body user_name;
        # default user_id is the first configured family member
        act_as = _header_text(request.headers.get("X-User-Name", ""))
        with db.session() as conn:
            if act_as:
                row = conn.execute("SELECT id, name FROM users WHERE name = ?", (act_as,)).fetchone()
                if not row:
                    raise HTTPException(status_code=400, detail=f"X-User-Name 不是有效的家庭成员: {act_as}")
            else:
                row = conn.execute("SELECT id, name FROM users ORDER BY id ASC LIMIT 1").fetchone()
            if not row:
                return None
            return Actor(kind="assistant", user_id=row["id"], user_name=row["name"])

    # Check paired family member token
    th = hash_token(raw)
    now = now_cst_str()
    with db.session() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.name
            FROM auth_tokens t
            JOIN users u ON u.id = t.user_id
            WHERE t.token_hash = ? AND t.expires_at > ?
            """,
            (th, now),
        ).fetchone()
        if not row:
            return None
        return Actor(kind="user", user_id=row["id"], user_name=row["name"])
