"""网页边界：路径、宿主身份、流消息中转与关闭后的资源回收。"""
import asyncio
import importlib
from types import SimpleNamespace

import pytest

web = importlib.import_module("stock_robot_plugin_test.plugin.web")


@pytest.fixture
def owner(tmp_path):
    launcher = SimpleNamespace(state="ready", base_url="http://127.0.0.1:25618")
    plugin = SimpleNamespace(_launcher=launcher, config={"webui_enabled": True})
    return web.EmbeddedWeb(plugin, tmp_path)


@pytest.mark.parametrize("path", [
    "http://evil.test/api/v1/config", "//evil.test/api/v1/config",
    "/api/v1/reports/%2e%2e/download", "/api/v1/%252e%252e/config",
    "/api/v1/../config", "/api/v1/abc%5cdef", "/api/v1/config\n",
    "/other/path",
])
def test_reject_unsafe_destinations(path):
    with pytest.raises(web.WebError):
        web.EmbeddedWeb.validate(path, "GET")


def test_management_and_future_routes_need_no_plugin_snapshot():
    for path, method in (("/api/v1/config/credentials/llm", "GET"),
                         ("/api/v1/config/file", "PUT"), ("/api/v1/auth/logout", "POST"),
                         ("/api/v1/future-feature?option=yes", "PATCH")):
        web.EmbeddedWeb.validate(path, method)


@pytest.mark.asyncio
async def test_handoff_is_owned_single_use_and_has_no_concurrency_quota(owner):
    keys = [owner.prepare("alice", {"message": str(i)}) for i in range(40)]
    with pytest.raises(web.WebError):
        owner.consume("bob", keys[0])
    for i, key in enumerate(keys):
        assert owner.consume("alice", key) == {"message": str(i)}
    with pytest.raises(web.WebError):
        owner.consume("alice", keys[0])
    assert not owner.tickets and not owner.ticket_timers
    await owner.close()


@pytest.mark.asyncio
async def test_unclaimed_message_is_reclaimed_on_existing_wait_timeout(owner):
    owner.plugin.config["timeout_seconds"] = 0.01
    key = owner.prepare("alice", {"message": "not subscribed"})
    await asyncio.sleep(0.03)
    assert not owner.tickets and not owner.ticket_timers
    with pytest.raises(web.WebError):
        owner.consume("alice", key)
    await owner.close()


@pytest.mark.asyncio
async def test_forward_preserves_management_payload_and_conflict(owner):
    import json

    import httpx

    async def upstream(request):
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/api/v1/config":
            return httpx.Response(200, json={"config": {"api": {"port": 25618}}, "remote_web": False})
        return httpx.Response(409, json={"detail": "配置已变化"})

    await owner.client.aclose()
    owner.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    response = await owner.forward("/api/v1/config", "GET", None)
    assert json.loads(response.body)["payload"]["remote_web"] is False
    response = await owner.forward("/api/v1/config/file", "PUT", {"source": ""})
    assert json.loads(response.body)["status_code"] == 409
    await owner.close()


@pytest.mark.asyncio
async def test_publish_replaces_assets_without_accumulating_backups(owner, tmp_path):
    instance = tmp_path / "instance"
    static = instance / "src/src/api/static"
    (static / "js").mkdir(parents=True)
    (static / "js/api.js").write_text("StockRobotTransport", "utf-8")
    (static / "index.html").write_text('<script type="module" src="./js/api.js"></script>', "utf-8")
    (tmp_path / "plugin").mkdir()
    (tmp_path / "plugin/web_bridge.js").write_text('bridge source', "utf-8")
    async def ready(**kwargs):
        return SimpleNamespace(ok=True)
    launcher = owner.plugin._launcher
    launcher.instance, launcher.ensure_ready = instance, ready
    launcher.install_timeout, launcher.timeout = 1800, 60
    await owner.publish()
    assert owner.published
    assert (tmp_path / "pages/stock/index.html").is_file()
    first = (tmp_path / "views/stock/host.js").read_text("utf-8")
    other = web.EmbeddedWeb(owner.plugin, tmp_path)
    await other.publish()
    assert (tmp_path / "views/stock/host.js").read_text("utf-8") == first
    assert [path.name for path in (tmp_path / "views").iterdir()] == ["stock"]
    await owner.close()
    await other.close()


@pytest.mark.asyncio
async def test_existing_service_is_usable_and_close_releases_resources(owner):
    # 没有进程所有权字段的已连接服务同样可以使用。
    key = owner.prepare("alice", {"message": "hello"})
    stopped = asyncio.Event()
    async def waiting():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    task = asyncio.create_task(waiting())
    await asyncio.sleep(0)
    owner.tasks.add(task)
    await owner.close()
    assert stopped.is_set() and not owner.tickets and owner.client.is_closed
    with pytest.raises(web.WebError):
        owner.consume("alice", key)
