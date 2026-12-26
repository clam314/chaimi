# 柴米 (Chaimi) — 家庭共同支出小账本

面向家庭/伴侣共同支出统计的轻量自托管记账服务：**移动端全屏 WebApp + 异步 AI 识图收件箱（模型可选、可换） + 外部 AI 助理 HTTP 接口（助理可选、可换）**。

## 核心特性

- **只记家庭支出，极致减负**：无资产账户余额平账负担；采用扁平一级分类（默认 10 类）+ 快捷备注胶囊词 + 支持简单加减运算的计算器数字盘，2 秒完成随手记。
- **丢图 / 一句话异步收件箱**：手机端选完截图自动在浏览器本地压缩至 ~200KB 秒传即走；后台自动剔除提现/还款/家庭内部互转、自动去除连续滚动截图重叠行、遇到退款自动找回原消费待确认、自动匹配熟店记忆表。滚动长截图自动切片，保证小字清晰。
- **乐观入账 + 晚间无打扰复核**：常规消费与小额缺商品名账单直接入账（仅贴 `❓待核对` 标，72 小时不改自动归档保持现状）；疑似单方重提与 `≥¥200` 陌生私人转账暂挂起防总额虚高；外部 AI 助理每晚汇总核对一次，无疑问不发声。
- **AI 可选、不绑定厂商**：主模型和备用模型都可以换成任意兼容 OpenAI 接口的服务、Google Gemini 或本机部署的模型，主模型出错自动切备用。一个都不配也能用：截图交给外部 AI 助理识别；助理也没接时收起相关入口，只留手动记账。
- **断联不丢数据**：模型全部连不上时，原图安全保留在收件箱定时重试，也可由外部助理接管。
- **分类随时可反悔**：每笔账保留商户与具体物品备注，调整分类定义后可让 AI 检查全部历史账单，先预览、再应用、可撤销。

## 文档导航

- 📘 **[产品与业务需求文档 (docs/REQUIREMENTS.md)](./docs/REQUIREMENTS.md)**：完整业务边界、状态流转图、单方去重与分级落库规则（适合了解产品逻辑或交由其他 AI 模型扩展功能前阅读）。
- 🛠️ **[代码架构与二次开发指南 (docs/CODE_GUIDE.md)](./docs/CODE_GUIDE.md)**：目录结构、SQLite 表设计、核心流水线解析、全量 API 速查表与 AI 修改守则。
- 🤖 **[外部 AI 助理接入规范 (ASSISTANT_SKILL.md)](./ASSISTANT_SKILL.md)**：任何语音/聊天 AI 助理都能直接挂载的 HTTP 接口调用说明、代识别流程与每晚复核模板。

## 快速启动

### 方式一：Docker 一键部署（VPS 或 NAS）

```bash
cp .env.example .env
# 编辑 .env：FAMILY_PAIR_CODE、FAMILY_MEMBERS 必填；AI 模型 (AI_*) 与外部助理 (ASSISTANT_*) 按需填写
docker compose up -d --build
```

> **公网部署前必改**：`FAMILY_PAIR_CODE` 换成 6 位以上的口令；接外部助理时 `ASSISTANT_API_TOKEN` 要用随机长字符串（旧版示例值已在公开仓库中，服务会直接拒绝）。

若绑定域名对外提供服务，可用 Caddy 两行配置自动 HTTPS（使 iOS Safari「添加到主屏幕」获得全屏独立窗口体验）：

```caddyfile
jz.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

### 方式二：本地 Python 直接运行

```bash
uv venv .venv
uv pip install starlette uvicorn httpx pydantic python-multipart python-dotenv
cp .env.example .env
.venv/bin/python -m app.main
```

### 接入或更换 AI

| 模型 | 外部助理 | 截图 / 一句话由谁识别 |
| :--- | :--- | :--- |
| 已配 | 有无均可 | 服务端模型；全部连不上时助理可接管 |
| 没配 | 已接入 | 全部交给助理 |
| 没配 | 没接 | 入口收起，手动记账、统计、核对照常 |

模型填 `.env` 里的 `AI_PROTOCOL`、`AI_BASE_URL`、`AI_MODEL`、`AI_API_KEY`（备用模型为 `AI_FALLBACK_*`），常见服务商的地址见 `.env.example`；改完执行 `docker compose up -d` 生效（`restart` 不会重新读取 `.env`），「设置 → AI 接入情况」会显示当前用的是谁、配置有没有写错。更换助理见 [ASSISTANT_SKILL.md](./ASSISTANT_SKILL.md)。

### 历史账单迁移（钱迹 CSV）

```bash
.venv/bin/python scripts/import_qianji.py /path/to/qianji_export.csv
```
（脚本按原始账单 ID 幂等去重，自动保留原二级分类与细类语义到备注中，并标出相隔 `≤15秒` 的疑似手抖连点记录。）

### 运行自动化测试

```bash
node --check web/compress.js && node --check web/app.js
.venv/bin/python tests/test_e2e.py
.venv/bin/python tests/test_business_rules.py
.venv/bin/python tests/test_ai_setup.py
```

## iPhone 添加到桌面方法

1. 使用 iPhone **Safari** 打开部署好的服务地址；
2. 点击底部「分享」按钮 → 选择 **「添加到主屏幕」**；
3. 从主屏幕点开图标，选择本人成员名称并输入 `.env` 中配置的 `FAMILY_PAIR_CODE`，一次配对后本机长期免登录。
