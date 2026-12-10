"""网页边界：路径、身份绑定凭据、配额与关闭后的资源回收。"""
import asyncio
import importlib
from types import SimpleNamespace

import pytest

web = importlib.import_module("stock_robot_plugin_test.plugin.web")


@pytest.fixture
def owner(tmp_path):
    launcher = SimpleNamespace(state="ready", owns_process=True)
    plugin = SimpleNamespace(_launcher=launcher, config={"webui_enabled": True})
    return web.EmbeddedWeb(plugin, tmp_path)


@pytest.mark.parametrize("path,method", [
    ("http://evil.test/api/v1/config", "GET"),
    ("/api/v1/config/credentials/llm", "GET"),
    ("/api/v1/config/file", "PUT"),
    ("/api/v1/auth/logout", "POST"),
    ("/api/v1/reports/%2e%2e/download", "GET"),
    ("/api/v1/sessions", "PUT"),
])
def test_reject_unsafe_destinations(path, method):
    with pytest.raises(web.WebError):
        web.EmbeddedWeb.validate(path, method)


def test_existing_function_routes_are_allowed():
    for path, method in (("/api/v1/config", "GET"), ("/api/v1/sessions/abc", "DELETE"),
                         ("/api/v1/radar/stocks/pools", "GET"), ("/api/v1/logs?level=ERROR", "GET")):
        web.EmbeddedWeb.validate(path, method)


@pytest.mark.asyncio
async def test_ticket_owner_expiry_and_single_consumption(owner, monkeypatch):
    key = owner.prepare("alice", {"message": "hello"})
    with pytest.raises(web.WebError):
        owner.consume("bob", key)
    assert owner.consume("alice", key) == {"message": "hello"}
    with pytest.raises(web.WebError):
        owner.consume("alice", key)
    expired = owner.prepare("alice", {"message": "expired"})
    monkeypatch.setattr(web.time, "monotonic", lambda: float("inf"))
    with pytest.raises(web.WebError):
        owner.consume("alice", expired)
    await owner.close()


@pytest.mark.asyncio
async def test_caps_apply_before_stream_task_starts(owner):
    for _ in range(8):
        owner.prepare("alice", {"message": "hello"})
    with pytest.raises(web.WebError):
        owner.prepare("alice", {"message": "overflow"})
    keys = list(owner.tickets)
    owner.consume("alice", keys[0])
    owner.consume("alice", keys[1])
    with pytest.raises(web.WebError):
        owner.consume("alice", keys[2])
    owner.release(keys[0])
    assert keys[0] not in owner.reservations and keys[0] not in owner.reservation_timers
    owner.consume("alice", keys[2])
    await owner.close()


@pytest.mark.asyncio
async def test_publish_replaces_assets_without_accumulating_backups(owner, tmp_path):
    instance = tmp_path / "instance"
    static = instance / "src/src/api/static"
    (static / "js").mkdir(parents=True)
    (static / "js/api.js").write_text("StockRobotTransport", "utf-8")
    (static / "index.html").write_text('<script type="module" src="./js/api.js"></script>', "utf-8")
    (tmp_path / "plugin").mkdir()
    (tmp_path / "plugin/web_bridge.js").write_text('@generation@', "utf-8")
    async def ready(**kwargs):
        return SimpleNamespace(ok=True)
    launcher = owner.plugin._launcher
    launcher.instance, launcher.ensure_ready = instance, ready
    launcher.install_timeout, launcher.timeout = 1800, 60
    await owner.publish()
    assert owner.published
    first = (tmp_path / "views/stock/host.js").read_text("utf-8")
    other = web.EmbeddedWeb(owner.plugin, tmp_path)
    await other.publish()
    assert (tmp_path / "views/stock/host.js").read_text("utf-8") != first
    assert [path.name for path in (tmp_path / "views").iterdir()] == ["stock"]
    await owner.close()
    await other.close()


@pytest.mark.asyncio
async def test_close_and_foreign_service_fail_closed(owner):
    owner.plugin._launcher.owns_process = False
    with pytest.raises(web.WebError):
        owner.prepare("alice", {"message": "hello"})
    owner.plugin._launcher.owns_process = True
    key = owner.prepare("alice", {"message": "hello"})
    stopped = asyncio.Event()
    async def waiting():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    task = asyncio.create_task(waiting())
    await asyncio.sleep(0)
    owner.tasks[task] = "alice"
    await owner.close()
    assert stopped.is_set() and not owner.tickets and owner.client.is_closed
    with pytest.raises(web.WebError):
        owner.consume("alice", key)
