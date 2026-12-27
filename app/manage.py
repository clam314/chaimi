"""
在服务器上运行的维护命令。

    python -m app.manage reset-password    管理员自己忘了密码时，重设任意一位成员的密码

Docker 部署时在前面加上：docker compose exec jizhang
"""
from __future__ import annotations

import sys
from getpass import getpass

from starlette.exceptions import HTTPException

from app.activity import log
from app.auth import Actor, check_new_password, hash_password, set_password
from app.backup import open_database
from app.config import get_settings


def reset_password() -> int:
    db = open_database(get_settings())
    with db.session() as conn:
        members = conn.execute("SELECT id, name, role FROM users WHERE disabled_at = '' ORDER BY id").fetchall()
    if not members:
        print("账本里还没有成员，请先打开网页完成首次设置。")
        return 1
    for i, m in enumerate(members, 1):
        print(f"  {i}. {m['name']}{'（管理员）' if m['role'] == 'admin' else ''}")
    choice = input("要重设谁的密码？输入前面的数字：").strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(members):
        print("没有这个编号，什么都没改。")
        return 1
    member = members[int(choice) - 1]

    while True:
        try:
            password = check_new_password(getpass("新密码（输入时不显示）："), member["name"])
        except HTTPException as exc:
            print(exc.detail)
            continue
        if getpass("再输一遍：") == password:
            break
        print("两次输入的不一样，请重来。")

    with db.session(Actor("system", "服务器命令行")) as conn:
        signed_out = set_password(conn, member["id"], hash_password(password))
        log(conn, "account", f"重设了「{member['name']}」的密码")
    print(f"「{member['name']}」的密码已重设" + (f"，{signed_out} 台已登录的设备需要重新登录。" if signed_out else "。"))
    return 0


COMMANDS = {"reset-password": reset_password}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    try:
        sys.exit(COMMANDS[sys.argv[1]]())
    except (KeyboardInterrupt, EOFError):
        print("\n已取消，什么都没改。")
        sys.exit(1)
