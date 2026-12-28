"""
在服务器上运行的维护命令。

    python -m app.manage login-link        生成一条一次性链接，供重绑通行密钥（不开启密码登录，换域名也能用）
    python -m app.manage reset-password    重设任意一位成员的密码（若之前关闭了密码登录，会自动重新开启）

Docker 部署时在前面加上：docker compose exec jizhang
"""
from __future__ import annotations

import sys
from getpass import getpass
from typing import Any

from starlette.exceptions import HTTPException

from app import admin_prefs
from app.activity import log
from app.auth import (
    Actor,
    check_new_password,
    create_invite,
    hash_password,
    revoke_passkeys,
    revoke_sessions,
    set_password,
)
from app.backup import open_database
from app.config import Settings, get_settings, host_only, is_passkey_domain


def _choose_member(db: Any, prompt: str) -> Any | None:
    with db.session() as conn:
        members = conn.execute("SELECT id, name, role FROM users WHERE disabled_at = '' ORDER BY id").fetchall()
    if not members:
        print("账本里还没有成员，请先打开网页完成首次设置。")
        return None
    for i, m in enumerate(members, 1):
        print(f"  {i}. {m['name']}{'（管理员）' if m['role'] == 'admin' else ''}")
    choice = input(prompt).strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(members):
        print("没有这个编号，什么都没改。")
        return None
    return members[int(choice) - 1]


def _load() -> tuple[Settings, Any]:
    cfg = get_settings()
    admin_prefs.load_saved(cfg)
    return cfg, open_database(cfg)


def _ask_new_domain(cfg: Settings) -> tuple[str, str]:
    """换了域名时返回 (新域名, 链接里用的地址，端口照填的来)；没换返回两个空字符串。"""
    if not cfg.saved_rp_id or cfg.env_rp_id:
        return "", ""
    while True:
        typed = input(f"当前通行密钥绑定域名为 {cfg.saved_rp_id}，换了域名请输入新域名（没换直接回车）：").strip().lower()
        host = host_only(typed)
        if not typed or host == cfg.saved_rp_id:
            return "", ""
        if is_passkey_domain(host):
            return host, typed.split("://")[-1].split("/")[0]
        print("要填正式域名（如 jz.example.com），IP 和内网短主机名用不了通行密钥，请重新输入。")


def login_link() -> int:
    cfg, db = _load()
    member = _choose_member(db, "要给谁生成一次性绑定链接？输入前面的数字：")
    if not member:
        return 1

    # 先把问题问完再动手，中途按 Ctrl+C 才是真的什么都没改
    domain, address = _ask_new_domain(cfg)
    if domain:
        with db.session() as conn:
            total = conn.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0]
        # 旧域名的密钥在新域名下一把也用不了。留着的话，页面会以为这些人还登得上，也就拦不住误关密码登录
        warning = f"换成 {domain} 后，全家在 {cfg.saved_rp_id} 下绑的 {total} 把通行密钥都用不了，会一起清空。确定换吗？[y/N]："
        if total and input(warning).strip().lower() != "y":
            print("没有换域名，什么都没改。")
            return 1
    wipe = input(f"要同时清空「{member['name']}」原有的通行密钥并退出已登录设备吗？[y/N]：").strip().lower() == "y"

    if domain:
        admin_prefs.save_auth_prefs(cfg, {"rp_id": domain})
    with db.session(Actor("system", "服务器命令行")) as conn:
        if domain:
            removed = conn.execute("DELETE FROM passkeys").rowcount
            log(conn, "account", f"通行密钥改为绑定域名 {domain}，清空了旧域名下的 {removed} 把")
        removed_pks = revoke_passkeys(conn, member["id"]) if wipe else 0
        signed_out = revoke_sessions(conn, member["id"]) if wipe else 0
        token, expires_at = create_invite(conn, member["name"], member["id"])
        extra = f"（已清空 {removed_pks} 把旧密钥、下线 {signed_out} 台设备）" if wipe else ""
        log(conn, "account", f"为「{member['name']}」生成了绑定链接{extra}")

    host = cfg.effective_rp_id or "你的账本域名"
    scheme = "http" if host == "localhost" else "https"
    print(f"\n请用浏览器打开下面的链接为「{member['name']}」绑定通行密钥（{expires_at} 前有效，只能用一次）：")
    print(f"  {scheme}://{address or host}/#invite={token}")
    if not address:
        print("（若使用了非 443 端口，请在域名后面加上你的端口号）")
    if domain:
        print("其他家人也要重新绑定：登录后在管理后台「成员与设备」里给每人发一个链接。")
    return 0


def reset_password() -> int:
    cfg, db = _load()
    member = _choose_member(db, "要重设谁的密码？输入前面的数字：")
    if not member:
        return 1

    while True:
        try:
            password = check_new_password(getpass("新密码（输入时不显示）："), member["name"])
        except HTTPException as exc:
            print(exc.detail)
            continue
        if getpass("再输一遍：") == password:
            break
        print("两次输入的不一样，请重来。")

    reopened = not cfg.password_login_enabled
    if reopened:
        admin_prefs.save_auth_prefs(cfg, {"password_login_enabled": True})

    with db.session(Actor("system", "服务器命令行")) as conn:
        signed_out = set_password(conn, member["id"], hash_password(password))
        note = "，并重新开启了密码登录" if reopened else ""
        log(conn, "account", f"重设了「{member['name']}」的密码{note}")
    msg = f"「{member['name']}」的密码已重设"
    if reopened:
        msg += "，密码登录已重新开启"
    msg += f"，{signed_out} 台已登录的设备需要重新登录。" if signed_out else "。"
    print(msg)
    return 0


COMMANDS = {"login-link": login_link, "reset-password": reset_password}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    try:
        sys.exit(COMMANDS[sys.argv[1]]())
    except (KeyboardInterrupt, EOFError):
        print("\n已取消，什么都没改。")
        sys.exit(1)
