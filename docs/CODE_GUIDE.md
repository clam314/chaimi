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
├── ASSISTANT_SKILL.md          # 供任意外部 AI 助理直接挂载的接口使用规范、代识别流程与定时复核流程
├── docs/
│   ├── REQUIREMENTS.md         # 产品业务需求与状态流转契约文档
│   └── CODE_GUIDE.md           # 代码架构与二次开发指南（本文档）
├── app/                        # 后端核心包
│   ├── config.py               # 环境变量读取与路径初始化 (Settings 数据类)
│   ├── db.py                   # SQLite WAL 连接管理、建表 DDL、旧库自动补列迁移、默认 10 分类与熟店规则种子
│   ├── auth.py                 # 双轨鉴权：家庭成员长效会话 Token (Cookie/Bearer) + 外部助理静态 Bearer Token
│   ├── ai.py                   # 模型调用层：Gemini / OpenAI 兼容两种协议、按配置顺序切换 + 历史重分类批处理
│   ├── ledger.py               # 业务规则层：金额/时间校验、商户识别、熟店记忆、重复与退款匹配、删除/恢复/合并
│   ├── pipeline.py             # 收件箱异步任务调度器、定时自愈重试循环、确定性去重与分级落库流水线
│   └── main.py                 # Starlette ASGI 应用工厂、全部 /api/v1/* 路由处理器与静态 Web 资源挂载
├── web/                        # 移动端全屏 WebApp 前端（原生 ES Modules，无打包构建步骤）
│   ├── index.html              # 单页应用骨架（配对页 + 记账/流水/统计/设置 4 个 Tab 页 + 通用底部弹窗）
│   ├── styles.css              # 暖曜石手账视觉系统、iOS 安全区适配、立体计算器按键与毛玻璃导航样式
│   ├── icons.js                # 定制线性 SVG 矢量图标库与 10 大分类专属柔和色彩映射
│   ├── compress.js             # 浏览器端 Canvas 图片等比压缩模块（大图压至 <=1600px JPEG，长截图切片）
│   ├── app.js                  # 前端交互主逻辑（配对、加减法计算器、收件箱上传轮询、待核对裁决、统计钻取、设置）
│   └── manifest.json           # PWA / 主屏幕独立全屏窗口配置（图标由 scripts/generate_icons.py 生成）
├── scripts/
│   ├── generate_icons.py       # 纯标准库 (zlib/struct) 生成 iOS apple-touch-icon.png 与 PWA 图标，无需 Pillow
│   └── import_qianji.py        # 钱迹 CSV 账单幂等迁移脚本（分类映射、备注无损保留、15秒内连点重复标记）
└── tests/
    ├── test_e2e.py             # 全链路端到端异步测试套件（覆盖鉴权、去重、撞车合并、模型降级、统计与热备）
    ├── test_business_rules.py  # 业务规则回归测试，每个用例对应一条“总支出必须算对”的规则
    └── test_ai_setup.py        # AI 接入方式测试：模型可不配/可换服务商、外部助理可替换、旧变量名兼容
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
| `origin` | `TEXT` | `user`（用户教的，始终优先）或 `builtin`（内置品牌规则，仅在看不出具体商品时兜底） |

