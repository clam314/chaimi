"""
AI 接入方式的回归测试：模型可以不配、可以换任意服务商，外部助理也可以换。
运行：.venv/bin/python tests/test_ai_setup.py
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from test_business_rules import at, bill, env, run_tests

from app import ai
from app.config import AIModel, Settings, load_ai_models


def load(**variables: str) -> tuple[list[AIModel], list[str]]:
    with patch.dict(os.environ, variables, clear=True):
        return load_ai_models()


# === 配置 ===


def test_models_are_optional_and_order_is_kept():
    assert load() == ([], [])
    assert load(AI_API_KEY="", AI_MODEL=" ", GEMINI_API_KEY="", FALLBACK_BASE_URL="https://x/v1") == ([], []), "留空等于没配"
    models, problems = load(
        AI_BASE_URL="https://a.example/v1/chat/completions", AI_MODEL="m1", AI_API_KEY="k1",
        AI_FALLBACK_PROTOCOL="gemini", AI_FALLBACK_MODEL="m2", AI_FALLBACK_API_KEY="k2",
    )
    assert not problems and [(m.role, m.protocol, m.model, m.host) for m in models] == [
        ("主模型", "openai", "m1", "a.example"),
        ("备用模型", "gemini", "m2", "generativelanguage.googleapis.com"),
    ]
    assert models[0].base_url == "https://a.example/v1", "照抄完整接口地址也能用"
    assert "k1" not in repr(models[0]), "密钥不能随日志打印出来"
    only_backup, _ = load(AI_FALLBACK_BASE_URL="http://nas.local:11434/v1", AI_FALLBACK_MODEL="m")
    assert len(only_backup) == 1 and only_backup[0].api_key == "", "可以只配一个；本机模型不需要密钥"


def test_blank_lines_in_env_mean_the_defaults():
    with patch.dict(os.environ, {"HOST": "", "PORT": "", "DATA_DIR": " "}, clear=True):
        s = Settings()
    assert (s.host, s.port) == ("0.0.0.0", 8000)
    assert s.data_dir == Path("data").resolve(), "账本不能跑到 data 外面去，重建容器就没了"


def test_old_env_names_still_work():
    models, problems = load(GEMINI_API_KEY="g", GEMINI_MODEL="old-g", FALLBACK_API_KEY="f", FALLBACK_MODEL="old-f")
    assert not problems and [(m.protocol, m.model, m.api_key) for m in models] == [
        ("gemini", "old-g", "g"), ("openai", "old-f", "f"),
    ]
    new, _ = load(GEMINI_API_KEY="g", AI_BASE_URL="https://a.example/v1", AI_MODEL="m1", AI_API_KEY="k1")
    assert [m.model for m in new] == ["m1"], "填了新变量就整组按新变量"
    with patch.dict(os.environ, {"MUSE_API_TOKEN": "old-token"}, clear=True):
        assert Settings().usable_assistant_token == "old-token"
    with patch.dict(os.environ, {"ASSISTANT_API_TOKEN": "jz_muse_secret_change_me"}, clear=True):
        s = Settings()
        assert s.usable_assistant_token == "" and "示例值" in s.config_warnings()[0], "公开过的示例密钥等于没填"


def test_retired_default_backup_model_is_reported():
    """旧版 .env 没写备用模型名时用的 qwen-vl-plus 已经下线，不说出来的话，要等主模型也断了才会发现。"""
    models, problems = load(GEMINI_API_KEY="g", FALLBACK_API_KEY="f")
    assert [m.role for m in models] == ["主模型"] and len(problems) == 1 and "FALLBACK_MODEL" in problems[0]


async def test_images_are_recognized_by_content_not_by_label():
    """助理转发的截图常标成 application/octet-stream，原样交给模型会被拒收。"""
    png, answer = b"\x89PNG\r\n\x1a\n", json.dumps({"items": [bill(at(0, "10:00"), 12, "店")]}, ensure_ascii=False)
    async with fake_provider(lambda _: (200, chat_reply(answer))) as (url, seen), env() as e:
        e.cfg.ai_models = [AIModel("主模型", "openai", "m", f"{url}/v1", "k")]
        for i, name in enumerate(("a.png", "blob", "c.jpg")):
            files = [("files", (name, png + bytes([i]), "application/octet-stream"))]
            assert (await e.req("POST", "/inbox", files=files, data={"sync": "1"}))["status"] == "done"
        assert all(s["body"]["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/png;") for s in seen)
        saved = {p for p in e.cfg.uploads_dir.rglob("*") if p.is_file()}
        assert len(saved) == 3 and {p.suffix for p in saved} == {".png"}
        mixed = [("files", ("d.png", png + b"d", "image/png")), ("files", ("bill.pdf", b"%PDF-1.4", "application/pdf"))]
        assert "bill.pdf" in (await e.req("POST", "/inbox", 400, files=mixed))["error"]
        assert {p for p in e.cfg.uploads_dir.rglob("*") if p.is_file()} == saved and len(seen) == 3
    for head, kind in ((b"\xff\xd8\xff\xe0", "image/jpeg"), (b"RIFF\0\0\0\0WEBPVP8 ", "image/webp"), (b"\0\0\0\x18ftypheic", "image/heic")):
        assert ai.image_type(head, "") == kind
    assert ai.image_type(b"GIF89a", "image/gif") == "image/gif" and ai.image_type(b"hello", "text/plain") == ""


def test_wrong_config_is_reported_not_guessed():
    for variables, word in (
        ({"AI_API_KEY": "k"}, "AI_BASE_URL"),
        ({"AI_PROTOCOL": "gemini", "AI_MODEL": "m"}, "AI_API_KEY"),
        ({"AI_PROTOCOL": "claude", "AI_MODEL": "m"}, "AI_PROTOCOL"),
        ({"AI_BASE_URL": "a.example/v1", "AI_MODEL": "m"}, "http"),
    ):
        models, problems = load(**variables)
        assert not models and len(problems) == 1 and word in problems[0], problems


# === 各家接口的差异（真实 HTTP 往返） ===


@asynccontextmanager
async def fake_provider(reply: Any):
    """reply(body) 返回 (状态码, 响应 JSON)；产出 (服务地址, 收到的请求列表)。"""
    seen: list[dict[str, Any]] = []

    async def handle(request: Request) -> JSONResponse:
        body = json.loads(await request.body())
        seen.append({"path": request.url.path, "headers": dict(request.headers), "body": body})
        status, content = reply(body)
        return JSONResponse(content, status_code=status)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    app = Starlette(routes=[Route("/{p:path}", handle, methods=["POST"])])
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}", seen
    finally:
        server.should_exit = True
        await task


def chat_reply(text: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"content": text}}]}


async def test_provider_that_rejects_json_mode_still_works():
    items = json.dumps({"items": [bill(at(0, "10:00"), 12, "店")]}, ensure_ascii=False)

    def strict(body: dict[str, Any]) -> tuple[int, Any]:
        if "response_format" in body or "temperature" in body:
            return 400, {"error": "unsupported"}
        return 200, chat_reply(f"<think>想一想 {{}}</think>好的：\n```json\n{items}\n```")

    async with fake_provider(strict) as (url, seen), env() as e:
        e.cfg.ai_models = [AIModel("主模型", "openai", "strict-model", f"{url}/v1", "secret")]
        for _ in range(2):
            r = await e.req("POST", "/inbox", json={"text": "一句话", "sync": True})
            assert r["status"] == "done" and r["provider"] == "strict-model" and r["inserted_count"] == 1
        assert len(seen) == 3, "第二次不再重复试探"
        assert seen[0]["path"] == "/v1/chat/completions" and seen[0]["headers"]["authorization"] == "Bearer secret"


async def test_gemini_protocol_skips_thoughts_and_local_model_needs_no_key():
    def gemini(_body: dict[str, Any]) -> tuple[int, Any]:
        parts = [{"text": "先看图", "thought": True}, {"text": '{"items": ['}, {"text": "]}"}]
        return 200, {"candidates": [{"content": {"parts": parts}}]}

    async with fake_provider(gemini) as (url, seen):
        cfg = Settings(ai_models=[AIModel("主模型", "gemini", "g1", url, "secret")])
        rows, name = await ai._ask_models(cfg, "p", [(b"img", "image/png")], ai.EXTRACT_RESPONSE_SCHEMA, "items")
        assert rows == [] and name == "g1" and seen[0]["headers"]["x-goog-api-key"] == "secret"
        assert "secret" not in seen[0]["path"]
    async with fake_provider(lambda _b: (200, chat_reply('{"items": []}'))) as (url, seen):
        cfg = Settings(ai_models=[AIModel("主模型", "openai", "local", f"{url}/v1")])
        await ai._ask_models(cfg, "p", [], ai.EXTRACT_RESPONSE_SCHEMA, "items")
        assert "authorization" not in seen[0]["headers"]


async def test_wrong_shape_switches_to_next_model():
    good = chat_reply(json.dumps({"items": [bill(at(0, "10:00"), 8, "店")]}))
    replies = {"weak": chat_reply('{"answer": "图里有一笔 8 元"}'), "empty": chat_reply(None), "good": good}
    async with fake_provider(lambda b: (200, replies[b["model"]])) as (url, _), env() as e:
        for broken in ("weak", "empty"):
            e.cfg.ai_models = [
                AIModel("主模型", "openai", broken, f"{url}/v1"), AIModel("备用模型", "openai", "good", f"{url}/v1"),
            ]
            r = await e.req("POST", "/inbox", json={"text": "一句话", "sync": True})
            assert r["provider"] == "good" and r["inserted_count"] == 1, "答非所问不能当成“没有账单”"


# === 没有模型时 ===


async def test_without_model_assistant_recognizes_everything():
    async with env() as e:
        e.cfg.ai_models, e.cfg.assistant_name = [], "小管家"
        e.restart()
        r = await e.req("POST", "/inbox", 202, json={"text": "早餐 15"})
        assert "小管家" in r["message"]
        assert await e.processor.retry_pending_jobs_once(ignore_backoff=True) == 0
        await e.req("POST", f"/inbox/{r['job_id']}/retry", 409)
        await e.req("POST", "/categories/reclassify", 409, json={})
        meta = await e.req("GET", "/meta")
        assert meta["ai"]["recognizer"] == "assistant" and meta["counts"]["waiting_inbox_count"] == 1

        pending = await e.req("GET", "/inbox/pending", 200, headers=e.assistant)
        job = pending["pending_jobs"][0]
        assert pending["recognizer"] == "assistant" and job["retry_count"] == 0 and not job["error_msg"]
        assert "早餐 15" in job["instructions"] and "日常吃喝" in job["instructions"] and "老婆" in job["instructions"]
        done = await e.req(
            "POST", f"/inbox/{job['id']}/complete", 200, headers=e.assistant,
            json={"items": [bill(at(0, "08:00"), 15, note="早餐")]},
        )
        assert done["inserted_count"] == 1 and await e.total() == 15

        r = await e.req("POST", "/inbox", 202, json={"text": "停车 12.5"})
        in_cents = {**bill(at(0, "09:00"), 0, note="停车"), "amount_yuan": None, "amount_cents": 1250}
        await e.req("POST", f"/inbox/{r['job_id']}/complete", 200, headers=e.assistant, json={"items": [in_cents]})
        assert await e.total() == 27.5, "金额用分写的也要记上"


async def test_adding_a_model_later_picks_up_waiting_jobs():
    async with env() as e:
        models, e.cfg.ai_models = e.cfg.ai_models, []
        await e.req("POST", "/inbox", 202, json={"text": "停车 10"})
        e.cfg.ai_models = models
        with patch("app.ai._call_gemini", return_value={"items": [bill(at(0, "10:00"), 10, note="停车")]}):
            assert await e.processor.retry_pending_jobs_once() == 1
        assert await e.total() == 10


async def test_without_any_ai_manual_bookkeeping_still_works():
    async with env() as e:
        e.cfg.ai_models, e.cfg.assistant_api_token = [], ""
        e.restart()
        assert (await e.req("GET", "/meta"))["ai"]["recognizer"] == "none"
        for kw in ({"json": {"text": "早餐 15"}}, {"files": [("files", ("a.jpg", b"img", "image/jpeg"))]}):
            r = await e.req("POST", "/inbox", 409, **kw)
            assert "手动记账" in r["error"]
        assert not (await e.req("GET", "/inbox/recent"))["jobs"] and not list(e.cfg.uploads_dir.rglob("*.*"))
        await e.manual(20, at(0, "10:00"))
        assert (await e.req("GET", "/stats/monthly", 200))["total_yuan"] == 20


# === 助理可替换 ===


async def test_replacing_the_assistant_keeps_history_and_revokes_old_token():
    async with env() as e:
        ok = {"amount_yuan": 5, "category_name": "孩子", "user_name": "Alice"}
        first = await e.req("POST", "/expenses", 201, headers=e.assistant, json=ok)
        assert first["expense"]["source"] == "assistant"
        e.cfg.assistant_api_token, e.cfg.assistant_name = "another_tok", "新助理"
        e.restart()
        await e.req("GET", "/meta", 401, headers=e.assistant)
        new = {"Authorization": "Bearer another_tok"}
        assert (await e.req("GET", "/meta", 200, headers=new))["ai"]["assistant"] == {"enabled": True, "name": "新助理"}
        # 旧助理的调用代码可能还显式传 muse
        await e.req("POST", "/expenses", 201, headers=new, json={**ok, "source": "muse"})
        assert (await e.req("GET", "/expenses?source=assistant"))["active_sum_yuan"] == 10


def test_local_and_lan_models_bypass_env_proxy():
    from app.ai import _use_env_proxy

    for local in ("localhost", "127.0.0.1", "::1", "192.168.1.50", "10.0.0.8", "172.18.0.1", "host.docker.internal", "nas.local", "ollama"):
        assert not _use_env_proxy(local), local
    for public in ("generativelanguage.googleapis.com", "api.openai.com", "dashscope.aliyuncs.com"):
        assert _use_env_proxy(public), public


async def test_voice_audio_formats_and_dual_protocol_fallback():
    m4a = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00isom"
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt "
    webm = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81"
    ogg = b"OggS\x00\x02\x00\x00\x00\x00"
    mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00"
    for head, expected in ((m4a, "audio/mp4"), (wav, "audio/wav"), (webm, "audio/webm"), (ogg, "audio/ogg"), (mp3, "audio/mpeg")):
        assert ai.audio_type(head, "application/octet-stream") == expected
    assert ai.audio_type(b"\0\0\0\x18ftypheic", "application/octet-stream") == "", "HEIC 图片不能当成音频"
    assert ai.audio_type(b"\xff\xfe<\x00?\x00x\x00", "application/octet-stream") == "", "UTF-16 文本 BOM 不能误判成 MP3"
    assert ai.audio_type(b"\x89PNG\r\n\x1a\n", "audio/mp4") == "" and ai.audio_type(b"%PDF-1.4", "audio/wav") == ""

    reply_json = json.dumps(
        {
            "transcript": "今天买菜38.5，充电46",
            "items": [
                bill(at(0, "10:00"), 38.5, note="买菜"),
                bill(at(0, "10:00"), 46, "特来电", note="汽车充电", category_name="车与交通"),
            ],
        },
        ensure_ascii=False,
    )

    # 1) Gemini 原生协议：inline_data 携带 audio/mp4
    def gemini_handler(body: dict[str, Any]) -> tuple[int, Any]:
        part = body["contents"][0]["parts"][0]["inline_data"]
        assert part["mime_type"] == "audio/mp4"
        return 200, {"candidates": [{"content": {"parts": [{"text": reply_json}]}}]}

    async with fake_provider(gemini_handler) as (url, seen), env() as e:
        e.cfg.ai_models = [AIModel("主模型", "gemini", "gemini-4-hydrogen", url, "gkey")]
        res = await e.req(
            "POST", "/inbox", files=[("audio", ("voice.m4a", m4a, "application/octet-stream"))], data={"sync": "1"}
        )
        assert res["status"] == "done" and res["inserted_count"] == 2 and await e.total() == 84.5
        job = (await e.req("GET", f"/inbox/{res['job_id']}"))["job"]
        assert job["input_type"] == "voice" and job["raw_text_input"] == "今天买菜38.5，充电46"
        exps = (await e.req("GET", "/expenses?source=ai_voice"))["expenses"]
        assert len(exps) == 2 and all(x["audio_url"].endswith(".m4a") and x["image_url"] == "" for x in exps)
        audio_resp = await e.client.get(exps[0]["audio_url"], headers=e.hdr)
        assert audio_resp.status_code == 200 and audio_resp.content == m4a

    # 2) OpenAI 兼容网关：不认 input_audio 时自动降级试 data:audio/... Data URI
    def proxy_that_wants_data_uri(body: dict[str, Any]) -> tuple[int, Any]:
        part = body["messages"][0]["content"][0]
        if part["type"] == "input_audio":
            return 400, {"error": {"message": "input_audio unsupported"}}
        assert part["image_url"]["url"].startswith("data:audio/webm;base64,")
        return 200, chat_reply(reply_json)

    async with fake_provider(proxy_that_wants_data_uri) as (url, _), env() as e:
        e.cfg.ai_models = [AIModel("主模型", "openai", "gemini-4-neon", f"{url}/v1", "okey")]
        res = await e.req("POST", "/inbox", files=[("audio", ("v.webm", webm, "audio/webm"))], data={"sync": "1"})
        assert res["status"] == "done" and res["inserted_count"] == 2

    # 3) 服务端未配模型时，外部助理可拉取语音任务并回填 transcript + items
    async with env() as e:
        e.cfg.ai_models = []
        queued = await e.req("POST", "/inbox", 202, files=[("audio", ("v.ogg", ogg, "audio/ogg"))])
        pending = (await e.req("GET", "/inbox/pending", 200, headers=e.assistant))["pending_jobs"]
        assert len(pending) == 1 and pending[0]["input_type"] == "voice" and "transcript" in pending[0]["instructions"]
        await e.req(
            "POST",
            f"/inbox/{queued['job_id']}/complete",
            200,
            headers=e.assistant,
            json={"transcript": "买水果25", "items": [bill(at(0, "11:00"), 25, note="水果")]},
        )
        detail = (await e.req("GET", f"/inbox/{queued['job_id']}"))["job"]
        assert detail["raw_text_input"] == "买水果25" and await e.total() == 25


if __name__ == "__main__":
    run_tests(dict(globals()))
