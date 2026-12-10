"""通过 AstrBot 已登录的后台访问分析服务，不开放额外监听端口。"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from .client import DEFAULT_TIMEOUT_SECONDS
from .runtime.bootstrap import runtime_path


class WebError(ValueError):
    """可向管理用户展示的接入错误。"""


class EmbeddedWeb:
    def __init__(self, plugin, root: Path):
        self.plugin = plugin
        self.root = root
        self.closed = False
        self.published = False
        self.tickets: dict[str, tuple[str | None, dict]] = {}
        self.ticket_timers: dict[str, asyncio.TimerHandle] = {}
        self.tasks: set[asyncio.Task] = set()
        # 上游任务自行控制执行期限，网页代理不再附加整请求或读流期限。
        self.client = httpx.AsyncClient(timeout=None, follow_redirects=False, trust_env=False)

    def check(self):
        launcher = self.plugin._launcher
        if self.closed or self.plugin.config.get("webui_enabled") is not True:
            raise WebError("股票助手网页入口未启用")
        if launcher is None or launcher.state != "ready":
            raise WebError("本插件的分析服务尚未就绪，请查看插件日志并稍后重试")
        return launcher

    @staticmethod
    def validate(path: str, method: str) -> None:
        parsed = urlsplit(path)
        decoded = unquote(parsed.path)
        while unquote(decoded) != decoded:
            decoded = unquote(decoded)
        if (parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path
                or any(ord(char) < 32 for char in path)
                or not decoded.startswith("/api/v1/")
                or any(part in {".", ".."} for part in decoded.split("/"))
                or "\\" in decoded):
            raise WebError("请求必须指向已连接分析服务的 API")

    def prepare(self, username: str | None, body: dict) -> str:
        self.check()
        key = secrets.token_urlsafe(32)
        self.tickets[key] = (username, body)
        # 仅回收无人领取的中转消息；已订阅的分析没有这项期限。
        wait = self.plugin.config.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS
        self.ticket_timers[key] = asyncio.get_running_loop().call_later(float(wait), self.discard, key)
        return key

    def discard(self, key: str) -> None:
        self.tickets.pop(key, None)
        timer = self.ticket_timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def consume(self, username: str | None, key: str) -> dict:
        self.check()
        record = self.tickets.get(key)
        if record is None or record[0] != username:
            raise WebError("消息中转编号无效或已回收，请重新发送消息")
        self.discard(key)
        return record[1]

    async def guarded(self, action, **kwargs):
        from astrbot.api.web import request
        from starlette.responses import JSONResponse
        # 身份与访问权限由 AstrBot 注册路由时校验，不另行检查 JWT。
        username = request.username
        try:
            self.check()
            if not self.published:
                raise WebError("绑定版本的网页资源尚未就绪，请稍后重载页面")
            body = await request.json() if request.method == "POST" else None
            if action == "prepare":
                if not isinstance(body, dict):
                    raise WebError("请求必须是 JSON 对象")
                return JSONResponse({"ticket": self.prepare(username, body)})
            if action == "stream":
                payload = self.consume(username, kwargs["key"])
                return self.stream(payload)
            if action == "download":
                path = request.query.get("path", "")
                self.validate(path, "GET")
                if not re.fullmatch(r"/api/v1/reports/[^/?]+/download", path):
                    raise WebError("下载路径无效")
                return await self.forward(path, "GET", None, download=True)
            if not isinstance(body, dict):
                raise WebError("请求必须是 JSON 对象")
            path, method = body.get("path"), body.get("method", "GET")
            if not isinstance(path, str) or not isinstance(method, str):
                raise WebError("请求路径或方法无效")
            self.validate(path, method)
            return await self.forward(path, method, body.get("body"))
        except WebError as error:
            return JSONResponse({"detail": str(error)}, status_code=403)
        except (httpx.HTTPError, json.JSONDecodeError):
            return JSONResponse({"detail": "分析服务请求失败，请查看服务日志"}, status_code=502)

    async def forward(self, path, method, body, *, download=False):
        from starlette.responses import Response
        launcher = self.check()
        response = await self.client.request(method, launcher.base_url + path, json=body)
        content = response.content
        headers = {"Cache-Control": "no-store"}
        if download:
            headers["Content-Disposition"] = response.headers.get("content-disposition", "attachment; filename=report.md")
        if not download:
            from starlette.responses import JSONResponse
            return JSONResponse({"status_code": response.status_code, "payload": json.loads(content)})
        return Response(content, status_code=response.status_code,
                        media_type=response.headers.get("content-type", "application/json"), headers=headers)

    def stream(self, body):
        from starlette.responses import StreamingResponse

        async def relay():
            task = asyncio.current_task()
            self.tasks.add(task)
            try:
                launcher = self.check()
                async with self.client.stream("POST", launcher.base_url + "/api/v1/chat/stream", json=body) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes():
                        self.check()
                        yield chunk
            except httpx.HTTPError:
                error = {"type": "error", "message": "分析服务连接中断，请查看历史记录或重试"}
                yield ("data: " + json.dumps(error, ensure_ascii=False) + "\n\n").encode()
            finally:
                self.tasks.discard(task)

        return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    async def close(self):
        self.closed = True
        for key in list(self.tickets):
            self.discard(key)
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.aclose()

    async def publish(self):
        launcher = self.plugin._launcher
        outcome = await launcher.ensure_ready(wait_timeout=launcher.install_timeout + launcher.timeout + 30)
        if not outcome.ok:
            raise WebError("服务准备失败，网页资源未启用")
        self.check()
        source = runtime_path(launcher.instance) / "src/src/api/static"
        if "StockRobotTransport" not in (source / "js/api.js").read_text("utf-8"):
            raise WebError("绑定版本尚不支持网页嵌入，需要发布并绑定支持嵌入的主仓版本")
        for directory in ("pages", "views"):
            self._publish_assets(source, self.root / directory)
        self.published = True

    def _publish_assets(self, source: Path, views: Path):
        replaced = False
        views.mkdir(exist_ok=True)
        staging_id = secrets.token_urlsafe(24)
        target = views / (".stock-" + staging_id)
        target.mkdir()
        active = views / "stock"
        previous = views / (".previous-" + staging_id)
        try:
            # 静态文件约 1 MB，同步复制避免取消后线程仍向已清理目录写入。
            shutil.copytree(source, target, dirs_exist_ok=True)
            adapter = (self.root / "plugin/web_bridge.js").read_text("utf-8")
            (target / "host.js").write_text(adapter, "utf-8")
            html = (target / "index.html").read_text("utf-8")
            html = html.replace('<script type="module"', '<script type="module" src="./host.js"></script>\n<script type="module"', 1)
            (target / "index.html").write_text(html, "utf-8")
            if active.exists():
                active.rename(previous)
            try:
                target.rename(active)
            except OSError:
                if previous.exists():
                    previous.rename(active)
                raise
            replaced = True
        finally:
            for artifact in (target, previous if replaced else target):
                if artifact.exists():
                    resolved = artifact.resolve()
                    if resolved.parent != views.resolve() or artifact.is_symlink():
                        raise WebError("网页暂存目录不安全，拒绝清理")
                    shutil.rmtree(resolved)

    def register(self, context):
        from functools import partial
        for route, action, methods in (
            ("request", "request", ["POST"]), ("prepare", "prepare", ["POST"]),
            ("stream/<key>", "stream", ["GET"]), ("download", "download", ["GET"]),
        ):
            context.register_web_api(f"/astrbot_plugin_stock_robot/web/{route}", partial(self.guarded, action), methods, "股票助手网页接口")
