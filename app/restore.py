"""
从备份恢复账本：先看看会变什么，确认了再整体换回去。

只换账本的内容，也就是账单、分类、商户记忆、识别记录和漏记提示里说过的话。成员、密码、登录设备、密钥和操作记录都保持现在的样子，
否则恢复一份旧备份，已经停用的密钥和设备会跟着活过来，管理员也可能把自己锁在外面。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.activity import Wording, log
from app.auth import Actor, create_member, find_member, set_aliases
from app.backup import BackupError, BackupFile, copy_image, keep_copy, list_backups, snapshot
from app.config import Settings
from app.db import CREATE_TRIGGERS_SQL, DROP_TRIGGERS_SQL, SCHEMA_VERSION, Database
from app.pipeline import OUTCOMES, row_item

# 被引用的排在前面，清空时反过来
_LEDGER_TABLES = (
    "categories", "merchant_rules", "inbox_jobs", "expenses", "inbox_rows", "quiet_days", "skipped_bills",
)
# 第一版就有的表，缺了就说明这不是柴米的账本
_ORIGINAL_TABLES = {"users", "categories", "merchant_rules", "inbox_jobs", "expenses"}
_IMAGE_PATH = re.compile(r"\d{4}-\d{2}/\w[\w.-]*")
_STATUS_NAMES = {"active": "已计入", "pending_confirm": "待核对"}
SAMPLE_LINES = 8


def _find(settings: Settings, name: str) -> BackupFile:
    """只认清单里的文件，不拿传进来的名字去拼路径。"""
    for b in list_backups(settings):
        if b.path.name == name:
            return b
    raise BackupError("这份备份已经不在了，请刷新页面看看", 404)


# === 打开备份 ===


@contextmanager
def _opened(path: Path) -> Iterator[sqlite3.Connection]:
    """在临时副本上升级到现在的结构、检查过没问题再用，不动备份本身。"""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Database(Path(tmp) / "copy.db")
        try:
            snapshot(Database(path), copy.db_path)
            _bring_up_to_date(copy)
        except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise BackupError("这不是柴米的备份，或者文件已经损坏", 400) from exc
        with copy.session() as conn:
            yield conn


def _bring_up_to_date(db: Database) -> None:
    with db.session() as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not _ORIGINAL_TABLES <= tables:
        raise BackupError("这个文件里没有柴米的账本", 400)
    if version > SCHEMA_VERSION:
        raise BackupError("这份备份来自更新的版本，请先把柴米升级到最新版", 400)
    db.init_and_seed([], [])
    with db.session() as conn:
        wrong = conn.execute(
            """
            SELECT 1 FROM expenses
            WHERE typeof(amount_cents) != 'integer' OR amount_cents <= 0 OR datetime(occurred_at) IS NULL
               OR typeof(refunded_cents) != 'integer' OR refunded_cents < 0
               OR status NOT IN ('active', 'pending_confirm', 'deleted')
               OR (bill_key != '' AND bill_key NOT GLOB '[0-9]*|*')
            """
        ).fetchone()
        broken = conn.execute("PRAGMA quick_check").fetchone()[0] != "ok"
        if wrong or broken or conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("bad ledger")
        for r in conn.execute("SELECT * FROM inbox_rows"):
            if row_item(r).amount_cents <= 0 or r["outcome"] not in OUTCOMES or r["bill_key"].count("|") < 3:
                raise ValueError("bad inbox row")
        # 识别任务会按这里的路径读文件、发给 AI 模型，不能让它指到截图目录外面去
        if any(not _IMAGE_PATH.fullmatch(p) for p in _image_paths(conn)):
            raise ValueError("bad image path")


def _image_paths(conn: sqlite3.Connection) -> set[str]:
    paths = {r["image_path"] for r in conn.execute("SELECT DISTINCT image_path FROM expenses WHERE image_path != ''")}
    for r in conn.execute("SELECT files_json FROM inbox_jobs"):
        paths.update(f["rel_path"] for f in json.loads(r["files_json"] or "[]") if f.get("rel_path"))
    return paths


# === 预览 ===


def _pair_members(conn: sqlite3.Connection, backup: sqlite3.Connection) -> list[tuple[sqlite3.Row, sqlite3.Row | None]]:
    """备份里记过账的每个人，对应现在的哪位成员。先认同一个人（改过名也认得），认不出再看名字；都没有就是 None。"""
    pairs = []
    for old in backup.execute(
        """
        SELECT * FROM users WHERE id IN (
            SELECT user_id FROM expenses UNION SELECT user_id FROM inbox_jobs UNION SELECT user_id FROM quiet_days
        ) ORDER BY id
        """
    ):
        same = conn.execute(
            "SELECT * FROM users WHERE id = ? AND created_at = ?", (old["id"], old["created_at"])
        ).fetchone()
        pairs.append((old, same or find_member(conn, old["name"], by_alias=True)))
    return pairs


def _totals(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT COUNT(*) AS count, COALESCE(SUM(amount_cents), 0) AS cents, COALESCE(MAX(occurred_at), '') AS last_at
        FROM expenses WHERE status = 'active'
        """
    ).fetchone()
    return {"count": row["count"], "total_yuan": round(row["cents"] / 100, 2), "last_at": row["last_at"]}


