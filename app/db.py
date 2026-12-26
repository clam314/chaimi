from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

CST = timezone(timedelta(hours=8))


def now_cst_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


DEFAULT_CATEGORIES: list[dict[str, Any]] = [
    {
        "name": "孩子",
        "icon": "👶",
        "sort_order": 10,
        "quick_tags": ["托育", "奶粉", "衣服", "玩具", "医疗保健"],
        "ai_hint": "最高优先级：凡用于孩子的奶粉、尿布、托育学费与餐费、童装童鞋、玩具绘本、儿科看病与保健品，一律归入孩子。",
    },
    {
        "name": "日常吃喝",
        "icon": "🍚",
        "sort_order": 20,
        "quick_tags": ["三餐", "外卖", "买菜水果", "咖啡奶茶", "零食面包"],
        "ai_hint": "日常三餐、工作餐、外卖、买菜生鲜、山姆日常食品采购、水果、零食、面包、咖啡、奶茶饮料。",
    },
    {
        "name": "车与交通",
        "icon": "🚗",
        "sort_order": 30,
        "quick_tags": ["停车费", "汽车充电", "保养维修", "打车/电驴", "高速保险"],
        "ai_hint": "汽车充电费、加油、停车费（含商场物业收取的零散停车费）、高速通行费、洗车、维修保养、车险、车载配件，以及打车、公交地铁、电动车充电。",
    },
    {
        "name": "固定账单",
        "icon": "🏠",
        "sort_order": 40,
        "quick_tags": ["电费", "水燃气", "物业车位", "话费宽带", "软件订阅"],
        "ai_hint": "水费、电费、燃气费、住宅物业管理费、固定车位管理费、手机话费、宽带网费、软件会员/云服务/梯子/车载娱乐包等周期性账单。",
    },
    {
        "name": "居家百货",
        "icon": "🛒",
        "sort_order": 50,
        "quick_tags": ["日用耗材", "家电五金", "厨房卫浴", "宠物用品", "快递杂费"],
        "ai_hint": "家庭日用消耗品（纸巾洗衣液等）、厨房卫浴物件、餐具地垫、五金工具（插排、线槽、电池、止逆阀、挂架）、大小家电（如油烟机）、宠物猫粮猫砂、快递运费。",
    },
    {
        "name": "孝亲人情",
        "icon": "🧧",
        "sort_order": 60,
        "quick_tags": ["孝敬父母", "亲友红包", "请客送礼"],
        "ai_hint": "最高优先级：给双方父母的生活费、给父母买衣服药品与看病，以及亲戚朋友红包、份子钱、节日送礼、请人吃饭。",
    },
    {
        "name": "服饰美妆",
        "icon": "👗",
        "sort_order": 70,
        "quick_tags": ["衣服鞋帽", "护肤美妆", "理发护理"],
        "ai_hint": "大人的衣服、裤子、鞋帽配饰、护肤品（面霜防晒精华等）、化妆品、美发个护。",
    },
    {
        "name": "聚餐玩乐",
        "icon": "🎉",
        "sort_order": 80,
        "quick_tags": ["外出大餐", "电影玩乐", "旅行度假"],
        "ai_hint": "周末或纪念日外出下馆子大餐（火锅、聚餐等）、电影演出、游乐门票、外出旅行机酒消费。",
    },
    {
        "name": "数码与自我",
        "icon": "💻",
        "sort_order": 90,
        "quick_tags": ["数码配件", "学习考试", "运动健身"],
        "ai_hint": "大人的电子数码设备与配件（耳机、便携屏、智能门铃、鼠标、网络配件）、书籍课程、驾照/考证报名费、运动器材与场馆。",
    },
    {
        "name": "医疗健康",
        "icon": "💊",
        "sort_order": 100,
        "quick_tags": ["常备买药", "门诊看病", "医疗器械"],
        "ai_hint": "大人门诊看病、体检、药店购买家庭常备药、体温计/耳温枪/通鼻贴等家用医疗健康用品。",
    },
]

