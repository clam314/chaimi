# 代码架构与二次开发说明文档 (Code & Architecture Guide)

本文档面向后续维护本项目的开发者与 AI 编程模型，说明代码目录结构、数据库 Schema、核心算法流水线、API 契约以及修改代码时必须遵守的核心不变量。

---

## 1. 目录与文件职责总览

```text
jizhang/
├── pyproject.toml              # Python 依赖声明 (Starlette, Uvicorn, HTTPX, Pydantic, python-multipart, python-dotenv, cryptography)
├── LICENSE                     # AGPL-3.0 开源协议
├── .env.example                # 环境变量配置模板（不含任何真实密钥与个人信息）
├── Dockerfile                  # 单容器镜像构建文件 (Python 3.13 slim，前后端一体托管)
├── .dockerignore               # 白名单：只有运行要用的文件能进镜像，新增要打包的目录时在这里放行
├── docker-compose.yml          # Docker Compose 启动编排，持久化挂载 ./data
├── .github/workflows/docker.yml # 推到 main 或推 v* 标签时检查、测试并发布镜像到 ghcr.io
├── ASSISTANT_SKILL.md          # 写给人看的：怎么把外部 AI 助理接进来
├── docs/
│   ├── REQUIREMENTS.md         # 产品业务需求与状态流转契约文档
│   └── CODE_GUIDE.md           # 代码架构与二次开发指南（本文档）
├── app/                        # 后端核心包
│   ├── config.py               # 环境变量读取与路径初始化 (Settings 数据类)
│   ├── db.py                   # SQLite WAL 连接管理、建表 DDL、旧库升级、记录账单改动的触发器、默认分类与熟店规则
│   ├── auth.py                 # 账号规则与存储：通行密钥、密码、登录限次、设备会话、邀请/绑定链接、访问密钥；识别请求是谁发的 (Actor)
│   ├── webauthn.py             # WebAuthn (Passkey) 协议层：来源与域名校验、一次性挑战管理、CBOR/COSE 公钥解析与签名验证
│   ├── ai.py                   # 模型调用层：Gemini / OpenAI 兼容两种协议、按配置顺序切换 + 历史重分类批处理 + 测试连接
│   ├── ai_settings.py          # 管理后台里保存的模型配置 (data/ai.json)，保存后立即生效
│   ├── admin_prefs.py          # 管理后台里保存的判定参数、备份计划和每晚复核由谁来做 (data/preferences.json)，保存后立即生效
│   ├── admin_stats.py          # 管理后台「支出统计」的数据：分类 × 月份、每月的固定 / 日常 / 大额构成。只读账本
│   ├── mcp.py                  # MCP 服务端 (/mcp)：支持 MCP 的助理从这里进来，每个工具照原样调一次自己的 HTTP 接口
│   ├── oauth.py                # 登录授权 (OAuth 2.1)：给填不了密钥的 MCP 助理登记、授权页、换和续通行证
│   ├── assistant_skill/        # 写给助理看的 Skill：SKILL.md + references/，__init__.py 负责填地址、打包
│   ├── ai_test.png             # 测试连接用的假账单截图，金额要和 ai.py 里的 _TEST_AMOUNT_CENTS 一致
│   ├── ledger.py               # 业务规则层：金额/时间校验、商户识别、熟店记忆、重复与退款匹配、按商品拆开、删除/恢复/合并
│   ├── pipeline.py             # 收件箱异步任务调度器、定时自愈重试循环、去重与分级落库流水线、重新识别时的逐行对照
│   ├── review.py               # 每晚复核：到点让识别模型把归好类的账再看一遍，记下上次什么时候做的
│   ├── hints.py                # 漏记提示：断档的日子、没出现的固定账单。只读账本，不靠 AI
│   ├── importer.py             # 导入别的软件导出的 CSV：认表头、预览、写入
│   ├── activity.py             # 操作记录：查看谁改了什么、把一次操作恢复回去
│   ├── flow.py                 # 运转全景的数据：每笔账从哪进来、拦下了什么、归到哪，最近几次记账各走了哪条路。只读账本
│   ├── backup.py               # 按计划自动备份、升级前和恢复前备份、打包下载、清理回收站和用不着的截图
│   ├── restore.py              # 从备份恢复：比较差异、整体换回、检查上传的备份
│   ├── api_common.py           # 接口层共用：读请求体、按身份放行 (require_actor / require_admin)、账单怎么返回
│   ├── api_accounts.py         # 账号接口：首次设置、登录、密码、设备、成员、访问密钥
│   ├── api_admin.py            # 管理后台接口：支出统计、运转全景、判定参数、AI 模型、下载 Skill、备份与恢复、导入账单
│   ├── api_inbox.py            # 收件箱与识别记录接口：提交、重试、助理代识别、逐行处理、重新识别
│   ├── api_tidy.py             # 整理账单的接口：漏记提示、批量改分类和删除、合并分类
│   ├── manage.py               # 服务器命令行：生成通行密钥绑定链接 (login-link)、重设密码 (reset-password)、打包备份到标准输出 (backup)
│   ├── web.py                  # 网页文件怎么发给浏览器：带版本号的网址、缓存多久、给 sw.js 填上要存的文件
│   └── main.py                 # Starlette ASGI 应用工厂、其余 /api/v1/* 路由处理器
├── web/                        # 前端（原生 ES Modules，无打包构建步骤）：手机记账页 index.html 与管理后台 admin.html
│   ├── index.html              # 记账页骨架（登录页 + 记账/流水/统计/设置 4 个 Tab 页 + 通用底部弹窗）
│   ├── styles.css              # 暖曜石手账视觉系统、iOS 安全区适配、立体计算器按键与毛玻璃导航样式
│   ├── icons.js                # 定制线性 SVG 矢量图标库与 10 大分类专属柔和色彩映射
│   ├── compress.js             # 浏览器端 Canvas 图片等比压缩模块（大图压至 <=1600px JPEG，长截图切片）
│   ├── core.js                 # 两个页面共用的底层：接口请求、轻提示、弹窗、下载与复制
│   ├── parts.js                # 两个页面共用的界面片段：时间说法、密码框、通行密钥与设备列表、操作记录、服务器状况
│   ├── passkey.js              # 浏览器原生 WebAuthn 调用与 Base64URL 编解码封装（零外部依赖）
│   ├── account.js              # 登录、通行密钥与密码管理，设置页里的个人安全、设备、最近操作和后台入口
│   ├── app.js                  # 记账页主逻辑（加减法计算器、收件箱上传轮询、待核对裁决、统计钻取）
│   ├── sw.js                   # 把记账页存在手机上，打开时不等网络
│   ├── voice.js                # 记账页语音录制与双模式入账（直接异步进收件箱 / 先预览确认再入账）
│   ├── bill.js                 # 一笔账单的弹窗：编辑、核对、看原图
│   ├── records.js              # 识别记录：每一批认出了哪些行、怎么处理的，指明退款，重新识别
│   ├── tidy.js                 # 流水页的多选整理、回收站
│   ├── hints.js                # 流水页的漏记提示
│   ├── admin.html / admin.css  # 管理后台的骨架和版式，颜色与控件沿用 styles.css
│   ├── admin.js                # 管理后台的入口：换栏目、统一处理动作，以及下面两个文件和运转全景以外的各栏
│   ├── admin-stats.js          # 管理后台「支出统计」：走势图、构成图、分类 × 月份矩阵、点开看账单
│   ├── admin-rules.js          # 管理后台「分类与归类」：判定参数、分类与合并、商户规则、不再提醒的固定账单
│   ├── flow.js / flow.css      # 运转全景：什么时候流什么、每一站正在做什么、上面的文字和小票
│   ├── flow-map.js             # 运转全景的地图：站点摆在哪、线怎么走、每笔账落在账本的什么位置。只算位置
│   ├── flow-stage.js           # 运转全景的画布：用 WebGL 2 画线、光点和账本；画不了的画一张不动的图
│   └── manifest.json           # PWA / 主屏幕独立全屏窗口配置（图标和 iPhone 启动图 launch-*.png 由 scripts/generate_icons.py 生成）
├── scripts/
│   ├── generate_icons.py       # 纯标准库 (zlib/struct) 生成 iOS apple-touch-icon.png 与 PWA 图标，无需 Pillow
│   └── import_qianji.py        # 在命令行里导入 CSV，规则都在 app/importer.py，和管理后台是同一套
└── tests/
    ├── test_e2e.py             # 全链路端到端异步测试套件（覆盖鉴权、去重、撞车合并、模型降级、统计与热备）
    ├── test_business_rules.py  # 业务规则回归测试，每个用例对应一条“总支出必须算对”的规则
    ├── test_goods.py           # 一单里有几类商品：怎么拆，拆开后去重、退款、撤销还对不对
    ├── test_skill.py           # 给助理用的 Skill：格式、地址，提到的接口是不是都在
    ├── test_mcp.py             # MCP 与登录授权测试：新旧两代协议、每个工具、授权全流程、授权码和通行证被盗用、停用后失效
    ├── test_ai_setup.py        # AI 接入方式测试：模型可不配/可换服务商、外部助理可替换、旧变量名兼容
    ├── test_accounts.py        # 账号、权限、操作记录、备份与升级测试；其中一条会遍历全部接口核对谁能调用
    ├── test_admin.py           # 管理后台测试：改名与停用、换模型、恢复备份、上传备份、操作记录筛选
    ├── test_review.py          # 每晚复核测试：由谁来做能换，模型只动它该动的，没做成时账一笔不变
    ├── test_tidy.py            # 账单整理测试：部分退款、识别记录与重新识别、漏记提示、批量整理、合并分类
    ├── test_import.py          # 导入 CSV 测试：各家格式、预览、疑似重复、整批撤销
    └── test_flow.py            # 运转全景测试：数字和账本对得上，每一行去了哪，新动静只报一次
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

数据库默认位于 `DATA_DIR/jizhang.db`，共 16 张表。结构版本记在 `PRAGMA user_version`，对应 `db.SCHEMA_VERSION`（现在是 9）；启动时发现版本低，先由 `backup.open_database()` 原样备份，再在一个事务里升级。

### 3.1 `users`（家庭成员表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `name` | `TEXT UNIQUE` | 成员名字，也是密码模式下的登录名 |
| `payment_aliases` | `TEXT (JSON)` | 该成员在微信/支付宝中的昵称数组，用于过滤家庭内部转账 |
| `role` | `TEXT` | `admin` 管理员 / `member` 成员 |
| `password_hash` | `TEXT` | 加盐 scrypt 哈希，参数写在开头；空字符串表示没设密码（或关闭密码登录时已清空） |
| `webauthn_id` | `TEXT` | 随机生成的 16 字节 Base64URL 标识，用作通行密钥 `userHandle`，改名也不变 |
| `voice_mode` | `TEXT` | 该成员在记账页的语音记账方式：`direct`（默认，直接异步入收件箱）或 `confirm`（先识别预览确认再入账），在管理后台按成员设置 |
| `disabled_at` | `TEXT` | 停用时间，空字符串表示在用。成员只停用、不删除，历史账单还要引用 |
| `created_at` | `TEXT` | 创建时间 (`YYYY-MM-DD HH:MM:SS`, UTC+8) |

### 3.2 `auth_tokens`（设备登录会话表）与 `passkeys`（通行密钥表）
`auth_tokens` 存已登录设备的会话哈希（默认 400 天有效）；`passkeys` 一对多存放成员绑定的 WebAuthn 公钥凭证（`id`, `user_id`, `credential_id`, `public_key` DER SPKI, `alg`, `sign_count`, `transports`, `label`, `backed_up`, `last_used_at`, `created_at`），不进 `_LEDGER_TABLES`，恢复账本备份时不会冲掉当前密钥。
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `token_hash` | `TEXT PK` | 原始会话 Token (`jz_u_...`) 的 SHA-256 哈希（数据库不存明文 Token） |
| `user_id` | `INTEGER FK` | 关联 `users.id`（多对一，允许同一成员在手机和电脑同时登录） |
| `device_label` | `TEXT` | 设备说明，如 `iPhone · 主屏幕` |
| `last_seen_at` | `TEXT` | 最近使用时间，最多每 10 分钟写一次 |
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
| `hit_count` | `INTEGER` | 累计命中次数（后台按它从多到少排） |
| `origin` | `TEXT` | `user`（用户教的，始终优先）或 `builtin`（内置品牌规则，仅在看不出具体商品时兜底） |

### 3.5 `inbox_jobs`（收件箱异步任务表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增任务 ID |
| `user_id` | `INTEGER FK` | 上传该素材的成员 ID |
| `input_type` | `TEXT` | `images`（含 1~N 张图片）、`voice`（单条语音录音）或 `text`（纯自然语言短句） |
| `files_json` | `TEXT (JSON)` | 数组：`[{rel_path, orig_name, sha256, mime_type, done, item_count, again, confirmed, asked}]`，其中 `rel_path` 相对于 `DATA_DIR/uploads/`；`done` 表示该图已识别入账，重试时跳过；`again` 表示正等着重新识别；`confirmed` 表示这段录音是本人核对过才入账的，重新识别时不自动记账；`asked` 是确认时提交内容的哈希，用来认出重发 |
| `raw_text_input` | `TEXT` | 用户输入的文本或传图附带的补充说明 |
| `status` | `TEXT` | `pending` → `processing` → `done` / `waiting_retry` / `failed` / `discarded`（用户放弃） |
| `provider_used` | `TEXT` | 实际完成识别的模型名，外部助理代识别时为 `assistant`（旧数据里可能是 `gemini` / `fallback`） |
| `parsed_count` | `INTEGER` | 最终成功入库的账单条数 |
| `retry_count` | `INTEGER` | 失败重试次数（间隔逐次翻倍、最长 6 小时，满 30 次转 `failed`；没配模型时任务停在 `pending` 等助理来取，不计次） |
| `error_msg` | `TEXT` | 最近一次模型调用失败原因，已脱敏（前端顶部状态条可见） |
| `request_id` | `TEXT UNIQUE` | 一句话快记的客户端幂等键 |
| `result_json` | `TEXT (JSON)` | 累计处理结果：入账、跳过非消费、跳过重叠、待核对、匹配退款的笔数。由 `tally()` 从 `inbox_rows` 数出来 |

### 3.6 `expenses`（核心支出流水表）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 自增主键 |
| `external_id` | `TEXT UNIQUE` | 可选外部幂等键（用于客户端 `request_id` 防重提，或导入 CSV 的原始账单号如 `qj...`） |
| `user_id` | `INTEGER FK` | 记账/付款成员 ID |
| `amount_cents` | `INTEGER` | **实际计入的金额（整数“分”）**，退掉的已经扣除。所有统计求和只用它，均为整数运算，杜绝浮点精度误差 |
| `refunded_cents` | `INTEGER` | 其中退掉了多少，没退过是 0。当初付的 = `amount_cents + refunded_cents`，用 `ledger.paid_cents()` 取 |
| `occurred_at` | `TEXT` | 消费发生时间 `YYYY-MM-DD HH:MM:SS` |
| `category_id` | `INTEGER FK` | 关联 `categories.id` |
| `merchant` | `TEXT` | 商户或收款对象原名 |
| `note` | `TEXT` | 具体商品或用途备注（统计钻取的核心聚合字段） |
| `raw_excerpt` | `TEXT` | 截图该行原始文本或导入来源摘要 |
| `source` | `TEXT` | `manual` / `ai_image` / `ai_text` / `ai_voice` / `assistant` / `csv_import`（写入与筛选时仍接受旧值 `muse`，按 `assistant` 处理） |
| `inbox_job_id` | `INTEGER FK` | 关联 `inbox_jobs.id` |
| `image_path` | `TEXT` | 凭证图片相对路径（非空时前端可点击查看原图） |
| `status` | `TEXT` | **`active`**（正式计入总支出）、**`pending_confirm`**（暂挂起不计入总支出）、**`deleted`**（软删除） |
| `needs_review` | `INTEGER` | `0` 无需核对 / `1` 待核对 |
| `review_kind` | `TEXT` | 待核对类型：`category`（分类拿不准）、`duplicate`（疑似重复）、`transfer`（大额个人转账）、`refund`（疑似整笔退了）、`partial_refund`（已扣掉部分退款，请人确认）、`released`（原重复对象被删而放行）。只有 `category` / `released` 会过期，默认 72 小时，由 `settings.review_expire_hours` 决定 |
| `review_reason` | `TEXT` | 标记待核对的具体原因说明 |
| `duplicate_of_id` | `INTEGER FK` | 当因疑似重记而挂起时，指向疑似撞车的已有 `expenses.id` |
| `split_of_id` | `INTEGER FK` | 一单里有几类商品、拆成几笔记的：同一单的几笔都填第一笔的 `id`，包括第一笔自己。没拆过的为空，见 4.3 |
| `reviewed` | `INTEGER` | 是否已被核对流程确认过 (`0`/`1`) |
| `bill_key` | `TEXT` | 截图原始行身份 `上传成员\|时间\|当初付的金额\|商户`，重叠去重只认它。编辑账单时**不能跟着改**，只有按重新识别的结果改账时才更新。拆开记的，只有第一笔有，写的是整单的金额 |
| `refund_at` | `TEXT` | 问过“是不是整笔退了”的退款时间（分钟）。不为空的不再问，防止同一条退款被反复处理 |
| `status_before_delete` | `TEXT` | 软删除前的状态，恢复时还原 |
| `purged_at` | `TEXT` | 从回收站里清掉的时间，空 = 没清。清掉的不再列出、不能恢复，但这一行要留着参与去重，不能 `DELETE` |

### 3.7 `invites`（一次性链接）
只存哈希，用过即删，同一个人只留最新一条。`user_id` 为空表示邀请新成员（`name` 是给他起的名字），设好密码或绑好通行密钥后才建成员；不为空表示给已有成员绑定通行密钥、设密码或重置。`passkey_only = 1` 是发给自己另一台设备的，**只能绑通行密钥**：改自己的密码必须先输旧密码，不能靠给自己发链接绕过去。`expires_at` 为 24 小时后。

### 3.8 `access_keys`（给程序用的密钥）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `scope` | `TEXT` | `assistant`（记账、查账、处理识别任务）或 `backup`（只能下载备份） |
| `name` | `TEXT` | 显示名，如助理的名字 |
| `key_hash` / `key_hint` | `TEXT` | 密钥的 SHA-256 与末 4 位。原文只在生成时返回一次 |
| `user_id` | `INTEGER FK` | 助理没说是谁花的时候记给谁；为空则记给第一位成员 |
| `origin` | `TEXT` | `app`（管理后台生成）、`oauth`（登录授权接进来的，密钥原文谁也没有，只当助理的身份用）或 `env`（从 `.env` 导入，最多一条，由 `sync_env_assistant()` 在启动时同步） |
| `last_used_at` / `revoked_at` | `TEXT` | 最近使用时间；停用时间，非空即失效 |

**登录授权的三张表**，凭证同样只存 SHA-256，不进 `_LEDGER_TABLES`，恢复备份时不动：
- `oauth_clients`：来登记过的助理程序和它的回调地址。谁都能登记，所以 `approved_at` 为空（管理员没点过允许）的只留一天、最多 500 个。
- `oauth_codes`：授权码，5 分钟内有效，只能换一次。被用第二次时，它换出去的通行证全部作废。
- `oauth_tokens`：通行证，`kind` 为 `access`（24 小时）或 `refresh`（90 天，每次续期重新算）。`key_id` 指向 `access_keys` 里的那个助理，停用它就全部失效。

### 3.9 `activity`（操作记录）
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `batch` | `INTEGER` | 同一次操作的多行共用一个编号（其中最小的 `id`），恢复时一起恢复；为空表示绕过服务直接改了库 |
| `at` | `TEXT` | 时间 |
| `actor_kind` / `actor_id` / `actor_name` | | 操作者：`user` / `assistant` / `backup` / `system`，名字按当时的写死 |
| `topic` | `TEXT` | `expense`（账单改动，由触发器写入）、`ledger`（分类与规则）、`account`（成员、设备、密钥、备份，只有管理员能看） |
| `expense_id`、`before_json`、`after_json` | | 哪笔账单，改动前后的样子；新增的没有 `before_json` |
| `detail` | `TEXT` | `ledger` / `account` 类的一句话说明 |
| `undone_at` | `TEXT` | 已被恢复的时间 |

`topic` 不是 `expense` 时，`before_json` 存的是账单以外的连带改动 `[[表, 编号, {列: [改之前, 改之后]}]]`（如合并分类时搬走的商户规则），由 `log(…, also=[…])` 写入，恢复时一起还原。

### 3.10 `inbox_rows`（识别记录）
素材里认出的每一行各占一条，**跳过的也留着**，这样才查得到“那笔为什么没记上”。

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `inbox_job_id` / `file_index` | `INTEGER` | 出自哪个任务的第几张图。一句话，或助理没标明是哪张图时，`file_index` 为空 |
| `bill_key` | `TEXT` | 与 `expenses.bill_key` 同义 |
| `item_json` | `TEXT` | 识别出的原样，就是一个 `ParsedBillItem`，用 `pipeline.row_item()` 取 |
| `outcome` | `TEXT` | 最后怎么处理的，全部取值和说法见 `pipeline.OUTCOMES` |
| `expense_id` | `INTEGER FK` | 记成了哪笔账；重叠和退款的指向对应的那笔。账单后来可能被合并，要经 `ledger.follow_merge()` 找到最后留下的 |

### 3.11 `quiet_days` 与 `skipped_bills`（对漏记提示的回答）
`quiet_days(user_id, day)` 是某人说过没花钱的日子；`skipped_bills(label, month)` 是说过“这次没有”的固定账单，`month` 为空表示不再提醒。提示本身不存，每次现算。

---

## 4. 关键模块与代码执行路径详解

### 4.1 谁来识别与模型调用 (`app/config.py` + `app/ai.py`)
- **识别方 `api_common.recognizer()`**，由模型配置和现在连得上的助理推导（登录授权已经断开的不算），不单独存储，接入或停用助理立即生效：

  | 值 | 条件 | 行为 |
  | :--- | :--- | :--- |
  | `model` | 至少配了一个模型 | 服务端识别；全部失败时进 `waiting_retry`，助理可接管 |
  | `assistant` | 没配模型，但接了外部助理 | 任务停在 `pending`，等助理通过 `/inbox/pending` + `/complete` 处理；日后配上模型会自动接着识别 |
  | `none` | 都没有 | `POST /inbox` 返回 409，前端收起截图、一句话与 AI 重分类入口 |

- **模型配置 `AIModel(role, protocol, model, base_url, api_key)`**：由 `load_ai_models()` 从 `AI_*`（主）与 `AI_FALLBACK_*`（备）读取，两组都可留空；配置写错的那组会被忽略并记入 `ai_problems`，显示在日志与管理后台。旧变量 `GEMINI_*` / `FALLBACK_*` 仍兼容，某组只要填了新变量就整组以新变量为准，不混用。
- **后台里保存的配置** (`app/ai_settings.py`)：存在 `data/ai.json`，不进账本，所以不会随备份流出。文件存在就完全以它为准，`.env` 里的 `AI_*` 不再生效；删掉它即改回 `.env`。保存时直接替换 `settings.ai_models`，不用重启，并让排队的任务马上重试。没传 `api_key` 表示沿用原来的，但**换了服务器就必须重新填**：既避免把这家的密钥发给另一家，也防止有人借改地址把密钥骗出来。
- **测试连接 `check_model()`**：用 `ai_test.png` 走一遍真实的识别流程，认得出金额才算通过，不用家里的数据。
- **入口函数**：`parse_with_ai(settings, reference_time, categories, image_file, raw_text)`，**一次只识别一张截图或一句话**；多图由 `InboxProcessor` 逐张调用（并发 3）。
- **调用链**：`_ask_models` 按顺序逐个尝试 → `_call_model` 按协议分发，瞬时故障重试 1 次，4xx 直接换下一个 → `_call_gemini`（`generateContent` + `responseSchema`）或 `_call_openai_compatible`（`chat/completions` + Base64 Data URI）。
- **兼容差异的处理**：各家对 OpenAI 格式的支持程度不同，因此不发送 `temperature`；`response_format` 被 400/422 拒绝时去掉重发并记住；`_parse_json_reply` 容忍代码围栏、`<think>` 与客套话；结构不对（缺 `items`）算该模型失败，不能当成“没有账单”。
- **每晚复核 (`app/review.py`)**：由谁来做是 `settings.review_by`（`assistant` / `model` / `off`），规则见 REQUIREMENTS 3.6。`Reviewer` 只在 `model` 时干活：`_to_check()` 挑出没有人定过的，`review_bills_with_ai()` 只提意见，`_apply()` 核对后在一次操作里落库。上次什么时候做的存在 `data/review.json`，不进账本。助理来没来过，是从它带着 `recent_days` 调 `/review-queue` 看出来的，按密钥分开记；来了以后一小时内算同一趟，那一趟改了几笔从操作记录里数，只点了“确认”、账本身没变的不算。没人在做的由 `_problem()` 写成一句话，后台首页和手机设置页都从 `adminProblems()` 里显示它。
- **模型给的值一个都不能信**：`normalize_parsed_items()` 逐行收拾。金额带着 `¥`、逗号、“元”也认，超过 `ledger.MAX_BILL_CENTS` 的当成没读到金额，跳过那一行；日期不存在或年份离谱的，按提交那天算；切成半个的 emoji 去掉，它存不进数据库。一行坏了不能连累同一张图里的其他行。
- **全部失败 (`AIUnavailableError`)**：由 `InboxProcessor.process_job` 捕获并将任务置为 `waiting_retry`。对外错误信息一律经 `describe_ai_error()` 脱敏，不要直接输出 `str(exc)`；密钥只放请求头。

### 4.2 确定性入库与去重流水线 (`app/pipeline.py` + `app/ledger.py`)
- 核心函数：`ingest_parsed_items(conn, ...)`，每次处理**一张截图或一句话**，在调用方事务内执行（入库与“该图已完成”标记同时提交）。无论是哪个模型、还是外部助理通过 `/inbox/{id}/complete` 回填的结果，**统一经过此函数入库**，每一行怎么处理的都记进 `inbox_rows`：
  0. **Step 0**（仅重新识别时）：先和上次的结果逐行对照，已经对上的不再往下走，见 4.4；
  1. **Step 1**：过滤 `income / repayment` 及收款方命中家庭成员的内部互转；`refund` 留到最后处理；
  2. **Step 2**（仅截图）：用 `bill_key` 与之前截图比对，同成员、同分钟、同金额、`merchants_compatible()` 相容则跳过；已删除的行也参与比对，一行只抵一行；
  3. **Step 3**（仅截图）：与 `HAND_SOURCES`（`manual / assistant / ai_text / csv_import`）前后 `±1 天` 同金额账单按时间就近一对一配对，命中则 `pending_confirm` 并记录 `duplicate_of_id`；
  4. **Step 4**：`classify()` 定分类。看得清一单里有几类商品的按商品分；其余用 `match_merchant_rule()` 匹配熟店字典，用户规则始终覆盖，内置规则仅在缺少具体商品时兜底（带金额区间的除外）；
  5. **Step 5**：按顺序判定：手记撞车 → 同图两行相同 → 与另一种截图撞车 → 满 `settings.large_transfer_cents`（默认 200 元）的个人转账（以上均挂起）→ 低置信度（计入并打问号）→ 正常入账；
  6. **Step 6**：`settle_refund()` 为每条退款找回当初的消费，见 4.3。
- **一张图出错不连累别的**：`InboxProcessor._recognize()` 里每张图各用一个事务，识别或入库出了任何意外都只让这一张留着重试，任务记成 `waiting_retry`。`recover_interrupted_jobs()` 每轮轮询开头都把写着 `processing`、却不在 `_running` 里的任务放回队列，所以不重启也不会一直停在“识别中”。
- 删除、恢复、合并必须走 `ledger.delete_expense / restore_expense / merge_expense`，不要直接 `UPDATE status`，它们负责维护重复项的挂起与放行。清空回收站走 `ledger.purge_trash()`，只记下 `purged_at`、放掉截图。

### 4.3 一单里有几类商品与退款 (`app/ledger.py`)
- **识别**：模型在 `goods` 里逐件列出商品、标价和分类，`ai._parts_by_category()` 合成每类一份的 `ParsedBillItem.parts`，用 `share_out()` 把优惠和运费摊进去。金额由代码算，不让模型算。只有一类，或者标价看不清、差得太多的，`parts` 是空的。
- **一次付款始终是 `inbox_rows` 里的一行**，金额是整单的；`pipeline.insert_payment()` 入账时才拆成几笔 `expenses`，用 `split_of_id` 串起来。已经记下的用 `split_bill()` 拆，它只在金额对得上时才动手。
- **凡是拿一笔账和截图上的一行比，都要先想到它可能只是一单的一部分**：整单付了多少用 `payment_cents()`，同一单的几笔用 `payment_of()`，按整单的金额找用 `split_payments()`。
- 撤销拆开时，拆出来的几笔直接去掉，不进回收站，否则一恢复就和整单算重了。
- **净额与付款金额**：`amount_cents` 是扣掉退款之后的，求总额只用它；凡是判断“是不是同一笔”，都要比 `paid_cents()`，因为截图上显示的一直是付款金额。接口收发金额统一经过 `amounts_from_body()` 和 `serialize_expense()`，`amount`（实际计入）、`paid`（当初付的）、`refunded`（退掉的）只传要改的那一项就行，其余的会推出来。
- **`ParsedBillItem.amount_cents` 是当初付的**，`refunded_cents` 是这一行上标着已退的，`net_cents` 才是要计入的。`voided` 为真表示这是标着“已全额退款”的原消费行，区别于退款到账的那一行。
- **`settle_refund()`** 决定一行退款落到哪笔账上，返回 `(outcome, expense_id)`：整笔退掉的移出总额请人确认；退了一部分的，同一家店、付的比退的多、只有一笔符合，才用 `deduct_refund()` 扣掉；都不是就返回 `refund_unmatched`，不猜。
- **同一笔退款在账单里会出现两次**（原消费行和到账行）。先处理了哪一行，另一行就记成 `refund_seen`，不能再去找别的账单扣。
- **人工指明**走 `refund_candidates()` 和 `assign_refund()`。候选按日期取、同一天的都列出：手填的账单时间常常是补记的时间，不能只看先后。

### 4.4 识别记录与重新识别 (`app/pipeline.py` + `app/api_inbox.py`)
- **一行还能怎么处理**由 `_row_action()` 推导，只有 `record`（还是记上）、`correct`（按重新识别的结果改）、`refund`（指明退的是哪笔）、`restore`（恢复被删的那笔）几种。网页照它显示按钮，`resolve` 接口也用它来拒绝过时的请求，不要在前端另写一套判断。
- **重新识别 `_compare_with_last_time()`**：和上次一样的行不动；金额或日期变了的记成 `differs`，等人决定；上次记了、这次没认出来的记成 `missing`；没记成账的行推倒重来。这次一行都没认出来时什么都不改。
- **本人确认过才入账的录音**，重新识别多听出来的记成 `unconfirmed`，退款记成 `refund_unmatched`，都不自动动账：那可能正是确认时去掉的。
- **改动可撤销**：行的变化作为 `also` 传给 `log()`，撤销账单时这一行跟着变回去。

### 4.5 漏记提示 (`app/hints.py`)
- 只读账本、不存结果，在 `GET /hints` 时现算。阈值都是文件里的常量，原则是**宁可少提**：改宽之前先想清楚会不会误报。
- **断档 `find_gaps()`**：空档比这个人平时的长（近 200 天里 14 天以内空档的 90 分位再加 1，至少 3 天）才提。当天哪怕只有一笔后来删掉的账，也说明那天看过了。
- **固定账单 `missing_bills()`**：按“分类 + 去掉月份数字的备注”归成一种，至少出现过 3 期、每期一笔左右、日子相差不大、中间很少断，才算固定账单。家里那半个月本来就没怎么记账时不提。

### 4.6 导入账单 (`app/importer.py`)
- `parse()` 只管读文件，`_plan()` 决定每一笔归到哪里、哪些不导，`preview()` 和 `run()` 都从它出发，所以预览看到的就是会写入的。服务器不留文件，确认时重新算一遍。
- 要多认一种软件的导出文件，先在 `_COLUMNS` 里加列名、在 `_FAMILIAR` 里加分类的叫法，一般不用写新代码。
- 导入的账 `created_at` 填的是消费时间，不算“最近录入”，否则助理当晚会把几年的旧账都复核一遍。
- 撤销导入时用 `ledger.forget_expense()` 整条删掉，这样改好文件还能再导一次。**其他账单一律软删除**，要留着参与去重。

### 4.7 身份、权限与操作记录 (`app/auth.py` + `app/api_common.py` + `app/activity.py`)
- **`resolve_actor(request, db)`** 把请求头 `Bearer` 或 Cookie 里的凭证换成 `Actor`：登录会话是 `user`，访问密钥是 `assistant` 或 `backup`，登录授权换来的通行证算它所属的那个 `assistant`。
- **放行**：每个接口开头调用 `require_actor(request)` 或 `require_admin(request)`。不写参数就只许真人操作，要对助理开放必须写明 `require_actor(request, "assistant")`，所以新接口默认对程序是关着的。
- **记录**：写库用 `with db.session(actor) as conn:`。账单改动由数据库触发器记下前后内容（`EXPENSE_TRACKED` 里的字段变了才算），会话结束时统一写上操作者并归为一个 `batch`；分类、规则、账号类操作另外调用 `activity.log()` 写一句话。这种会话一开始就占住写锁，**里面不要等网络、不要算密码哈希、不要再开另一个会写库的会话**。
- **恢复** `activity.undo()`：核对这批账单现在的样子和当时改完的样子完全一致，才还原到改动前；有一笔对不上就整批拒绝。连带改动（`also`）不影响总额，后来又被改过的留着不动。要能马上撤销的接口，用 `conn.batch()` 取到这次操作的编号一起返回。
- **登录限次** `LoginThrottle`：先记一次失败再验证，通过后清零；来源由 `client_source()` 判断，只有直连方是内网地址（反向代理、Docker 网关）时才采信 `X-Forwarded-For` 最右边一项。只管密码和首次设置口令；通行密钥登录不走它，签名没法靠猜，家里有人输错密码也不该连累别人。
- **通行密钥** `app/webauthn.py`：`inspect_origin()` 判断当前地址能不能用，用不了要说清原因（IP、没有 HTTPS、反向代理没传 `Host`、换了域名）。挑战存在内存里，5 分钟过期、取出即删，每个来源最多留 30 个，免得外人不停地领，把家人正在用的挤掉。
- **绑定的域名** `rp_id`：第一次绑定时锁定，存在 `preferences.json`，`.env` 的 `WEBAUTHN_RP_ID` 优先。**库里的通行密钥都要属于现在这个域名**，`has_admin()` 和关闭密码登录前的检查都靠这一点；所以 `login-link` 换域名时会清空旧的，删光通行密钥（停用的成员不算）且开着密码登录时自动解锁。
- **scrypt 每次约 0.1 秒、16 MB**，一律通过 `in_password_thread()` 在单独的线程里算，不能占住事件循环。

- **登录授权** `app/oauth.py`：只有管理员能点允许；网页来源不对的提交一律拒绝。回调地址必须和登记的完全一致（本机程序的端口可以变），必须用 PKCE S256。授权页要写清授权会交给哪个网站，`KNOWN_SITES` 只是让人看得懂，不影响能不能连。续期时**不换新的 refresh token**：谷歌会同时用同一个来续，换掉就断了。
- **网址由 `webauthn.public_origin()` 决定**，登记、授权、`/mcp` 的 401 都靠它告诉助理去哪儿。反向代理没传 `Host` 或 `X-Forwarded-Proto` 时会给出错的地址，后台「接入助理」会检查并提醒。

### 4.8 备份与恢复 (`app/backup.py` + `app/restore.py`)
- **备份**是 `snapshot()`：SQLite 在线备份到临时文件，检查通过才改成正式文件名。除了自动备份，升级前、恢复前、上传的各留最近 3 份，用文件名区分。
- **什么时候备份**由 `BackupKeeper.run_if_due()` 判断：按“该轮到的那一天”算，不按上次实际备份的时刻算，所以半夜没开机、早上补的那次，不会让后面的都往后挪。
- **清理 `cleanup_storage()`**：账单只标记 `purged_at`；放弃的任务和截图，凡是 `inbox_rows` 还引用着的都留下，否则识别记录会断、旧图能重复记账。刚传上来不到一小时的文件不动，那时账本里可能还没写到它。先提交账本，再删文件。
- **打开备份**一律走 `restore._opened()`：先复制一份，升级到当前结构并检查，再使用，不会改动备份文件。换结构版本时，旧备份因此仍能恢复。
- **预览 `preview()`**：账单按“编号 + 录入时间”配对，两者都相同才算同一笔，分成会没有的、会变回去的、会回来的。
- **恢复 `restore()`**：在一个事务里清空再放回 `_LEDGER_TABLES` 里的七张表，其他表不动。新加的表如果属于账本，要一并加进去。先占住写锁再留底，所以留下的正好是恢复前一刻的账本。不能改成把后来的账标为已删除：已删除的账单和截图仍参与去重，会让那几天的截图再也传不进来。
- **成员对应**：按编号和建立时间认同一个人（改过名也认得），认不出再按名字和昵称；都没有就加回来，不带密码。

### 4.9 前端约定 (`web/`)
- 拼进 HTML 的名字、备注等一律经过 `escapeHtml()`。
- **管理后台**：每一栏是一个返回 HTML 的函数，只读 `state`；按钮和下拉框用 `data-do` / `data-change` 写明动作名，在 `ACTIONS` 里找到对应的处理函数。新增按钮要同时加动作，`test_accounts.py` 会核对两边是否一致。改动之后一律 `refresh()`，重新取数据、重画当前栏目，不在页面上局部修补。
- **后台各栏共用一个外框**：宽度只在 `admin.css` 的 `--frame` 里定，顶栏也用它；标题一律用 `pageHead()`，并排的卡片用 `sideBySide()`，滚动条一直占着位置。不要给某一栏单独设宽度、边距或另一种标题，否则点左栏时整页会左右跳。后台按电脑屏幕设计，窄屏只求能用，不专门调。
- **打开时不等网络**：慢的是一趟趟来回问服务器，所以分三层省掉：
  1. `web.py` 把 `/` 和 `/admin` 里引用的脚本、样式改成 `/s/<版本号>/app.js`。版本号是全部网页文件的指纹，现算的，不用手改；内容变了网址就变，所以浏览器可以一直留着，新旧版本也不会混用。网页本身每次都确认有没有新版。
  2. `sw.js` 把 `/` 和它用到的文件存在手机上，打开时直接用。它只管这些，接口、登录、管理后台一概不碰。更新后第一次打开的还是旧版，新版在后台存好后提示“柴米有新版了”，点刷新或下次打开就是新的。只在 HTTPS 下有效；`localhost` 和 `127.0.0.1` 上特意不启用，免得改了文件刷新看不到。以后要是不想要这个功能，不能只删掉 `sw.js`：手机上存着的那份会一直用下去，要换成一个会注销自己、清掉 `page-` 缓存的 `sw.js`。
  3. 上次 `/meta` 的结果记在 `localStorage`（`core.js` 的 `rememberMeta()`），先拿来画页面，再问有没有变。里面没有账目和登录凭证；退出、换人、登录失效时由 `forgetAccount()` 清掉。别把金额放进去，先显示一个过时的数字会误导人。
- **记账页加了新模块**，要在 `index.html` 里加一行 `modulepreload`，存到手机上的名单就是从那里来的，漏了 `test_accounts.py` 会报出来。不要用 `import()` 临时下载模块。
- **出了新尺寸的 iPhone**，在 `generate_icons.py` 的 `LAUNCH_SCREENS` 和 `index.html` 里各加一行启动图，尺寸要一个像素不差，否则打开时是白屏或黑屏。
- **记账页各模块互不引用 `app.js`**：它是入口，事件都在那里绑。别的模块改了账单，用 `parts.js` 的 `ledgerChanged()` 发一个 `ledger-changed` 事件，`app.js` 和正开着的弹窗各自刷新。
- **弹窗**用 `openModal(html, { name })`。会原地重画的弹窗（往下翻、处理完一行）要起名字，同名的重画时停在原来滚到的位置。
- **改完能撤销的操作**用 `offerUndo(说明, batch)`，屏幕上方会出现带“撤销”的提示。
- **只能跑自家的脚本文件**：`main.py` 的 `SafetyHeaders` 给每个响应加了内容安全策略，混进页面的脚本执行不了。代价是自己也不能写内联 `<script>`、`onclick=` 和 `javascript:`，写了没有任何反应，只在控制台里报一行；事件用 `addEventListener` 或 `data-do`。
- **金额**用 `parts.js` 的 `yuan()` 显示，带千分位和两位小数。

### 4.10 运转全景 (`app/flow.py` + `web/flow*.js`)
- **每个光点是一笔真实的账**，不做装饰用的假数据。打开时从第一笔账开始重演一遍入库，之后轮流重演最近几次记账；开着的时候每 4 秒问一次 `/flow/news`，有新账就让它流进来。页面切到后台就停下，不再问。
- **放在概览里**：`renderOverview()` 返回三块 HTML，中间一块是全景。`render()` 按块比较，哪块变了只重画哪块，所以卡片上的数字变了，全景不会从头来。反过来，全景发现账本或收件箱变了，会叫一声 `changed`，概览就重新取数据。
- **停下来**：按了暂停、3 分钟没人动（`NAP_MS`）、滚出画面，都要停。这三样一律用 `shift()` 改，它会连同网页元素的动画一起停；停着时没有循环在跑，改了画面要调 `redraw()`，不然看不到变化。
- **本月、全年、全部按消费日期算**，和统计页、手机首页是同一个数；收件箱收过几份没有消费日期，按交上来的时间算。总数只算 `active`，和总额口径一致。`dates` 是这段时间的日期开头（`2026-12`、`2026` 或空的），每一行带着 `day`（哪天花的），网页据此判断刚记的一笔算不算在内：不算的照样演，数字不动，结尾说明不是这段时间花的。有过账的分类都列出来，这段时间没有的是 0 笔，圈上只留一道缝，月初头几笔进来时才有地方落。`stories` 也只挑有这段时间的账的。`bills` 按记进来的先后排，补记旧账时原来的光点才不用挪地方；开场另按消费日期先后出发。`/flow/news` 的 `today` 让开着过夜的页面知道换了一天，可能也换了月。
- **换范围时什么都不留**：正在演的、还在飞的光点、等着做的事都按原来那张图记着线和分类的编号，`show()` 见 `dates` 变了就全部清掉。
- **一次记账是一个 story**：谁、从哪个入口，以及每一行最后去了哪（`to`：分类 ID、`held` 等人点头，或没另记一笔的原因）。新增一种“识别出来但不记”的结果时，要在 `flow.SKIPPED` 里归进五类原因之一，否则那一行不会出现在画面上。
- **每晚复核也是一个 story**，`kind` 是 `review`，由 `Reviewer.story()` 给出：每一行多一个 `from`，从账本里的哪一类取出来的；`to` 除了分类 ID 和 `held`，还可以是 `gone`（去掉了）。改了账的从操作记录里取；只打了问号的不进操作记录（`needs_review` 不在 `EXPENSE_TRACKED` 里），按 `review_reason` 开头的 `ASKED` 从账单上找，所以复核时写原因一律用它开头。助理是边看边改的，网页比对两次的 `rows`，只演多出来的。
- **入口**有六个：手机手记、AI 助理、账单导入、拍截图、语音记账、一句话。`bills` 用下标指代入口，所以 `flow.SOURCES` 和 `flow-map.js` 的 `SOURCES` 必须一样、顺序也一样；加入口时，`flow.js` 里的 `NAMES`、`ICONS`、`ABOUT` 也要各补一条，漏了 `ABOUT` 点开那一站会报错。
- **分工**：`flow-map.js` 只算位置，`flow-stage.js` 只管画，`flow.js` 决定什么时候流什么。每条线事先算成 128 个点存进一张贴图，光点的位置在显卡里按时间查表，几百个同时飞也不占脚本时间；账单超过 900 笔时一个光点代表好几笔（`per_dot`）。
- **画不了的时候**：不支持 WebGL 2 就画一张静态图；系统开了“减弱动态效果”的，不飞、不重演，数字照常更新。

### 4.11 HTTP API 路由速查表

所有接口前缀为 `/api/v1`。“谁能用”一栏：公开 = 不用登录；成员 = 任何登录的人；助理 = 成员，以及助理密钥；管理员 = 只有管理员。

**账号** (`app/api_accounts.py`)

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/auth/status` | 公开 | `{needs_setup, password_login, has_passkeys, webauthn}`：决定显示首次设置、通行密钥还是密码登录 |
| `POST` | `/auth/setup` | 公开 | 密码首次设置管理员：`{code, name, password}`（关闭密码登录时返回 403） |
| `POST` | `/auth/login` | 公开 | `{name, password}`，凭证通过 HttpOnly Cookie 下发（关闭密码登录时返回 403） |
| `POST` | `/auth/logout` | 公开 | 退出本机 |
| `POST` | `/auth/invite` | 公开 | `{token}`：预览一次性链接给谁用，只看不消耗；失效返回 410 |
| `POST` | `/auth/invite/accept` | 公开 | `{token, password}`：设好密码并登录（关闭密码登录时，或链接是发给自己绑设备的，返回 403） |
| `POST` | `/auth/passkey/register/begin` | 公开 | 凭首次设置 `{code, name}` 或一次性链接 `{token}` 领取 WebAuthn 注册挑战 |
| `POST` | `/auth/passkey/register/finish` | 公开 | 校验公钥签名完成管理员初始化或成员绑定，自动固化 `rp_id` 并下发 Cookie |
| `POST` | `/auth/passkey/login/begin` | 公开 | 领取免用户名 WebAuthn 登录挑战 |
| `POST` | `/auth/passkey/login/finish` | 公开 | 校验通行密钥签名并下发登录 Cookie |
| `PUT` | `/auth/policy` | 管理员 | `{password_login_enabled, clear_passwords}`：开关密码登录（关闭前校验管理员已绑有通行密钥） |
| `GET` | `/passkeys` | 成员 | 自己绑定的通行密钥列表；管理员加 `?all=1` 看全家的 |
| `POST` | `/passkeys/register/begin` | 成员 | 已登录成员给当前设备加绑通行密钥（第一步） |
| `POST` | `/passkeys/register/finish` | 成员 | 已登录成员完成当前设备通行密钥绑定（第二步） |
| `POST` | `/passkeys/link` | 成员 | 给自己的另一台设备生成一条 24 小时一次性绑定链接，只能绑通行密钥；当前地址用不了通行密钥时返回 400 |
| `DELETE` | `/passkeys/{id}` | 成员 | 删除一把通行密钥；管理员可删除任何人的，但禁止删掉最后一位能登录的管理员凭证 |
| `POST` | `/auth/password` | 成员 | `{current_password, new_password}`；关闭密码登录时返回 403 |
| `GET` | `/devices` | 成员 | 自己的登录设备；管理员加 `?all=1` 看全家的 |
| `DELETE` | `/devices/{id}` | 成员 | 让一台设备下线；管理员可以操作任何人的 |
| `GET` | `/members` | 管理员 | 成员（身份、支付昵称、是否设了密码、停用时间、设备数、最近使用）与还没用掉的链接 |
| `POST` | `/members/invites` | 管理员 | `{name}` 邀请新成员，或 `{user_id}` 给已有成员发链接（发给自己的只能绑通行密钥）。前端拼成 `网址/#invite=<token>`，井号后面的内容不会发给服务器、不进日志 |
| `DELETE` | `/members/invites/{id}` | 管理员 | 作废一个链接 |
| `PATCH` | `/members/{id}` | 管理员 | `{name, payment_aliases, role, voice_mode, disabled}`，只传要改的；停用自己或最后一位管理员返回 409 |
| `GET` / `POST` | `/keys` | 管理员 | 查看密钥；生成 `{scope, name, user_id}`，原文只返回这一次 |
| `PATCH` / `DELETE` | `/keys/{id}` | 管理员 | 改默认记给谁；停用 |

