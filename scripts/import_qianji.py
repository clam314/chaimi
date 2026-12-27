"""
在命令行里导入钱迹等软件导出的 CSV，规则和管理后台的「导入账单」是同一套。

    python scripts/import_qianji.py 账单.csv

命令行里没法挑选：认不出的分类归到「居家百货」，没见过的记账人自动建成员。想自己选的话，请用管理后台。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from starlette.exceptions import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import importer
from app.auth import Actor
from app.backup import open_database
from app.config import get_settings
from app.ledger import LedgerError


def import_csv(path: Path) -> dict[str, Any]:
    settings = get_settings()
    db = open_database(settings)
    statement = importer.parse(path.read_bytes(), path.name)
    with db.session(Actor("system", "历史账单导入")) as conn:
        first_member = conn.execute("SELECT MIN(id) FROM users").fetchone()[0]
        spare = conn.execute(
            "SELECT id FROM categories WHERE is_active = 1 ORDER BY name != '居家百货', sort_order LIMIT 1"
        ).fetchone()["id"]
        choices: dict[str, Any] = {"members": {"": first_member}}
        seen = importer.preview(conn, settings, statement, choices)
        unknown = {k: [x["name"] for x in seen[k] if x["to"] is None] for k in ("members", "categories")}
        if "" in unknown["members"]:
            raise LedgerError("账单里没有写是谁记的，账本里也还没有成员：请先打开网页完成首次设置，再来导入")
        choices["members"].update(dict.fromkeys(unknown["members"], importer.NEW))
        choices["categories"] = dict.fromkeys(unknown["categories"], spare)
        done = importer.run(conn, settings, statement, choices)
    return {
        "导入": done["count"], "金额": done["total_yuan"], "待核对": done["to_review"], "以前导入过": seen["known"],
        "疑似已经记过，没有导入": seen["twins"]["count"], "没法导入": seen["problems"]["lines"],
        "认不出、归到居家百货的分类": unknown["categories"],
    }


if __name__ == "__main__":
    files = [Path(a) for a in sys.argv[1:]] or sorted(ROOT.glob("QianJi_*.csv"), key=lambda p: p.stat().st_mtime)
    if not files or not files[-1].is_file():
        sys.exit(__doc__ if not files else f"找不到文件：{files[-1]}")
    print(f"正在导入 {files[-1].name}")
    try:
        for name, value in import_csv(files[-1]).items():
            print(f"  {name}：{value}")
    except (LedgerError, HTTPException) as exc:
        sys.exit(f"没有导入：{getattr(exc, 'detail', exc)}")
