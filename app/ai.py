from __future__ import annotations

import asyncio
import base64
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings


class AIUnavailableError(RuntimeError):
    """Raised when both primary Gemini and fallback OpenAI-compatible providers cannot complete the request."""


@dataclass
class ParsedBillItem:
    occurred_at: str
    amount_cents: int
    tx_type: str  # expense | refund | income | transfer | repayment
    merchant: str
    note: str
    raw_excerpt: str
    category_name: str
    confidence: str  # high | low
    low_confidence_reason: str = ""


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _build_extraction_prompt(
    reference_time: str,
    categories: list[dict[str, Any]],
    couple_aliases: list[str],
    extra_user_text: str = "",
) -> str:
    cat_lines = "\n".join(
        f"- {c['name']}：{c.get('ai_hint') or ''}" for c in categories
    )
    alias_str = "、".join(couple_aliases) if couple_aliases else "无"
    note_section = f"\n用户补充说明/原始文字：\n{extra_user_text.strip()}\n" if extra_user_text.strip() else ""

    return f"""你是家庭共同支出记账系统的账单解析器。请从输入的图片或文字中提取每一笔交易记录，严格输出 JSON。

当前参考时间（上传时间）：{reference_time}
家庭内部成员昵称（互转过滤参考）：{alias_str}

可选的一级支出分类（category_name 必须严格从以下名称中选一个）：
{cat_lines}
{note_section}
提取与判定规则：
1. 时间换算：将图上的相对时间（如“今天 14:32”、“昨天 09:15”、“11月1日 12:34”）结合当前参考时间换算为 `YYYY-MM-DD HH:MM:SS` 格式；若只有日期无时分，时分填参考时间的时分或 `12:00:00`；若完全无时间，填当前参考时间。
2. 交易类型 (tx_type) 判定：
   - 普通商品/服务付款 -> `"expense"`
   - 退款、已全额退款 -> `"refund"`
   - 收款、带 `+` 号入账、红包退回 -> `"income"`
   - 零钱提现、充值、信用卡还款、花呗还款、理财转入转出 -> `"repayment"`
   - 微信/支付宝好友转账、发红包、或向家庭内部成员({alias_str})转钱 -> `"transfer"`
   - 线下扫个人收款码（如“二维码收款-向(*强)付款”）：金额 < 200 元视为路边摊日常消费 `"expense"`（但若无商品名则 confidence 设为 `"low"`，low_confidence_reason 写 `"陌生个人收款码"`）；金额 >= 200 元设为 `"transfer"`。
3. 多图重叠去重：如果同时提供了多张连续滚动的账单列表截图，两张图首尾拍重的同一笔交易只输出一次。
4. 严禁臆造商品名：
   - 如果账单列表某行只显示平台名称（如微信账单仅显示“拼多多”、“京东商城”、“美团”）且看不到具体买了什么物品，`merchant` 填平台名，`note` 必须留空 `""`，`confidence` 必须设为 `"low"`，`low_confidence_reason` 填 `"仅显示平台名无商品明细"`。
   - 如果有明确商品说明（如淘宝订单图“公牛插排”、一句话“买猫砂 68”）或行业特征极其明确的连锁商户（如“特来电”、“瑞幸咖啡”、“中国电信”），提取简短物品/用途到 `note`（不超过20字），`confidence` 设为 `"high"`。
5. 如果用户输入的是一句话（例如“今天买插排 89，停车 10 块”），按语义拆分为多条 `tx_type="expense"` 记录。

请严格输出如下 JSON 对象结构（不要包含额外解释）：
{{
  "items": [
    {{
      "occurred_at": "YYYY-MM-DD HH:MM:SS",
      "amount_yuan": 38.50,
      "tx_type": "expense",
      "merchant": "商户或收款方名称",
      "note": "具体物品或简短用途",
      "raw_excerpt": "原图该行或原句摘要",
      "category_name": "日常吃喝",
      "confidence": "high",
      "low_confidence_reason": ""
    }}
  ]
}}"""


GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "occurred_at": {"type": "STRING"},
                    "amount_yuan": {"type": "NUMBER"},
                    "tx_type": {
                        "type": "STRING",
                        "enum": ["expense", "refund", "income", "transfer", "repayment"],
                    },
                    "merchant": {"type": "STRING"},
                    "note": {"type": "STRING"},
                    "raw_excerpt": {"type": "STRING"},
                    "category_name": {"type": "STRING"},
                    "confidence": {"type": "STRING", "enum": ["high", "low"]},
                    "low_confidence_reason": {"type": "STRING"},
                },
                "required": [
                    "occurred_at",
                    "amount_yuan",
                    "tx_type",
                    "merchant",
                    "note",
                    "raw_excerpt",
                    "category_name",
                    "confidence",
                ],
            },
        }
    },
    "required": ["items"],
}


def _normalize_parsed_json(
    data: dict[str, Any], reference_time: str, valid_categories: set[str], default_cat: str
) -> list[ParsedBillItem]:
    raw_items = data.get("items") or []
    result: list[ParsedBillItem] = []
    for it in raw_items:
        try:
            amt_float = float(it.get("amount_yuan", 0))
        except (TypeError, ValueError):
            continue
        amt_cents = int(round(abs(amt_float) * 100))
        if amt_cents <= 0:
            continue

        occ = str(it.get("occurred_at") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", occ):
            if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", occ):
                occ = occ + ":00"
            elif re.match(r"^\d{4}-\d{2}-\d{2}$", occ):
                occ = occ + " " + reference_time[11:]
            else:
                occ = reference_time

        cat_name = str(it.get("category_name") or "").strip()
        if cat_name not in valid_categories:
            cat_name = default_cat

        tx_type = str(it.get("tx_type") or "expense").strip().lower()
        if tx_type not in {"expense", "refund", "income", "transfer", "repayment"}:
            tx_type = "expense"

        conf = str(it.get("confidence") or "high").strip().lower()
        if conf not in {"high", "low"}:
            conf = "low"

        result.append(
            ParsedBillItem(
                occurred_at=occ,
                amount_cents=amt_cents,
                tx_type=tx_type,
                merchant=str(it.get("merchant") or "").strip()[:100],
                note=str(it.get("note") or "").strip()[:150],
                raw_excerpt=str(it.get("raw_excerpt") or "").strip()[:240],
                category_name=cat_name,
                confidence=conf,
                low_confidence_reason=str(it.get("low_confidence_reason") or "").strip()[:150],
            )
        )
    return result


async def _call_gemini(
    settings: Settings,
    prompt: str,
    images: list[tuple[bytes, str]],
) -> dict[str, Any]:
    url = f"{settings.gemini_base_url}/v1beta/models/{settings.gemini_model}:generateContent"
    parts: list[dict[str, Any]] = []
    for img_bytes, mime in images:
        parts.append(
            {
                "inline_data": {
                    "mime_type": mime or "image/jpeg",
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                }
            }
        )
    parts.append({"text": prompt})

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    last_err: Exception | None = None
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as client:
                resp = await client.post(
                    url,
                    params={"key": settings.gemini_api_key},
                    json=payload,
                )
                resp.raise_for_status()
                body = resp.json()
                text = body["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(_strip_json_fences(text))
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                await asyncio.sleep(1.2)
    raise RuntimeError(f"Gemini 调用失败: {last_err}")


async def _call_fallback_openai(
    settings: Settings,
    prompt: str,
    images: list[tuple[bytes, str]],
) -> dict[str, Any]:
    url = f"{settings.fallback_base_url}/chat/completions"
    content: list[dict[str, Any]] = []
    for img_bytes, mime in images:
        b64 = base64.b64encode(img_bytes).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime or 'image/jpeg'};base64,{b64}"},
            }
        )
    content.append({"type": "text", "text": prompt})

    payload = {
        "model": settings.fallback_model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": content}],
    }
    headers = {"Authorization": f"Bearer {settings.fallback_api_key}"}

    async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        text = body["choices"][0]["message"]["content"]
        return json.loads(_strip_json_fences(text))