**账本** (`app/main.py`)

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | 公开 | 健康检查及当前由谁识别 (`recognizer`) |
| `GET` | `/meta` | 助理 | 获取现在的北京时间 `now`、当前登录者信息、成员表、分类表、待核对数量、收件箱排队数量与 AI 接入情况 (`ai`) |
| `GET` | `/expenses` | 助理 | 多条件分页查询流水（支持 `month`, `from`, `to`, `category_id/name`, `user_id/name`, `keyword`, `source`, `status`, `needs_review`；`limit` 默认 100、最多 5000；`keyword` 按原样找，`%` 和 `_` 不是通配符；成员或分类的名字找不到、日期或 `status` 写得不对都返回 400，不会当成 0 笔），返回列表及匹配的 `active_sum_yuan`；一单拆成几笔的，每笔带着 `split_of_id` 和整单付了多少 `order_yuan`；回收站用的是 `?status=deleted&sort=updated`，最近移除的在前。从回收站里清掉的，怎么查都不列出 |
| `POST` | `/expenses` | 助理 | 直接新增单笔或批量 (`{"items": [...]}`) 正式支出；支持中文 `category_name`、`user_name`（不存在的成员、不存在或停用的分类返回 400，分类的会列出能选哪些）与幂等 `request_id`：原样重发返回原来那笔，同一个编号写了别的内容、或那笔已删掉的返回 409，整批都不记；时间带时区的换算成北京时间；返回 `possible_duplicates` 提示当天同额记录 |
| `PATCH` | `/expenses/{id}` | 助理 | 修改单笔支出字段；退了一部分的只传 `{"refunded_yuan": 30}`，付款金额不变、计入的自动减少；支持 `save_merchant_rule: true` 同步写入记忆字典。不传 `status` 就不改变是否计入：挂起的仍旧挂起，已删除的返回 409；`{"status": "active"}` 才是同意计入或恢复 |
| `DELETE` | `/expenses/{id}` | 助理 | 软删除账单 (`status='deleted'`) |
| `POST` | `/expenses/{id}/restore` | 助理 | 撤销软删除，恢复到删除前的状态 |
| `GET` | `/review-queue` | 助理 | 获取所有待核对记录（含撞车对照的原账单 `duplicate_target`）；传 `?recent_days=2` 附带近期发生或近期录入的全部已入账流水供外部助理全局复核。`nightly_review` 是每晚复核由谁来做，不是 `assistant` 时助理就不用往下做 |
| `POST` | `/expenses/{id}/resolve` | 助理 | 裁决存疑账单：`action` 支持 `confirm` / `update`（可改全部字段）/ `merge_into_existing` / `discard`，可选 `save_merchant_rule`；已被处理过的返回 409 |
| `GET` | `/stats/monthly` | 助理 | 统计看板接口：`?month=YYYY-MM` 按月统计或 `?month=YYYY` 按年统计，含环比（本期未结束时只比同期）、每日/月度时间序列 `series`、`structure`（日均和月均，从第一笔账那天算起；日常与大额拆分，单笔满 `major_threshold_yuan` 或属于 `fixed_category` 的算大额）、待确认未计入金额、各分类占比与同期增减 `diff_yuan` 及类内按备注聚合的 `top_items`、成员分布、Top 10 大额单笔 |
| `POST` | `/categories` | 管理员 | 新增一级分类 |
| `PATCH` | `/categories/{id}` | 管理员 | 编辑分类图标、名称、快捷词、`ai_hint` 或启停状态 |
| `POST` | `/categories/reclassify` | 管理员 | 两步：空对象返回 AI 建议 `changes`（不落库）；`{"apply": [...]}` 应用所选建议，对调 from/to 再提交即撤销 |
| `GET` / `POST` | `/merchant-rules` | 管理员 | 查询、新增商户/收款人自动归类规则 |
| `PATCH` | `/merchant-rules/{id}` | 管理员 | 修改一条规则，只传要改的；金额上下限传空就是不限 |
| `DELETE` | `/merchant-rules/{id}` | 管理员 | 删除一条规则 |
| `GET` | `/export/csv` | 管理员 | 导出带 UTF-8 BOM 的 Excel 友好 CSV 账单文件；可用 `from`、`to`、`user_id` 只导一部分，不写就是全部 |
| `GET` | `/activity`（别名 `/changes`） | 成员 | 操作记录，新的在前（网页端统一走 `/changes`，避开浏览器广告拦截扩展对 `/activity` 关键词的误杀）。默认略去单纯的新记账，`?all=1` 全部显示；`?before=<上一页最后一条的 id>` 往下翻；可用 `?topic=expense\|ledger\|account`、`?by=user:3\|assistant\|assistant:5\|system` 筛选（冒号后面是成员或密钥的 id） |
| `GET` | `/activity/{id}`（别名 `/changes/{id}`） | 成员 | 一次操作的全部明细（列表里每次最多显示 6 条） |
| `POST` | `/activity/{id}/undo`（别名 `/changes/{id}/undo`） | 成员 | 把这次操作恢复回去；其中有账单后来又被改过则返回 409 |
| `GET` | `/uploads/{rel_path}` | 助理 | 鉴权读取上传的账单凭证图片 |

