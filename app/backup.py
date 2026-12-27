"""
自动备份：默认每天凌晨 3 点后给账本留一份快照，并把新增的截图复制过去，都放在 data/backups 里。
多久一次、几点、留多久都能在管理后台里改，见 admin_prefs.py。从备份恢复见 restore.py。

- jizhang-日期-时间.db                账本快照。默认最近 30 天的都留着，更早的每月留一份
- jizhang-before-upgrade-日期-时间.db 升级账本结构之前的原样
- jizhang-before-restore-日期-时间.db 恢复备份之前的原样，恢复错了靠它换回来
- jizhang-uploaded-日期-时间.db       在后台上传的备份。和上面两种一样，各留最近 3 份
- uploads/                            截图。入库后不再改动，所以只复制还没备份过的

备份和账本在同一块盘上，只防误删和改坏，不防硬盘损坏；要防后者，得把 data/backups 同步走，或定时下载到别的机器。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.activity import log
from app.auth import Actor
from app.config import Settings
from app.db import CST, Database
from app.ledger import purge_trash

logger = logging.getLogger("jizhang.backup")

KEEP_ALL_DAYS = 30
KEEP_OTHER_COPIES = 3
CHECK_INTERVAL_SECONDS = 600
SETTLE_SECONDS = 3600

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


def _expired(taken: list[datetime], now: datetime, keep_days: int = KEEP_ALL_DAYS) -> list[datetime]:
    """最近 keep_days 天的都留着，更早的每月只留最早一份。"""
    cutoff, seen, expired = now - timedelta(days=keep_days), set(), []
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


# === 占用的空间 ===

# 放弃识别、也没认出过东西的任务。认出过的要留着：那几行可能已经记成了账，或者扣过退款
_USELESS_JOB = "status = 'discarded' AND id NOT IN (SELECT inbox_job_id FROM inbox_rows)"


def _files_in(root: Path) -> list[tuple[Path, os.stat_result]]:
    """目录里的全部文件，连同大小和修改时间，不算写到一半的。"""
    found = []
    for path in root.rglob("*") if root.is_dir() else ():
        try:
            if path.is_file() and not path.name.endswith(".partial"):
                found.append((path, path.stat()))
        except FileNotFoundError:  # 刚好被别人删掉了
            continue
    return found


def _bytes(files: list[tuple[Path, os.stat_result]]) -> int:
    return sum(stat.st_size for _, stat in files)


def _images_in_use(conn: sqlite3.Connection, bills: str = "TRUE", jobs: str = "TRUE") -> set[str]:
    """账单和识别任务用到的截图。bills、jobs：只看哪些账单和任务。"""
    paths = {r["image_path"] for r in conn.execute(f"SELECT DISTINCT image_path FROM expenses WHERE {bills}")}
    for r in conn.execute(f"SELECT files_json FROM inbox_jobs WHERE {jobs}"):
        paths.update(f["rel_path"] for f in json.loads(r["files_json"] or "[]") if f.get("rel_path"))
    return paths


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
            for t in _expired(list(daily), datetime.now(CST), keep_days=self.settings.backup_keep_days):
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
        """按设好的频率和钟点自动备份。到点时关着机的，开机后马上补上，哪怕已经过了零点。"""
        if not self.settings.backup_enabled:
            return False
        now, hour = datetime.now(CST), self.settings.backup_hour

        def turn(at: datetime) -> date:
            """这个时间归哪天的那一次管：还没到钟点的，算前一天的。"""
            return (at - timedelta(hours=hour)).date()

        daily = list_backups(self.settings, "daily")
        if daily:
            due = (turn(now) - turn(daily[-1].at)).days >= self.settings.backup_interval_days
        else:
            # 一份都还没有：今天到点了就备；没到点的，看上一次到点时是不是已经在用了
            due = now.hour >= hour or self._in_use_since() < f"{turn(now)} {hour:02d}:00:00"
        if due:
            self.run()
        return due

    def _in_use_since(self) -> str:
        with self.db.session() as conn:
            return conn.execute("SELECT COALESCE(MIN(created_at), '9999') FROM users").fetchone()[0]

    # === 查看、下载与存储维护 ===

    def storage_info(self) -> dict[str, Any]:
        """占了多少空间，以及全部清理的话能清掉什么。"""
        db_bytes = sum(
            p.stat().st_size
            for suffix in ("", "-wal", "-shm")
            if (p := self.settings.data_dir / f"jizhang.db{suffix}").is_file()
        )
        with self.db.session() as conn:
            trash_count = conn.execute(
                "SELECT COUNT(*) FROM expenses WHERE status = 'deleted' AND purged_at = ''"
            ).fetchone()[0]
            discarded_jobs = conn.execute(f"SELECT COUNT(*) FROM inbox_jobs WHERE {_USELESS_JOB}").fetchone()[0]
            in_use = _images_in_use(conn, "status != 'deleted'", f"NOT ({_USELESS_JOB})")
        uploads = _files_in(self.settings.uploads_dir)
        idle = self._idle_images(in_use)
        return {
            "db_bytes": db_bytes,
            "uploads_count": len(uploads),
            "uploads_bytes": _bytes(uploads),
            "backups_bytes": _bytes(_files_in(self.settings.backup_dir)),
            "trash_count": trash_count,
            "discarded_jobs_count": discarded_jobs,
            "orphan_images_count": len(idle),
            "orphan_images_bytes": _bytes(idle),
        }

    def _idle_images(self, in_use: set[str]) -> list[tuple[Path, os.stat_result]]:
        """没有哪条记录还用得着的截图。刚存进来的不算：上传时先存图、后登记，图多的时候中间会隔一会儿。"""
        root, settled = self.settings.uploads_dir, time.time() - SETTLE_SECONDS
        return [
            (path, stat)
            for path, stat in _files_in(root)
            if path.relative_to(root).as_posix() not in in_use and stat.st_mtime < settled
        ]

    def cleanup_storage(self, actor: Actor, older_than_days: int = 30) -> dict[str, int]:
        """
        清掉回收站里的账单、放弃了也没认出过东西的识别任务，以及因此没人再用的截图。older_than_days=0 是全部清掉。

        清掉的账单仍然参与去重，见 ledger.purge_trash()；任务里认出过账单的，识别记录要留着。
        """
        before = ""
        if older_than_days > 0:
            before = (datetime.now(CST) - timedelta(days=older_than_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db.session(actor) as conn:
            purged_bills = purge_trash(conn, before)
            purged_jobs = conn.execute(
                f"DELETE FROM inbox_jobs WHERE {_USELESS_JOB} AND (? = '' OR updated_at < ?)", (before, before)
            ).rowcount
            idle = self._idle_images(_images_in_use(conn))
            if purged_bills or purged_jobs or idle:
                scope = f" {older_than_days} 天前的" if before else ""
                done = [
                    purged_bills and f"{purged_bills} 笔已删账单",
                    purged_jobs and f"{purged_jobs} 条放弃识别的素材",
                    idle and f"{len(idle)} 张用不着的截图",
                ]
                log(conn, "account", f"清理了{scope}回收站和闲置素材：{'、'.join(filter(None, done))}")
        # 账本改好了再删文件：中途出错的话，账本还指着的图一定都在
        for path, _ in idle:
            path.unlink(missing_ok=True)
        return {
            "purged_bills": purged_bills,
            "purged_jobs": purged_jobs,
            "purged_images": len(idle),
            "freed_bytes": _bytes(idle),
        }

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
            "schedule": {
                "enabled": self.settings.backup_enabled,
                "interval_days": self.settings.backup_interval_days,
                "hour": self.settings.backup_hour,
                "keep_days": self.settings.backup_keep_days,
            },
            "storage": self.storage_info(),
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