def _visible_bills(conn: sqlite3.Connection) -> dict[tuple[int, str], dict[str, Any]]:
    """编号和录入时间都相同才算同一笔：别处装的账本里，同一个编号是另一笔账。"""
    rows = conn.execute("SELECT * FROM expenses WHERE status != 'deleted' ORDER BY occurred_at DESC, id DESC")
    return {(r["id"], r["created_at"]): dict(r) for r in rows}


def preview(db: Database, settings: Settings, name: str) -> dict[str, Any]:
    """恢复这份备份会变什么：哪些账会没有、会变回去、会回来。"""
    source = _find(settings, name)
    with _opened(source.path) as backup, db.session() as conn:
        members = _pair_members(conn, backup)
        ids = {old["id"]: member["id"] for old, member in members if member}
        now, then = _visible_bills(conn), _visible_bills(backup)
        here, there = Wording(conn), Wording(backup)

        changed = []
        for key, bill in now.items():
            if key not in then:
                continue
            details = here.details(bill, {**then[key], "user_id": ids.get(then[key]["user_id"])})
            if bill["status"] != then[key]["status"]:
                details.append(f"{_STATUS_NAMES[bill['status']]} → {_STATUS_NAMES[then[key]['status']]}")
            if details:
                changed.append(f"{bill['occurred_at'][:10]} {here.bill(bill)}（{'，'.join(details)}）")
        lost = [f"{b['occurred_at'][:10]} {here.bill(b)}" for key, b in now.items() if key not in then]
        returned = [f"{b['occurred_at'][:10]} {there.bill(b)}" for key, b in then.items() if key not in now]
        return {
            "name": name,
            "kind": source.kind,
            "at": source.at.strftime("%Y-%m-%d %H:%M:%S"),
            "now": _totals(conn),
            "then": _totals(backup),
            **{
                label: {"count": len(lines), "lines": lines[:SAMPLE_LINES]}
                for label, lines in (("lost", lost), ("changed", changed), ("returned", returned))
            },
            "new_members": [old["name"] for old, member in members if not member],
        }


# === 恢复 ===


def restore(db: Database, settings: Settings, name: str, actor: Actor) -> dict[str, Any]:
    """把账本换成备份里的样子。换之前先留一份现在的，恢复错了可以再恢复回来。"""
    source = _find(settings, name)
    with _opened(source.path) as backup:
        for rel in _image_paths(backup):
            kept = settings.backup_dir / "uploads" / rel
            if kept.is_file() and not (settings.uploads_dir / rel).exists():
                copy_image(kept, settings.uploads_dir / rel)
        with db.session(actor) as conn:
            if conn.execute("SELECT 1 FROM inbox_jobs WHERE status = 'processing'").fetchone():
                raise BackupError("正在识别截图，请过一两分钟再恢复", 409)
            before = _totals(conn)
            # 已经占住写锁，别人这时写不进来，所以留下的正好是恢复前一刻的账本
            keep_copy(db, settings, "before-restore")
            _replace_ledger(conn, backup, _bring_back_members(conn, backup))
            after = _totals(conn)
            log(
                conn, "ledger",
                f"把账本恢复到 {source.at.strftime('%Y-%m-%d %H:%M')} 的备份（{before['count']} 笔 → {after['count']} 笔）",
            )
    return after


