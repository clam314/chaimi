# 代码架构与二次开发说明文档 (Code & Architecture Guide)

本文档面向后续维护本项目的开发者与 AI 编程模型，说明代码目录结构、数据库 Schema、核心算法流水线、API 契约以及修改代码时必须遵守的核心不变量。

---

## 1. 目录与文件职责总览

```text
jizhang/
├── pyproject.toml              # Python 依赖声明 (Starlette, Uvicorn, HTTPX, Pydantic, python-multipart, python-dotenv)
├── .env.example                # 环境变量配置模板（不含任何真实密钥与个人信息）
├── Dockerfile                  # 单容器镜像构建文件 (Python 3.13 slim，前后端一体托管)
├── docker-compose.yml          # Docker Compose 启动编排，持久化挂载 ./data
├── MUSE_SKILL.md               # 供外部 AI 助理 (如 Muse) 直接挂载的接口使用规范与定时复核流程
├── docs/
│   ├── REQUIREMENTS.md         # 产品业务需求与状态流转契约文档
│   └── CODE_GUIDE.md           # 代码架构与二次开发指南（本文档）
├── app/                        # 后端核心包
│   ├── config.py               # 环境变量读取与路径初始化 (Settings 数据类)
│   ├── db.py                   # SQLite WAL 连接管理、建表 DDL、默认 10 分类与熟店规则种子、规则匹配器
│   ├── auth.py                 # 双轨鉴权：家庭成员长效会话 Token (Cookie/Bearer) + 外部助理静态 Bearer Token
│   ├── ai.py                   # 多模态模型调用层：主模型 Gemini REST + 备用 OpenAI 兼容接口 + 历史重分类批处理
│   ├── pipeline.py             # 收件箱异步任务调度器、定时自愈重试循环、确定性去重与分级落库流水线
│   └── main.py                 # Starlette ASGI 应用工厂、全部 /api/v1/* 路由处理器与静态 Web 资源挂载
├── web/                        # 移动端全屏 WebApp 前端（原生 ES Modules，无打包构建步骤）
│   ├── index.html              # 单页应用骨架（配对页 + 记账/流水/统计/设置 4 个 Tab 页 + 通用底部弹窗）
│   ├── styles.css              # iOS 安全区适配、防双击缩放数字盘样式、响应式卡片布局
│   ├── compress.js             # 浏览器端 Canvas 图片等比压缩模块（大图压至 <=1600px JPEG）
│   ├── app.js                  # 前端交互主逻辑（配对、加减法计算器、收件箱上传轮询、待核对裁决、统计钻取、设置）
│   └── manifest.json           # PWA / 主屏幕独立全屏窗口配置（图标由 scripts/generate_icons.py 生成）
├── scripts/
│   ├── generate_icons.py       # 纯标准库 (zlib/struct) 生成 iOS apple-touch-icon.png 与 PWA 图标，无需 Pillow
│   └── import_qianji.py        # 钱迹 CSV 账单幂等迁移脚本（分类映射、备注无损保留、15秒内连点重复标记）
└── tests/
    └── test_e2e.py             # 全链路端到端异步测试套件（覆盖鉴权、去重、撞车合并、模型降级、统计与热备）
```

---

## 2. 技术栈设计考量

1. **后端采用 `Starlette` + 原生 `sqlite3`（WAL 模式）**：
   - 路由与 SQL 查询完全显式直观，无 ORM 隐式懒加载陷阱，便于任何模型或开发者一眼定位逻辑。
   - 开启 `PRAGMA journal_mode=WAL` 与 `busy_timeout=10000`，完全满足家庭多端并发读写，且整个账本仅单个 `.db` 文件，可通过 SQLite 原生 `Connection.backup()` 实现零停机一致性热备份。
2. **前端采用零构建（Zero-Build）原生 ES Modules**：
   - 不引入 Node/Vite/Webpack 编译步骤与庞大的 `node_modules`，不引用任何外部 CDN 字体或脚本（消除国内移动网络白屏阻塞）。
   - 修改 `web/` 下任意 `.html` / `.css` / `.js` 文件保存后刷新浏览器即刻生效，极大地简化了后续 AI 模型直接修改前端 UI 的链路。

---

## 3. 数据库 Schema 详解 (`app/db.py`)

数据库默认位于 `DATA_DIR/jizhang.db`，共 6 张表：

