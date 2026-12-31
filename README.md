<div align="center">

<img src="web/icon-192.png" width="76" height="76" alt="柴米" />

# 柴米 (Chaimi)

家里两个人一起记日常花销的自建小账本（**只记支出，不对银行卡和零钱余额**）。<br/>
平时人只管丢截图、对着手机说一段、随口跟 AI 助理讲一句，或者顺手按两下；**认图、听写、拆单归类、去重、扣退款、对疑问账**这些烦人活交给 AI 和规则流水线去干。

[AI 与助理怎么干活](#-ai-和外部-ai-助理是怎么配合干活的) · [手机与后台界面](#-平时怎么用) · [3 分钟部署](#-跑起来) · [备份与导旧账](#-备份恢复与导旧账单) · [文档与测试](#-文档与开发说明)

</div>

<p align="center">
  <img src="docs/screenshots/admin-flow.webp" width="100%" alt="柴米运转全景：手记、AI 助理、导入、截图、语音、一句话六个入口的账，经过识别、筛除、查重、归类汇入家庭账本，每晚再复核一遍" />
</p>

<p align="center"><sub>后台首页的「运转全景」：每个光点都是一笔真实的账，手机上刚记的几秒后就会流进来。图里是演示数据。</sub></p>

---

## ✨ AI 和外部 AI 助理是怎么配合干活的？

直接拿聊天大模型当账本用，很快就会烂尾：大模型会算错总数、把连续两张截屏里重叠的行算两遍、把信用卡还款和夫妻互转也当成花销。

柴米的做法是把活拆开——**模型只负责“把图和录音读成结构化字”，服务端代码用死规则过筛入账，你自己的外部 AI 助理（Agent）负责平时陪家人对话记账、兜底识图和每晚复核疑问账**：

<p align="center">
  <img src="docs/screenshots/admin-ai.webp" width="100%" alt="AI 识别模型主备配置、外部 AI 助理密钥与识别队列" />
</p>

### 1. 丢截图 / 说一段 / 打一句话进收件箱：模型读字听写 + 6 道死规则过筛

家人在手机上有三种省事的交法，交完就能关掉页面：

- **丢截图**：选一张或十几张微信/支付宝/电商订单截图。**支持几屏长的滚动长截图**，网页在本地会按宽度切段压缩，既秒传又不会把小字缩糊。
- **说一段**：点「语音」录一段，最长 1 分钟，可以一口气说好几笔；当场改口（“买菜 38……不对，48”）只记最后说的。每个人可以在后台各选一种：**说完直接入账**，或者**先听写出来，核对完金额和分类再入账**。原录音和听写都留着，在账单详情里能重新听。
- **打一句话**：比如 `早饭 15，充电 46`。

后台自动走完 6 步（第 2、4 步只针对截图）：

1. **模型按分类边界读图、听写**：把你在后台写的「AI 归类说明」（比如“凡给孩子买的衣服奶粉玩具一律归孩子”）喂给模型，提取出每行的金额、时间、商户、商品清单、交易类型和建议分类。后台支持配 **主模型 + 备用模型**（百炼 Qwen-VL、火山、Gemini、OpenAI、本机 Ollama 等任何接口），保存前会拿一张内置假账单实测看图能力，主模型超时或报错自动切备用。**要用语音，得选能听音频的模型**（如 Gemini）；保存时的测试只看图，配好后自己录一句试试。
2. **一单多类商品自动拆单归类**：如果一张超市或网购订单图里同时买了孩子的奶粉和家里的拖把，系统会按每样商品所属类别自动拆成多笔入账，**优惠和运费按标价比例分摊，加起来严格等于实付金额**（单价看不清或没截全的不硬拆，只记一笔并标出来请你核对）。
3. **硬剔非支出项**：账单列表里的**收入、零钱提现、信用卡还款、理财，以及转给家人名字/微信昵称（如老婆、老公）的内部互转**，代码直接拦下不入账（在「识别记录」里留底可查为什么跳过）。
4. **去连续截屏重叠行 & 抓单方重提**：
   - 上下两张截图首尾重叠的那几行（同分钟 + 同金额 + 商户相容），自动静默跳过；
   - 拆过单的订单查重、配退款仍按整单金额核对，同一单再传不会重记；若白天手记或跟语音助理说过一笔 `¥88`，晚上截的账单图里又出现同一天 `¥88`，会先挂起标为「疑似重复」等你或助理确认。
5. **退款自动回溯原单抵扣**：认出退款行时，自动往前翻 90 天找当初那笔消费——能对上具体商品的只减那一类，退一部分的直接从原账单扣减实付金额，整笔全退的先移出总支出等你点头。
6. **熟店记忆与分级落库**：
   - 没列具体商品的支付账单（如微信账单列表），若命中商户记忆规则（如 `特来电 → 车与交通`，或带金额条件的 `物业 ≤ ¥70 → 停车费`），**直接按规则归类，不听模型瞎猜**；看清了商品明细的订单则按实际买的东西归类，不被商户规则生硬覆盖；
   - 常规消费直接入账；只有“只写了拼多多/超市名看不出买啥”会贴个轻标（默认 72 小时不管自动消标保持现状），“向陌生个人转账满 `¥200`（可在后台调）”则暂挂起防总额虚高。

### 2. 接入你自己的外部 AI 助理（Agent）：MCP 填个网址就能连，也能用 Skill + 密钥

柴米不内置聊天机器人外壳，而是让你已经在用的助理连进来，有两种接法（详见 [`ASSISTANT_SKILL.md`](./ASSISTANT_SKILL.md)）：

**支持 MCP 的助理**（Gemini、Claude、ChatGPT 的自定义应用或连接器，各种编程工具）：在助理里填上 `https://你的域名/mcp`，客户端 ID 和密钥留空，按提示登录柴米、点「允许」就接好了。只能填请求头的，用下面的密钥，写成 `Authorization: Bearer <密钥>`。

**其他助理**（常驻智能体、OpenClaw、Dify、Coze、n8n，自己搭的微信/Telegram/语音机器人）：用标准 HTTP 接口加一键生成的 **Agent Skill 包**，3 步接进来：

1. 在后台 `/admin#ai` 点 **「接入助理」→「用密钥接入」**，起个名字、选好没指明是谁花时默认记给谁，复制生成的一次性密钥；
2. 点旁边的 **「下载 Skill」**，填好助理能访问到的服务地址（云端助理填公网 `https` 地址），按平台支持情况选下载 **Skill 包（`.zip`，符合通用 [Agent Skills](https://agentskills.io/specification) 规范）** 或 **单文件说明书（`.md`）**；
3. 把 **Skill** 和 **密钥** 一起交给助理即可（可同时接多个助理各用各的密钥，随时单独停用；助理密钥被服务端锁死权限，只能记账、查账、核对和拉取待识图，碰不到成员管理、规则配置与备份）。

**接好之后，外部 AI 助理能替全家人干 4 件实事**：

- **随时开口记账、改账、扣退款**：跟助理说一句 *“今天车充电花了 46，给娃交餐费 500”*，助理直接传中文人名和分类名调 `POST /api/v1/expenses` 写入（若当天已有同额记录，接口会返回 `possible_duplicates` 让助理顺口问一句是不是记重了）；说 *“上周那双鞋退了 30”*，助理查出原账单调 `PATCH` 扣减退款。
- **随时查账与问漏记**：问 *“上个月孩子花了多少”“今年在山姆一共花了多少”*，助理调 `/stats/monthly` 或 `/expenses?keyword=山姆` 直接汇总回答；还能调 `/hints` 查谁连着好几天没记账、哪笔固定水电网费这个月还没出现。
- **每晚定时复核（没疑问不打扰，有疑问只发 1 条）**：这件事默认由助理做，也可以在后台[换成识别模型，或者关掉](#每晚复核由谁来做)。让助理每晚（如 21:30）调一次 `GET /api/v1/review-queue?recent_days=2`：
  - 助理同时拿到待核对列表与近两天流水，能先自己跨账单拼图（例如上午截图里有笔没写商品名的 `拼多多 ¥89.3`，下午你随口记过 `买插排 ¥89`，助理能看出来是一回事）；
  - 账目清楚时**一声不吭**；真有需要人拍板的（如 *“下午转给王师傅 ¥600 要不要计入家庭支出？”*），才合在一起发 **1 条消息**问你，你回一句 *“修水管的，算居家百货，以后记住他”*，助理调 `/resolve` 确认入账并自动写进商户记忆表。
- **代为看图 & 模型断联兜底**：
  - **服务端完全不配模型也能用**：如果记账服务部署在连不上外网模型 API 的机器上，或者你想直接复用助理自己的多模态能力，服务端模型留空即可——家人手机照常传截图进收件箱，助理定时调 `GET /api/v1/inbox/pending` 把原图和服务端同一份识别提示词（含拆单与分类要求）拉走，看完图调 `POST /api/v1/inbox/{id}/complete` 回填，同样经过服务端那套去重、拆单、扣退款规则入库。
  - **服务端模型挂了自动接手**：服务端配了模型但偶发欠费或断网超过 15 分钟没认出来时，助理巡检也会自动把滞留图片接过去认完。

#### 每晚复核由谁来做

识别时已经归好类的账，晚上再看一遍，挑出归错的和记重的。在后台「AI 与助理」的「每晚复核」里选：

| 选项 | 怎么做 |
| :--- | :--- |
| **AI 助理**（默认） | 助理按自己的定时任务来做，拿不准的合成一条消息问你们。后台逐个写明哪个助理什么时候来过、改了几笔 |
| **识别模型** | 不用接助理。每晚 21:30 由服务端配的模型看一遍当天认出来的账：明显归错的直接改（操作记录里能撤销），拿不准的放进手机上的「待核对」，不发消息。你们自己选的、改过的分类和教过它的商户都不动 |
| **关闭** | 不看第二遍，只靠识别时的把关 |

该有人复核却没人做时，后台首页和管理员的手机设置页会标红提醒：助理一直没来过、超过 30 小时没再来，或者识别模型上次没做成。

#### 模型和助理怎么搭配

| 服务端识别模型 | 外部 AI 助理 | 实际运行方式 |
| :--- | :--- | :--- |
| **已配**（主 / 备） | **已接入** | 截图、录音和一句话由服务端模型异步识别，断联时助理自动兜底；助理平时负责对话记账、查账与每晚汇总复核 |
| **未配** | **已接入** | 截图和录音存进收件箱，全权交给外部助理拉取识别并回填（录音要助理自己能听音频），对话记账与晚间复核照常 |
| **已配** | **未接入** | 网页传图、语音、一句话自动识别入库，待核对条目由家人在手机流水页顶上顺手点一下处理 |
| **未配** | **未接入** | 网页自动收起传图、语音和一句话入口，当作纯粹、轻快的家庭双人手动记账本使用 |

---

## 📱 × 💻 平时怎么用

### 1. 手机端：随手记、顺手核对

在 iPhone Safari 打开网址点「添加到主屏幕」，平时就像原生 App 一样独立全屏运行。支持绑定 **通行密钥（Passkey）** 刷脸或指纹免密登录（在后台也可一键关闭密码登录）。普通家庭成员底部只有个人「我的」页（通行密钥/密码、看设备、撤回误操作），不展示任何系统设置。

<table>
  <tr>
    <td width="25%" align="center">
      <img src="docs/screenshots/mobile-record.webp" alt="记一笔" />
    </td>
    <td width="25%" align="center">
      <img src="docs/screenshots/mobile-voice.webp" alt="语音记账：先核对再入账" />
    </td>
    <td width="25%" align="center">
      <img src="docs/screenshots/mobile-list.webp" alt="账单流水与待核对" />
    </td>
    <td width="25%" align="center">
      <img src="docs/screenshots/mobile-stats.webp" alt="手机月度统计" />
    </td>
  </tr>
  <tr>
    <td valign="top">
      <b>记一笔</b><br/>
      左上角显示今日与本月已花，点开看最近几笔；常按的都放在拇指够得着的下半屏，键盘能直接按 <code>38.5 + 26</code> 连算；键盘上方就是「语音」「识图」「一句话」。
    </td>
    <td valign="top">
      <b>说一段</b><br/>
      一段话里的几笔自动分开，金额、分类、日期都填好，改对了再点「确认入账」。嫌多一步的，可以改成说完直接入账。
    </td>
    <td valign="top">
      <b>流水与待核对</b><br/>
      需要人拍板的大额个人转账、疑似重复或笼统超市单集中在顶部卡片，点一下就能确认、改分类或忽略；漏记提示也只安静放在这里。
    </td>
    <td valign="top">
      <b>月度概况</b><br/>
      当月还没过完时，自动只和<b>上个月同期前几天</b>比涨跌；两人各付了多少、哪天花了大头一目了然。
    </td>
  </tr>
</table>

### 2. 电脑管理后台（`/admin`）：跨月对比与全局规则

手机屏幕放不下的多月横向对比和系统配置，都收在管理员后台：

<p align="center">
  <img src="docs/screenshots/admin-stats.webp" width="100%" alt="桌面端跨月支出统计与分类月份热力表" />
</p>

- **打开就看见账怎么流进来**：首页最上面是上次备份、待核对和识别失败，下面就是「运转全景」（本页第一张图），把每一站正在做什么、拦下了什么、为什么拦都演出来，晚上复核时改了哪几笔也看得到。点任何一站能看明细，也能铺满整个屏幕当大屏挂着；没人看时自己停下，不费电。
- **类别跨月横向比**：左图可勾选 1～3 个分类对比每月起伏；右图把每月拆成「固定账单 + 日常零花 + 单笔大额」并画出日常底盘虚线，分清某月花超了是日常开销涨了，还是交了一笔车险或学费。下方热力表自动标出明显高于该类月均的异常月份，**点任意金额格子直接弹窗看当月那几笔明细**。

<p align="center">
  <img src="docs/screenshots/admin-rules.webp" width="100%" alt="分类归类说明与规则参数配置" />
</p>

- **调 AI 分类边界与商户记忆**：个人转账满多少拦下来问、单笔满多少算大额、家人互转备注词、每个分类给 AI 看的归类说明、带金额上限的商户自动归类规则（如「物业 `≤ ¥70` → 停车费」），都在网页里直接改；改完分类想法还能点 **「让 AI 复查历史账单分类」**，先预览建议、勾选后批量调整、随时可撤销。

---

## 🚀 跑起来

### 方式一：用现成的 Docker 镜像（VPS 或家里 NAS）

镜像在 `ghcr.io/clam314/chaimi`，x86 和 ARM 都能用，里面只有程序，不带任何账本数据。新建一个文件夹，放一个 `docker-compose.yml`：

```yaml
services:
  jizhang:
    image: ghcr.io/clam314/chaimi:latest
    container_name: jizhang
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - ./data:/srv/jizhang/data   # 账本、截图和备份都在这里
```

```bash
docker compose up -d
docker compose logs jizhang   # 找到日志里的 8 位「首次设置口令」
```

以后更新：`docker compose pull && docker compose up -d`。

### 方式二：下载源码自己构建

```bash
git clone https://github.com/clam314/chaimi.git
cd chaimi
cp .env.example .env          # 保持默认就行，模型、助理和成员进网页后台再配
docker compose up -d --build
docker compose logs jizhang   # 找到日志里的 8 位「首次设置口令」
```

两种方式起来之后都一样：打开 `http://服务器IP:8000`（若已套好 HTTPS 域名，打开 `https://你的域名` 可直接绑定通行密钥而无需设密码），填上日志里的**首次设置口令**和你的名字完成初始化（口令随即作废）。接着进 `/admin#members` 的「成员与设备」点「邀请成员」，把一次性链接发给家里人即可；所有人都绑好通行密钥后，可在该页点 **「关闭密码登录」** 切换为纯通行密钥模式。

> [!IMPORTANT]
> **放公网、使用通行密钥（Passkey）或语音记账，请务必套 HTTPS 域名**（没有 HTTPS，浏览器不给用麦克风，通行密钥也必须运行在受信任的 HTTPS 域名下，支持非 443 自定义端口；iOS Safari「添加到主屏幕」全屏体验同样要求 HTTPS）。
> 用 **Caddy** 两行就够：
> ```caddyfile
> jz.example.com {
>     reverse_proxy 127.0.0.1:8000
> }
> ```
> 用 **Nginx** 时要自己加上这几行（不传 `Host` 用不了通行密钥；不传 `Host` 或 `X-Forwarded-Proto`，Gemini 这类要登录授权的助理连不上；不传 `X-Forwarded-For`，防密码试错限流会把所有访问当成同一个 IP）：
> ```nginx
> client_max_body_size 20m;
> location / {
>     proxy_pass http://127.0.0.1:8000;
>     proxy_set_header Host $host;
>     proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
>     proxy_set_header X-Forwarded-Proto $scheme;
> }
> ```

### 方式三：本地 Python 直接跑

需要 Python 3.11+（前端为原生 ES Modules，零 Node 打包步骤、零外部 CDN）：

```bash
uv venv .venv
uv pip install starlette uvicorn httpx pydantic python-multipart python-dotenv cryptography
cp .env.example .env
.venv/bin/python -m app.main
```

---

## 💾 备份、恢复与导旧账单

账本数据就是 `data/jizhang.db` 单文件外加 `data/uploads/` 截图和录音目录。默认每天凌晨 3 点后自动做一次在线快照（可在 `/admin#backup` 修改备份频率、整点时段与保留天数，也能一键清理回收站过期账单和无引用的废图）。

本机备份防误删、不防坏盘，建议留一份异机副本：
- **让家里 NAS 定时拉取**：在 `/admin#backup` 生成一枚**仅限下载备份**的密钥，把页面给出的命令加进 NAS 定时任务，每天拉一个带日期的完整 `.zip`（含库、全部原图和录音）：
  ```bash
  curl -fOJ -H "Authorization: Bearer 备份密钥" https://jz.example.com/api/v1/admin/backup
  ```
- **能 SSH 到服务器的，走 SSH 更省心**：不用生成密钥，也不经过公网接口，内容和上面一样（只要账本就在 `backup` 后面加 `--db-only`；`-T` 不能少）：
  ```bash
  ssh 服务器 "cd chaimi && docker compose exec -T jizhang python -m app.manage backup" > chaimi.zip
  ```
- **在线比对恢复**：改错几笔账直接在「操作记录」单条撤回就行；真要整库回退到某天，在 `/admin#backup` 点那份快照的「恢复…」，页面会先列出**恢复后哪些账会少、会变、会回来**，确认后在线热替换，不用停服务，也不会冲掉现在的密码、登录设备和密钥。
- **把以前别的软件的账导进来**：从钱迹、微信、支付宝或其他记账软件导出 CSV，拖进 `/admin#import` 选好分类和成员对应关系即可预览导入（重导不会翻倍，导错可在操作记录整批撤回）；也可在命令行运行 `.venv/bin/python scripts/import_qianji.py 账单.csv`。

<details>
<summary><strong>从早期「配对码」版本升级说明</strong></summary>

```bash
git pull && docker compose up -d --build
```

- 启动前会自动把旧库原样备份到 `data/backups/jizhang-before-upgrade-*.db`。
- 原来登录着的手机不会掉线，打开网页会提示设个密码；最早的成员自动成为管理员。`FAMILY_PAIR_CODE` 已作废可从 `.env` 删掉。
- 以前用助理密钥定时拉 `/admin/backup` 的，请到后台「备份与恢复」里换一枚专门的备份密钥。

</details>

<details>
<summary><strong>丢了通行密钥 / 忘了管理员密码 / 网页打不开时怎么在命令行恢复</strong></summary>

- **生成一次性通行密钥绑定链接（不开启密码登录；换域名也用它，旧域名下的通行密钥会一起清空，家人要重新绑定）**：
  ```bash
  docker compose exec jizhang python -m app.manage login-link
  ```
- **重置管理员密码（若之前关闭了密码登录，会自动重新开启）**：
  ```bash
  docker compose exec jizhang python -m app.manage reset-password
  ```
- **命令行手动换回某天的备份**：
  ```bash
  docker compose stop
  mkdir -p data/broken && mv data/jizhang.db* data/broken/
  cp data/backups/jizhang-20261227-030000.db data/jizhang.db   # 或 unzip -o chaimi-xxx.zip -d data
  docker compose up -d
  ```

</details>

---

## 📚 文档与开发说明

- **[`ASSISTANT_SKILL.md`](./ASSISTANT_SKILL.md)**：怎么把 Gemini、Claude、语音音箱、聊天机器人接进来（写给助理直接加载的 Skill 可在管理后台下载，模板原文在 [`app/assistant_skill/`](./app/assistant_skill/)）。
- **[`docs/REQUIREMENTS.md`](./docs/REQUIREMENTS.md)**：业务边界、收件箱状态流转、拆单与去重/退款抵扣细则（想让其他 AI 接着改代码可以先喂这篇）。
- **[`docs/CODE_GUIDE.md`](./docs/CODE_GUIDE.md)**：目录结构、SQLite 表与触发器设计、全量 API 速查表。

运行语法检查与 11 套回归测试：

```bash
for f in web/*.js; do node --check "$f" || exit 1; done
.venv/bin/python tests/test_e2e.py
.venv/bin/python tests/test_business_rules.py
.venv/bin/python tests/test_goods.py
.venv/bin/python tests/test_skill.py
.venv/bin/python tests/test_mcp.py
.venv/bin/python tests/test_ai_setup.py
.venv/bin/python tests/test_accounts.py
.venv/bin/python tests/test_admin.py
.venv/bin/python tests/test_tidy.py
.venv/bin/python tests/test_import.py
.venv/bin/python tests/test_flow.py
```

---

## 📄 开源协议

Copyright (C) 2026 clam314

本项目按 [GNU AGPL-3.0](./LICENSE) 开源：

- 自己家里用、照着改，都没有限制，也不用公开什么。
- 把它（包括改过的版本）分发给别人，要同样按 AGPL-3.0 提供完整源码，并保留版权声明。
- 改过之后架成网站给别人用，也要让这些用户能拿到你改过的源码。

软件按现状提供，不作任何担保。以上只是概括，以协议原文为准。
