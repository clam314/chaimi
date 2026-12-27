"""
给助理用的 Skill：格式符合通用规范，下载下来地址是对的，里面写的接口、字段和分类都真的存在。
运行：.venv/bin/python tests/test_skill.py
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any

from starlette.routing import Match
from test_accounts import env
from test_business_rules import run_tests

from app import assistant_skill
from app.assistant_skill import clean_origin
from app.db import DEFAULT_CATEGORIES

SITE = "https://jz.example.com"
FOLDER = Path(assistant_skill.__file__).parent


def test_follows_the_agent_skills_format():
    text = (FOLDER / "SKILL.md").read_text("utf-8")
    front = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text)
    assert front, "开头要有 name 和 description，各占一行"
    name, description = front.groups()
    assert name == assistant_skill.NAME and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) and len(name) <= 64
    assert 0 < len(description) <= 1024 and not re.search(r": |[<>]", description), "YAML 里不加引号就不能有“: ”"
    linked = set(re.findall(r"\]\((references/[\w-]+\.md)\)", text))
    assert linked == {p.relative_to(FOLDER).as_posix() for p in (FOLDER / "references").glob("*.md")}
    assert len(text.splitlines()) < 500


def test_address_is_reduced_to_a_plain_origin():
    good = {
        "https://jz.example.com/": SITE,
        " HTTPS://JZ.example.com/admin#ai ": SITE,
        "http://192.168.1.10:8000/api/v1": "http://192.168.1.10:8000",
        "http://nas_1.local:8000": "http://nas_1.local:8000",
        "http://[::1]:8000": "http://[::1]:8000",
    }
    assert {raw: clean_origin(raw) for raw in good} == good
    for bad in (
        "", "jz.example.com", "ftp://a.com", "javascript:alert(1)", "https://", "https://me:pw@a.com", "https://a.com:port",
        "https://a b.com", "https://a.com`id`", "https://a\"b.com", "https://例子.com", "https://a..com", "http://[::1", "https://$(id)",
    ):
        assert clean_origin(bad) == "", bad


async def test_download_both_formats():
    async with env() as e:
        async def get(headers: Any = None, **params: str) -> Any:
            return await e.client.get("/api/v1/assistant-skill", params=params, headers=headers or e.assistant)

        resp = await get(base=f"{SITE}/admin")
        assert resp.status_code == 200 and 'filename="chaimi-skill.zip"' in resp.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
            assert archive.testzip() is None
            files = {n: archive.read(n).decode() for n in archive.namelist()}
        assert set(files) == {"chaimi/SKILL.md", "chaimi/references/nightly-review.md", "chaimi/references/recognize-images.md"}
        assert f"{SITE}/api/v1" in files["chaimi/SKILL.md"] and not any("{{" in text for text in files.values())

        resp = await get(base=SITE, format="md")
        assert resp.headers["content-type"].startswith("text/markdown")
        one = resp.text
        assert one.startswith("---\nname: chaimi\n") and "references/" not in one and "{{" not in one
        for title in re.findall(r"下文「(.+?)」", one):
            assert re.search(rf"^#+ {re.escape(title)}$", one, re.M), f"合成一个文件后找不到「{title}」"

        # 助理自己来取的，就用它连过来的地址；反向代理后面是 https
        proxied = {**e.assistant, "Host": "jz.example.com", "X-Forwarded-Proto": "https"}
        assert f"{SITE}/api/v1" in (await get(proxied, format="md")).text
        assert (await get(base="https://a.com`id`")).status_code == 400
        assert (await get({**e.assistant, "Host": "a b"})).status_code == 400


async def test_everything_it_mentions_exists():
    """说明书和接口对得上：提到的每个接口都有，助理的密钥也都进得去；举例用的分类是默认就有的。"""
    text = assistant_skill.as_markdown(SITE)
    calls = set(re.findall(r"\b(GET|POST|PATCH|PUT|DELETE) `?(/[\w/{}-]+)", text))
    calls |= {(m, p) for m, p in re.findall(rf'curl -X (\w+) "{SITE}/api/v1(/[\w/{{}}-]+)', text.replace("$JOB_ID", "{id}"))}
    assert len(calls) > 12
    async with env() as e:
        for method, path in sorted(calls):
            real = "/api/v1" + re.sub(r"\{[^}]*\}", "1", path)
            scope = {"type": "http", "method": method, "path": real}
            assert any(r.matches(scope)[0] == Match.FULL for r in e.app.routes if getattr(r, "path", "").startswith("/api/")), (method, path)
            status = (await e.client.request(method, real, headers=e.assistant, json={})).status_code
            assert status not in (401, 403, 405), (method, path, status)
    names = {c["name"] for c in DEFAULT_CATEGORIES}
    assert set(re.findall(r'"category_name": "([^"]+)"', text)) <= names


if __name__ == "__main__":
    run_tests(dict(globals()))
