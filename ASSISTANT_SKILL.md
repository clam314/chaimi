# 家庭记账 AI 助理接入说明 (ASSISTANT_SKILL.md)

本文档写给**任何**要接入记账服务的 AI 助理（语音终端、聊天机器人、智能体平台等），可直接作为 Skill / Tool 说明加载。助理只需要会发 HTTP 请求；要代为识别截图的话，还需要能看图。

**接入或更换助理**（由管理员操作）：打开管理后台（网址后面加 `/admin`）的「AI 与助理」，点「接入助理」，起个名字，并选好没说是谁花的时候记给谁。密钥只显示一次，把它和本文档、服务地址一起交给助理。换助理就停用旧密钥、生成新的，旧助理立刻失效，历史账单不受影响。可以同时接几个助理，各用各的密钥。

也可以在服务端 `.env` 里填 `ASSISTANT_NAME` 和 `ASSISTANT_API_TOKEN`（随机长字符串），执行 `docker compose up -d` 后自动导入。

## 一、 认证与基础约定

- **Base URL**: `http://<NAS或VPS地址>:8000/api/v1`（或你的 HTTPS 域名 `https://jz.example.com/api/v1`）
- **认证 Header**: `Authorization: Bearer <密钥>`（下文示例中的 `$ASSISTANT_API_TOKEN`）。密钥不能放在网址里
- **成员名称**: 先调 `GET /meta` 获取成员列表（`is_active` 为 `false` 的已经停用，不能再记到 TA 名下）；所有写入接口均支持直接传 `user_name` 和中文 `category_name`，无需先查数字 ID。成员名写错会返回 400，不会悄悄记到别人名下；不传则记给管理员为这把密钥指定的成员（没指定就是第一位成员），即 `GET /meta` 返回的 `actor.user_name`。**知道是谁花的就请始终传 `user_name`**
- **能做什么**: 记账、改账、删账与恢复，查账和统计，处理待核对账单，识别收件箱里的素材，回答漏记提示。导入导出、备份、批量整理、处理识别记录、管理分类和商户规则、管理成员只能由家人在网页上操作，助理调用会返回 403，**不要重试**
- **金额**: 每笔账返回三个数：`amount_yuan` 是实际计入总支出的，`refunded_yuan` 是退掉的，`paid_yuan` 是当初付的（前两个之和）。没退过款时 `amount_yuan` 和 `paid_yuan` 一样
- **改动留痕**: 助理的每次改动都会以它的名字写进操作记录，家人可以一键恢复，所以记错了直接改或删即可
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
- **退了一部分款**（“那双鞋退了 30”）:
  先用下面的明细检索找到那笔，再 `PATCH /expenses/{id}`，Body：`{"refunded_yuan": 30}`。填的是**一共**退了多少，付款金额不变，计入的自动减少；不要另记一笔负数，也不要自己算好差额去改金额。整笔都退了的，直接 `DELETE`

---

## 三、 日常查账与周报汇总

### 1. 月度 / 年度统计摘要（一次返回总额、环比、各分类占比及类内 Top 明细、成员分布、大额 Top 10）
- 查某月：`GET /stats/monthly?month=2026-11`（不传 `month` 默认当月）
- 查全年：`GET /stats/monthly?month=2026`

### 2. 明细检索（自动附带匹配总笔数 `total_count` 与金额合计 `active_sum_yuan`）
- 查某个关键词（如“山姆花了多少”）：`GET /expenses?keyword=山姆`
- 按条件组合：`GET /expenses?month=2026-11&category_name=孩子&user_name=成员B`

### 3. “我传的截图里那笔怎么没记上？”
`GET /inbox` 列出交过的每一批（新的在前），`GET /inbox/{id}` 能看到认出的每一行，`outcome_text` 写着是怎么处理的（例如“之前处理过，没有重复记”）。要补记、重新识别，请家人在流水页的「识别记录」里操作。

### 4. “最近有没有漏记？”
`GET /hints` 返回可能漏记的地方，每条的 `text` 是一句完整的话，`usual` 是为什么这样觉得：
- `gaps`：某人连着好几天一笔都没记（`user_name` 说明是谁的）
- `bills`：往常这时候该有、还没出现的固定账单

问到结果后这样回写：
- 想起来了要补记：照常 `POST /expenses`，带上 `occurred_at`
- 那几天确实没花钱：`POST /hints/days`，`{"user_name": "成员A", "from": "2026-11-03", "to": "2026-11-06"}`
- 这次没有这笔：`POST /hints/bills`，`{"label": "电费", "month": "2026-11"}`（照抄提示里的 `label` 和 `month`）；以后都不用提醒就不写 `month`

---

## 四、 每晚定时复核与异常问询流程（建议每晚 21:30 执行一次）

