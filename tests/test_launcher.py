"""共享准备任务与自有进程生命周期回归。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import socket
import sys
import types
from pathlib import Path

import pytest
import respx
from httpx import Response

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = types.ModuleType("launcher_test_plugin")
PACKAGE.__path__ = [str(ROOT)]
sys.modules.setdefault(PACKAGE.__name__, PACKAGE)
launcher = importlib.import_module(f"{PACKAGE.__name__}.plugin.runtime.launcher")


def make_launcher(tmp_path, **overrides):
    async def runner(*_):
        return 0, ""

    options = {
        "base_url": "http://127.0.0.1:25618",
        "archive_url": None,
        "extras": "",
        "auto_install": True,
        "timeout": 0.05,
        "data_dir": tmp_path,
        "runner": runner,
    }
    options.update(overrides)
    return launcher.ServiceLauncher(**options)


@pytest.mark.asyncio
async def test_cancelling_unowned_probe_never_rolls_back_another_instance(tmp_path, monkeypatch):
    instance = tmp_path / "instance"
    candidate = instance / ".releases/release-other"
    candidate.mkdir(parents=True)
    pointer = instance / "active-runtime.json"
    body = json.dumps({"active": ".releases/release-other", "previous": ".", "pending_health": True})
    pointer.write_text(body)
    probing = asyncio.Event()

    async def health(*args):
        probing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(launcher, "probe_health", health)
    service = make_launcher(tmp_path)
    task = asyncio.create_task(service._prepare(True))
    await probing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pointer.read_text() == body


@pytest.mark.asyncio
@pytest.mark.parametrize("already_pending", [False, True])
async def test_failed_candidate_start_rolls_back_and_starts_previous(tmp_path, monkeypatch, already_pending):
    instance = tmp_path / "instance"
    instance.mkdir()
    candidate = instance / ".releases/release-candidate"
    candidate.mkdir(parents=True)
    if already_pending:
        (instance / "active-runtime.json").write_text(json.dumps({
            "active": ".releases/release-candidate", "previous": ".", "pending_health": True,
        }))
    service = make_launcher(tmp_path, managed_release_tag="v0.2.0")
    started = []

    async def unhealthy(*args):
        return False

    async def install(*args, **kwargs):
        assert not already_pending
        (instance / "active-runtime.json").write_text(json.dumps({
            "active": ".releases/release-candidate", "previous": ".", "pending_health": True,
        }))
        return launcher.StepResult(True)

    async def configured(*args):
        return launcher.StepResult(True)

    async def start():
        current = launcher.runtime_path(instance)
        started.append(current)
        return launcher.ReadyOutcome(current == instance, "bad candidate" if current != instance else "")

    monkeypatch.setattr(launcher, "probe_health", unhealthy)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "source_matches_release", lambda *_: already_pending)
    monkeypatch.setattr(launcher, "ensure_instance", install)
    monkeypatch.setattr(service, "_configure", configured)
    monkeypatch.setattr(service, "_start", start)
    try:
        result = await service._prepare(True)
        assert result.ok
        assert started == [candidate, instance]
        assert launcher.runtime_path(instance) == instance
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_successful_start_deletes_previous_and_legacy_root(tmp_path, monkeypatch):
    instance = tmp_path / "instance"
    active = instance / ".releases/release-active"
    previous = instance / ".releases/release-previous"
    for candidate in (active, previous):
        candidate.mkdir(parents=True)
        (candidate / ".bootstrap-runtime.json").write_text(
            json.dumps({"owner": "stock-robot-bootstrap-v1"})
        )
    active_info = {
        "archive_url": "https://example.org/v0.4.0.zip",
        "archive_sha256": "a" * 64,
        "release_tag": "v0.4.0",
    }
    root_info = {
        "archive_url": "https://example.org/v0.2.1.zip",
        "archive_sha256": "b" * 64,
        "release_tag": "v0.2.1",
    }
    (active / "src").mkdir()
    (active / "src/pyproject.toml").touch()
    (active / "src/.bootstrap-source.json").write_text(json.dumps(active_info))
    (instance / "src").mkdir()
    (instance / "src/pyproject.toml").touch()
    (instance / "src/.bootstrap-source.json").write_text(json.dumps(root_info))
    (instance / "venv").mkdir()
    (instance / "venv/marker").touch()
    (instance / "install-state.json").write_text(json.dumps({
        "version": 1,
        "extras": "",
        "source": root_info,
    }))
    (instance / "report").mkdir()
    (instance / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-active",
        "previous": ".releases/release-previous",
        "pending_health": False,
    }))

    service = make_launcher(tmp_path, managed_release_tag="v0.4.0")

    async def unhealthy(*_):
        return False

    async def configured(*_):
        return launcher.StepResult(True)

    async def started():
        return launcher.ReadyOutcome(True)

    monkeypatch.setattr(launcher, "probe_health", unhealthy)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "source_matches_release", lambda *_: True)
    monkeypatch.setattr(service, "_configure", configured)
    monkeypatch.setattr(service, "_start", started)

    try:
        outcome = await service._prepare(allow_install=True)
        assert outcome.ok
        assert active.is_dir()
        assert not previous.exists()
        assert not (instance / "src").exists()
        assert not (instance / "venv").exists()
        assert not (instance / "install-state.json").exists()
        assert (instance / "report").is_dir()
        assert json.loads((instance / "active-runtime.json").read_text()) == {
            "active": ".releases/release-active",
            "pending_health": False,
        }
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_managed_release_upgrade_passes_pinned_tag_to_bootstrap(tmp_path, monkeypatch):
    service = make_launcher(
        tmp_path,
        managed_release_tag="v0.2.0",
    )
    monkeypatch.setattr(launcher, "probe_health", lambda *_: asyncio.sleep(0, False))
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "source_matches_release", lambda *_: False)
    monkeypatch.setattr(service, "_configure", lambda *_: asyncio.sleep(0, launcher.StepResult(True)))
    monkeypatch.setattr(service, "_start", lambda: asyncio.sleep(0, launcher.ReadyOutcome(True)))
    seen = {}

    async def ensure(*args, **kwargs):
        seen["release_tag"] = kwargs["expected_release_tag"]
        return launcher.StepResult(True)

    monkeypatch.setattr(launcher, "ensure_instance", ensure)

    result = await service._prepare(allow_install=True)

    assert result.ok
    assert seen == {"release_tag": "v0.2.0"}


class FakeProcess:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.terminated = 0
        self.killed = 0
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()

    def terminate(self):
        self.terminated += 1
        self.returncode = 0

    def kill(self):
        self.killed += 1
        self.returncode = -1

    async def wait(self):
        return self.returncode


@pytest.fixture(autouse=True)
def reap_fake_process(monkeypatch):
    original = launcher.reap_process

    async def reap(proc):
        if isinstance(proc, FakeProcess):
            assert proc.returncode is not None
            return
        await original(proc)

    monkeypatch.setattr(launcher, "reap_process", reap)


@pytest.mark.asyncio
async def test_shared_task_waiters_timeout_and_cancel_do_not_cancel_preparation(
    tmp_path, monkeypatch
):
    service = make_launcher(tmp_path)
    gate = asyncio.Event()
    calls = 0

    async def prepare(allow_install):
        nonlocal calls
        calls += 1
        assert allow_install
        await gate.wait()
        return launcher.ReadyOutcome(True)

    monkeypatch.setattr(service, "_prepare", prepare)
    service.start_background()
    results = await asyncio.gather(
        *(service.ensure_ready(wait_timeout=0.01) for _ in range(2))
    )
    assert not any(result.ok for result in results)
    assert all(result.pending and "后台继续准备" in result.reason for result in results)
    waiter = asyncio.create_task(service.ensure_ready(wait_timeout=1))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert service._task is not None and not service._task.cancelled()
    gate.set()
    assert (await service.ensure_ready(wait_timeout=1)).ok
    assert calls == 1
    await service.stop()


@pytest.mark.asyncio
async def test_slow_prepare_reports_current_stage_and_continues(tmp_path, monkeypatch):
    service = make_launcher(tmp_path, install_timeout=3600)
    gate = asyncio.Event()

    async def prepare(allow_install):
        service.progress.enter(3, "安装依赖")
        await gate.wait()
        return launcher.ReadyOutcome(True)

    monkeypatch.setattr(service, "_prepare", prepare)
    service.start_background()
    outcome = await service.ensure_ready(wait_timeout=0.01)
    assert outcome.pending and "[3/5]" in outcome.reason
    assert not service._task.done()
    gate.set()
    assert (await service.ensure_ready(wait_timeout=1)).ok
    await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"status": "ok"}, True),
        (200, [], False),
        (200, {"status": "bad"}, False),
        (503, {"status": "ok"}, False),
        (200, "bad-json", False),
    ],
)
async def test_health_response_contract(status, payload, expected):
    body = payload if isinstance(payload, str) else json.dumps(payload)
    with respx.mock:
        respx.get("http://127.0.0.1:12345/health").mock(
            return_value=Response(status, text=body)
        )
        assert await launcher.probe_health("http://127.0.0.1:12345") is expected


@pytest.mark.asyncio
async def test_log_pump_redacts_split_and_oversized_lines(tmp_path):
    service = make_launcher(tmp_path)
    reader = asyncio.StreamReader()
    output = io.StringIO()
    task = asyncio.create_task(service._pump_log(reader, output))
    for block in (
        b"Authorization: Bearer split-",
        b"secret\n",
        b"prefix " + b"x" * 9000,
        b" token=long-secret\n",
        b'{"api_key": "tail-secret"}',
    ):
        reader.feed_data(block)
        await asyncio.sleep(0)
    reader.feed_eof()
    await task
    log = output.getvalue()
    assert all(
        secret not in log for secret in ("split-secret", "long-secret", "tail-secret")
    )
    assert "过长服务日志行已略去" in log


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "llm: [", "llm: secret-key"])
async def test_call_does_not_repair_invalid_config_or_install(
    tmp_path, monkeypatch, content
):
    service = make_launcher(tmp_path)
    if content is not None:
        configured(service)
        path = service.instance / ".stock_robot" / "config.yaml"
        path.write_text(content, encoding="utf-8")

    async def health(_):
        return False

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    result = await service.ensure_ready(wait_timeout=1)
    assert not result.ok and "配置文件" in result.reason
    assert "secret-key" not in result.reason
    assert service._process is None
    if content is not None:
        assert path.read_text("utf-8") == content
    await service.stop()


@pytest.mark.asyncio
async def test_confirmed_exit_allows_exactly_one_restart(tmp_path, monkeypatch):
    service = make_launcher(tmp_path)
    configured(service)
    old = FakeProcess(5)
    service._process = old
    new = FakeProcess()
    spawns = 0

    async def health(_):
        return spawns > 0

    async def spawn(*args, **kwargs):
        nonlocal spawns
        spawns += 1
        return new

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "spawn_process", spawn)
    results = await asyncio.gather(
        *(service.ensure_ready(wait_timeout=1) for _ in range(2))
    )
    assert all(result.ok for result in results) and spawns == 1
    assert old.terminated == 0 and service._process is new
    await service.stop()


@pytest.mark.asyncio
async def test_real_http_child_start_and_stop(tmp_path, monkeypatch):
    # 动态端口仅用于此冒烟，正式产品仍从 base_url 推导端口。
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    service = make_launcher(tmp_path, base_url=f"http://127.0.0.1:{port}", timeout=5)
    configured(service)
    script = tmp_path / "server.py"
    script.write_text(
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "import sys\n"
        "print('Authorization: Bearer raw-bearer-secret', flush=True)\n"
        'print(\'{"api_key": "raw-json-secret"}\', flush=True)\n'
        "class H(BaseHTTPRequestHandler):\n"
        " def do_GET(self):\n"
        '  self.send_response(200); self.end_headers(); self.wfile.write(b\'{"status":"ok"}\')\n'
        "HTTPServer((sys.argv[1], int(sys.argv[2])), H).serve_forever()\n",
        encoding="utf-8",
    )
    original_spawn = launcher.spawn_process

    async def spawn(*args, **kwargs):
        return await original_spawn(
            sys.executable, str(script), args[-3], args[-1], **kwargs
        )

    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "spawn_process", spawn)
    proc = None
    try:
        # 验证真实子进程生命周期，避免机器负载使启动耗时超过测试窗口。
        assert (await service.ensure_ready(wait_timeout=30)).ok
        proc = service._process
        assert proc is not None and proc.returncode is None
    finally:
        await service.stop()
    assert proc is not None and proc.returncode is not None
    log = (tmp_path / "service.log").read_text("utf-8")
    assert "raw-bearer-secret" not in log and "raw-json-secret" not in log
    assert "已隐藏" in log
    assert service._log_task is None and service._log is None
    assert not (await service.ensure_ready(wait_timeout=1)).ok


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,enabled",
    [
        ("http://remote.example:123", True),
        ("https://localhost:123", True),
        ("http://localhost:123/path", True),
        ("http://localhost:123", False),
    ],
)
async def test_reuse_only_never_installs_or_spawns(tmp_path, monkeypatch, url, enabled):
    healthy = False

    async def health(_):
        return healthy

    async def forbidden(*args, **kwargs):
        pytest.fail("复用模式不能安装或创建进程")

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "ensure_instance", forbidden)
    monkeypatch.setattr(launcher, "spawn_process", forbidden)
    service = make_launcher(tmp_path, base_url=url, auto_install=enabled)
    assert not (await service.ensure_ready(wait_timeout=1)).ok
    healthy = True
    assert (await service.ensure_ready(wait_timeout=1)).ok
    assert service._process is None
    await service.stop()


@pytest.mark.asyncio
async def test_live_unhealthy_owned_process_is_retained(tmp_path, monkeypatch):
    async def unhealthy(_):
        return False

    monkeypatch.setattr(launcher, "probe_health", unhealthy)
    service = make_launcher(tmp_path)
    proc = FakeProcess()
    service._process = proc
    result = await service.ensure_ready(wait_timeout=1)
    assert not result.ok and "仍运行" in result.reason
    assert service._process is proc and proc.terminated == 0
    await service.stop()
    assert proc.terminated == 1


def configured(service):
    path = service.instance / ".stock_robot" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("llm:\n  enabled: false\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["ready", "exit", "timeout"])
async def test_initial_start_and_failure_cleanup(tmp_path, monkeypatch, behavior):
    service = make_launcher(tmp_path)
    configured(service)
    proc = FakeProcess(1 if behavior == "exit" else None)
    calls = 0

    async def health(_):
        return calls > 0 and behavior == "ready"

    async def spawn(*args, **kwargs):
        nonlocal calls
        calls += 1
        assert kwargs["cwd"] == service.instance
        assert args[-4:] == ("--host", "127.0.0.1", "--port", "25618")
        return proc

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "spawn_process", spawn)
    results = await asyncio.gather(
        *(service.ensure_ready(wait_timeout=1) for _ in range(2))
    )
    assert calls == 1
    assert all(r.ok for r in results) == (behavior == "ready")
    if behavior != "ready":
        assert proc.returncode is not None and service._process is None
    await service.stop()
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_stop_during_creation_obtains_and_reaps_process(tmp_path, monkeypatch):
    service = make_launcher(tmp_path)
    configured(service)
    entered, release = asyncio.Event(), asyncio.Event()
    proc = FakeProcess()

    async def health(_):
        return False

    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return proc

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "spawn_process", spawn)
    service.start_background()
    await entered.wait()
    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    assert not (await service.ensure_ready(wait_timeout=1)).ok
    release.set()
    await stopping
    assert proc.terminated == 1 and service._process is None
    await service.stop()


@pytest.mark.asyncio
async def test_failed_install_is_not_repeated_during_call(tmp_path, monkeypatch, caplog):
    calls = 0

    async def health(_):
        return False

    async def install(*args, progress, **kwargs):
        nonlocal calls
        calls += 1
        progress.enter(1, "下载源码")
        return launcher.StepResult(False, "安装失败")

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: False)
    monkeypatch.setattr(launcher, "ensure_instance", install)
    service = make_launcher(tmp_path)
    service.start_background()
    try:
        outcomes = [await service.ensure_ready(wait_timeout=1)]
        service.progress.started -= 3600
        outcomes.extend([await service.ensure_ready(wait_timeout=1) for _ in range(2)])
    finally:
        await service.stop()

    assert len({outcome.reason for outcome in outcomes}) == 1
    assert calls == 1
    for outcome in outcomes:
        assert not outcome.ok
        assert "安装失败" in outcome.reason
        assert outcome.reason.count("[1/5]") == 1
        assert outcome.reason.count("service.log") == 1
    assert caplog.messages == [f"服务未就绪：{outcome.reason}" for outcome in outcomes]


def write_instance_config(tmp_path):
    path = tmp_path / "instance" / ".stock_robot" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("llm:\n  enabled: false\n", encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_configure_syncs_settings_before_service_start(tmp_path):
    write_instance_config(tmp_path)
    seen = []
    service = make_launcher(
        tmp_path, settings_sync=lambda instance: seen.append(instance)
    )

    result = await service._configure(allow_install=False)

    assert result.ok
    assert seen == [tmp_path / "instance"]


@pytest.mark.asyncio
async def test_configure_continues_when_settings_sync_fails(tmp_path):
    write_instance_config(tmp_path)

    def broken(_instance):
        raise OSError("配置被占用")

    service = make_launcher(tmp_path, settings_sync=broken)

    result = await service._configure(allow_install=False)

    assert result.ok


@pytest.mark.asyncio
async def test_reused_external_service_is_not_configured(tmp_path, monkeypatch):
    """健康复用外部服务时不能写配置，只能由服务端自行管理。"""
    seen = []
    service = make_launcher(
        tmp_path, settings_sync=lambda instance: seen.append(instance)
    )

    async def healthy(_url):
        return True

    monkeypatch.setattr(launcher, "probe_health", healthy)

    outcome = await service.ensure_ready(wait_timeout=1)

    assert outcome.ok
    assert seen == []
    await service.stop()

@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['external', 'pending', 'busy'])
async def test_reused_health_cannot_confirm_or_prune_unowned_upgrade(tmp_path, monkeypatch, mode):
    options = {'base_url': 'https://example.org', 'auto_install': False} if mode == 'external' else {}
    service = make_launcher(tmp_path, **options)
    active = service.instance / '.releases/release-active'
    previous = service.instance / '.releases/release-previous'
    for path in (active, previous):
        path.mkdir(parents=True)
        (path / '.bootstrap-runtime.json').write_text(json.dumps({'owner': 'stock-robot-bootstrap-v1'}))
    pointer = service.instance / 'active-runtime.json'
    state = {'active': '.releases/release-active', 'previous': '.releases/release-previous',
             'pending_health': mode != 'external'}
    pointer.write_text(json.dumps(state))
    holder = launcher.FileLock(service._service_lock.path)
    if mode == 'busy':
        assert holder.acquire()
    monkeypatch.setattr(launcher, 'probe_health', lambda *_: asyncio.sleep(0, True))
    try:
        outcome = await service._prepare(allow_install=True)
        assert outcome.ok
        assert previous.is_dir()
        assert json.loads(pointer.read_text()) == state
    finally:
        holder.close()
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('actual', ['0.4.0', None])
async def test_healthy_unowned_wrong_version_is_not_reused_or_cleaned(tmp_path, monkeypatch, actual):
    from unittest.mock import AsyncMock
    service = make_launcher(tmp_path, managed_release_tag='v0.4.1')
    monkeypatch.setattr(launcher, 'probe_health', AsyncMock(return_value=True))
    monkeypatch.setattr(launcher, 'probe_service_version', AsyncMock(return_value=actual), raising=False)
    cleanup = AsyncMock()
    monkeypatch.setattr(service, '_cleanup_runtimes', cleanup)
    result = await service._prepare(allow_install=True)
    assert not result.ok
    assert '0.4.1' in result.reason
    cleanup.assert_not_awaited()
    assert service._process is None
    await service.stop()


@pytest.mark.asyncio
async def test_healthy_pinned_version_can_be_reused(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    service = make_launcher(tmp_path, managed_release_tag='v0.4.1')
    monkeypatch.setattr(launcher, 'probe_health', AsyncMock(return_value=True))
    monkeypatch.setattr(launcher, 'probe_service_version', AsyncMock(return_value='0.4.1'), raising=False)
    monkeypatch.setattr(service, '_cleanup_runtimes', AsyncMock())
    assert (await service._prepare(allow_install=True)).ok
    await service.stop()


@pytest.mark.asyncio
async def test_requests_keep_healthy_old_service_after_upgrade_download_fails(tmp_path, monkeypatch):
    service = make_launcher(tmp_path, managed_release_tag="v0.5.0")
    configured(service)
    old = FakeProcess()
    started = False
    installs = 0

    async def health(_):
        return started and old.returncode is None

    async def spawn(*args, **kwargs):
        nonlocal started
        assert not started
        started = True
        return old

    async def install(*args, **kwargs):
        nonlocal installs
        installs += 1
        return launcher.StepResult(False, "下载源码失败：HTTP 404")

    monkeypatch.setattr(launcher, "probe_health", health)
    monkeypatch.setattr(launcher, "probe_service_version", lambda *_: asyncio.sleep(0, "0.4.6"))
    monkeypatch.setattr(launcher, "instance_ready", lambda *_: True)
    monkeypatch.setattr(launcher, "source_matches_release", lambda *_: False)
    monkeypatch.setattr(launcher, "ensure_instance", install)
    monkeypatch.setattr(launcher, "spawn_process", spawn)

    try:
        service.start_background()
        assert (await service.ensure_ready(wait_timeout=1)).ok
        for _ in range(2):
            outcome = await service.ensure_ready(wait_timeout=1)
            assert outcome.ok, outcome.reason
        assert old.terminated == 0
        assert installs == 1
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_owned_healthy_old_service_enters_existing_upgrade_flow(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    service = make_launcher(tmp_path, managed_release_tag='v0.4.1')
    old = FakeProcess()
    service._process = old
    monkeypatch.setattr(launcher, 'probe_health', AsyncMock(return_value=True))
    monkeypatch.setattr(launcher, 'probe_service_version', AsyncMock(return_value='0.4.0'))
    monkeypatch.setattr(launcher, 'instance_ready', lambda *_: True)
    monkeypatch.setattr(launcher, 'source_matches_release', lambda *_: False)
    install = AsyncMock(return_value=launcher.StepResult(True))
    monkeypatch.setattr(launcher, 'ensure_instance', install)
    monkeypatch.setattr(service, '_configure', AsyncMock(return_value=launcher.StepResult(True)))
    monkeypatch.setattr(service, '_start', AsyncMock(return_value=launcher.ReadyOutcome(True)))
    monkeypatch.setattr(service, '_cleanup_runtimes', AsyncMock())
    try:
        assert (await service._prepare(allow_install=True)).ok
        assert old.terminated == 1
        assert install.await_args.kwargs['expected_release_tag'] == 'v0.4.1'
    finally:
        await service.stop()


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize('payload,expected', [({'status':'ok','version':'0.4.1'},'0.4.1'),({'status':'ok','version':'0.4.0'},'0.4.0'),({'status':'ok'},None),({'status':'failed','version':'0.4.1'},None),({'status':'ok','version':123},None)])
async def test_probe_reads_actual_service_version(payload, expected):
    respx.get('http://127.0.0.1:25618/health').respond(200,json=payload)
    assert await launcher.probe_service_version('http://127.0.0.1:25618') == expected