### 3.1 `users`（家庭成员表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `name` | `TEXT UNIQUE` | 成员显示名称（由环境变量 `FAMILY_MEMBERS` 初始化，导入 CSV 时自动补齐新成员） |
| `payment_aliases` | `TEXT (JSON)` | 该成员在微信/支付宝中的昵称数组，用于过滤家庭内部转账 |
| `created_at` | `TEXT` | 创建时间 (`YYYY-MM-DD HH:MM:SS`, UTC+8) |

### 3.2 `auth_tokens`（设备登录会话表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `token_hash` | `TEXT PK` | 原始会话 Token (`jz_u_...`) 的 SHA-256 哈希（数据库不存明文 Token） |
| `user_id` | `INTEGER FK` | 关联 `users.id`（多对一，允许同一成员在手机和电脑同时配对登录） |
| `device_label` | `TEXT` | 设备 User-Agent 摘要 |
| `expires_at` | `TEXT` | 过期时间（默认签发 400 天） |
| `created_at` | `TEXT` | 签发时间 |

### 3.3 `categories`（扁平一级分类表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `name` | `TEXT UNIQUE` | 分类名称（如 `孩子`、`日常吃喝`） |
| `icon` | `TEXT` | Emoji 图标 |
| `sort_order` | `INTEGER` | 前端网格排列顺序（升序） |
| `is_active` | `INTEGER` | `1` 启用 / `0` 停用 |
| `quick_tags` | `TEXT (JSON)` | 字符串数组：记账页点选分类后浮现的快捷备注胶囊词 |
| `ai_hint` | `TEXT` | 自然语言分类边界定义，每次调用 AI 提取或重分类时动态拼入 Prompt |

### 3.4 `merchant_rules`（商户与收款人记忆字典）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `match_type` | `TEXT` | `exact`（精确相等，优先级更高）或 `contains`（子串包含，大小写不敏感） |
| `pattern` | `TEXT` | 匹配关键词（如 `特来电`、`(*强)`、`物业`） |
| `min_amount_cents` | `INTEGER NULL` | 可选最小金额（单位：分） |
| `max_amount_cents` | `INTEGER NULL` | 可选最大金额（单位：分，如 `7000` 表示 ≤70 元） |
| `category_id` | `INTEGER FK` | 命中后强制指定的分类 ID |
| `default_note` | `TEXT` | 当原记录无商品备注时自动填充的默认备注（如 `停车费`） |
| `hit_count` | `INTEGER` | 累计命中次数（用于设置页按高频排序展示） |

### 3.5 `inbox_jobs`（收件箱异步任务表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增任务 ID |
| `user_id` | `INTEGER FK` | 上传该素材的成员 ID |
| `input_type` | `TEXT` | `images`（含 1~N 张图片）或 `text`（纯自然语言短句） |
| `files_json` | `TEXT (JSON)` | 数组：`[{rel_path, orig_name, sha256, mime_type}]`，其中 `rel_path` 相对于 `DATA_DIR/uploads/` |
| `raw_text_input` | `TEXT` | 用户输入的文本或传图附带的补充说明 |
| `status` | `TEXT` | `pending` → `processing` → `done` / `waiting_retry` / `failed` |
| `provider_used` | `TEXT` | 实际完成解析的提供方：`gemini` / `fallback` / `muse` |
| `parsed_count` | `INTEGER` | 最终成功入库的账单条数 |
| `retry_count` | `INTEGER` | 失败重试次数（`< 20` 次由后台定时循环自动重试） |
| `error_msg` | `TEXT` | 最近一次模型调用失败原因（前端顶部状态条可见） |

