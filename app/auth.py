from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from starlette.requests import Request

from app.config import Settings
from app.db import CST, Database, now_cst_str

COOKIE_NAME = "jz_token"


@dataclass
class Actor:
    kind: str  # "user" | "muse"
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
    if cookie_tok:
        return cookie_tok
    q_tok = request.query_params.get("token", "").strip()
    return q_tok


def resolve_actor(request: Request, db: Database, settings: Settings) -> Actor | None:
    raw = extract_raw_token(request)
    if not raw:
        return None

    # Check Muse static API token first
    if settings.muse_api_token and hmac.compare_digest(raw, settings.muse_api_token):
        # Muse can optionally specify acting user via X-Act-As-User or query/body later;
        # default user_id is the first configured family member
        act_as = request.headers.get("X-User-Name", "").strip()
        with db.session() as conn:
            row = None
            if act_as:
                row = conn.execute("SELECT id, name FROM users WHERE name = ?", (act_as,)).fetchone()
            if not row:
                row = conn.execute("SELECT id, name FROM users ORDER BY id ASC LIMIT 1").fetchone()
            if not row:
                return None
            return Actor(kind="muse", user_id=row["id"], user_name=row["name"])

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