**收件箱与识别记录** (`app/api_inbox.py`)

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `POST` | `/inbox` | 助理 | 上传图片 (`multipart/form-data` 字段 `files`)、单条语音 (`audio`) 或文本 JSON (`{"text": "..."}`)；传 `sync=1`/`true` 可同步等待解析结果；可带 `request_id` 防重提；按文件头内容认图片和音频格式；`recognizer` 为 `none` 时返回 409 |
| `POST` | `/inbox/voice-preview` | 成员 | 语音「先确认再入账」第一步：上传 `audio` 当场识别返回 `{transcript, items, skipped}` 供预览编辑，不落库、不留文件。`skipped` 是听到了但不算支出的（退款、收入、还款、家里互转），`reason` 写着原因 |
| `POST` | `/inbox/voice-confirm` | 成员 | 语音「先确认再入账」第二步：上传 `audio`、`transcript` 与核对后的 `items` 正式入账并留存原始录音；`skipped` 里留下的退款和直接入账时一样去找当初那笔扣掉，其余只进识别记录。返回 `{job_id, expenses, batch, refunds_matched, refunds_unmatched}` |
| `GET` | `/inbox` | 助理 | 识别记录：交过的每一批，新的在前；`?before=<上一页最后一条的 id>` 往下翻 |
| `GET` | `/inbox/{job_id}` | 助理 | 这一批认出的每一行：识别出的样子、处理结果 `outcome` / `outcome_text`、对应的账单 `expense`、一单里有哪几类商品 `goods`、拆开后记成了哪几笔 `split_into`、还能怎么处理 `action`；没配上的退款另带候选账单 `candidates` |
| `POST` | `/inbox/rows/{row_id}/resolve` | 成员 | 处理一行：`{"action": "record"}` 还是记上，`"correct"` 按重新识别的结果改，`"refund"` 加 `expense_id` 指明退的是哪笔，`"split"` 把合在一起记的一单按商品拆开。返回 `{expense, batch}`；这一行已经处理过的返回 409 |
| `POST` | `/inbox/{job_id}/recheck` | 成员 | 把一张图重新识别一遍：`{"file_index": 0}`。配了模型的识别完才返回，只接了助理的放回队列 |
| `GET` | `/inbox/recent` | 助理 | 收件箱任务状态：没识别完的全部列出并排在前面，再加上最近 25 条 |
| `GET` | `/inbox/pending` | 助理 | 供外部助理拉取所有 `pending / waiting_retry / failed` 任务，每条附带识别要求 `instructions`（与服务端模型同一份提示词） |
| `POST` | `/inbox/{job_id}/retry` | 成员 | 立即重试一条收件箱任务，识别完才返回结果（没配模型时返回 409） |
| `POST` | `/inbox/{job_id}/discard` | 成员 | 放弃识别不了的素材，不再重试；正等着重新识别的，回到原来识别完的样子 |
| `POST` | `/inbox/{job_id}/complete` | 助理 | 外部助理代为识图后回填 `{"items": [...]}` 完结任务；多图任务每条需带 `file_index` |

