"""
自动备份：每天凌晨给账本留一份快照，并把新增的截图复制过去，都放在 data/backups 里。从备份恢复见 restore.py。

- jizhang-日期-时间.db                账本快照。最近 30 天的都留着，更早的每月留一份
- jizhang-before-upgrade-日期-时间.db 升级账本结构之前的原样
- jizhang-before-restore-日期-时间.db 恢复备份之前的原样，恢复错了靠它换回来
- jizhang-uploaded-日期-时间.db       在后台上传的备份。和上面两种一样，各留最近 3 份
- uploads/                            截图。入库后不再改动，所以只复制还没备份过的

备份和账本在同一块盘上，只防误删和改坏，不防硬盘损坏；要防后者，得把 data/backups 同步走，或定时下载到别的机器。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.config import Settings
from app.db import CST, Database

logger = logging.getLogger("jizhang.backup")

RUN_AFTER_HOUR = 3
KEEP_ALL_DAYS = 30
KEEP_OTHER_COPIES = 3
CHECK_INTERVAL_SECONDS = 600

# 操作记录里的这句话，也用来判断上次把备份存到别处是什么时候
DOWNLOADED = "下载了备份"


class BackupError(Exception):
    """备份或恢复没做成。消息直接给人看。"""

    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


# === 备份文件 ===

_FILE_NAME = re.compile(r"^jizhang-(?:(before-upgrade|before-restore|uploaded)-)?(\d{8}-\d{6})\.db$")


@dataclass(frozen=True)
class BackupFile:
    path: Path
    kind: str  # daily | before-upgrade | before-restore | uploaded
    at: datetime


def list_backups(settings: Settings, kind: str = "") -> list[BackupFile]:
    """从早到晚。"""
    found = []
    for path in settings.backup_dir.glob("jizhang-*.db"):
        m = _FILE_NAME.match(path.name)
        if m and kind in ("", m.group(1) or "daily"):
            at = datetime.strptime(m.group(2), "%Y%m%d-%H%M%S").replace(tzinfo=CST)
            found.append(BackupFile(path, m.group(1) or "daily", at))
    return sorted(found, key=lambda b: b.at)


def _new_path(settings: Settings, kind: str) -> Path:
    mark, at = "" if kind == "daily" else f"{kind}-", datetime.now(CST)
    while (path := settings.backup_dir / f"jizhang-{mark}{at.strftime('%Y%m%d-%H%M%S')}.db").exists():
        at += timedelta(seconds=1)  # 一秒内连着备份两次，也不能把前一份盖掉
    return path


def snapshot(db: Database, target: Path) -> None:
    """SQLite 在线备份：服务照常读写，也能拿到一份完整一致的账本。写完检查过没问题才改成正式的文件名。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    try:
        src, dst = db.connect(), sqlite3.connect(partial)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode = DELETE")  # 收成单个文件，拷走就能直接打开
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("账本文件有损坏，已保留之前的备份")
        finally:
            dst.close()
            src.close()
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def keep_copy(db: Database, settings: Settings, kind: str) -> Path:
    """留一份每日备份以外的快照，这类只保留最近几份。"""
    target = _new_path(settings, kind)
    snapshot(db, target)
    for old in list_backups(settings, kind)[:-KEEP_OTHER_COPIES]:
        old.path.unlink()
    return target