### 第 1 步：拉取待核对队列与近 2 天上下文
```bash
curl -H "Authorization: Bearer $ASSISTANT_API_TOKEN" "$BASE_URL/review-queue?recent_days=2"
```
- `items`: 系统已标记需核对的记录：
  - `status == "active"` 且 `needs_review == true`：**已先计入总支出**，但缺商品名或陌生收款方（如微信列表仅显示 `拼多多`、陌生个人码）。
  - `status == "pending_confirm"`：**暂挂起未计入总支出**（包括疑似与手记撞车的重提记录，字段 `duplicate_target` 会附带原记录详情；或满 200 元（默认值，管理员可调）的未知私人转账、检测到同额退款的原消费）。
  - 用 `review_kind` 区分该怎么问：`category` 分类拿不准；`duplicate` 疑似重复；`transfer` 大额个人转账；`refund` 疑似整笔退了；`partial_refund` 退了一部分，已经从这笔里扣掉；`released` 原重复对象已删、已改为计入。`review_reason` 是写给人看的原因，可以直接引用。
- `recent_active_expenses`: 近 2 天发生或近 2 天录入（含补传的旧账单）的全部已入账记录，供助理检查是否存在跨时段拼图（例如上午有黑盒 `拼多多 89.3`，下午有口头记录 `插排 89`）或明显归类偏差（如几十元的物业公司实为停车费，可直接调 `PATCH /expenses/{id}` 纠偏并设 `save_merchant_rule: true`）。

### 第 2 步：无事静默，有疑汇总发 1 条消息
- 若 `count == 0` 且 `recent_active_expenses` 无异常：**不要发送任何消息**。
- 若仍有需要人确认的条目，汇总成 **1 条简短消息**，明确告知当前默认状态，结尾注明 **“没问题不用回复，保持现状即可”**。
- 漏记提示（`GET /hints`）只能在**当晚本来就要发消息时**顺带说一句，同一条只提一次。**不要为它单独发消息。**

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
- **`partial_refund` 类**：扣得对就 `{"action": "confirm"}`；数目不对就 `{"action": "update", "refunded_yuan": 20}`，其实没退过就填 `0`
- 返回 409 表示这笔已被家人在手机上处理过，跳过即可。

---

## 五、 代为识别截图与一句话记账

家人在手机上传的截图和一句话会进收件箱。先看 `GET /inbox/pending` 返回的 `recognizer`：

| `recognizer` | 含义 | 助理该做什么 |
| :--- | :--- | :--- |
| `assistant` | 服务端没配 AI 模型，**全部素材都等你识别** | 每 5–10 分钟拉取一次，`pending_jobs` 有任务就立即处理 |
| `model` | 服务端自己识别，你只在模型断联时兜底 | 巡检时顺带查看，只处理创建超过 15 分钟的任务 |

处理一条任务：

1. 取材料：图片用 `files[].url` 下载（带同一 `Bearer` 头），文字已包含在 `instructions` 里。`files[].done == true` 的图片已经入账，跳过。家人觉得没认全、要求重新识别的图也会回到这里，照常识别就行，记过的不会重复记；
2. 把 `instructions` 原样作为提示词，**连同一张图片**交给你的模型。里面写明了分类、时间换算、转账与退款的判定和输出格式，与服务端模型用的是同一份要求，不要自行改写；
3. 多张图逐张识别，给每条结果加上 `file_index`（对应 `files[].file_index`），否则无法区分重叠行与真实的两笔同额消费；
4. 所有图片都识别完后，一次性提交，去重、撞车检测和分级入账由服务端完成：

```bash
curl -X POST "$BASE_URL/inbox/$JOB_ID/complete" \
  -H "Authorization: Bearer $ASSISTANT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items": [{"file_index": 0, "occurred_at": "2026-11-01 12:34:00", "has_clock_time": true,
       "amount_yuan": 38.5, "refunded_yuan": 0, "tx_type": "expense", "merchant": "便利店", "note": "饮料",
       "raw_excerpt": "便利店 -38.50", "category_name": "日常吃喝", "confidence": "high", "low_confidence_reason": ""}]}'
```

- 这里的 `amount_yuan` 是图上印着的**当初付的金额**，`refunded_yuan` 是这一行标着已经退了多少（“已退款(¥30.00)”就填 30），不要自己减。退款、收入、还款的行也要提交，由服务端决定怎么处理。
- 提交后任务即完结，不能补交；图里没有账单就提交 `{"items": []}`。
- 返回 409 表示服务端正在识别这条，跳过即可；返回 `already_done` 表示已经处理过。
- 自己也识别不了时不要提交，发一条消息请家人检查，或在手机上放弃该素材。