**整理账单** (`app/api_tidy.py`)

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/hints` | 助理 | 漏记提示：`gaps` 断档的日子、`bills` 没出现的固定账单、`muted` 不再提醒的。成员只看到自己的断档，助理能看到每个人的 |
| `POST` | `/hints/days` | 助理 | `{"from", "to"}` 这几天没花钱；`"quiet": false` 收回。助理代答时加 `user_name` |
| `POST` | `/hints/bills` | 助理 | `{"label", "month"}` 这一期没有这笔固定账单，不写 `month` 就是不再提醒；`"skip": false` 收回 |
| `POST` | `/expenses/batch` | 成员 | 一次最多 5000 笔：`{"ids": [...], "category_id": 5}` 改分类，或 `{"ids": [...], "action": "delete"}` 删除。返回 `{changed, batch}` |
| `POST` | `/categories/{id}/merge` | 管理员 | `{"into_category_id": 5}` 把账单和商户记忆都搬过去，原分类停用。返回 `{changed, batch}` |

返回里带 `batch` 的，都可以用 `POST /activity/{batch}/undo` 整批撤销。

**管理后台** (`app/api_admin.py`)

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/admin/stats` | 管理员 | 「支出统计」的数据：`?window=6m`、`12m` 或某一年 `2026`，`?user_id=` 只看一个人。时间段截止到最近有账的月份，填了将来日期的账不会把它往后推；月均从这个人第一笔账那个月算起 |
| `GET` / `PUT` | `/preferences` | 管理员 | 判定参数，见 4.12。`PUT` 只传要改的，有一项不对就整个不存 |
| `GET` | `/flow` | 管理员 | 「运转全景」整张图的数据，`?period=month`（本月）、`year`（全年）或 `all`（全部，默认），按消费日期算：总数 `total`、各入口 `sources`、各分类 `categories`、每一笔 `bills`、认出却没另记的 `skipped`、收件箱现状、等人确认的 `held`、最近几次记账 `stories`、上次每晚复核 `review`（没做过、关掉了是 `null`）、是不是正在复核 `reviewing`，以及接着问新动静用的 `cursor` |
| `GET` | `/flow/news` | 管理员 | `?after=<上一次的 cursor>`：之后刚交上来的素材 `arrived`、记完的 `stories`、收件箱现状、`review` 和 `reviewing`（同上），今天的日期 `today`，和新的 `cursor`。`cursor` 不对返回 400 |
| `GET` | `/assistant-skill` | 管理员、助理 | 下载给助理用的 Skill：`?format=zip`（默认）或 `md`，`?base=` 是助理连过来用的地址，只留协议、主机和端口，不给就用现在访问的。不含密钥和家里的信息 |
| `GET` | `/ai` | 管理员 | 主模型和备用模型的配置（密钥只给末 4 位）、配置问题、是否以后台保存的为准 |
| `PUT` / `DELETE` | `/ai/{slot}` | 管理员 | `slot` 为 `main` 或 `fallback`。`PUT` 保存 `{protocol, base_url, model, api_key}`，立即生效；`DELETE` 不再使用这一个 |
| `POST` | `/ai/{slot}/test` | 管理员 | 用假账单截图试一遍，返回 `{ok, message, seconds}`，不保存 |
| `GET` / `PUT` | `/review` | 管理员 | 每晚复核：由谁来做 `by`（`assistant` / `model` / `off`）、几点、识别模型上次的结果 `last`、没做成的原因 `error`、每个助理上次来的时间和改了几笔 `assistants`、没有人在做时要提醒的话 `problem`（没事是空的）。`PUT` 传 `{by}`，没配识别模型时选 `model` 返回 409 |
| `POST` | `/review/run` | 管理员 | 现在就让识别模型看一遍最近两天的，看完才返回。不是由它来做时返回 409，没做成返回 503 |
| `DELETE` | `/ai` | 管理员 | 删掉后台保存的配置，改回用 `.env` 里的 |
| `GET` / `POST` | `/backups` | 管理员 | 备份清单、上次备份时间、失败原因、上次存到别处的时间；立即备份 |
| `PUT` | `/backups/schedule` | 管理员 | 改自动备份的计划：`{enabled, interval_days, hour, keep_days}`，只传要改的 |
| `GET` | `/backups/{name}` | 管理员 | 恢复这一份会变什么 |
| `GET` | `/backups/{name}/download` | 管理员 | 单独下载这一份 `.db`，不含截图 |
| `DELETE` | `/backups/{name}` | 管理员 | 删掉这一份，删了找不回来 |
| `POST` | `/storage/cleanup` | 管理员 | `{"older_than_days": 30}` 清掉这么多天以前移除的账单、放弃的任务和用不着的截图，`0` 是全部 |
| `POST` | `/backups/{name}/restore` | 管理员 | 恢复。正在识别截图时返回 409 |
| `POST` | `/import/preview` | 管理员 | 导入 CSV 前先看看：`multipart/form-data`，`file` 是文件，`choices` 是 JSON，写着分类和成员各归到哪里、疑似记过的要不要也导入。返回里 `to` 为空的必须选好才能导入 |
| `POST` | `/import` | 管理员 | 参数同上，确认导入。返回 `{count, total_yuan, to_review, batch}` |
| `POST` | `/backups/upload` | 管理员 | 请求体就是下载过的 `.zip` 或 `.db`，检查通过后加进清单，返回 `{name}`，不改账本 |
| `GET` | `/admin/backup` | 管理员，或备份密钥 | 下载完整备份 `.zip`（账本 + 截图），目录结构和 `DATA_DIR` 一样；`?images=0` 只要账本 |