def copy_image(source: Path, target: Path) -> None:
    """先写成临时文件再改名，中途断电也不会留下半张图。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    shutil.copy2(source, partial)
    os.replace(partial, target)


def open_database(settings: Settings) -> Database:
    """打开账本。旧版本留下的账本先原样备份一份再升级；备份不成就不升级，账本保持原样。"""
    db = Database(settings.db_path)
    if db.needs_upgrade():
        try:
            target = keep_copy(db, settings, "before-upgrade")
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(f"升级前备份账本失败，没有动你的账本：{exc}") from exc
        logger.warning("账本需要升级，升级前的原样已备份到 %s", target)
    db.init_and_seed(settings.family_members, settings.couple_aliases)
    return db


# === 每日备份 ===


def _expired(taken: list[datetime], now: datetime) -> list[datetime]:
    """最近 30 天的都留着，更早的每月只留最早一份。"""
    cutoff, seen, expired = now - timedelta(days=KEEP_ALL_DAYS), set(), []
    for t in sorted(taken):
        if t < cutoff and (t.year, t.month) in seen:
            expired.append(t)
        seen.add((t.year, t.month))
    return expired


class _ZipSink:
    """给 ZipFile 当输出文件：写进来的先攒着，随时取走发给对方。"""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = b"".join(self._parts)
        self._parts.clear()
        return out


class BackupKeeper:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self.last_error = ""
        self._task: asyncio.Task[None] | None = None

    # === 备份 ===

    def run(self) -> None:
        """立即备份一次。失败时抛出 BackupError，并留下原因供后台显示。"""
        try:
            # 先账本后截图：账单引用的截图一定比账单先落盘，这样快照里提到的截图都不会漏
            snapshot(self.db, _new_path(self.settings, "daily"))
            self._copy_new_images()
            daily = {b.at: b.path for b in list_backups(self.settings, "daily")}
            for t in _expired(list(daily), datetime.now(CST)):
                daily[t].unlink()
        except (OSError, sqlite3.Error) as exc:
            self.last_error = str(exc) or type(exc).__name__
            raise BackupError(f"备份失败：{self.last_error}") from exc
        self.last_error = ""

    def _copy_new_images(self) -> None:
        source = self.settings.uploads_dir
        for path in source.rglob("*"):
            target = self.settings.backup_dir / "uploads" / path.relative_to(source)
            if path.is_file() and not (target.is_file() and target.stat().st_size == path.stat().st_size):
                copy_image(path, target)

    def run_if_due(self) -> bool:
        """今天凌晨 3 点之后还没备份过就补上，所以那会儿正好关机也不会漏掉一天。"""
        now = datetime.now(CST)
        due = now.replace(hour=RUN_AFTER_HOUR, minute=0, second=0, microsecond=0)
        if now < due or any(b.at >= due for b in list_backups(self.settings, "daily")):
            return False
        self.run()
        return True

    # === 查看与下载 ===

    def status(self) -> dict[str, Any]:
        files = [
            {
                "name": b.path.name,
                "kind": b.kind,
                "at": b.at.strftime("%Y-%m-%d %H:%M:%S"),
                "size": b.path.stat().st_size,
            }
            for b in reversed(list_backups(self.settings))
        ]
        daily = [f for f in files if f["kind"] == "daily"]
        return {
            "last_at": daily[0]["at"] if daily else "",
            "count": len(daily),
            "error": self.last_error,
            "files": files,
            "copied_at": self._copied_at(),
        }

    def _copied_at(self) -> str:
        """上次有人下载备份、或别的机器用密钥来取备份的时间。只留在这台服务器上的备份，硬盘坏了会和账本一起没。"""
        with self.db.session() as conn:
            return conn.execute(
                """
                SELECT MAX(
                    (SELECT COALESCE(MAX(at), '') FROM activity WHERE topic = 'account' AND detail = ?),
                    (SELECT COALESCE(MAX(last_used_at), '') FROM access_keys WHERE scope = 'backup')
                )
                """,
                (DOWNLOADED,),
            ).fetchone()[0]

    def stream_zip(self, with_images: bool = True) -> Iterator[bytes]:
        """
        打包当前的账本和全部截图，边打包边发送，不在服务器上另存一份大文件。
        包里的目录结构和 data 一样，解压进去就能用。
        """
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "jizhang.db"
            try:
                snapshot(self.db, ledger)
            except (OSError, sqlite3.Error) as exc:
                raise BackupError(f"备份失败：{exc}") from exc
            files = [(ledger, "jizhang.db")]
            if with_images:
                root = self.settings.uploads_dir
                files += [(p, f"uploads/{p.relative_to(root)}") for p in sorted(root.rglob("*")) if p.is_file()]
            sink = _ZipSink()
            with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as archive:
                for path, name in files:
                    archive.write(path, name)
                    yield sink.take()
            yield sink.take()

    # === 每天自动运行 ===

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.run_if_due)
            except Exception:
                logger.exception("自动备份失败，稍后重试")
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)

    def start(self) -> None:
        for leftover in self.settings.backup_dir.glob("*.partial"):  # 上次写到一半时服务被关掉了
            leftover.unlink()
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