### 3.5 `inbox_jobs`（收件箱异步任务表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增任务 ID |
| `user_id` | `INTEGER FK` | 上传该素材的成员 ID |
| `input_type` | `TEXT` | `images`（含 1~N 张图片）或 `text`（纯自然语言短句） |
| `files_json` | `TEXT (JSON)` | 数组：`[{rel_path, orig_name, sha256, mime_type, done, item_count}]`，其中 `rel_path` 相对于 `DATA_DIR/uploads/`；`done` 表示该图已识别入账，重试时跳过 |
| `raw_text_input` | `TEXT` | 用户输入的文本或传图附带的补充说明 |
| `status` | `TEXT` | `pending` → `processing` → `done` / `waiting_retry` / `failed` / `discarded`（用户放弃） |
| `provider_used` | `TEXT` | 实际完成识别的模型名，外部助理代识别时为 `assistant`（旧数据里可能是 `gemini` / `fallback`） |
| `parsed_count` | `INTEGER` | 最终成功入库的账单条数 |
| `retry_count` | `INTEGER` | 失败重试次数（间隔逐次翻倍、最长 6 小时，满 30 次转 `failed`；没配模型时任务停在 `pending` 等助理来取，不计次） |
| `error_msg` | `TEXT` | 最近一次模型调用失败原因，已脱敏（前端顶部状态条可见） |
| `request_id` | `TEXT UNIQUE` | 一句话快记的客户端幂等键 |
| `result_json` | `TEXT (JSON)` | 累计处理结果：入账、跳过非消费、跳过重叠、待核对、匹配退款的笔数 |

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
| `source` | `TEXT` | `manual` / `ai_image` / `ai_text` / `assistant` / `csv_import`（写入与筛选时仍接受旧值 `muse`，按 `assistant` 处理） |
| `inbox_job_id` | `INTEGER FK` | 关联 `inbox_jobs.id` |
| `image_path` | `TEXT` | 凭证图片相对路径（非空时前端可点击查看原图） |
| `status` | `TEXT` | **`active`**（正式计入总支出）、**`pending_confirm`**（暂挂起不计入总支出）、**`deleted`**（软删除） |
| `needs_review` | `INTEGER` | `0` 无需核对 / `1` 待核对 |
| `review_kind` | `TEXT` | 待核对类型：`category`（分类拿不准）、`duplicate`（疑似重复）、`transfer`（大额个人转账）、`refund`（疑似已退款）、`released`（原重复对象被删而放行）。只有 `category` / `released` 会 72 小时过期 |
| `review_reason` | `TEXT` | 标记待核对的具体原因说明 |
| `duplicate_of_id` | `INTEGER FK` | 当因疑似重记而挂起时，指向疑似撞车的已有 `expenses.id` |
| `reviewed` | `INTEGER` | 是否已被核对流程确认过 (`0`/`1`) |
| `bill_key` | `TEXT` | 截图原始行身份 `上传成员\|时间\|金额\|商户`，入库后**不可修改**，重叠去重只认它 |
| `refund_at` | `TEXT` | 命中该账单的退款时间（分钟），防止同一条退款被反复处理 |
| `status_before_delete` | `TEXT` | 软删除前的状态，恢复时还原 |

---

## 4. 关键模块与代码执行路径详解

### 4.1 谁来识别与模型调用 (`app/config.py` + `app/ai.py`)
- **识别方 `Settings.recognizer`**，由配置推导，不存库，改配置重启即切换：

  | 值 | 条件 | 行为 |
  | :--- | :--- | :--- |
  | `model` | 至少配了一个模型 | 服务端识别；全部失败时进 `waiting_retry`，助理可接管 |
  | `assistant` | 没配模型，但接了外部助理 | 任务停在 `pending`，等助理通过 `/inbox/pending` + `/complete` 处理；日后配上模型会自动接着识别 |
  | `none` | 都没有 | `POST /inbox` 返回 409，前端收起截图、一句话与 AI 重分类入口 |

- **模型配置 `AIModel(role, protocol, model, base_url, api_key)`**：由 `load_ai_models()` 从 `AI_*`（主）与 `AI_FALLBACK_*`（备）读取，两组都可留空；配置写错的那组会被忽略并记入 `ai_problems`，显示在日志与设置页。旧变量 `GEMINI_*` / `FALLBACK_*` 仍兼容，某组只要填了新变量就整组以新变量为准，不混用。
- **入口函数**：`parse_with_ai(settings, reference_time, categories, image_file, raw_text)`，**一次只识别一张截图或一句话**；多图由 `InboxProcessor` 逐张调用（并发 3）。
- **调用链**：`_ask_models` 按顺序逐个尝试 → `_call_model` 按协议分发，瞬时故障重试 1 次，4xx 直接换下一个 → `_call_gemini`（`generateContent` + `responseSchema`）或 `_call_openai_compatible`（`chat/completions` + Base64 Data URI）。
- **兼容差异的处理**：各家对 OpenAI 格式的支持程度不同，因此不发送 `temperature`；`response_format` 被 400/422 拒绝时去掉重发并记住；`_parse_json_reply` 容忍代码围栏、`<think>` 与客套话；结构不对（缺 `items`）算该模型失败，不能当成“没有账单”。
- **全部失败 (`AIUnavailableError`)**：由 `InboxProcessor.process_job` 捕获并将任务置为 `waiting_retry`。对外错误信息一律经 `describe_ai_error()` 脱敏，不要直接输出 `str(exc)`；密钥只放请求头。

