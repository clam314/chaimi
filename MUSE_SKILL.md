# Muse 家庭记账助理接入说明 (MUSE_SKILL.md)

本文档可直接作为 Muse 的 Skill / Tool 说明加载。记账服务端提供统一的 HTTP JSON 接口。

## 一、 认证与基础约定

- **Base URL**: `http://<NAS或VPS地址>:8000/api/v1`（或你的 HTTPS 域名 `https://jz.example.com/api/v1`）
- **认证 Header**: `Authorization: Bearer <MUSE_API_TOKEN>`
- **成员名称**: 以服务端 `.env` 中 `FAMILY_MEMBERS` 配置为准（可先调 `GET /meta` 获取成员列表；所有写入接口均支持直接传 `user_name` 和中文 `category_name`，无需先查数字 ID）
- **默认 10 个一级分类**:
  `孩子`、`日常吃喝`、`车与交通`、`固定账单`、`居家百货`、`孝亲人情`、`服饰美妆`、`聚餐玩乐`、`数码与自我`、`医疗健康`（可通过 `GET /meta` 动态读取最新分类表与判定说明）。

---

## 二、 日常对话记账与改账

### 1. 语音 / 对话直接记账（单笔或多笔）
当家庭成员口头说 *“今天车子充电花了 60，给娃交托育餐费 500”*：

```bash
curl -X POST "$BASE_URL/expenses" \
  -H "Authorization: Bearer $MUSE_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "items": [
      {"amount_yuan": 60, "category_name": "车与交通", "note": "汽车充电", "user_name": "成员A"},
      {"amount_yuan": 500, "category_name": "孩子", "note": "托育餐费", "user_name": "成员B"}
    ]
  }'
```

### 2. 修改或撤销刚才记错的账
- **修改分类或金额**:
  `PATCH /expenses/{id}`，Body 示例：`{"category_name": "居家百货", "note": "插排"}`
- **软删除**:
  `DELETE /expenses/{id}`
- **恢复误删**:
  `POST /expenses/{id}/restore`

---

## 三、 日常查账与周报汇总

### 1. 月度 / 年度统计摘要（一次返回总额、环比、各分类占比及类内 Top 明细、成员分布、大额 Top 10）
- 查某月：`GET /stats/monthly?month=2026-11`（不传 `month` 默认当月）
- 查全年：`GET /stats/monthly?month=2026`

### 2. 明细检索（自动附带匹配总笔数 `total_count` 与金额合计 `active_sum_yuan`）
- 查某个关键词（如“山姆花了多少”）：`GET /expenses?keyword=山姆`
- 按条件组合：`GET /expenses?month=2026-11&category_name=孩子&user_name=成员B`

---

## 四、 每晚定时复核与异常问询流程（建议每晚 21:30 执行一次）

### 第 1 步：拉取待核对队列与近 2 天上下文
```bash
curl -H "Authorization: Bearer $MUSE_API_TOKEN" "$BASE_URL/review-queue?recent_days=2"
```
- `items`: 系统已标记需核对的记录：
  - `status == "active"` 且 `needs_review == true`：**已先计入总支出**，但缺商品名或陌生收款方（如微信列表仅显示 `拼多多`、陌生个人码）。
  - `status == "pending_confirm"`：**暂挂起未计入总支出**（包括疑似与手记撞车的重提记录，字段 `duplicate_target` 会附带原记录详情；或 `>= 200` 元的未知私人转账）。
- `recent_active_expenses`: 近 2 天全部已入账记录，供 Muse 检查是否存在跨时段拼图（例如上午有黑盒 `拼多多 89.3`，下午有口头记录 `插排 89`）或明显归类偏差（如几十元的物业公司实为停车费，可直接调 `PATCH /expenses/{id}` 纠偏并设 `save_merchant_rule: true`）。

### 第 2 步：无事静默，有疑汇总发 1 条消息
- 若 `count == 0` 且 `recent_active_expenses` 无异常：**不要发送任何消息**。
- 若仍有需要人确认的条目，汇总成 **1 条简短消息**，明确告知当前默认状态，结尾注明 **“没问题不用回复，保持现状即可”**。

### 第 3 步：根据人的回复写回裁决（`POST /expenses/{id}/resolve`）
- **确认分类 / 修改分类并记住商户**:
  ```json
  {
    "action": "update",
    "category_name": "日常吃喝",
    "note": "买菜",
    "save_merchant_rule": true
  }
  ```
- **确认确实是单方重复记账（合并备注到原手记账单并删掉重提项）**:
  `{"action": "merge_into_existing"}`
- **确认不是重复（保留为两笔独立支出）**:
  `{"action": "confirm"}`
- **确认不是家庭支出（如私人转账，直接忽略）**:
  `{"action": "discard"}`

---

## 五、 极端兜底：当服务端 Gemini 与备用模型均断联时接管收件箱

在定时巡检时顺带请求 `GET /inbox/pending`：
- 若 `pending_jobs` 非空且任务创建时间已超过 15 分钟：
  1. 通过 `files[].url` 下载图片（带同一 `Bearer` 头）或读取 `raw_text_input`；
  2. 用 Muse 自身模型识别后，调用 `POST /inbox/{job_id}/complete` 提交 `{"items": [...]}` 完成入库；
  3. 若无法处理，发一条消息提醒主人检查记账服务的模型网络或 API Key。