**MCP 与登录授权** (`app/mcp.py`、`app/oauth.py`)，不在 `/api/v1` 下面，路径和返回都由协议规定

| 方法 | 路径 | 谁能用 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `POST` | `/mcp` | 只有助理 | MCP（Streamable HTTP），只回普通 JSON，没有会话。`2026-07-28` 版每个请求自带版本，更早的先 `initialize`，都支持。只认请求头里的凭证，不认 Cookie；没带或失效返回 401，并指明去哪儿授权 |
| `GET` | `/.well-known/oauth-protected-resource`、`/.well-known/oauth-authorization-server` | 公开 | 告诉助理去哪儿登记、授权、换通行证，后面带 `/mcp` 的也认 |
| `POST` | `/oauth/register` | 公开 | 助理登记自己，返回 `client_id`。每分钟最多 60 次 |
| `GET` / `POST` | `/oauth/authorize` | 管理员 | 授权页，没登录的先去登录再回来；`POST` 是点了允许或不允许 |
| `POST` | `/oauth/token`、`/oauth/revoke` | 登记过的助理 | 拿授权码换通行证、续期；作废通行证 |

MCP 的工具在进程内用 `httpx.ASGITransport` 调 `/api/v1`，所以权限、规则和报错都不用另写一遍；`mcp.py` 只管协议、检查参数、把结果收短。加工具就在 `TOOLS` 里加一个，测试会要求每个工具都试过。

