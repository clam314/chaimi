from __future__ import annotations

import base64
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from app.auth import Actor

CST = timezone(timedelta(hours=8))

# 改了表结构就加一：服务启动时据此判断要不要先备份、再升级
SCHEMA_VERSION = 9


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
    role TEXT NOT NULL DEFAULT 'member',
    password_hash TEXT NOT NULL DEFAULT '',
    webauthn_id TEXT NOT NULL DEFAULT '',
    voice_mode TEXT NOT NULL DEFAULT 'direct',
    disabled_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_label TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 成员绑定的通行密钥（Passkey / WebAuthn），一人可绑多把（如手机钥匙串 + 电脑 Windows Hello），只存公钥与凭证编号
CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id TEXT NOT NULL UNIQUE,
    public_key BLOB NOT NULL,
    alg INTEGER NOT NULL DEFAULT -7,
    sign_count INTEGER NOT NULL DEFAULT 0,
    transports TEXT NOT NULL DEFAULT '[]',
    label TEXT NOT NULL DEFAULT '',
    backed_up INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 一次性链接，用过即删。user_id 为空表示邀请新成员，对方设好密码或绑好通行密钥后才建成员
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    passkey_only INTEGER NOT NULL DEFAULT 0, -- 1 = 只能绑定通行密钥，不能设密码
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 给程序用的密钥。scope: assistant（记账、查账、处理识别任务）| backup（只能下载备份）
CREATE TABLE IF NOT EXISTS access_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    key_hint TEXT NOT NULL DEFAULT '',
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    last_used_at TEXT NOT NULL DEFAULT '',
    revoked_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 用登录授权接进来的助理（Gemini 这类只认 OAuth 的），见 oauth.py。助理本身是 access_keys 里 origin = 'oauth' 的一行，
-- 停用那一行，它手里的通行证就都不认了。client 是助理的服务器自己来登记的，approved_at 为空的还没有人允许过，过一天就清掉
CREATE TABLE IF NOT EXISTS oauth_clients (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    secret_hash TEXT NOT NULL DEFAULT '',
    redirect_uris TEXT NOT NULL,
    approved_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 点了允许后交给助理的一次性授权码，几分钟内换成通行证
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
    key_id INTEGER NOT NULL REFERENCES access_keys(id) ON DELETE CASCADE,
    redirect_uri TEXT NOT NULL,
    challenge TEXT NOT NULL,
    used_at TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL
);