### 3.6 `expenses`（核心支出流水表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `external_id` | `TEXT UNIQUE` | 可选外部幂等键（用于客户端 `request_id` 防重提，或导入 CSV 的原始账单号如 `qj...`） |
| `user_id` | `INTEGER FK` | 记账/付款成员 ID |
| `amount_cents` | `INTEGER` | **金额（整数“分”）**，所有统计求和均用整数运算，杜绝浮点精度误差 |
| `occurred_at` | `TEXT` | 消费发生时间 `YYYY-MM-DD HH:MM:SS` |
| `category_id` | `INTEGER FK` | 关联 `categories.id` |
| `merchant` | `TEXT` | 商户或收款对象原名 |
| `note` | `TEXT` | 具体商品或用途备注（统计钻取的核心聚合字段） |
| `raw_excerpt` | `TEXT` | 截图该行原始文本或导入来源摘要 |
| `source` | `TEXT` | `manual` / `ai_image` / `ai_text` / `muse` / `csv_import` |
| `inbox_job_id` | `INTEGER FK` | 关联 `inbox_jobs.id` |
| `image_path` | `TEXT` | 凭证图片相对路径（非空时前端可点击查看原图） |
| `status` | `TEXT` | **`active`**（正式计入总支出）、**`pending_confirm`**（暂挂起不计入总支出）、**`deleted`**（软删除） |
| `needs_review` | `INTEGER` | `0` 无需核对 / `1` 待核对 |
| `review_reason` | `TEXT` | 标记待核对的具体原因说明 |
| `duplicate_of_id` | `INTEGER FK` | 当因疑似重记而挂起时，指向疑似撞车的已有 `expenses.id` |
| `reviewed_by_muse` | `INTEGER` | 是否已被核对流程确认过 (`0`/`1`) |

---

## 4. 关键模块与代码执行路径详解

### 4.1 多模态模型解析与自动降级 (`app/ai.py`)
- 入口函数：`parse_with_ai(settings, reference_time, categories, image_files, raw_text)`。
- **主模型 (`_call_gemini`)**：直接请求 Gemini REST `generateContent` 接口，通过 `responseMimeType: "application/json"` + `GEMINI_RESPONSE_SCHEMA` 强制结构化输出，内置 1 次瞬时故障退避重试。
- **备用模型 (`_call_fallback_openai`)**：当 `GEMINI_API_KEY` 未配置或 `_call_gemini` 抛出超时/HTTP 异常时，若配置了 `FALLBACK_API_KEY`，立即以标准 OpenAI `chat/completions` 多模态格式（`image_url` Base64 Data URI + `response_format: {"type": "json_object"}`）调用备用模型。
- **全断联异常 (`AIUnavailableError`)**：若主备均未配置或均失败，抛出 `AIUnavailableError`，由 `InboxProcessor.process_job` 捕获并将任务置为 `waiting_retry`。

### 4.2 确定性入库与去重流水线 (`app/pipeline.py`)
- 核心函数：`ingest_parsed_items(...)`。无论是 `Gemini`、`Fallback` 还是外部助理通过 `/inbox/{id}/complete` 回填的结果，**统一经过此函数入库**：
  1. **Step 1**：过滤 `refund / income / repayment` 及命中 `couple_aliases` 的内部互转；
  2. **Step 2**：查询同 `user_id`、同分钟 `substr(occurred_at, 1, 16)`、同 `amount_cents` 的非删除记录，通过 `_merchants_compatible()` 判断店名前缀或包含关系（兼容长店名 `...` 截断），命中则判定为连续截图重叠行静默跳过；
  3. **Step 3**：调用 `db.match_merchant_rule()` 匹配熟店字典，命中则覆盖分类与默认备注，并将置信度提升为 `high`；
  4. **Step 4**：查询同 `user_id` 在 `occurred_at` 前后 `±1 天` 内是否已有同金额的 `manual` / `muse` 正式账单；若有则设为 `status='pending_confirm'` 并记录 `duplicate_of_id`；
  5. **Step 5**：未命中字典的 `≥ 200 元` 个人转账设为 `pending_confirm`；低置信度消费设为 `active + needs_review=1`；其余设为 `active + needs_review=0`。

### 4.3 HTTP API 路由速查表 (`app/main.py`)

所有接口前缀为 `/api/v1`（除 `/health`、`/auth/members`、`/auth/pair` 外均需鉴权）：

