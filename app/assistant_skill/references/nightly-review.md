# 每晚复核

每晚做一次，建议 21:30。目的是把系统拿不准的账单问清楚，尽量不打扰人。

## 第一步：看看有什么

```bash
curl -H "Authorization: Bearer $CHAIMI_TOKEN" "{{BASE_URL}}/api/v1/review-queue?recent_days=2"
```

`items` 是等着核对的账单，`count` 是几笔。先看 `status`：

- `active`：**已经算进总支出**，只是有地方拿不准
- `pending_confirm`：**还没算进去**，等人点头

再看 `review_kind`，决定怎么问。`review_reason` 是写给人看的原因，可以直接引用：

| `review_kind` | 是什么情况 | 问什么 |
| :--- | :--- | :--- |
| `category` | 分类拿不准，比如只看得到平台名 | 买的是什么 |
| `duplicate` | 可能和另一笔重复，`duplicate_target` 是那一笔 | 是不是同一笔 |
| `transfer` | 金额较大的个人转账 | 是不是家里的花销，算哪一类 |
| `refund` | 可能整笔都退了 | 是不是退了 |
| `partial_refund` | 退了一部分，已经从这笔里扣掉 | 扣得对不对 |
| `released` | 原来和它重复的那笔删了，所以改成计入 | 该不该算 |

`recent_active_expenses` 是最近两天发生的、或最近两天才记进来的账单。自己先过一遍：

- 同一笔钱记了两次，比如上午有一笔只写着“拼多多 89.3”，下午又口头记了“插排 89”：列进要问的，不要自己删
- 明显归错了类，比如几十块的物业公司其实是停车费：直接 `PATCH /expenses/{id}` 改过来，加上 `"save_merchant_rule": true` 以后就记住了。只改有十足把握的

再调一次 `GET /inbox/pending`。`pending_jobs` 不是空的，按「代为识别截图」处理。

## 第二步：要不要发消息

- 没有要问的：**什么都不要发**
- 有要问的：合成**一条**短消息，说清每笔现在算没算进去，结尾写上“没问题不用回复，保持现状就行”
- 已经计入的，问过一次没人回就不要再问；还没计入的，隔几天可以再提一次
- 今晚本来就要发消息时，可以带一句 `GET /hints` 里的漏记提示，同一条只提一次

例子：

> 今天有 2 笔想确认一下：
> 1. 拼多多 89.30（已计入「日常吃喝」）买的是什么？
> 2. 转给张三 500（还没计入）是家里的花销吗？
>
> 没问题不用回复，保持现状就行。

## 第三步：把回答写回去

`POST /expenses/{id}/resolve`，按对方的意思选一种：

| 对方的意思 | 内容 |
| :--- | :--- |
| 没问题，就这样 | `{"action": "confirm"}` |
| 说了是什么、该归哪类 | `{"action": "update", "category_name": "日常吃喝", "note": "买菜"}`，以后这家都这么归就再加 `"save_merchant_rule": true` |
| 是同一笔 | `{"action": "merge_into_existing"}`，备注会合并到原来那笔上，这笔删掉 |
| 不是同一笔 | `{"action": "confirm"}`，两笔都留着 |
| 不是家里的花销，或者整笔都退了 | `{"action": "discard"}` |
| 退款数目不对 | `{"action": "update", "refunded_yuan": 20}`，填一共退了多少；其实没退就填 `0` |

- `pending_confirm` 的，`confirm` 和 `update` 之后就会算进总支出
- 返回 409，说明家里人已经在手机上处理过了，跳过就行
- 对方没回，就什么都不要写