-- 通行证。kind: access（带着它来访问）| refresh（用它换新的 access）。code_hash 是由哪个授权码换来的，收回时一起收回
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    client_id TEXT NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
    key_id INTEGER NOT NULL REFERENCES access_keys(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- 操作记录。topic: expense（账单改动，由触发器写入）| ledger（分类与规则）| account（成员、设备、密钥、备份）
-- 同一次操作的改动共用一个 batch（等于其中最小的 id）；为空表示不是经由服务改的，例如直接用工具改了库
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch INTEGER,
    at TEXT NOT NULL,
    actor_kind TEXT NOT NULL DEFAULT '',
    actor_id INTEGER,
    actor_name TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL,
    expense_id INTEGER,
    before_json TEXT NOT NULL DEFAULT '',
    after_json TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    undone_at TEXT NOT NULL DEFAULT ''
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

-- amount_cents 是实际计入的金额。退过一部分款的，当初付的是 amount_cents + refunded_cents
-- split_of_id：一次付款里有几类商品，按类拆成了几笔，这几笔都填第一笔的编号（包括第一笔自己）；没拆过的为空
-- purged_at 是从回收站里清掉的时间：不再显示、不能恢复，但这一行要留着，重传截图或重复导入时才认得出它
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    amount_cents INTEGER NOT NULL,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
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
    purged_at TEXT NOT NULL DEFAULT '',
    split_of_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 素材里认出的每一行，以及它最后怎么处理的。跳过的也留着，才查得到“那笔为什么没记上”
-- item_json 是识别出的原样，bill_key 与 expenses 里的同义，outcome 的取值见 pipeline.py
CREATE TABLE IF NOT EXISTS inbox_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_job_id INTEGER NOT NULL REFERENCES inbox_jobs(id) ON DELETE CASCADE,
    file_index INTEGER,
    bill_key TEXT NOT NULL,
    item_json TEXT NOT NULL,
    outcome TEXT NOT NULL,
    expense_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

-- 漏记提示：说过“没花钱”的日子
CREATE TABLE IF NOT EXISTS quiet_days (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    PRIMARY KEY (user_id, day)
);

-- 漏记提示：说过“这次没有”的固定账单。month 为空表示以后都不提醒
CREATE TABLE IF NOT EXISTS skipped_bills (
    label TEXT NOT NULL,
    month TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (label, month)
);

CREATE INDEX IF NOT EXISTS idx_expenses_occurred_at ON expenses(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_expenses_status_review ON expenses(status, needs_review);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_inbox_rows_job ON inbox_rows(inbox_job_id);
CREATE INDEX IF NOT EXISTS idx_inbox_rows_bill_key ON inbox_rows(bill_key);
CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);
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
    ("expenses", "refunded_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("expenses", "purged_at", "TEXT NOT NULL DEFAULT ''"),
    ("expenses", "split_of_id", "INTEGER REFERENCES expenses(id) ON DELETE SET NULL"),
    ("users", "role", "TEXT NOT NULL DEFAULT 'member'"),
    ("users", "password_hash", "TEXT NOT NULL DEFAULT ''"),
    ("users", "webauthn_id", "TEXT NOT NULL DEFAULT ''"),
    ("users", "voice_mode", "TEXT NOT NULL DEFAULT 'direct'"),
    ("users", "disabled_at", "TEXT NOT NULL DEFAULT ''"),
    ("auth_tokens", "last_seen_at", "TEXT NOT NULL DEFAULT ''"),
    ("invites", "passkey_only", "INTEGER NOT NULL DEFAULT 0"),
]

# 这几项变了才算“改了账单”，恢复前也用它们判断后来有没有人再改过
EXPENSE_TRACKED = (
    "user_id", "amount_cents", "refunded_cents", "occurred_at", "category_id", "merchant", "note", "status",
)
# 记录改动时连同这些一起存下来，恢复时才能还原到完全一样的状态
EXPENSE_SNAPSHOT = (
    *EXPENSE_TRACKED, "raw_excerpt", "image_path", "needs_review", "review_kind", "review_reason",
    "duplicate_of_id", "reviewed", "refund_at", "status_before_delete", "split_of_id",
)


def _row_json(alias: str) -> str:
    return "json_object(" + ", ".join(f"'{c}', {alias}.{c}" for c in EXPENSE_SNAPSHOT) + ")"


_SQL_NOW_CST = "strftime('%Y-%m-%d %H:%M:%S', 'now', '+8 hours')"

# 触发器会引用表里的列，改表结构前必须先卸掉；升级时回填旧数据也不该算成“有人改了账”。
# 每次启动都卸掉重建，保证与上面的字段清单一致。
DROP_TRIGGERS_SQL = [
    "DROP TRIGGER IF EXISTS trg_expense_created",
    "DROP TRIGGER IF EXISTS trg_expense_changed",
]

LATE_INDEXES_SQL = [
    "DROP INDEX IF EXISTS idx_expenses_user_amount",  # 旧版按计入金额建的；找同一笔账要按当初付的金额
    "CREATE INDEX IF NOT EXISTS idx_expenses_user_paid"
    " ON expenses(user_id, amount_cents + refunded_cents, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_expenses_job ON expenses(inbox_job_id)",
    "CREATE INDEX IF NOT EXISTS idx_expenses_bill_key ON expenses(bill_key)",
    "CREATE INDEX IF NOT EXISTS idx_expenses_duplicate_of ON expenses(duplicate_of_id)",
    "CREATE INDEX IF NOT EXISTS idx_expenses_split_of ON expenses(split_of_id) WHERE split_of_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_request_id ON inbox_jobs(request_id) WHERE request_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_activity_batch ON activity(batch)",
]

CREATE_TRIGGERS_SQL = [
    f"""
    CREATE TRIGGER trg_expense_created AFTER INSERT ON expenses
    BEGIN
        INSERT INTO activity (at, topic, expense_id, after_json)
        VALUES ({_SQL_NOW_CST}, 'expense', NEW.id, {_row_json("NEW")});
    END
    """,
    f"""
    CREATE TRIGGER trg_expense_changed AFTER UPDATE ON expenses
    WHEN {" OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in EXPENSE_TRACKED)}
    BEGIN
        INSERT INTO activity (at, topic, expense_id, before_json, after_json)
        VALUES ({_SQL_NOW_CST}, 'expense', NEW.id, {_row_json("OLD")}, {_row_json("NEW")});
    END
    """,
]


def _migrate(conn: sqlite3.Connection) -> None:
    for statement in DROP_TRIGGERS_SQL:
        conn.execute(statement)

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

    if ("users", "role") in added:
        # 旧版没有管理员，由 .env 里排第一位的成员（最早建的那个）接任
        conn.execute("UPDATE users SET role = 'admin' WHERE id = (SELECT MIN(id) FROM users)")

    for row in conn.execute("SELECT id FROM users WHERE webauthn_id = ''").fetchall():
        handle = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode("ascii")
        conn.execute("UPDATE users SET webauthn_id = ? WHERE id = ?", (handle, row["id"]))

    if ("expenses", "refunded_cents") in added:
        _backfill_inbox_rows(conn)

    for statement in (*LATE_INDEXES_SQL, *CREATE_TRIGGERS_SQL):
        conn.execute(statement)


def _backfill_inbox_rows(conn: sqlite3.Connection) -> None:
    """旧版没有逐行留底，先把记成账的那些行按账单补出来：识别记录里看得到，重新识别时也有得对照。"""
    for e in conn.execute(
        """
        SELECT e.*, j.files_json, c.name AS category_name FROM expenses e
        JOIN inbox_jobs j ON j.id = e.inbox_job_id
        JOIN categories c ON c.id = e.category_id
        ORDER BY e.id
        """
    ).fetchall():
        # bill_key 里是截图上原来的样子，账单后来可能改过
        key = e["bill_key"] or f"{e['user_id']}|{e['occurred_at'][:16]}|{e['amount_cents']}|{e['merchant']}"
        _, when, cents, merchant = key.split("|", 3)
        item = {
            "occurred_at": when + e["occurred_at"][len(when):], "has_clock": len(when) == 16,
            "amount_cents": int(cents), "tx_type": "expense", "merchant": merchant, "note": e["note"],
            "raw_excerpt": e["raw_excerpt"], "category_name": e["category_name"], "confidence": "high",
        }
        paths = [f.get("rel_path") for f in json.loads(e["files_json"] or "[]")]
        conn.execute(
            """
            INSERT INTO inbox_rows (inbox_job_id, file_index, bill_key, item_json, outcome, expense_id, created_at)
            VALUES (?, ?, ?, ?, 'recorded', ?, ?)
            """,
            (
                e["inbox_job_id"], paths.index(e["image_path"]) if e["image_path"] in paths else None,
                key, json.dumps(item, ensure_ascii=False), e["id"], e["created_at"],
            ),
        )


class Connection(sqlite3.Connection):
    """记着这次操作从操作记录的哪一条开始，好把编号告诉网页，让人一键撤销。"""

    mark = 0

    def batch(self) -> int | None:
        """这次操作的编号，要在改完之后取；什么都没改就是 None。"""
        return self.execute("SELECT MIN(id) FROM activity WHERE id > ?", (self.mark,)).fetchone()[0]


class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def connect(self) -> Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, factory=Connection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    @contextmanager
    def session(self, actor: Actor | None = None) -> Iterator[Connection]:
        """
        actor：这次写入算谁的操作，期间产生的操作记录会归为一次、记在这个人名下。会改账单、分类或账号的地方都要传。

        传了 actor 会立刻占住写锁，所以里面不要做耗时的事，也不要再开另一个会写库的 session。
        """
        conn = self.connect()
        try:
            if actor:
                # 先占写锁再记起点，别人同时写入的记录才不会算到这个人头上
                conn.execute("BEGIN IMMEDIATE")
                conn.mark = conn.execute("SELECT COALESCE(MAX(id), 0) FROM activity").fetchone()[0]
            yield conn
            if actor:
                conn.execute(
                    "UPDATE activity SET batch = ?, actor_kind = ?, actor_id = ?, actor_name = ? WHERE id > ?",
                    (conn.batch(), actor.kind, actor.ref_id, actor.name, conn.mark),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def needs_upgrade(self) -> bool:
        """是不是旧版留下的账本。空库或还没建库不算。"""
        if not self.db_path.exists():
            return False
        with self.session() as conn:
            has_ledger = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'expenses'").fetchone()
            return bool(has_ledger) and conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION

    def init_and_seed(self, member_names: list[str], couple_aliases: list[str]) -> None:
        """建表、升级、放入默认数据。外部请改用 backup.open_database()，它会在升级前先备份。"""
        now = now_cst_str()
        with self.session() as conn:
            conn.executescript(SCHEMA_SQL)
            # 补列和回填放在同一个事务里，中途断电不会留下只升级了一半的账本
            conn.execute("BEGIN IMMEDIATE")
            _migrate(conn)

            # .env 里的成员只在账本还没有任何成员时使用；之后加人走邀请，改 .env 不会再多出一个人
            if not conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                for name in dict.fromkeys(member_names):
                    handle = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode("ascii")
                    conn.execute(
                        "INSERT INTO users (name, payment_aliases, webauthn_id, created_at) VALUES (?, ?, ?, ?)",
                        (name, json.dumps(sorted({name, *couple_aliases}), ensure_ascii=False), handle, now),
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
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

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
