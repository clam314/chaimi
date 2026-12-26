from __future__ import annotations

import csv
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.db import Database, now_cst_str

OLD_TO_NEW_CATEGORY: dict[str, str] = {
    "孩子": "孩子",
    "父母": "孝亲人情",
    "人情往来": "孝亲人情",
    "三餐": "日常吃喝",
    "水果": "日常吃喝",
    "零食": "日常吃喝",
    "饮料": "日常吃喝",
    "汽车": "车与交通",
    "交通": "车与交通",
    "住房": "固定账单",
    "话费网费": "固定账单",
    "软件服务": "固定账单",
    "日用品": "居家百货",
    "餐具": "居家百货",
    "宠物": "居家百货",
    "衣服": "服饰美妆",
    "美妆": "服饰美妆",
    "娱乐": "聚餐玩乐",
    "旅行": "聚餐玩乐",
    "电器数码": "数码与自我",
    "学习": "数码与自我",
    "运动": "数码与自我",
    "医疗": "医疗健康",
    "其它": "居家百货",
    "其他": "居家百货",
}

PRESERVE_OLD_CAT_AS_NOTE = {
    "水果",
    "零食",
    "饮料",
    "父母",
    "话费网费",
    "软件服务",
    "宠物",
    "美妆",
    "旅行",
    "学习",
    "运动",
    "电器数码",
}


def map_record(old_cat: str, old_sub: str, raw_note: str) -> tuple[str, str]:
    old_cat = (old_cat or "").strip()
    old_sub = (old_sub or "").strip()
    note = (raw_note or "").strip()

    # 修正常见历史误分类
    if old_cat == "三餐" and any(k in note for k in ("地垫", "宜家")):
        new_cat = "居家百货"
    elif old_cat in ("其它", "其他"):
        if any(k in note for k in ("耳温枪", "通鼻贴", "药")):
            new_cat = "医疗健康"
        elif any(k in note.lower() for k in ("poe", "微动开关", "鼠标", "键盘", "路由器")):
            new_cat = "数码与自我"
        else:
            new_cat = "居家百货"
    else:
        new_cat = OLD_TO_NEW_CATEGORY.get(old_cat, "居家百货")

    # 完整保留原二级分类与被合并细类的语义到备注中，方便随时按备注钻取或未来拆分重分类
    clean_sub = "" if old_sub in ("", "其他", "其它") else old_sub
    if clean_sub and note:
        final_note = note if clean_sub in note else f"{clean_sub} · {note}"
    elif clean_sub:
        final_note = clean_sub
    elif note:
        if old_cat == "宠物" and "猫" not in note and "宠" not in note:
            final_note = f"宠物 · {note}"
        else:
            final_note = note
    elif old_cat in PRESERVE_OLD_CAT_AS_NOTE:
        final_note = old_cat
    else:
        final_note = ""

    return new_cat, final_note


def import_qianji_csv(csv_path: Path) -> dict[str, int | float]:
    settings = get_settings()
    db = Database(settings.db_path)
    db.init_and_seed(settings.family_members, settings.couple_aliases)

    with open(csv_path, encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r.get("类型", "").strip() == "支出"]

    # 按时间升序导入，便于检测相隔 <15 秒的疑似手抖连点重复
    rows.sort(key=lambda r: r["时间"].strip())

    now = now_cst_str()
    inserted = 0
    skipped_existing = 0
    flagged_rapid_dup = 0
    total_cents = 0

    with db.session() as conn:
        cat_map = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories").fetchall()}
        user_map = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM users").fetchall()}

        # Ensure any user present in CSV exists
        for r in rows:
            uname = (r.get("记账者") or "").strip() or settings.family_members[0]
            if uname not in user_map:
                cur = conn.execute(
                    "INSERT INTO users (name, payment_aliases, created_at) VALUES (?, '[]', ?)",
                    (uname, now),
                )
                user_map[uname] = cur.lastrowid

        recent_by_user: dict[int, tuple[int, datetime, str, int]] = {}

        for r in rows:
            ext_id = (r.get("ID") or "").strip() or None
            if ext_id:
                exists = conn.execute("SELECT id FROM expenses WHERE external_id = ?", (ext_id,)).fetchone()
                if exists:
                    skipped_existing += 1
                    continue

            amt_cents = int(round(float(r["金额"]) * 100))
            occ_str = r["时间"].strip()
            occ_dt = datetime.strptime(occ_str, "%Y-%m-%d %H:%M:%S")
            uname = (r.get("记账者") or "").strip() or settings.family_members[0]
            uid = user_map[uname]

            new_cat_name, final_note = map_record(r.get("分类", ""), r.get("二级分类", ""), r.get("备注", ""))
            cid = cat_map[new_cat_name]

            # 检测相隔 <= 15 秒的同人、同金额、同原分类连点记录（不擅自删账，仅打待核对标记）
            needs_review = 0
            review_kind = ""
            review_reason = ""
            dup_of_id = None
            prev = recent_by_user.get(uid)
            old_cat = (r.get("分类") or "").strip()
            if prev:
                prev_id, prev_dt, prev_old_cat, prev_cents = prev
                gap_sec = abs((occ_dt - prev_dt).total_seconds())
                if prev_cents == amt_cents and prev_old_cat == old_cat and gap_sec <= 15:
                    needs_review = 1
                    review_kind = "duplicate"
                    dup_of_id = prev_id
                    review_reason = f"历史账单疑似手抖连点重复（相隔 {int(gap_sec)} 秒）"
                    flagged_rapid_dup += 1

            # 从 qj<unix_ts> 提取原始创建时间
            created_str = occ_str
            if ext_id:
                m = re.match(r"^qj(\d{10})", ext_id)
                if m:
                    from app.db import CST
                    created_str = datetime.fromtimestamp(int(m.group(1)), CST).strftime("%Y-%m-%d %H:%M:%S")

            cur = conn.execute(
                """
                INSERT INTO expenses (
                    external_id, user_id, amount_cents, occurred_at, category_id,
                    merchant, note, raw_excerpt, source, status,
                    needs_review, review_kind, review_reason, duplicate_of_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, 'csv_import', 'active', ?, ?, ?, ?, ?, ?)
                """,
                (
                    ext_id,
                    uid,
                    amt_cents,
                    occ_str,
                    cid,
                    final_note,
                    f"钱迹导入:{old_cat}/{r.get('二级分类','')}/{r.get('备注','')}".strip("/"),
                    needs_review,
                    review_kind,
                    review_reason,
                    dup_of_id,
                    created_str,
                    now,
                ),
            )
            recent_by_user[uid] = (cur.lastrowid, occ_dt, old_cat, amt_cents)
            inserted += 1
            total_cents += amt_cents

    return {
        "inserted": inserted,
        "skipped_existing": skipped_existing,
        "flagged_rapid_dup": flagged_rapid_dup,
        "imported_yuan": round(total_cents / 100.0, 2),
    }


if __name__ == "__main__":
    if len(sys.argv) > 1:
        target = Path(sys.argv[1]).resolve()
    else:
        candidates = sorted(ROOT.glob("QianJi_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            print("未找到 QianJi_*.csv 文件", file=sys.stderr)
            sys.exit(1)
        target = candidates[0]

    print(f"正在导入: {target.name}")
    res = import_qianji_csv(target)
    print("导入结果:", res)