### 4.2 确定性入库与去重流水线 (`app/pipeline.py` + `app/ledger.py`)
- 核心函数：`ingest_parsed_items(conn, ...)`，每次处理**一张截图或一句话**，在调用方事务内执行（入库与“该图已完成”标记同时提交）。无论是哪个模型、还是外部助理通过 `/inbox/{id}/complete` 回填的结果，**统一经过此函数入库**：
  1. **Step 1**：过滤 `income / repayment` 及收款方命中家庭成员的内部互转；`refund` 留到最后处理；
  2. **Step 2**（仅截图）：用 `bill_key` 与之前截图比对，同成员、同分钟、同金额、`merchants_compatible()` 相容则跳过；已删除的行也参与比对，一行只抵一行；
  3. **Step 3**（仅截图）：与 `HAND_SOURCES`（`manual / assistant / ai_text / csv_import`）前后 `±1 天` 同金额账单按时间就近一对一配对，命中则 `pending_confirm` 并记录 `duplicate_of_id`；
  4. **Step 4**：`match_merchant_rule()` 匹配熟店字典，用户规则始终覆盖，内置规则仅在缺少具体商品时兜底（带金额区间的除外）；
  5. **Step 5**：按顺序判定：手记撞车 → 同图两行相同 → 与另一种截图撞车 → `≥ 200 元` 个人转账（以上均挂起）→ 低置信度（计入并打问号）→ 正常入账；
  6. **Step 6**：`apply_refund()` 为每条退款找回已计入的原消费。
- 删除、恢复、合并必须走 `ledger.delete_expense / restore_expense / merge_expense`，不要直接 `UPDATE status`，它们负责维护重复项的挂起与放行。

### 4.3 HTTP API 路由速查表 (`app/main.py`)

所有接口前缀为 `/api/v1`（除 `/health`、`/auth/members`、`/auth/pair` 外均需鉴权）：

| 方法 | 路径 | 功能说明 |
| :--- | :--- | :--- |
| `GET` | `/health` | 健康检查及当前由谁识别 (`recognizer`) |
| `GET` | `/auth/members` | 获取家庭成员列表（供配对页渲染按钮） |
| `POST` | `/auth/pair` | 校验 `pair_code` 与 `user_name`，签发长效 Token 与 Cookie |
| `GET` | `/meta` | 获取当前登录者信息、成员表、分类表、待核对数量、收件箱排队数量与 AI 接入情况 (`ai`) |
| `POST` | `/inbox` | 上传图片 (`multipart/form-data` 字段 `files`) 或文本 JSON (`{"text": "..."}`)；传 `sync=1`/`true` 可同步等待解析结果；文本可带 `request_id` 防重提；`recognizer` 为 `none` 时返回 409 |
| `GET` | `/inbox/recent` | 最近 25 条收件箱任务状态（滞留/重试中任务置顶） |
| `GET` | `/inbox/pending` | 供外部助理拉取所有 `pending / waiting_retry / failed` 任务，每条附带识别要求 `instructions`（与服务端模型同一份提示词） |
| `POST` | `/inbox/{job_id}/retry` | 手动立即触发单条收件箱任务重试（没配模型时返回 409） |
| `POST` | `/inbox/{job_id}/discard` | 放弃识别不了的素材，不再重试 |
| `POST` | `/inbox/{job_id}/complete` | 外部助理代为识图后回填 `{"items": [...]}` 完结任务；多图任务每条需带 `file_index` |
| `GET` | `/expenses` | 多条件分页查询流水（支持 `month`, `from`, `to`, `category_id/name`, `user_id/name`, `keyword`, `source`, `status`, `needs_review`），返回列表及匹配的 `active_sum_yuan` |
| `POST` | `/expenses` | 直接新增单笔或批量 (`{"items": [...]}`) 正式支出；支持中文 `category_name`、`user_name`（不存在的成员返回 400）与幂等 `request_id`；返回 `possible_duplicates` 提示当天同额记录 |
| `PATCH` | `/expenses/{id}` | 修改单笔支出字段；支持 `save_merchant_rule: true` 同步写入记忆字典 |
| `DELETE` | `/expenses/{id}` | 软删除账单 (`status='deleted'`) |
| `POST` | `/expenses/{id}/restore` | 撤销软删除，恢复到删除前的状态 |
| `GET` | `/review-queue` | 获取所有待核对记录（含撞车对照的原账单 `duplicate_target`）；传 `?recent_days=2` 附带近期发生或近期录入的全部已入账流水供外部助理全局复核 |
| `POST` | `/expenses/{id}/resolve` | 裁决存疑账单：`action` 支持 `confirm` / `update`（可改全部字段）/ `merge_into_existing` / `discard`，可选 `save_merchant_rule`；已被处理过的返回 409 |
| `GET` | `/stats/monthly` | 统计看板接口：`?month=YYYY-MM` 按月统计或 `?month=YYYY` 按年统计，含环比（本期未结束时只比同期）、待确认未计入金额、各分类占比及类内按备注聚合的 `top_items`、成员分布、Top 10 大额单笔 |
| `POST` | `/categories` | 新增一级分类 |
| `PATCH` | `/categories/{id}` | 编辑分类图标、名称、快捷词、`ai_hint` 或启停状态 |
| `POST` | `/categories/reclassify` | 两步：空对象返回 AI 建议 `changes`（不落库）；`{"apply": [...]}` 应用所选建议，对调 from/to 再提交即撤销 |
| `GET/POST/DELETE` | `/merchant-rules` | 查询、新增、删除商户/收款人自动归类规则 |
| `GET` | `/export/csv` | 导出带 UTF-8 BOM 的 Excel 友好 CSV 账单文件 |
| `GET` | `/admin/backup` | 下载 SQLite 一致性在线热备份 `.db` 快照 |
| `GET` | `/uploads/{rel_path}` | 鉴权读取上传的账单凭证图片 |