def _bring_back_members(conn: sqlite3.Connection, backup: sqlite3.Connection) -> dict[int, int]:
    """返回 备份里的成员 ID -> 现在的成员 ID。现在没有的人加回来，是还没设密码的普通成员。"""
    ids = {}
    for old, member in _pair_members(conn, backup):
        old_aliases = json.loads(old["payment_aliases"] or "[]")
        if member is None:
            ids[old["id"]] = create_member(conn, old["name"])
            conn.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (old["disabled_at"], ids[old["id"]]))
            set_aliases(conn, ids[old["id"]], old_aliases)
            log(conn, "ledger", f"「{old['name']}」随备份回到账本")
            continue
        ids[old["id"]] = member["id"]
        if (old["id"], old["created_at"]) != (member["id"], member["created_at"]):
            # 换了服务器重装：昵称当初是一个个填进去的，一起带过来
            set_aliases(conn, member["id"], list(dict.fromkeys([*json.loads(member["payment_aliases"]), *old_aliases])))
    return ids


def _replace_ledger(conn: sqlite3.Connection, backup: sqlite3.Connection, ids: dict[int, int]) -> None:
    """
    清空再放回，而不是把后来的账标成已删除：标成删除的账单和截图仍会参与去重，之后重传那几天的截图就进不来了。
    """
    conn.execute("PRAGMA defer_foreign_keys = ON")  # 账单会互相引用，等全部放回再检查
    for statement in DROP_TRIGGERS_SQL:  # 整体换回去算一次操作，不逐笔记
        conn.execute(statement)
    for table in reversed(_LEDGER_TABLES):
        conn.execute(f"DELETE FROM {table}")
    for table in _LEDGER_TABLES:
        columns = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        rows = []
        for r in backup.execute(f"SELECT {', '.join(columns)} FROM {table}"):
            row = dict(r)
            if "user_id" in row:
                row["user_id"] = ids[row["user_id"]]
            if row.get("bill_key"):  # 开头是当初上传截图的人，不一定是现在的记账人
                uploader, rest = row["bill_key"].split("|", 1)
                row["bill_key"] = f"{ids.get(int(uploader), uploader)}|{rest}"
            if row.get("status") == "processing":  # 备份那一刻正在识别的，重新排队
                row["status"] = "pending"
            rows.append(tuple(row.values()))
        conn.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", rows)
    for statement in CREATE_TRIGGERS_SQL:
        conn.execute(statement)


# === 上传 ===


def accept_upload(settings: Settings, upload: Path) -> str:
    """
    检查上传的备份（下载得到的 .zip，或单独一个账本 .db），没问题就收进备份清单，返回文件名。

    包里的截图放进 backups/uploads，恢复时缺哪张取哪张。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "jizhang.db"
        if not zipfile.is_zipfile(upload):
            shutil.copyfile(upload, ledger)
            return _keep_uploaded(settings, ledger)
        try:
            with zipfile.ZipFile(upload) as archive:
                names = archive.namelist()
                # 有人会把整个 data 目录重新打包，所以账本不一定在最外层
                inside = min((n for n in names if n.rsplit("/", 1)[-1] == "jizhang.db"), key=len, default="")
                if not inside:
                    raise BackupError("压缩包里没有账本文件 jizhang.db", 400)
                for suffix in ("", "-wal"):  # 直接打包运行中的 data 目录时，最近的改动还在 -wal 里
                    if inside + suffix in names:
                        _extract(archive, inside + suffix, ledger.with_name(ledger.name + suffix))
                kept = _keep_uploaded(settings, ledger)
                folder = inside.removesuffix("jizhang.db") + "uploads/"
                for name in names:
                    rel = name.removeprefix(folder)
                    target = settings.backup_dir / "uploads" / rel
                    if name.startswith(folder) and _IMAGE_PATH.fullmatch(rel) and not target.exists():
                        _extract(archive, name, target)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
            raise BackupError("压缩包打不开，可能没有下载完整", 400) from exc
        return kept


def _extract(archive: zipfile.ZipFile, name: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        with archive.open(name) as src, partial.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def _keep_uploaded(settings: Settings, ledger: Path) -> str:
    with _opened(ledger):  # 先确认能用，免得一份坏文件把之前上传的挤掉
        return keep_copy(Database(ledger), settings, "uploaded").name