| 方法 | 路径 | 功能说明 |
| :--- | :--- | :--- |
| `GET` | `/health` | 健康检查及主备 AI 密钥是否已配置 |
| `GET` | `/auth/members` | 获取家庭成员列表（供配对页渲染按钮） |
| `POST` | `/auth/pair` | 校验 `pair_code` 与 `user_name`，签发长效 Token 与 Cookie |
| `GET` | `/meta` | 获取当前登录者信息、成员表、分类表、待核对数量与收件箱排队数量 |
| `POST` | `/inbox` | 上传图片 (`multipart/form-data` 字段 `files`) 或文本 JSON (`{"text": "..."}`)；传 `sync=1`/`true` 可同步等待解析结果 |
| `GET` | `/inbox/recent` | 最近 25 条收件箱任务状态（滞留/重试中任务置顶） |
| `GET` | `/inbox/pending` | 拉取所有 `pending / waiting_retry` 任务（供外部助理故障接管） |
| `POST` | `/inbox/{job_id}/retry` | 手动立即触发单条收件箱任务重试 |
| `POST` | `/inbox/{job_id}/complete` | 外部助理代为识图后回填 `{"items": [...]}` 完结任务 |
| `GET` | `/expenses` | 多条件分页查询流水（支持 `month`, `from`, `to`, `category_id/name`, `user_id/name`, `keyword`, `source`, `status`, `needs_review`），返回列表及匹配的 `active_sum_yuan` |
| `POST` | `/expenses` | 直接新增单笔或批量 (`{"items": [...]}`) 正式支出；支持中文 `category_name`、`user_name` 与幂等 `request_id` |
| `PATCH` | `/expenses/{id}` | 修改单笔支出字段；支持 `save_merchant_rule: true` 同步写入记忆字典 |
| `DELETE` | `/expenses/{id}` | 软删除账单 (`status='deleted'`) |
| `POST` | `/expenses/{id}/restore` | 撤销软删除恢复为 `active` |
| `GET` | `/review-queue` | 获取所有待核对记录（含撞车对照的原账单 `duplicate_target`）；传 `?recent_days=2` 附带近期全量已入账流水供外部助理全局复核 |
| `POST` | `/expenses/{id}/resolve` | 裁决存疑账单：`action` 支持 `confirm` / `update` / `merge_into_existing` / `discard`，可选 `save_merchant_rule` |
| `GET` | `/stats/monthly` | 统计看板接口：`?month=YYYY-MM` 按月统计或 `?month=YYYY` 按年统计，含环比、各分类占比及类内按备注聚合的 `top_items`、成员分布、Top 10 大额单笔 |
| `POST` | `/categories` | 新增一级分类 |
| `PATCH` | `/categories/{id}` | 编辑分类图标、名称、快捷词、`ai_hint` 或启停状态 |
| `POST` | `/categories/reclassify` | 调用 AI 按保留的商户与备注批量重整历史账单分类 |
| `GET/POST/DELETE` | `/merchant-rules` | 查询、新增、删除商户/收款人自动归类规则 |
| `GET` | `/export/csv` | 导出带 UTF-8 BOM 的 Excel 友好 CSV 账单文件 |
| `GET` | `/admin/backup` | 下载 SQLite 一致性在线热备份 `.db` 快照 |
| `GET` | `/uploads/{rel_path}` | 鉴权读取上传的账单凭证图片 |

---

## 5. 给后续修改代码的 AI 模型的开发守则 (Guardrails for AI Agents)

当其他大模型受命修改或扩展本仓库时，**必须遵守以下约束**：

1. **金额精度守则**：数据库读写与后端内部计算一律使用整数分 `amount_cents` (`int(round(float(yuan) * 100))`)，严禁在 SQLite 中将金额改成 `REAL/FLOAT`。
2. **总额口径守则**：任何统计报表、分类求和、月度汇总 SQL **必须限定 `WHERE status = 'active'`**。`pending_confirm`（挂起待确认）与 `deleted`（软删除）绝对不能混入支出总额。
3. **通用平台防污染守则**：在 `_upsert_merchant_rule` 中保留对 `拼多多 / 淘宝 / 京东 / 美团 / 抖音` 等综合平台的拦截，禁止将整个综合电商平台绑定死到某一个分类。
4. **前端无构建与国内网络守则**：修改 `web/` 时保持原生 ES Module 结构，不要往 `index.html` 中引入 `unpkg` / `jsdelivr` / `googleapis` 等外部公共 CDN 链接，确保离线/国内移动网络下秒开。同时保持按钮与键盘的 `touch-action: manipulation`，防止 iOS Safari 快速连按数字时触发双击放大。
5. **隐私与脱敏守则**：严禁在代码默认值、测试用例、文档或提交记录中硬编码任何真实用户的个人姓名、昵称、真实账单流水、密钥或服务器 IP；所有本地 `.csv` / `.xlsx` 账单与个人截图必须保持被 `.gitignore` 忽略。
6. **回归验证命令**：每次修改完成后，必须执行以下两条命令并确保零报错通过：
   ```bash
   node --check web/compress.js && node --check web/app.js
   .venv/bin/python tests/test_e2e.py
   ```
