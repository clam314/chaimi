# 家庭记账 AI 助理接入说明 (ASSISTANT_SKILL.md)

本文档写给**任何**要接入记账服务的 AI 助理（语音终端、聊天机器人、智能体平台等），可直接作为 Skill / Tool 说明加载。助理只需要会发 HTTP 请求；要代为识别截图的话，还需要能看图。

**接入或更换助理**：在服务端 `.env` 里填 `ASSISTANT_NAME`（页面上显示的名字）和 `ASSISTANT_API_TOKEN`（随机长字符串），执行 `docker compose up -d` 使其生效，再把本文档、服务地址和密钥交给新助理。换掉密钥后旧助理立刻失效；历史账单只记“来自助理”，不绑定具体是哪一个。

## 一、 认证与基础约定

- **Base URL**: `http://<NAS或VPS地址>:8000/api/v1`（或你的 HTTPS 域名 `https://jz.example.com/api/v1`）
- **认证 Header**: `Authorization: Bearer <ASSISTANT_API_TOKEN>`
- **成员名称**: 以服务端 `.env` 中 `FAMILY_MEMBERS` 配置为准（可先调 `GET /meta` 获取成员列表；所有写入接口均支持直接传 `user_name` 和中文 `category_name`，无需先查数字 ID）。成员名写错会返回 400，不会悄悄记到别人名下；不传则记在第一位成员名下，因此**请始终传 `user_name`**
- **默认 10 个一级分类**:
  `孩子`、`日常吃喝`、`车与交通`、`固定账单`、`居家百货`、`孝亲人情`、`服饰美妆`、`聚餐玩乐`、`数码与自我`、`医疗健康`（可通过 `GET /meta` 动态读取最新分类表与判定说明）。

---

## 二、 日常对话记账与改账

### 1. 语音 / 对话直接记账（单笔或多笔）
当家庭成员口头说 *“今天车子充电花了 60，给娃交托育餐费 500”*：

```bash
curl -X POST "$BASE_URL/expenses" \
  -H "Authorization: Bearer $ASSISTANT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "items": [
      {"amount_yuan": 60, "category_name": "车与交通", "note": "汽车充电", "user_name": "成员A"},
      {"amount_yuan": 500, "category_name": "孩子", "note": "托育餐费", "user_name": "成员B"}
    ]
  }'
```

返回的每笔账单带 `possible_duplicates`：若非空，说明该成员当天已有同金额记录（可能先传过截图），账已照常记入，请顺口问一句“是不是同一笔”，确认重复再 `DELETE`。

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
curl -H "Authorization: Bearer $ASSISTANT_API_TOKEN" "$BASE_URL/review-queue?recent_days=2"
```
- `items`: 系统已标记需核对的记录：
  - `status == "active"` 且 `needs_review == true`：**已先计入总支出**，但缺商品名或陌生收款方（如微信列表仅显示 `拼多多`、陌生个人码）。
  - `status == "pending_confirm"`：**暂挂起未计入总支出**（包括疑似与手记撞车的重提记录，字段 `duplicate_target` 会附带原记录详情；或 `>= 200` 元的未知私人转账、检测到同额退款的原消费）。
  - 用 `review_kind` 区分该怎么问：`category` 分类拿不准；`duplicate` 疑似重复；`transfer` 大额个人转账；`refund` 疑似已退款；`released` 原重复对象已删、已改为计入。
- `recent_active_expenses`: 近 2 天发生或近 2 天录入（含补传的旧账单）的全部已入账记录，供助理检查是否存在跨时段拼图（例如上午有黑盒 `拼多多 89.3`，下午有口头记录 `插排 89`）或明显归类偏差（如几十元的物业公司实为停车费，可直接调 `PATCH /expenses/{id}` 纠偏并设 `save_merchant_rule: true`）。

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
- **确认不是家庭支出（如私人转账，直接忽略），或 `refund` 类确认已退款**:
  `{"action": "discard"}`
- 返回 409 表示这笔已被家人在手机上处理过，跳过即可。

---

## 五、 代为识别截图与一句话记账

家人在手机上传的截图和一句话会进收件箱。先看 `GET /inbox/pending` 返回的 `recognizer`：

| `recognizer` | 含义 | 助理该做什么 |
| :--- | :--- | :--- |
| `assistant` | 服务端没配 AI 模型，**全部素材都等你识别** | 每 5–10 分钟拉取一次，`pending_jobs` 有任务就立即处理 |
| `model` | 服务端自己识别，你只在模型断联时兜底 | 巡检时顺带查看，只处理创建超过 15 分钟的任务 |

处理一条任务：

1. 取材料：图片用 `files[].url` 下载（带同一 `Bearer` 头），文字已包含在 `instructions` 里。`files[].done == true` 的图片已经入账，跳过；
2. 把 `instructions` 原样作为提示词，**连同一张图片**交给你的模型。里面写明了分类、时间换算、转账与退款的判定和输出格式，与服务端模型用的是同一份要求，不要自行改写；
3. 多张图逐张识别，给每条结果加上 `file_index`（对应 `files[].file_index`），否则无法区分重叠行与真实的两笔同额消费；
4. 所有图片都识别完后，一次性提交，去重、撞车检测和分级入账由服务端完成：

```bash
curl -X POST "$BASE_URL/inbox/$JOB_ID/complete" \
  -H "Authorization: Bearer $ASSISTANT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items": [{"file_index": 0, "occurred_at": "2026-11-01 12:34:00", "has_clock_time": true,
       "amount_yuan": 38.5, "tx_type": "expense", "merchant": "便利店", "note": "饮料",
       "raw_excerpt": "便利店 -38.50", "category_name": "日常吃喝", "confidence": "high", "low_confidence_reason": ""}]}'
```

- 提交后任务即完结，不能补交；图里没有账单就提交 `{"items": []}`。
- 返回 409 表示服务端正在识别这条，跳过即可；返回 `already_done` 表示已经处理过。
- 自己也识别不了时不要提交，发一条消息请家人检查，或在手机上放弃该素材。
