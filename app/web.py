"""
网页文件怎么发给浏览器。

打开网页最花时间的是一趟趟来回问服务器，不是下载。所以脚本和样式的网址里带上版本号（/s/<版本号>/app.js），
内容一变网址就变，浏览器存下来以后不用再问；脚本之间写的是 ./core.js 这样的相对地址，自然落在同一个版本里，
不会新旧混用。网页本身（/ 和 /admin）每次都要确认有没有新版，由它带出新的网址。

版本号是现算的，web/ 里的文件照常直接改，刷新就能看到。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import NotModifiedResponse, StaticFiles

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# 每次都来确认有没有新版。只写 no-cache 不够：Cloudflare 会把网页脚本的缓存时间改成自己默认的 4 小时，标了 private 它才不插手
ALWAYS_CHECK = "private, no-cache"
KEEP_FOREVER = "private, max-age=31536000, immutable"

# 网页里引用的脚本和样式。图标不带版本号：主屏幕图标和启动图由系统自己取，网址要稳定
_LINKED = re.compile(r'((?:src|href)=")/([\w.-]+\.(?:js|css))"')


class WebFiles(StaticFiles):
    """web/ 里的文件。直接按文件名来取的（没带版本号），每次都确认有没有新版，没变只回一个 304。"""

    def __init__(self, folder: Path = WEB_DIR):
        super().__init__(directory=str(folder), html=True)
        self.folder = folder
        self._seen: list[tuple[str, int, int]] = []
        self._version = ""

    def routes(self) -> list[BaseRoute]:
        return [
            Route("/", self.index, methods=["GET"]),
            *(Route(path, self.admin, methods=["GET"]) for path in ("/admin", "/admin/")),
            Route("/sw.js", self.service_worker, methods=["GET"]),
            Route("/s/{version}/{name}", self.versioned, methods=["GET"]),
            Mount("/", app=self, name="web"),
        ]

    def version(self) -> str:
        """全部网页文件的指纹，改了任何一个都会变。文件没动过就用上次算好的。"""
        files = sorted(p for p in self.folder.iterdir() if p.suffix in (".html", ".css", ".js"))
        seen = [(p.name, s.st_mtime_ns, s.st_size) for p in files for s in (p.stat(),)]
        if seen != self._seen:
            digest = hashlib.sha256(Path(__file__).read_bytes())  # 这里改了拼网页的办法，也算新版
            for p in files:
                digest.update(p.name.encode() + hashlib.sha256(p.read_bytes()).digest())
            self._seen, self._version = seen, digest.hexdigest()[:16]
        return self._version

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = ALWAYS_CHECK
        return resp

    async def index(self, request: Request) -> Response:
        return self._page(request, "index.html")

    async def admin(self, request: Request) -> Response:
        """管理后台的空壳，数据都由接口给；不是管理员的人打开了也看不到东西。"""
        return self._page(request, "admin.html")

    def _page(self, request: Request, name: str) -> Response:
        version = self.version()
        html = (self.folder / name).read_text(encoding="utf-8")
        resp = HTMLResponse(
            _LINKED.sub(rf'\1/s/{version}/\2"', html),
            headers={"Cache-Control": ALWAYS_CHECK, "ETag": f'"{version}"', "X-Web-Version": version},
        )
        return NotModifiedResponse(resp.headers) if self.is_not_modified(resp.headers, request.headers) else resp

    async def versioned(self, request: Request) -> Response:
        """
        带版本号的脚本和样式。版本号对得上才能长期留着；对不上（刚好在更新的当口打开）就给现在的，但不许留。
        X-Web-Version 写明给的是哪一版，sw.js 靠它确认存下来的是同一版。
        """
        path, version = self.folder / request.path_params["name"], self.version()
        if path.suffix not in (".js", ".css") or not path.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        resp = self.file_response(path, path.stat(), request.scope)
        if request.path_params["version"] == version:
            resp.headers["Cache-Control"] = KEEP_FOREVER
        resp.headers["X-Web-Version"] = version
        return resp

    async def service_worker(self, request: Request) -> Response:
        """sw.js 前面加上版本号和要存的文件：就是 index.html 里引用的那些，所以模块都要在那里列出来。"""
        version = self.version()
        linked = [name for _, name in _LINKED.findall((self.folder / "index.html").read_text(encoding="utf-8"))]
        files = json.dumps(["/", *(f"/s/{version}/{name}" for name in linked)])
        script = (self.folder / "sw.js").read_text(encoding="utf-8")
        return Response(
            f'const VERSION = "{version}";\nconst FILES = {files};\n{script}',
            media_type="text/javascript",
            headers={"Cache-Control": ALWAYS_CHECK},
        )