DEFAULT_MERCHANT_RULES: list[dict[str, Any]] = [
    {"match_type": "contains", "pattern": "特来电", "category_name": "车与交通", "default_note": "汽车充电"},
    {"match_type": "contains", "pattern": "星星充电", "category_name": "车与交通", "default_note": "汽车充电"},
    {"match_type": "contains", "pattern": "小桔充电", "category_name": "车与交通", "default_note": "汽车充电"},
    {"match_type": "contains", "pattern": "捷顺", "category_name": "车与交通", "default_note": "停车费"},
    {"match_type": "contains", "pattern": "科拓", "category_name": "车与交通", "default_note": "停车费"},
    {"match_type": "contains", "pattern": "ETCP", "category_name": "车与交通", "default_note": "停车费"},
    {"match_type": "contains", "pattern": "滴滴", "category_name": "车与交通", "default_note": "打车"},
    {"match_type": "contains", "pattern": "瑞幸", "category_name": "日常吃喝", "default_note": "咖啡"},
    {"match_type": "contains", "pattern": "星巴克", "category_name": "日常吃喝", "default_note": "咖啡"},
    {"match_type": "contains", "pattern": "Manner", "category_name": "日常吃喝", "default_note": "咖啡"},
    {"match_type": "contains", "pattern": "喜茶", "category_name": "日常吃喝", "default_note": "奶茶"},
    {"match_type": "contains", "pattern": "霸王茶姬", "category_name": "日常吃喝", "default_note": "奶茶"},
    {"match_type": "contains", "pattern": "奈雪", "category_name": "日常吃喝", "default_note": "奶茶"},
    {"match_type": "contains", "pattern": "麦当劳", "category_name": "日常吃喝", "default_note": "三餐"},
    {"match_type": "contains", "pattern": "肯德基", "category_name": "日常吃喝", "default_note": "三餐"},
    {"match_type": "contains", "pattern": "山姆", "category_name": "日常吃喝", "default_note": "山姆采购"},
    {"match_type": "contains", "pattern": "钱大妈", "category_name": "日常吃喝", "default_note": "买菜"},
    {"match_type": "contains", "pattern": "盒马", "category_name": "日常吃喝", "default_note": "买菜生鲜"},
    {"match_type": "contains", "pattern": "供电", "category_name": "固定账单", "default_note": "电费"},
    {"match_type": "contains", "pattern": "国网", "category_name": "固定账单", "default_note": "电费"},
    {"match_type": "contains", "pattern": "南方电网", "category_name": "固定账单", "default_note": "电费"},
    {"match_type": "contains", "pattern": "燃气", "category_name": "固定账单", "default_note": "燃气费"},
    {"match_type": "contains", "pattern": "水务", "category_name": "固定账单", "default_note": "水费"},
    {"match_type": "contains", "pattern": "自来水", "category_name": "固定账单", "default_note": "水费"},
    {"match_type": "contains", "pattern": "中国移动", "category_name": "固定账单", "default_note": "话费宽带"},
    {"match_type": "contains", "pattern": "中国电信", "category_name": "固定账单", "default_note": "话费宽带"},
    {"match_type": "contains", "pattern": "中国联通", "category_name": "固定账单", "default_note": "话费宽带"},
    {"match_type": "contains", "pattern": "丰巢", "category_name": "居家百货", "default_note": "快递"},
    {"match_type": "contains", "pattern": "顺丰", "category_name": "居家百货", "default_note": "快递"},
    {"match_type": "contains", "pattern": "菜鸟", "category_name": "居家百货", "default_note": "快递"},
    # 商场物业零散金额自动判为停车费 (<= 70元)
    {
        "match_type": "contains",
        "pattern": "物业",
        "max_amount_cents": 7000,
        "category_name": "车与交通",
        "default_note": "停车费",
    },
]


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    payment_aliases TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_label TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    icon TEXT NOT NULL DEFAULT '📌',
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_active INTEGER NOT NULL DEFAULT 1,
    quick_tags TEXT NOT NULL DEFAULT '[]',
    ai_hint TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS merchant_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_type TEXT NOT NULL DEFAULT 'contains',
    pattern TEXT NOT NULL,
    min_amount_cents INTEGER,
    max_amount_cents INTEGER,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    default_note TEXT NOT NULL DEFAULT '',
    hit_count INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    input_type TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    raw_text_input TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    provider_used TEXT NOT NULL DEFAULT '',
    parsed_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    error_msg TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    amount_cents INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    merchant TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    raw_excerpt TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    inbox_job_id INTEGER REFERENCES inbox_jobs(id) ON DELETE SET NULL,
    image_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT NOT NULL DEFAULT '',
    duplicate_of_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL,
    reviewed INTEGER NOT NULL DEFAULT 0,
    review_kind TEXT NOT NULL DEFAULT '',
    bill_key TEXT NOT NULL DEFAULT '',
    refund_at TEXT NOT NULL DEFAULT '',
    status_before_delete TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_expenses_occurred_at ON expenses(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_expenses_status_review ON expenses(status, needs_review);
CREATE INDEX IF NOT EXISTS idx_expenses_user_amount ON expenses(user_id, amount_cents, occurred_at);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox_jobs(status, created_at);
"""

# 旧库升级：缺列则补列。索引依赖新列，必须在补列之后再建。
ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("merchant_rules", "origin", "TEXT NOT NULL DEFAULT 'user'"),
    ("inbox_jobs", "request_id", "TEXT"),
    ("inbox_jobs", "result_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("expenses", "review_kind", "TEXT NOT NULL DEFAULT ''"),
    ("expenses", "bill_key", "TEXT NOT NULL DEFAULT ''"),
    ("expenses", "refund_at", "TEXT NOT NULL DEFAULT ''"),
    ("expenses", "status_before_delete", "TEXT NOT NULL DEFAULT ''"),
]

POST_MIGRATION_SQL = """
CREATE INDEX IF NOT EXISTS idx_expenses_bill_key ON expenses(bill_key);
CREATE INDEX IF NOT EXISTS idx_expenses_duplicate_of ON expenses(duplicate_of_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_request_id ON inbox_jobs(request_id) WHERE request_id IS NOT NULL;
"""


def _migrate(conn: sqlite3.Connection) -> None:
    added: set[tuple[str, str]] = set()
    for table, column, ddl in ADDED_COLUMNS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            added.add((table, column))

    if ("merchant_rules", "origin") in added:
        for rule in DEFAULT_MERCHANT_RULES:
            conn.execute(
                "UPDATE merchant_rules SET origin = 'builtin' WHERE pattern = ? AND default_note = ?",
                (rule["pattern"], rule["default_note"]),
            )

    if ("expenses", "review_kind") in added:
        # 旧版 72 小时自动消标按 created_at 计算，会把历史导入的“疑似连点重复”瞬间清掉
        # （人工核对过的记录 review_reason 会被清空，仍有原因说明是被误清的），这里恢复提示。
        conn.execute(
            """
            UPDATE expenses SET needs_review = 1
            WHERE status = 'active' AND needs_review = 0
              AND source = 'csv_import' AND duplicate_of_id IS NOT NULL AND review_reason != ''
            """
        )
        conn.execute(
            """
            UPDATE expenses
            SET review_kind = CASE
                WHEN duplicate_of_id IS NOT NULL THEN 'duplicate'
                WHEN status = 'pending_confirm' THEN 'transfer'
                ELSE 'category' END
            WHERE status = 'pending_confirm' OR (status = 'active' AND needs_review = 1)
            """
        )

    if ("expenses", "bill_key") in added:
        conn.execute(
            """
            UPDATE expenses
            SET bill_key = user_id || '|' || substr(occurred_at, 1, 16) || '|' || amount_cents || '|' || merchant
            WHERE source = 'ai_image'
            """
        )

    expense_columns = {r["name"] for r in conn.execute("PRAGMA table_info(expenses)").fetchall()}
    if "reviewed_by_muse" in expense_columns:
        # 旧版把某个具体助理的名字写进了数据里，统一换成与品牌无关的说法
        conn.execute("ALTER TABLE expenses RENAME COLUMN reviewed_by_muse TO reviewed")
        conn.execute("UPDATE expenses SET source = 'assistant' WHERE source = 'muse'")
        conn.execute("UPDATE inbox_jobs SET provider_used = 'assistant' WHERE provider_used = 'muse'")

    conn.executescript(POST_MIGRATION_SQL)


class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_and_seed(self, member_names: list[str], couple_aliases: list[str]) -> None:
        now = now_cst_str()
        with self.session() as conn:
            conn.executescript(SCHEMA_SQL)
            _migrate(conn)

            # Seed users
            for name in member_names:
                existing = conn.execute("SELECT id FROM users WHERE name = ?", (name,)).fetchone()
                if not existing:
                    aliases = sorted({name, *couple_aliases})
                    conn.execute(
                        "INSERT INTO users (name, payment_aliases, created_at) VALUES (?, ?, ?)",
                        (name, json.dumps(aliases, ensure_ascii=False), now),
                    )

            # Seed categories if empty
            cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
            if cat_count == 0:
                for cat in DEFAULT_CATEGORIES:
                    conn.execute(
                        """
                        INSERT INTO categories (name, icon, sort_order, is_active, quick_tags, ai_hint)
                        VALUES (?, ?, ?, 1, ?, ?)
                        """,
                        (
                            cat["name"],
                            cat["icon"],
                            cat["sort_order"],
                            json.dumps(cat["quick_tags"], ensure_ascii=False),
                            cat["ai_hint"],
                        ),
                    )

            # Seed merchant rules if empty
            rule_count = conn.execute("SELECT COUNT(*) FROM merchant_rules").fetchone()[0]
            if rule_count == 0:
                cat_map = {
                    r["name"]: r["id"]
                    for r in conn.execute("SELECT id, name FROM categories").fetchall()
                }
                for rule in DEFAULT_MERCHANT_RULES:
                    cid = cat_map.get(rule["category_name"])
                    if cid:
                        conn.execute(
                            """
                            INSERT INTO merchant_rules
                                (match_type, pattern, min_amount_cents, max_amount_cents, category_id, default_note, origin, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, 'builtin', ?)
                            """,
                            (
                                rule["match_type"],
                                rule["pattern"],
                                rule.get("min_amount_cents"),
                                rule.get("max_amount_cents"),
                                cid,
                                rule["default_note"],
                                now,
                            ),
                        )

    def auto_expire_stale_review_flags(self, hours: int = 72) -> int:
        """
        超过 72 小时未修改的“仅分类拿不准”的已入账记录，自动消掉问号并保持原分类，避免红点无限堆积。

        只处理分类类疑问：疑似重复 / 疑似已退款关系到总额对不对，必须等人拍板，不能过期作废。
        计时用 updated_at（最近一次被标记或修改的时间）而不是 created_at，否则给旧账打的问号会立刻消失。
        """
        cutoff = (datetime.now(CST) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self.session() as conn:
            cur = conn.execute(
                """
                UPDATE expenses
                SET needs_review = 0, review_kind = '', updated_at = ?
                WHERE status = 'active' AND needs_review = 1 AND updated_at < ?
                  AND review_kind IN ('', 'category', 'released')
                """,
                (now_cst_str(), cutoff),
            )
            return cur.rowcount
