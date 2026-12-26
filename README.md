# 柴米 (Chaimi) — 家庭共同支出小账本

面向家庭/伴侣共同支出统计的轻量自托管记账服务：**移动端全屏 WebApp + 异步 AI 识图收件箱（Gemini 主模型 + 兼容接口备用模型） + 外部 AI 助理 HTTP 接口**。

## 核心特性

- **只记家庭支出，极致减负**：无资产账户余额平账负担；采用扁平一级分类（默认 10 类）+ 快捷备注胶囊词 + 支持简单加减运算的计算器数字盘，2 秒完成随手记。
- **丢图 / 一句话异步收件箱**：手机端选完截图自动在浏览器本地压缩至 ~200KB 秒传即走；后台自动剔除退款/提现/家庭内部互转、自动去除连续滚动截图重叠行、自动匹配熟店记忆表。
- **乐观入账 + 晚间无打扰复核**：常规消费与小额缺商品名账单直接入账（仅贴 `❓待核对` 标，72 小时不改自动归档保持现状）；疑似单方重提与 `≥¥200` 陌生私人转账暂挂起防总额虚高；外部 AI 助理每晚汇总核对一次，无疑问不发声。
- **主备模型自动容灾**：主模型（Google Gemini）超时或断联时自动切换兼容 OpenAI 协议的备用视觉模型（如通义千问 VL / 豆包视觉）；极端全断联时原图安全保留在收件箱定时重试或由外部助理接管。
- **分类随时可反悔**：每笔账保留商户与具体物品备注，调整分类定义后可一键调用 AI 批量重整历史账单。

## 文档导航

- 📘 **[产品与业务需求文档 (docs/REQUIREMENTS.md)](./docs/REQUIREMENTS.md)**：完整业务边界、状态流转图、单方去重与分级落库规则（适合了解产品逻辑或交由其他 AI 模型扩展功能前阅读）。
- 🛠️ **[代码架构与二次开发指南 (docs/CODE_GUIDE.md)](./docs/CODE_GUIDE.md)**：目录结构、SQLite 表设计、核心流水线解析、全量 API 速查表与 AI 修改守则。
- 🤖 **[外部 AI 助理接入规范 (MUSE_SKILL.md)](./MUSE_SKILL.md)**：供 Muse 等语音/聊天 AI 助理直接挂载的 HTTP 接口调用说明与每晚复核模板。

## 快速启动

### 方式一：Docker 一键部署（VPS 或 NAS）

```bash
cp .env.example .env
# 编辑 .env 配置 FAMILY_PAIR_CODE、MUSE_API_TOKEN、FAMILY_MEMBERS、GEMINI_API_KEY 等
docker compose up -d --build
```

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

### 历史账单迁移（钱迹 CSV）

```bash
.venv/bin/python scripts/import_qianji.py /path/to/qianji_export.csv
```
（脚本按原始账单 ID 幂等去重，自动保留原二级分类与细类语义到备注中，并标出相隔 `≤15秒` 的疑似手抖连点记录。）

### 运行自动化测试

```bash
node --check web/compress.js && node --check web/app.js
.venv/bin/python tests/test_e2e.py
```

## iPhone 添加到桌面方法

1. 使用 iPhone **Safari** 打开部署好的服务地址；
2. 点击底部「分享」按钮 → 选择 **「添加到主屏幕」**；
3. 从主屏幕点开图标，选择本人成员名称并输入 `.env` 中配置的 `FAMILY_PAIR_CODE`，一次配对后本机长期免登录。
