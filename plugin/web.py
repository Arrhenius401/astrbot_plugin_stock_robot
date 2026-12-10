"""通过 AstrBot 已登录的后台访问自建服务，不开放额外监听端口。"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import time
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from .runtime.bootstrap import runtime_path


class WebError(ValueError):
    """可向管理用户展示的接入错误。"""


# 固定接口快照，不能按客户端提供的 URL 任意转发。
ROUTES: tuple[tuple[str, str], ...] = (
    ('DELETE', '/api/v1/sessions/[^/]+'),
    ('DELETE', '/api/v1/subscriptions/[^/]+'),
    ('GET', '/api/v1/config'),
    ('GET', '/api/v1/indices'),
    ('GET', '/api/v1/indices/resolve'),
    ('GET', '/api/v1/industry\\-mapping/[^/]+'),
    ('GET', '/api/v1/logs'),
    ('GET', '/api/v1/maintenance/status'),
    ('GET', '/api/v1/push/status'),
    ('GET', '/api/v1/push/symbols'),
    ('GET', '/api/v1/radar/backtests'),
    ('GET', '/api/v1/radar/backtests/latest'),
    ('GET', '/api/v1/radar/backtests/tasks/[^/]+'),
    ('GET', '/api/v1/radar/collector/autostart'),
    ('GET', '/api/v1/radar/collector/config'),
    ('GET', '/api/v1/radar/collector/runs'),
    ('GET', '/api/v1/radar/collector/runs/[^/]+'),
    ('GET', '/api/v1/radar/collector/startup'),
    ('GET', '/api/v1/radar/collector/status'),
    ('GET', '/api/v1/radar/overseas'),
    ('GET', '/api/v1/radar/performance'),
    ('GET', '/api/v1/radar/pools'),
    ('GET', '/api/v1/radar/refresh/[^/]+'),
    ('GET', '/api/v1/radar/score\\-profiles/[^/]+'),
    ('GET', '/api/v1/radar/snapshots/[^/]+'),
    ('GET', '/api/v1/radar/snapshots/latest'),
    ('GET', '/api/v1/radar/stocks/[^/]+'),
    ('GET', '/api/v1/radar/stocks/[^/]+/completion/plan'),
    ('GET', '/api/v1/radar/stocks/[^/]+/financial\\-review/scope'),
    ('GET', '/api/v1/radar/stocks/[^/]+/members'),
    ('GET', '/api/v1/radar/stocks/[^/]+/screening'),
    ('GET', '/api/v1/radar/stocks/[^/]+/screening/companies/[^/]+'),
    ('GET', '/api/v1/radar/stocks/[^/]+/screening/preview'),
    ('GET', '/api/v1/radar/stocks/[^/]+/screening/rules'),
    ('GET', '/api/v1/radar/stocks/[^/]+/screening/tasks/latest'),
    ('GET', '/api/v1/radar/stocks/candidates'),
    ('GET', '/api/v1/radar/stocks/companies/[^/]+'),
    ('GET', '/api/v1/radar/stocks/companies/[^/]+/manual\\-review\\-packet'),
    ('GET', '/api/v1/radar/stocks/companies/[^/]+/research\\-summary'),
    ('GET', '/api/v1/radar/stocks/drafts'),
    ('GET', '/api/v1/radar/stocks/memberships/events'),
    ('GET', '/api/v1/radar/stocks/screening/tasks/[^/]+'),
    ('GET', '/api/v1/radar/stocks/updates'),
    ('GET', '/api/v1/radar/stocks/updates/[^/]+'),
    ('GET', '/api/v1/radar/stocks/updates/[^/]+/financial\\-results'),
    ('GET', '/api/v1/radar/stocks/updates/latest'),
    ('GET', '/api/v1/radar/universes'),
    ('GET', '/api/v1/radar/updates/latest'),
    ('GET', '/api/v1/reports'),
    ('GET', '/api/v1/reports/[^/]+'),
    ('GET', '/api/v1/reports/[^/]+/download'),
    ('GET', '/api/v1/sessions'),
    ('GET', '/api/v1/sessions/[^/]+/artifacts/[^/]+'),
    ('GET', '/api/v1/sessions/[^/]+/messages'),
    ('GET', '/api/v1/subscriptions'),
    ('GET', '/api/v1/subscriptions/[^/]+'),
    ('GET', '/api/v1/subscriptions/[^/]+/runs'),
    ('GET', '/api/v1/subscriptions/[^/]+/runs/[^/]+'),
    ('GET', '/api/v1/tools'),
    ('PATCH', '/api/v1/sessions/[^/]+'),
    ('POST', '/api/v1/analyze'),
    ('POST', '/api/v1/chat'),
    ('POST', '/api/v1/commentary/retry'),
    ('POST', '/api/v1/gold'),
    ('POST', '/api/v1/index'),
    ('POST', '/api/v1/index/commentary/retry'),
    ('POST', '/api/v1/indices/refresh'),
    ('POST', '/api/v1/industry\\-mapping/update'),
    ('POST', '/api/v1/maintenance/sweep'),
    ('POST', '/api/v1/push/email/test'),
    ('POST', '/api/v1/radar/backtests'),
    ('POST', '/api/v1/radar/collector/runs'),
    ('POST', '/api/v1/radar/collector/runs/[^/]+/retry'),
    ('POST', '/api/v1/radar/refresh'),
    ('POST', '/api/v1/radar/stocks/[^/]+/completion/apply'),
    ('POST', '/api/v1/radar/stocks/[^/]+/dividend\\-review'),
    ('POST', '/api/v1/radar/stocks/[^/]+/financial\\-review'),
    ('POST', '/api/v1/radar/stocks/[^/]+/screening/update'),
    ('POST', '/api/v1/radar/stocks/[^/]+/turnover\\-review'),
    ('POST', '/api/v1/radar/stocks/[^/]+/update'),
    ('POST', '/api/v1/radar/stocks/companies/[^/]+/draft'),
    ('POST', '/api/v1/radar/stocks/companies/[^/]+/research\\-explanation'),
    ('POST', '/api/v1/radar/stocks/companies/[^/]+/reviews'),
    ('POST', '/api/v1/radar/stocks/discover'),
    ('POST', '/api/v1/radar/stocks/membership\\-changes'),
    ('POST', '/api/v1/radar/stocks/reference\\-review'),
    ('POST', '/api/v1/subscriptions'),
    ('POST', '/api/v1/subscriptions/[^/]+/run'),
    ('PUT', '/api/v1/config'),
    ('PUT', '/api/v1/radar/collector/autostart'),
    ('PUT', '/api/v1/radar/collector/config'),
    ('PUT', '/api/v1/radar/collector/startup'),
    ('PUT', '/api/v1/subscriptions/[^/]+'),
)


class EmbeddedWeb:
    def __init__(self, plugin, root: Path):
        self.plugin = plugin
        self.root = root
        self.closed = False
        self.published = False
        self.generation = secrets.token_urlsafe(24)
        self.reservations: dict[str, str] = {}
        self.reservation_timers: dict[str, asyncio.TimerHandle] = {}
        self.tickets: dict[str, tuple[str, float, dict]] = {}
        self.tasks: dict[asyncio.Task, str] = {}
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(180, read=600), follow_redirects=False, trust_env=False)

    def check(self):
        launcher = self.plugin._launcher
        if self.closed or self.plugin.config.get("webui_enabled") is not True:
            raise WebError("股票助手网页入口未启用")
        if launcher is None or launcher.state != "ready" or not launcher.owns_process:
            raise WebError("本插件的分析服务尚未就绪，请查看插件日志并稍后重试")
        return launcher

    @staticmethod
    def validate(path: str, method: str) -> None:
        parsed = urlsplit(path)
        if (parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path
                or any(part in {".", ".."} for part in unquote(parsed.path).split("/"))
                or not any(method == verb and re.fullmatch(pattern, parsed.path) for verb, pattern in ROUTES)):
            raise WebError("此接口不允许通过插件页面访问")

    def prepare(self, username: str, body: dict) -> str:
        self.check()
        now = time.monotonic()
        self.tickets = {key: value for key, value in self.tickets.items() if value[1] > now}
        if len(self.tickets) >= 32 or sum(item[0] == username for item in self.tickets.values()) >= 8:
            raise WebError("待处理请求过多，请稍后重试")
        if not isinstance(body.get("message"), str) or not body["message"].strip():
            raise WebError("message 不能为空")
        key = secrets.token_urlsafe(32)
        self.tickets[key] = (username, now + 60, body)
        return key

    def consume(self, username: str, key: str) -> dict:
        self.check()
        record = self.tickets.get(key)
        if record is None or record[0] != username or record[1] < time.monotonic():
            raise WebError("流凭据无效或已过期，请重新发送消息")
        counts = Counter(self.reservations.values())
        if len(self.reservations) >= 4 or counts[username] >= 2:
            raise WebError("当前网页分析较多，请稍后重试")
        del self.tickets[key]
        self.reservations[key] = username
        self.reservation_timers[key] = asyncio.get_running_loop().call_later(60, self.release, key)
        return record[2]

    def release(self, key):
        self.reservations.pop(key, None)
        timer = self.reservation_timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    async def identity(self, raw):
        # 清除请求级鉴权缓存，每次重新检查 JWT 有效期，拒绝 API key 与资源 token。
        from astrbot.dashboard.api.auth import require_dashboard_user
        from starlette.requests import Request
        scope = dict(raw.scope, state={})
        return await require_dashboard_user(Request(scope))

    async def guarded(self, action, **kwargs):
        from astrbot.api.web import request
        from starlette.responses import JSONResponse
        raw = request._request
        username = await self.identity(raw)
        try:
            self.check()
            if not self.published:
                raise WebError("绑定版本的网页资源尚未就绪，请稍后重载页面")
            body = await request.json() if raw.method == "POST" else None
            if action in {"request", "prepare"} and (not isinstance(body, dict) or body.get("generation") != self.generation):
                raise WebError("网页版本已变化，请重新打开插件页面")
            if action == "download" and request.query.get("generation") != self.generation:
                raise WebError("网页版本已变化，请重新打开插件页面")
            if action == "prepare":
                if not isinstance(body, dict):
                    raise WebError("请求必须是 JSON 对象")
                return JSONResponse({"ticket": self.prepare(username, body)})
            if action == "stream":
                payload = self.consume(username, kwargs["key"])
                return self.stream(raw, username, payload, kwargs["key"])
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
            if urlsplit(path).path == "/api/v1/config" and method == "PUT":
                data = body.get("body")
                if not isinstance(data, dict) or not isinstance(data.get("config"), dict) or "api" in data["config"]:
                    raise WebError("插件页面不能修改服务监听设置")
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
        if urlsplit(path).path == "/api/v1/config" and response.status_code == 200:
            payload = response.json()
            # 复用主仓远程配置展示限制，不开放文件编辑与明文凭据。
            payload["remote_web"] = True
            content = json.dumps(payload).encode()
        headers = {"Cache-Control": "no-store"}
        if download:
            headers["Content-Disposition"] = response.headers.get("content-disposition", "attachment; filename=report.md")
        if not download:
            from starlette.responses import JSONResponse
            return JSONResponse({"status_code": response.status_code, "payload": json.loads(content)})
        return Response(content, status_code=response.status_code,
                        media_type=response.headers.get("content-type", "application/json"), headers=headers)

    def stream(self, raw, username, body, key):
        from starlette.responses import StreamingResponse
        async def relay():
            if key not in self.reservations:
                raise WebError("流请求预留已失效，请重新发送消息")
            task = asyncio.current_task()
            timer = self.reservation_timers.pop(key, None)
            if timer is not None:
                timer.cancel()
            self.tasks[task] = username
            pending = None
            try:
                launcher = self.check()
                async with self.client.stream("POST", launcher.base_url + "/api/v1/chat/stream", json=body) as response:
                    response.raise_for_status()
                    try:
                        iterator = response.aiter_bytes().__aiter__()
                        while True:
                            self.check()
                            await self.identity(raw)
                            if pending is None:
                                pending = asyncio.create_task(anext(iterator))
                            done, _ = await asyncio.wait({pending}, timeout=5)
                            if not done:
                                continue
                            try:
                                chunk = pending.result()
                            except StopAsyncIteration:
                                break
                            pending = None
                            yield chunk
                    finally:
                        if pending is not None:
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                            pending = None
            finally:
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                self.tasks.pop(task, None)
                self.release(key)
        return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    async def close(self):
        self.closed = True
        self.tickets.clear()
        for key in list(self.reservations):
            self.release(key)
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
        views = self.root / "views"
        views.mkdir(exist_ok=True)
        target = views / (".stock-" + self.generation)
        target.mkdir()
        active = views / "stock"
        previous = views / (".previous-" + self.generation)
        try:
            # 静态文件约 1 MB，同步复制避免取消后线程仍向已清理目录写入。
            shutil.copytree(source, target, dirs_exist_ok=True)
            adapter = (self.root / "plugin/web_bridge.js").read_text("utf-8")
            (target / "host.js").write_text(adapter.replace("@generation@", self.generation), "utf-8")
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
            self.published = True
        finally:
            for artifact in (target, previous if self.published else target):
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