async def parse_with_ai(
    settings: Settings,
    reference_time: str,
    categories: list[dict[str, Any]],
    image_files: list[tuple[Path, str]] | None = None,
    raw_text: str = "",
) -> tuple[list[ParsedBillItem], str]:
    """
    Returns (parsed_items, provider_used).
    Tries primary Gemini first; automatically falls back to OpenAI-compatible model if Gemini fails or is unconfigured.
    Raises AIUnavailableError if neither succeeds.
    """
    if not categories:
        raise ValueError("分类表为空")
    valid_cats = {c["name"] for c in categories}
    default_cat = "日常吃喝" if "日常吃喝" in valid_cats else categories[0]["name"]

    images: list[tuple[bytes, str]] = []
    for path, mime in image_files or []:
        images.append((path.read_bytes(), mime))

    prompt = _build_extraction_prompt(
        reference_time=reference_time,
        categories=categories,
        couple_aliases=settings.couple_aliases,
        extra_user_text=raw_text,
    )

    errors: list[str] = []

    if settings.gemini_api_key:
        try:
            data = await _call_gemini(settings, prompt, images)
            return _normalize_parsed_json(data, reference_time, valid_cats, default_cat), "gemini"
        except Exception as exc:
            errors.append(str(exc))

    if settings.fallback_api_key:
        try:
            data = await _call_fallback_openai(settings, prompt, images)
            return _normalize_parsed_json(data, reference_time, valid_cats, default_cat), "fallback"
        except Exception as exc:
            errors.append(f"备用模型失败: {exc}")

    if not errors:
        raise AIUnavailableError("未配置 GEMINI_API_KEY 或 FALLBACK_API_KEY，任务已暂存等待重试或由 Muse 接管")
    raise AIUnavailableError("；".join(errors))


async def reclassify_expenses_with_ai(
    settings: Settings,
    expenses: list[dict[str, Any]],
    categories: list[dict[str, Any]],
) -> tuple[dict[int, str], str]:
    """
    Batch reclassify historical expenses based on their preserved merchant/note/raw_excerpt.
    Returns ({expense_id: new_category_name}, provider_used).
    """
    if not expenses:
        return {}, "none"

    valid_cats = {c["name"] for c in categories}
    cat_lines = "\n".join(f"- {c['name']}：{c.get('ai_hint') or ''}" for c in categories)
    mapping: dict[int, str] = {}
    provider_used = ""

    # Process in chunks of 60 records to keep token sizes snappy
    for i in range(0, len(expenses), 60):
        chunk = expenses[i : i + 60]
        records_desc = json.dumps(
            [
                {
                    "id": r["id"],
                    "amount_yuan": round(r["amount_cents"] / 100, 2),
                    "merchant": r["merchant"],
                    "note": r["note"],
                    "raw_excerpt": r["raw_excerpt"],
                    "old_category": r["category_name"],
                }
                for r in chunk
            ],
            ensure_ascii=False,
        )
        prompt = f"""请根据最新的家庭支出分类定义，对以下历史账单记录重新归类。
最新分类列表（category_name 必须严格从以下名称中选择）：
{cat_lines}

待重分类账单 JSON：
{records_desc}

严格输出 JSON 格式：{{"mappings": [{{"id": 1, "category_name": "日常吃喝"}}]}}"""

        data: dict[str, Any] | None = None
        errors: list[str] = []
        if settings.gemini_api_key:
            try:
                url = f"{settings.gemini_base_url}/v1beta/models/{settings.gemini_model}:generateContent"
                payload = {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
                }
                async with httpx.AsyncClient(timeout=settings.ai_timeout_seconds * 2) as client:
                    resp = await client.post(url, params={"key": settings.gemini_api_key}, json=payload)
                    resp.raise_for_status()
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    data = json.loads(_strip_json_fences(text))
                    provider_used = "gemini"
            except Exception as exc:
                errors.append(str(exc))

        if data is None and settings.fallback_api_key:
            try:
                data = await _call_fallback_openai(settings, prompt, [])
                provider_used = "fallback"
            except Exception as exc:
                errors.append(str(exc))

        if data is None:
            raise AIUnavailableError("；".join(errors) or "未配置可用的 AI 模型密钥")

        for item in data.get("mappings") or []:
            eid = int(item.get("id", 0))
            cname = str(item.get("category_name") or "").strip()
            if eid and cname in valid_cats:
                mapping[eid] = cname

    return mapping, provider_used