### 4.12 后台里能调的参数 (`app/admin_prefs.py`)
- 转账核对界线、大额界线、存疑转正时长、家人互转备注词、每晚复核由谁来做和备份计划，都是 `Settings` 里的字段，用的地方一律读 `settings`，**不要再写成常量**，页面上的说明文字也要用接口给的数。
- 存在 `data/preferences.json`，不进账本，所以恢复备份不会冲掉。只写保存过的那一类：只改过备份计划的，家人互转备注词仍旧听 `.env` 的。
- 先写文件、写成了才生效；启动时哪一项不对就只忽略那一项。
- 要多加一个参数：在 `config.py` 加字段和默认值，在 `_FIELDS` 里写明名字和怎么检查。

---

## 5. 给后续修改代码的 AI 模型的开发守则 (Guardrails for AI Agents)

当其他大模型受命修改或扩展本仓库时，**必须遵守以下约束**：

1. **金额精度守则**：数据库读写与后端内部计算一律使用整数分 `amount_cents` (`int(round(float(yuan) * 100))`)，严禁在 SQLite 中将金额改成 `REAL/FLOAT`。外面传来的金额一律经过 `ledger.yuan_to_cents()` 或 `amounts_from_body()`，时间一律经过 `normalize_occurred_at()`，由它们拦下超过上限的金额和离谱的年份。
2. **总额口径守则**：任何统计报表、分类求和、月度汇总 SQL **必须限定 `WHERE status = 'active'`**，求和只用 `amount_cents`（已经是扣掉退款的净额）。`pending_confirm`（挂起待确认）与 `deleted`（软删除）绝对不能混入支出总额。反过来，判断“是不是同一笔”要比 `paid_cents()`。
3. **通用平台防污染守则**：所有写入规则的入口必须经过 `ledger.check_rule_pattern()`，保留对 `拼多多 / 淘宝 / 京东 / 美团 / 抖音` 等综合平台及其变体的拦截，禁止将整个综合电商平台绑定死到某一个分类。
4. **前端无构建与国内网络守则**：修改 `web/` 时保持原生 ES Module 结构，不要往页面里引入 `unpkg` / `jsdelivr` / `googleapis` 等外部公共 CDN 链接，确保离线/国内移动网络下秒开。同时保持按钮与键盘的 `touch-action: manipulation`，防止 iOS Safari 快速连按数字时触发双击放大。不写内联脚本和 `onclick=`，会被内容安全策略拦下（见 4.9）。
5. **隐私与脱敏守则**：严禁在代码默认值、测试用例、文档或提交记录中硬编码任何真实用户的个人姓名、昵称、真实账单流水、密钥或服务器 IP；所有本地 `.csv` / `.xlsx` 账单与个人截图必须保持被 `.gitignore` 忽略。
6. **不绑定厂商守则**：模型与外部助理都是可选、可替换的。代码、数据库、页面里不要出现某家模型或某个助理的专属判断；新增接口差异优先用“被拒绝就降级重试”处理，确需新协议时在 `_call_model` 增加一种 `protocol`。任何依赖 AI 的功能都要先看 `api_common.recognizer()`，在 `none` 时收起入口。
7. **权限守则**：新接口必须先调用 `require_actor` 或 `require_admin`，对助理开放要写明理由；`test_accounts.py` 会遍历全部接口核对，新增接口时一并更新那里的名单。凭证、密码、密钥不写日志，不放进网址。
8. **留痕守则**：写库一律用 `db.session(actor)`，不能省掉 `actor`，否则操作记录里只会显示“直接改库”。会话里不做耗时的事。一次改动很多笔的接口要能整批撤销：返回 `conn.batch()`，账单以外的改动写进 `log(…, also=[…])`。
9. **改表结构守则**：改了 `db.py` 里的表，要把 `SCHEMA_VERSION` 加一、在 `ADDED_COLUMNS` 或 `_migrate()` 里写好旧库怎么升，这样升级前才会自动备份。给 `expenses` 加了影响总额或归属的字段，要同时加进 `EXPENSE_TRACKED` 或 `EXPENSE_SNAPSHOT`，否则恢复时会漏掉它。
10. **不打扰守则**：漏记提示、待核对都只在人打开网页或问起时出现，不推送。漏记提示宁可少提，加新的提示之前先想清楚会不会误报。
11. **回归验证命令**：每次修改完成后，必须执行以下命令并确保零报错通过；改动业务规则时同步补充 `test_business_rules.py` 用例，改动账号、权限、备份时补充 `test_accounts.py`，改动管理后台和恢复时补充 `test_admin.py`，改动退款、识别记录、漏记提示和批量整理时补充 `test_tidy.py`，改动导入时补充 `test_import.py`，改动运转全景时补充 `test_flow.py`，改动按商品拆开时补充 `test_goods.py`。改动 MCP 和登录授权时补充 `test_mcp.py`，改动每晚复核时补充 `test_review.py`。**助理用得到的接口变了，要一并改 `app/assistant_skill/` 和 `app/mcp.py`**，`test_skill.py` 会核对里面提到的接口。测试都用临时目录，不会碰 `./data` 里的账本，所以 `app/main.py` 只有在服务真正启动时才能打开账本（见文件末尾的 `__getattr__`）：
   ```bash
   for f in web/*.js; do node --input-type=module --check < "$f" || echo "$f 有语法错误"; done
   .venv/bin/python tests/test_e2e.py
   .venv/bin/python tests/test_business_rules.py
   .venv/bin/python tests/test_ai_setup.py
   .venv/bin/python tests/test_accounts.py
   .venv/bin/python tests/test_admin.py
   .venv/bin/python tests/test_tidy.py
   .venv/bin/python tests/test_import.py
   .venv/bin/python tests/test_flow.py
   .venv/bin/python tests/test_goods.py
   .venv/bin/python tests/test_skill.py
   .venv/bin/python tests/test_mcp.py
   .venv/bin/python tests/test_review.py
   ```