---

## 5. 给后续修改代码的 AI 模型的开发守则 (Guardrails for AI Agents)

当其他大模型受命修改或扩展本仓库时，**必须遵守以下约束**：

1. **金额精度守则**：数据库读写与后端内部计算一律使用整数分 `amount_cents` (`int(round(float(yuan) * 100))`)，严禁在 SQLite 中将金额改成 `REAL/FLOAT`。
2. **总额口径守则**：任何统计报表、分类求和、月度汇总 SQL **必须限定 `WHERE status = 'active'`**。`pending_confirm`（挂起待确认）与 `deleted`（软删除）绝对不能混入支出总额。
3. **通用平台防污染守则**：所有写入规则的入口必须经过 `ledger.check_rule_pattern()`，保留对 `拼多多 / 淘宝 / 京东 / 美团 / 抖音` 等综合平台及其变体的拦截，禁止将整个综合电商平台绑定死到某一个分类。
4. **前端无构建与国内网络守则**：修改 `web/` 时保持原生 ES Module 结构，不要往 `index.html` 中引入 `unpkg` / `jsdelivr` / `googleapis` 等外部公共 CDN 链接，确保离线/国内移动网络下秒开。同时保持按钮与键盘的 `touch-action: manipulation`，防止 iOS Safari 快速连按数字时触发双击放大。
5. **隐私与脱敏守则**：严禁在代码默认值、测试用例、文档或提交记录中硬编码任何真实用户的个人姓名、昵称、真实账单流水、密钥或服务器 IP；所有本地 `.csv` / `.xlsx` 账单与个人截图必须保持被 `.gitignore` 忽略。
6. **不绑定厂商守则**：模型与外部助理都是可选、可替换的。代码、数据库、页面里不要出现某家模型或某个助理的专属判断；新增接口差异优先用“被拒绝就降级重试”处理，确需新协议时在 `_call_model` 增加一种 `protocol`。任何依赖 AI 的功能都要先看 `settings.recognizer`，在 `none` 时收起入口。
7. **回归验证命令**：每次修改完成后，必须执行以下命令并确保零报错通过；改动业务规则时同步补充 `test_business_rules.py` 用例：
   ```bash
   node --input-type=module --check < web/icons.js && node --input-type=module --check < web/compress.js && node --input-type=module --check < web/app.js
   .venv/bin/python tests/test_e2e.py
   .venv/bin/python tests/test_business_rules.py
   .venv/bin/python tests/test_ai_setup.py
   ```
