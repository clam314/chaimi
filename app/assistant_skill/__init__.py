"""
给 AI 助理用的 Skill（SKILL.md 是通用格式，见 agentskills.io）：教它怎么记账、查账、每晚复核、代为识别截图。

说明书就是同目录下的几个 .md，改接口时一并更新；用 MCP 连的助理看不到它，规矩另写在 app/mcp.py 里，也要一起改。下载时把里面的 {{BASE_URL}} 换成这台服务器的地址。
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

NAME = "chaimi"  # 要和 SKILL.md 里的 name 一致
_HERE = Path(__file__).resolve().parent
_REFERENCE_LINK = re.compile(r"\[([^\]]+)\]\(references/[\w-]+\.md\)")


def clean_origin(raw: str) -> str:
    """只留 http(s)://主机[:端口]，不像样的返回空。这个地址会写进说明书，助理会照着去连，不能夹带别的东西。"""
    try:
        url = urlsplit(raw.strip())
        host, port = url.hostname or "", url.port
    except ValueError:
        return ""
    if url.scheme not in ("http", "https") or url.username is not None:
        return ""
    if re.fullmatch(r"[0-9a-f:.]+", host) and ":" in host:
        host = f"[{host}]"
    elif not re.fullmatch(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*", host):
        return ""
    return f"{url.scheme}://{host}" + (f":{port}" if port else "")


def _files(origin: str) -> dict[str, str]:
    """相对路径 -> 内容，SKILL.md 排第一。"""
    paths = [_HERE / "SKILL.md", *sorted((_HERE / "references").glob("*.md"))]
    return {p.relative_to(_HERE).as_posix(): p.read_text("utf-8").replace("{{BASE_URL}}", origin) for p in paths}


def as_zip(origin: str) -> bytes:
    """标准的 Skill 包：最外层是以 Skill 名字命名的文件夹。"""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, text in _files(origin).items():
            archive.writestr(f"{NAME}/{path}", text)
    return out.getvalue()


def as_markdown(origin: str) -> str:
    """合成一个文件，给不认 Skill 文件夹、只能贴一段说明的助理。"""
    main, *references = _files(origin).values()
    return "\n\n---\n\n".join([_REFERENCE_LINK.sub(r"下文「\1」", main).strip(), *(r.strip() for r in references)]) + "\n"
