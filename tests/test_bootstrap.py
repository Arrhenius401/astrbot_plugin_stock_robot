"""自举安装的归档、恢复与取消回归。"""

import asyncio
import ctypes
import hashlib
import importlib
import io
import json
import logging
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# 隔离 AstrBot 的包初始化副作用，子模块仍按正式包内导入。
PACKAGE = "bootstrap_test_plugin"
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
bootstrap = importlib.import_module(f"{PACKAGE}.plugin.runtime.bootstrap")


def installed_stub(instance, tag, extras=""):
    (instance / "src").mkdir(parents=True, exist_ok=True)
    (instance / "src/pyproject.toml").touch()
    info = {"archive_url": bootstrap.release_archive_url(tag),
            "archive_sha256": "a" * 64, "release_tag": tag}
    (instance / "src/.bootstrap-source.json").write_text(json.dumps(info))
    for path in (bootstrap.venv_python(instance), bootstrap.venv_launcher(instance)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (instance / "install-state.json").write_text(json.dumps({
        "version": 1, "extras": extras, "source": info,
        "dependency_strategy": "locked-requirements-v1",
    }))


@pytest.mark.asyncio
async def test_upgrade_keeps_venv_at_fixed_install_path_and_rolls_back(tmp_path, monkeypatch):
    installed_stub(tmp_path, "v0.1.0")
    (tmp_path / ".stock_robot").mkdir()
    config = tmp_path / ".stock_robot/config.yaml"
    config.write_text("llm: {enabled: false}")
    (tmp_path / "reports").mkdir()
    report = tmp_path / "reports/previous.md"
    report.write_text("old report")
    candidate_paths = []

    async def install(candidate, *args, **kwargs):
        candidate_paths.append(candidate)
        installed_stub(candidate, "v0.2.0")
        return bootstrap.StepResult(True)

    monkeypatch.setattr(bootstrap, "ensure_instance", install)
    result = await bootstrap.upgrade_instance(
        tmp_path, "v0.2.0", "", runner=None, install_timeout=60,
        package_index_url="", progress=None,
    )
    assert result.ok
    assert bootstrap.runtime_path(tmp_path) == candidate_paths[0]
    assert candidate_paths[0].is_dir()
    assert bootstrap.source_matches_release(tmp_path, "v0.2.0")
    assert bootstrap.instance_ready(tmp_path, "")
    assert config.read_text() == "llm: {enabled: false}"
    assert report.read_text() == "old report"
    assert bootstrap.rollback_runtime(tmp_path)
    assert bootstrap.runtime_path(tmp_path) == tmp_path
    assert bootstrap.source_matches_release(tmp_path, "v0.1.0")


@pytest.mark.asyncio
async def test_upgrade_install_failure_leaves_original_runtime_active(tmp_path, monkeypatch):
    installed_stub(tmp_path, "v0.1.0")

    async def fail(*args, **kwargs):
        return bootstrap.StepResult(False, "dependency failure")

    monkeypatch.setattr(bootstrap, "ensure_instance", fail)
    result = await bootstrap.upgrade_instance(
        tmp_path, "v0.2.0", "", runner=None, install_timeout=60,
        package_index_url="", progress=None,
    )
    assert not result.ok
    assert bootstrap.runtime_path(tmp_path) == tmp_path
    assert bootstrap.instance_ready(tmp_path, "")


def test_runtime_pointer_rejects_escape_paths(tmp_path):
    (tmp_path / "active-runtime.json").write_text(json.dumps({"active": "../other"}))
    with pytest.raises(ValueError, match="目录"):
        bootstrap.runtime_path(tmp_path)
    assert not bootstrap.instance_ready(tmp_path, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", ["extras", "missing_launcher"])
async def test_active_runtime_repair_never_installs_old_root_source(tmp_path, monkeypatch, repair):
    installed_stub(tmp_path, "v0.1.0")
    active = tmp_path / ".releases/release-current"
    installed_stub(active, "v0.2.0")
    (tmp_path / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-current", "previous": ".",
    }))
    extras = "rag" if repair == "extras" else ""
    if repair == "missing_launcher":
        bootstrap.venv_launcher(active).unlink()
    built = []

    async def download(url, candidate, *, extras, release_tag):
        assert url == bootstrap.release_archive_url("v0.2.0")
        installed_stub(candidate, release_tag, extras)
        return bootstrap.StepResult(True)

    async def env(candidate, *args, **kwargs):
        built.append(candidate)
        assert candidate != tmp_path and candidate != active
        return bootstrap.StepResult(True)

    async def runner(*args):
        return 0, ""

    monkeypatch.setattr(bootstrap, "download_source", download)
    monkeypatch.setattr(bootstrap, "make_env", env)
    result = await bootstrap.ensure_instance(tmp_path, None, extras, runner=runner)
    assert result.ok
    assert bootstrap.runtime_path(tmp_path) == built[0]
    assert bootstrap.source_matches_release(tmp_path, "v0.2.0")
    assert bootstrap.instance_ready(tmp_path, extras)
    root_marker = json.loads((tmp_path / "install-state.json").read_text())
    assert root_marker["source"]["release_tag"] == "v0.1.0"
    assert root_marker["extras"] == ""


def test_prune_only_removes_owned_unprotected_runtime(tmp_path):
    active = tmp_path / ".releases/release-active"
    stale = tmp_path / ".releases/release-stale"
    unknown = tmp_path / ".releases/release-user"
    for candidate in (active, stale, unknown):
        candidate.mkdir(parents=True)
    for candidate in (active, stale):
        (candidate / ".bootstrap-runtime.json").write_text(json.dumps({"owner": "stock-robot-bootstrap-v1"}))
    (tmp_path / "active-runtime.json").write_text(json.dumps({"active": ".releases/release-active", "previous": "."}))
    bootstrap.prune_runtimes(tmp_path)
    assert active.is_dir() and unknown.is_dir()
    assert not stale.exists()


def test_prune_skips_when_active_runtime_directory_is_missing(tmp_path):
    stale = tmp_path / ".releases/release-stale"
    stale.mkdir(parents=True)
    (stale / ".bootstrap-runtime.json").write_text(
        json.dumps({"owner": "stock-robot-bootstrap-v1"})
    )
    (tmp_path / "active-runtime.json").write_text(
        json.dumps({"active": ".releases/release-missing"})
    )

    bootstrap.prune_runtimes(tmp_path)
    assert stale.is_dir()


def test_prune_removes_previous_release_by_default_and_can_keep_it(tmp_path):
    active = tmp_path / ".releases/release-active"
    previous = tmp_path / ".releases/release-previous"
    for candidate in (active, previous):
        candidate.mkdir(parents=True)
        (candidate / ".bootstrap-runtime.json").write_text(
            json.dumps({"owner": "stock-robot-bootstrap-v1"})
        )
    (tmp_path / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-active",
        "previous": ".releases/release-previous",
    }))

    bootstrap.prune_runtimes(tmp_path)
    assert active.is_dir() and not previous.exists()

    previous.mkdir()
    (previous / ".bootstrap-runtime.json").write_text(
        json.dumps({"owner": "stock-robot-bootstrap-v1"})
    )
    bootstrap.prune_runtimes(tmp_path, keep_previous=True)
    assert active.is_dir() and previous.is_dir()


def test_confirm_drops_previous_and_blocks_rollback(tmp_path):
    active = tmp_path / ".releases/release-active"
    previous = tmp_path / ".releases/release-previous"
    active.mkdir(parents=True)
    previous.mkdir()
    pointer = tmp_path / "active-runtime.json"
    pointer.write_text(json.dumps({
        "active": ".releases/release-active",
        "previous": ".releases/release-previous",
        "pending_health": True,
    }))

    bootstrap.confirm_runtime(tmp_path, drop_previous=True)

    assert json.loads(pointer.read_text()) == {
        "active": ".releases/release-active",
        "pending_health": False,
    }
    assert bootstrap.rollback_runtime(tmp_path) is False
    assert bootstrap.runtime_path(tmp_path) == active


def test_prune_legacy_root_after_release_is_active(tmp_path):
    info = {
        "archive_url": bootstrap.release_archive_url("v0.2.1"),
        "archive_sha256": "a" * 64,
        "release_tag": "v0.2.1",
    }
    root = tmp_path
    (root / ".releases/release-active").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src/pyproject.toml").touch()
    (root / "src/.bootstrap-source.json").write_text(json.dumps(info))
    (root / "venv").mkdir()
    (root / "venv/marker").touch()
    (root / "install-state.json").write_text(json.dumps({
        "version": 1,
        "extras": "",
        "source": info,
        "dependency_strategy": "locked-requirements-v1",
    }))
    (root / ".stock_robot").mkdir()
    (root / "reports").mkdir()
    (root / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-active",
        "pending_health": False,
    }))

    bootstrap.prune_legacy_runtime(root)

    assert not (root / "src").exists()
    assert not (root / "venv").exists()
    assert not (root / "install-state.json").exists()
    assert (root / ".stock_robot").is_dir()
    assert (root / "reports").is_dir()


def test_prune_legacy_keeps_active_or_unverified_root(tmp_path):
    info = {
        "archive_url": bootstrap.release_archive_url("v0.2.1"),
        "archive_sha256": "a" * 64,
        "release_tag": "v0.2.1",
    }
    other = dict(info, release_tag="v0.1.0")
    root = tmp_path
    (root / "src").mkdir()
    (root / "src/pyproject.toml").touch()
    (root / "src/.bootstrap-source.json").write_text(json.dumps(info))
    (root / "venv").mkdir()
    (root / "install-state.json").write_text(json.dumps({
        "version": 1,
        "extras": "",
        "source": other,
    }))
    (root / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-active",
        "pending_health": False,
    }))
    (root / ".releases/release-active").mkdir(parents=True)

    bootstrap.prune_legacy_runtime(root)
    assert (root / "src").is_dir() and (root / "venv").is_dir()

    (root / "active-runtime.json").write_text(json.dumps({
        "active": ".",
        "pending_health": False,
    }))
    (root / "install-state.json").write_text(json.dumps({
        "version": 1,
        "extras": "",
        "source": info,
    }))
    bootstrap.prune_legacy_runtime(root)
    assert (root / "src").is_dir() and (root / "venv").is_dir()


@pytest.mark.asyncio
async def test_pending_upgrade_keeps_earlier_verified_previous(tmp_path, monkeypatch):
    instance = tmp_path / "instance"
    first = instance / ".releases/release-first"
    pending = instance / ".releases/release-pending"
    installed_stub(first, "v0.2.0")
    installed_stub(pending, "v0.3.0")
    (instance / "active-runtime.json").write_text(json.dumps({
        "active": ".releases/release-pending",
        "previous": ".releases/release-first",
        "pending_health": True,
    }))

    async def install(candidate, *args, **kwargs):
        installed_stub(candidate, "v0.4.0")
        return bootstrap.StepResult(True)

    monkeypatch.setattr(bootstrap, "ensure_instance", install)
    result = await bootstrap.upgrade_instance(
        instance, "v0.4.0", "", runner=None, install_timeout=60,
        package_index_url="", progress=None,
    )

    assert result.ok
    state = json.loads((instance / "active-runtime.json").read_text())
    assert state["previous"] == ".releases/release-first"
    assert (instance / ".releases/release-first").is_dir()


def test_source_matches_only_explicit_pinned_release(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").touch()
    (source / ".bootstrap-source.json").write_text(
        json.dumps(
            {
                "archive_url": "https://example.org/v0.2.0.zip",
                "archive_sha256": "a" * 64,
                "release_tag": "v0.2.0",
                "release_resolution": "pinned",
            }
        )
    )

    assert bootstrap.source_matches_release(tmp_path, "v0.2.0")
    assert not bootstrap.source_matches_release(tmp_path, "v0.2.1")


@pytest.mark.asyncio
async def test_ready_instance_with_different_pinned_release_upgrades(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "instance_ready", lambda *_: True)
    monkeypatch.setattr(bootstrap, "source_matches_release", lambda *_: False)
    seen = {}

    async def upgrade(*args, **kwargs):
        seen["release_tag"] = args[1]
        return bootstrap.StepResult(True, "已升级")

    monkeypatch.setattr(bootstrap, "upgrade_instance", upgrade)
    result = await bootstrap.ensure_instance(
        tmp_path,
        None,
        "",
        runner=lambda *_: None,
        expected_release_tag="v0.2.0",
    )

    assert result.ok
    assert seen == {"release_tag": "v0.2.0"}


@pytest.mark.asyncio
@pytest.mark.parametrize("uv", [None, "C:/uv.exe"])
async def test_custom_index_and_install_stages(tmp_path, monkeypatch, uv):
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").touch()
    (source / "requirements-core.lock.txt").touch()
    (source / ".bootstrap-source.json").write_text(
        json.dumps(
            {
                "archive_url": "https://example.org/a.zip",
                "archive_sha256": "a" * 64,
            }
        )
    )
    commands = []
    progress = bootstrap.InstallProgress(tmp_path / "service.log")

    async def runner(cmd, cwd):
        commands.append((cmd, progress.stage))
        bootstrap.venv_python(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        bootstrap.venv_python(tmp_path).touch()
        bootstrap.venv_launcher(tmp_path).touch()
        return 0, ""

    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: uv)
    result = await bootstrap.ensure_instance(
        tmp_path,
        None,
        "",
        runner=runner,
        progress=progress,
        package_index_url="https://example.org/simple",
    )
    assert result.ok
    installs = [cmd for cmd, _ in commands if "install" in cmd]
    assert len(installs) == 2
    assert all(
        cmd[cmd.index("--default-index" if uv else "--index-url") + 1] == "https://example.org/simple"
        for cmd in installs
    )
    assert all(stage == 3 for cmd, stage in commands if "install" in cmd)
    assert commands[-1][1] == 4
    log = progress.log_path.read_text("utf-8")
    assert all(f"[{stage}/5]" in log for stage in range(1, 5))


@pytest.mark.asyncio
async def test_install_timeout_keeps_artifacts_and_reports_stage(tmp_path, monkeypatch):
    async def download(*args, **kwargs):
        (tmp_path / "src").mkdir()
        return bootstrap.StepResult(True)

    async def env(*args, progress, **kwargs):
        progress.enter(3, "安装依赖")
        progress.record(
            "Downloading scipy from https://user:secret@example.org/file?token=secret"
        )
        await asyncio.Event().wait()

    monkeypatch.setattr(bootstrap, "download_source", download)
    monkeypatch.setattr(bootstrap, "make_env", env)
    result = await bootstrap.ensure_instance(
        tmp_path,
        None,
        "",
        runner=None,
        install_timeout=0.02,
        progress=bootstrap.InstallProgress(tmp_path / "service.log"),
    )
    assert not result.ok
    assert "后台安装超时" in result.detail and "[3/5]" in result.detail
    assert "scipy" in result.detail and "secret" not in result.detail
    assert (tmp_path / "src").exists()
    assert not (tmp_path / "install-state.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("uv", [None, "uv"])
@pytest.mark.parametrize("custom,first,second", [
    ("", "https://pypi.tuna.tsinghua.edu.cn/simple", None),
    ("https://example.org/simple", "https://example.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple"),
])
async def test_install_source_falls_back_once_and_stays_on_fallback(tmp_path, monkeypatch, custom, first, second, uv):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/requirements-core.lock.txt").touch()
    bootstrap.venv_python(tmp_path).parent.mkdir(parents=True)
    bootstrap.venv_python(tmp_path).touch()
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: uv)
    installs = []

    async def runner(cmd, cwd):
        if "install" in cmd:
            installs.append(cmd)
            if len(installs) == 1:
                return 1, "Failed to fetch: connection refused"
        return 0, ""

    assert (await bootstrap.make_env(tmp_path, "", runner=runner, package_index_url=custom)).ok
    assert len(installs) == 3
    def source(cmd):
        flag = "--default-index" if uv else "--index-url"
        return cmd[cmd.index(flag) + 1] if flag in cmd else None
    assert [source(cmd) for cmd in installs] == [first, second, second]
    if uv:
        assert ["--no-config" in cmd for cmd in installs] == [True, bool(second), bool(second)]
    assert "--require-hashes" in installs[1] and "--no-deps" in installs[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["HASH MISMATCH: failed to download", "Permission denied",
                                   "No space left on device", "requires-python >=3.15",
                                   "Failed building wheel", "unknown installation error",
                                   "Ignored versions that require a different Python version; No matching distribution found",
                                   "not a supported wheel on this platform", "No matching distribution found",
                                   "Failed to download package: There is not enough space on the disk.",
                                   "Failed to download package: certificate verify failed"])
async def test_install_non_source_failure_never_changes_source(tmp_path, monkeypatch, reason):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/requirements-core.lock.txt").touch()
    bootstrap.venv_python(tmp_path).parent.mkdir(parents=True)
    bootstrap.venv_python(tmp_path).touch()
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "uv")
    calls = []

    async def runner(cmd, cwd):
        calls.append(cmd)
        return 1, reason

    assert not (await bootstrap.make_env(tmp_path, "", runner=runner)).ok
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_explicit_tsinghua_is_not_retried_against_itself(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/requirements-core.lock.txt").touch()
    bootstrap.venv_python(tmp_path).parent.mkdir(parents=True)
    bootstrap.venv_python(tmp_path).touch()
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "uv")
    calls = []

    async def runner(cmd, cwd):
        calls.append(cmd)
        return 1, "Connection refused"

    assert not (await bootstrap.make_env(tmp_path, "", runner=runner,
                                       package_index_url="https://pypi.tuna.tsinghua.edu.cn/simple/")).ok
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_both_sources_share_total_deadline_and_cancel_fallback(tmp_path, monkeypatch):
    cancelled = []
    installs = []

    async def download(*args, **kwargs):
        (tmp_path / "src").mkdir()
        (tmp_path / "src/requirements-core.lock.txt").touch()
        bootstrap.venv_python(tmp_path).parent.mkdir(parents=True)
        bootstrap.venv_python(tmp_path).touch()
        return bootstrap.StepResult(True)

    async def runner(cmd, cwd):
        installs.append(cmd)
        if len(installs) == 1:
            return 1, "Connection refused"
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(bootstrap, "download_source", download)
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "uv")
    result = await bootstrap.ensure_instance(tmp_path, None, "", runner=runner,
                                           package_index_url="https://example.org/simple", install_timeout=0.05)
    assert not result.ok and "后台安装超时" in result.detail
    assert len(installs) == 2 and cancelled == [True]
    assert not (tmp_path / "install-state.json").exists()


@pytest.mark.asyncio
async def test_fallback_failure_stops_after_two_attempts_and_redacts_log(tmp_path, monkeypatch, caplog):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/requirements-core.lock.txt").touch()
    bootstrap.venv_python(tmp_path).parent.mkdir(parents=True)
    bootstrap.venv_python(tmp_path).touch()
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "uv")
    commands = []

    async def runner(cmd, cwd):
        commands.append(cmd)
        return 1, "Connection refused"

    result = await bootstrap.make_env(tmp_path, "", runner=runner,
                                     package_index_url="https://user:secret@example.org/simple?token=secret")
    assert not result.ok and len(commands) == 2
    assert "切换至" in caplog.text and "secret" not in caplog.text


def test_explicit_index_environment_is_process_local_and_fallback_inherits(monkeypatch):
    monkeypatch.setenv("UV_INDEX", "https://extra.example/simple")
    monkeypatch.setenv("UV_CONFIG_FILE", "original-uv.toml")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://extra.example/simple")
    monkeypatch.setenv("PIP_CONFIG_FILE", "original.conf")
    isolated = bootstrap._command_environment(["uv", "pip", "install", "--default-index", "https://chosen.example/simple"])
    assert isolated is not None
    assert "UV_INDEX" not in isolated and "PIP_EXTRA_INDEX_URL" not in isolated and "UV_CONFIG_FILE" not in isolated
    assert isolated["PIP_CONFIG_FILE"] == bootstrap.os.devnull
    assert bootstrap.os.environ["PIP_CONFIG_FILE"] == "original.conf"
    assert bootstrap.os.environ["UV_INDEX"] == "https://extra.example/simple"
    assert bootstrap.os.environ["UV_CONFIG_FILE"] == "original-uv.toml"
    assert bootstrap._command_environment(["uv", "pip", "install", "-r", "requirements.txt"]) is None


@pytest.mark.asyncio
async def test_real_install_child_env_isolated_then_original_settings_restored(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_INDEX", "https://original.example/simple")
    monkeypatch.setenv("PIP_CONFIG_FILE", "original.conf")
    command = [sys.executable, "-c", "import os,json; print(json.dumps([os.getenv('UV_INDEX'),os.getenv('PIP_CONFIG_FILE')]))", "install"]
    code, output = await bootstrap.run_command(command + ["--index-url", "https://chosen.example/simple"],
                                              tmp_path, log_path=tmp_path / "child.log", timeout=10)
    assert code == 0 and json.loads(output) == [None, bootstrap.os.devnull]
    code, output = await bootstrap.run_command(command, tmp_path, log_path=tmp_path / "child.log", timeout=10)
    assert code == 0 and json.loads(output) == ["https://original.example/simple", "original.conf"]
    assert bootstrap.os.environ["UV_INDEX"] == "https://original.example/simple"


def test_progress_heartbeat_without_output_and_redaction(tmp_path, caplog):
    progress = bootstrap.InstallProgress(tmp_path / "service.log")
    with caplog.at_level(logging.INFO, logger="plugin-test"):
        progress.enter(3, "安装依赖")
        progress.heartbeat()
        progress.record("api_key=secret")
        progress.heartbeat()
    assert "等待安装程序输出" in caplog.text
    assert "[3/5]" in caplog.text and "secret" not in caplog.text


def archive(member="project/pyproject.toml"):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        if member == "symlink":
            link = zipfile.ZipInfo("project/link")
            link.external_attr = 0o120777 << 16
            bundle.writestr(link, "../../outside")
            member = "project/pyproject.toml"
        bundle.writestr(member, "[project]\nname='sample'\n")
        bundle.writestr("project/requirements-core.lock.txt", "")
    return output.getvalue()


@pytest.mark.asyncio
async def test_default_latest_release_records_tag_and_reuses_offline(
    tmp_path, monkeypatch
):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        if str(request.url).endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.2.0",
                    "id": 42,
                    "draft": False,
                    "prerelease": False,
                },
            )
        assert (
            str(request.url)
            == "https://codeload.github.com/Arrhenius401/stock_robot/zip/refs/tags/v0.2.0"
        )
        return httpx.Response(200, content=archive())

    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    assert (await bootstrap.download_source(None, tmp_path)).ok
    info = json.loads((tmp_path / "src/.bootstrap-source.json").read_text())
    assert info["release_tag"] == "v0.2.0"
    assert info["release_id"] == 42
    assert info["release_resolution"] == "api"
    assert len(info["archive_sha256"]) == 64
    assert (await bootstrap.download_source(None, tmp_path)).ok
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,headers,body",
    [
        (429, {}, {}),
        (403, {"x-ratelimit-remaining": "0"}, {}),
        (403, {"retry-after": "60"}, {}),
        (403, {}, {"message": "API rate limit exceeded"}),
    ],
)
async def test_rate_limit_web_fallback_and_offline_reuse(
    tmp_path, monkeypatch, status, headers, body
):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(status, headers=headers, json=body)
        if request.url.host == "github.com":
            return httpx.Response(
                302,
                headers={
                    "location": "https://github.com/Arrhenius401/stock_robot/releases/tag/v1%2Bhotfix",
                },
            )
        assert (
            str(request.url)
            == "https://codeload.github.com/Arrhenius401/stock_robot/zip/refs/tags/v1%2Bhotfix"
        )
        return httpx.Response(200, content=archive())

    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    assert (await bootstrap.download_source(None, tmp_path)).ok
    info = json.loads((tmp_path / "src/.bootstrap-source.json").read_text())
    assert info["release_tag"] == "v1+hotfix"
    assert info["release_resolution"] == "web"
    assert "release_id" not in info
    assert len(info["archive_sha256"]) == 64
    assert (await bootstrap.download_source(None, tmp_path)).ok
    assert len(requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,location",
    [
        (200, ""),
        (404, ""),
        (503, ""),
        (302, ""),
        (302, "http://github.com/Arrhenius401/stock_robot/releases/tag/v1"),
        (302, "https://evil.example/Arrhenius401/stock_robot/releases/tag/v1"),
        (302, "https://github.com/other/repo/releases/tag/v1"),
        (302, "https://user@github.com/Arrhenius401/stock_robot/releases/tag/v1"),
        (
            302,
            "https://github.com/Arrhenius401/stock_robot/releases/tag/v1?token=secret",
        ),
        (302, "https://github.com/Arrhenius401/stock_robot/releases/tag/v1#fragment"),
        (302, "https://github.com/Arrhenius401/stock_robot/releases/tag/"),
        (302, "https://github.com/Arrhenius401/stock_robot/releases/tag/%2E%2E/main"),
        (302, "https://github.com/Arrhenius401/stock_robot/releases/tag/v1%3Fwrong"),
    ],
)
async def test_rate_limit_fallback_rejects_untrusted_redirect(
    tmp_path, monkeypatch, status, location
):
    requests = []

    def respond(request):
        requests.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(429)
        assert request.url.host == "github.com"
        return httpx.Response(status, headers={"location": location})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    result = await bootstrap.download_source(None, tmp_path)
    assert not result.ok
    assert "限流" in result.detail
    assert not (tmp_path / "src").exists()
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,reason",
    [
        (404, {}, "尚无正式发布"),
        (403, {}, "403"),
        (200, {"tag_name": "v1", "id": 1, "draft": False, "prerelease": True}, "正式"),
        (200, {"tag_name": "", "id": 1, "draft": False, "prerelease": False}, "标签"),
        (200, [], "响应"),
    ],
)
async def test_latest_release_errors_leave_no_source(
    tmp_path, monkeypatch, status, body, reason
):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda _: httpx.Response(status, json=body)),
            **kw,
        ),
    )
    result = await bootstrap.download_source(None, tmp_path)
    assert not result.ok
    assert reason in result.detail
    assert not (tmp_path / "src").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("extras", ["", "rag"])
async def test_required_lock_missing_does_not_publish_source(
    tmp_path, monkeypatch, extras
):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        bundle.writestr("project/pyproject.toml", "[project]")
        if extras == "rag":
            bundle.writestr("project/requirements-core.lock.txt", "")
    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=output.getvalue())
            ),
            **kw,
        ),
    )
    result = await bootstrap.download_source(
        "https://example.org/source.zip", tmp_path, extras=extras
    )
    assert not result.ok
    assert "锁" in result.detail
    assert not (tmp_path / "src").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "member,ok",
    [
        ("project/pyproject.toml", True),
        ("../pyproject.toml", False),
        ("/pyproject.toml", False),
        ("symlink", False),
        ("project/C:escape", False),
        ("project/.. /escape", False),
        ("project/CON", False),
    ],
)
async def test_archive_publication(tmp_path, monkeypatch, member, ok):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=archive(member))
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=transport, **kwargs),
    )
    result = await bootstrap.download_source("https://example.org/source.zip", tmp_path)
    assert result.ok is ok
    assert (tmp_path / "src").exists() is ok
    if ok:
        info = json.loads((tmp_path / "src/.bootstrap-source.json").read_text())
        assert len(info["archive_sha256"]) == 64


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "corrupt"])
async def test_download_failure_unpublished(tmp_path, monkeypatch, failure):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            503 if failure == "http" else 200, content=b"bad"
        )
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=transport, **kwargs),
    )
    assert not (
        await bootstrap.download_source("https://example.org/source.zip", tmp_path)
    ).ok
    assert not (tmp_path / "src").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("uv,fail", [(None, False), ("C:/uv.exe", False), (None, True)])
async def test_install_recovery_and_locked_commands(tmp_path, monkeypatch, uv, fail):
    source = tmp_path / "src"
    source.mkdir()
    (source / "pyproject.toml").touch()
    (source / "requirements-core.lock.txt").touch()
    (source / ".bootstrap-source.json").write_text(
        json.dumps(
            {"archive_url": "https://example.org/a.zip", "archive_sha256": "a" * 64}
        )
    )
    commands = []

    async def runner(cmd, cwd):
        commands.append(cmd)
        bootstrap.venv_python(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        bootstrap.venv_python(tmp_path).touch()
        bootstrap.venv_launcher(tmp_path).touch()
        return (1, "failed") if fail and "--require-hashes" in cmd else (0, "")

    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: uv)
    result = await bootstrap.ensure_instance(tmp_path, None, "", runner=runner)
    assert result.ok is not fail
    assert bootstrap.instance_ready(tmp_path, "") is not fail
    assert any("--require-hashes" in cmd for cmd in commands)
    if not fail:
        assert any("--no-deps" in cmd for cmd in commands)
        assert not bootstrap.instance_ready(tmp_path, "rag")
        before = len(commands)
        assert (await bootstrap.ensure_instance(tmp_path, None, "", runner=runner)).ok
        assert len(commands) == before


@pytest.mark.parametrize("existing", [False, True, "broken"])
def test_config_preserves_existing(tmp_path, existing):
    path = tmp_path / ".stock_robot/config.yaml"
    if existing:
        path.parent.mkdir()
        path.write_text(
            "[broken" if existing == "broken" else "llm:\n  api_key: existing-key\n"
        )
    result = bootstrap.write_config(tmp_path, None, 8765)
    assert result.ok is (existing != "broken")
    if existing is True:
        assert "existing-key" in path.read_text()
    elif existing is False:
        assert yaml.safe_load(path.read_text())["llm"]["enabled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_command_reaps_child(tmp_path, monkeypatch, cancel):
    pid_path = tmp_path / "pid"
    if not cancel:
        monkeypatch.setattr(bootstrap, "INSTALL_TIMEOUT_SECONDS", 0.5)
    command = [
        sys.executable,
        "-c",
        f"import os,time;open({str(pid_path)!r},'w').write(str(os.getpid()));time.sleep(60)",
    ]
    task = asyncio.create_task(
        bootstrap.run_command(command, tmp_path, log_path=tmp_path / "service.log")
    )
    for _ in range(100):
        if pid_path.exists():
            break
        await asyncio.sleep(0.02)
    assert pid_path.exists()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        code, detail = await task
        assert code == 1
        assert "安装命令超时" in detail and "0.5 秒" in detail
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(
            0x1000, False, int(pid_path.read_text())
        )
        if handle:
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            assert code.value != 259


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "Authorization: Bearer dummy-review-secret",
        '{"api_key":"dummy-review-secret"}',
        "password = 'dummy-review-secret with spaces'",
        "x" * 8180 + '{"api_key": "dummy-review-secret"}' + "y" * 10000,
    ],
    ids=["bearer", "json", "spaces", "oversized"],
)
async def test_command_log_and_tail_redact_credentials(tmp_path, output):
    path = tmp_path / "service.log"
    code, tail = await bootstrap.run_command(
        [sys.executable, "-c", f"print({output!r})"],
        tmp_path,
        log_path=path,
    )
    assert code == 0
    assert "dummy-review-secret" not in tail
    assert "dummy-review-secret" not in path.read_text("utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object 进程树回归")
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_after_parent_exit_reaps_inherited_pipe_child(
    tmp_path, monkeypatch, cancel
):
    parent_path, child_path = tmp_path / "parent-pid", tmp_path / "child-pid"
    child_script = f"import os,time;open({str(child_path)!r},'w').write(str(os.getpid()));time.sleep(60)"
    parent_script = (
        "import os,subprocess,sys,time,pathlib;"
        f"open({str(parent_path)!r},'w').write(str(os.getpid()));"
        f"subprocess.Popen([sys.executable,'-c',{child_script!r}]);"
        f"p=pathlib.Path({str(child_path)!r});"
        "\nfor _ in range(200):\n if p.exists():break\n time.sleep(.01)"
    )
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel.GetExitCodeProcess.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int

    def alive(pid):
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            status = ctypes.c_ulong()
            assert kernel.GetExitCodeProcess(handle, ctypes.byref(status))
            return status.value == 259
        finally:
            assert kernel.CloseHandle(handle)

    # 暂停自动父退出清理，确定性验证取消路径本身关闭 Job。
    watcher_gate = asyncio.Event()

    async def paused_watcher(process, job):
        await watcher_gate.wait()

    if cancel:
        monkeypatch.setattr(bootstrap, "_watch_parent_exit", paused_watcher)
    task = asyncio.create_task(
        bootstrap.run_command(
            [sys.executable, "-c", parent_script],
            tmp_path,
            log_path=tmp_path / "service.log",
        )
    )
    try:
        for _ in range(200):
            if (
                parent_path.exists()
                and child_path.exists()
                and not alive(int(parent_path.read_text()))
            ):
                break
            await asyncio.sleep(0.02)
        assert parent_path.exists() and child_path.exists()
        assert not alive(int(parent_path.read_text()))
        if cancel:
            assert alive(int(child_path.read_text()))
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            code, _ = await asyncio.wait_for(task, 5)
            assert code == 0
        assert not alive(int(child_path.read_text()))
    finally:
        watcher_gate.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # 只针对本用例写出的 PID 清理失败产物。
        if child_path.exists() and alive(int(child_path.read_text())):
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                child_path.read_text(),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()


@pytest.mark.asyncio
async def test_published_source_repairs_partial_old_install_and_reuses_cache(tmp_path, monkeypatch):
    instance = tmp_path / "instance"
    installed_stub(instance, "v0.5.0")
    (instance / "install-state.json").unlink()
    content = archive()
    digest = hashlib.sha256(content).hexdigest()
    metadata = tmp_path / "release.json"
    metadata.write_text(json.dumps({"tag": "v0.6.0", "commit": "c" * 40, "sha256": digest}))
    monkeypatch.setattr(bootstrap, "SOURCE_METADATA_PATH", metadata)
    requests = []
    requests_allowed = True

    def respond(request):
        assert requests_allowed, f"已校验缓存应支持离线安装：{request.url}"
        requests.append((request.url.host, request.url.path))
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json={"tag": "v0.6.0", "commit": "c" * 40, "sha256": digest})
        return httpx.Response(200, content=b"damaged" if request.url.host == "mirror.example" else content)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def make_env(path, *args, **kwargs):
        for entry in (bootstrap.venv_python(path), bootstrap.venv_launcher(path)):
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.touch()
        return bootstrap.StepResult(True)

    async def runner(*_):
        return 0, ""

    monkeypatch.setattr(bootstrap, "make_env", make_env)
    kwargs = {
        "runner": runner, "expected_release_tag": "v0.6.0",
        "published_source": True, "source_mirror": "https://mirror.example/downloads",
    }
    result = await bootstrap.ensure_instance(instance, None, "", **kwargs)
    assert result.ok, result.detail
    assert [host for host, _ in requests] == ["mirror.example", "codeload.github.com"]
    assert bootstrap.source_matches_release(instance, "v0.6.0")
    assert json.loads((instance / "src/.bootstrap-source.json").read_text())["release_tag"] == "v0.5.0"
    requests_allowed = False
    result = await bootstrap.ensure_instance(
        tmp_path / "fresh", None, "", source_cache=instance / ".source-archives", **kwargs,
    )
    assert result.ok, result.detail
    assert bootstrap.instance_ready(tmp_path / "fresh", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("first_chunk", [False, True])
async def test_first_byte_deadline_only_applies_before_body(tmp_path, monkeypatch, first_chunk):
    class DelayedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            if first_chunk:
                yield b"part"
            await asyncio.sleep(.08)
            yield b"end"

    monkeypatch.setattr(bootstrap, "SOURCE_FIRST_BYTE_TIMEOUT", .02)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=DelayedBody()))
    target = tmp_path / "archive"
    async with httpx.AsyncClient(transport=transport) as client:
        if first_chunk:
            digest, size = await bootstrap._stream_verified_source(client, "https://mirror.example/file", target)
            assert size == 7 and digest == hashlib.sha256(b"partend").hexdigest()
        else:
            with pytest.raises(bootstrap.SourceAttemptError, match="首字节超时") as failed:
                await bootstrap._stream_verified_source(client, "https://mirror.example/file", target)
            assert failed.value.size == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("official_ok", [True, False])
async def test_mirror_cannot_replace_bundled_digest(tmp_path, monkeypatch, official_ok):
    content = archive()
    digest = hashlib.sha256(content).hexdigest()
    metadata = tmp_path / "release.json"
    metadata.write_text(json.dumps({"tag": "v0.6.0", "commit": "c" * 40, "sha256": digest}))
    monkeypatch.setattr(bootstrap, "SOURCE_METADATA_PATH", metadata)
    attempts = []

    def respond(request):
        attempts.append(request.url.host)
        assert not request.url.path.endswith(".json")
        valid = request.url.host == "codeload.github.com" and official_ok
        return httpx.Response(200, content=content if valid else b"damaged")

    client = httpx.AsyncClient
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    cache = tmp_path / "cache"
    distribution = await bootstrap._resolve_source_distribution("v0.6.0", "", cache)
    result = await bootstrap._download_verified_source(distribution, tmp_path / "instance", cache, "", None)
    assert result.ok is official_ok
    assert attempts == ["ghfast.top", "codeload.github.com"]
    if official_ok:
        assert (cache / f"{digest}.zip").read_bytes() == content
    else:
        assert not list(cache.glob("*.zip"))
        assert not (tmp_path / "instance/src").exists()


@pytest.mark.asyncio
async def test_managed_download_retries_one_temporary_failure(tmp_path, monkeypatch):
    tag = "v0.6.0"
    urls = ("https://mirror.example/source.zip", "https://github.com/test/source.zip")
    distribution = bootstrap.SourceDistribution(tag, "c" * 40, "a" * 64, urls)
    attempted = []

    def respond(request):
        attempted.append(request.url.host)
        return httpx.Response(503 if request.url.host == "mirror.example" else 404)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(bootstrap, "SOURCE_RETRY_DELAY", 0)
    result = await bootstrap._download_verified_source(distribution, tmp_path / "instance", tmp_path, "", None)
    assert not result.ok
    assert attempted == ["mirror.example", "github.com", "mirror.example"]
    assert "HTTP 503" in result.detail and "HTTP 404" in result.detail
    assert not list(tmp_path.glob("*.zip"))


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_archive", [True, False])
async def test_missing_metadata_recovers_only_from_official_archive(tmp_path, monkeypatch, valid_archive):
    metadata = tmp_path / "not-generated.json"
    monkeypatch.setattr(bootstrap, "SOURCE_METADATA_PATH", metadata)
    buffer = io.BytesIO(archive())
    with zipfile.ZipFile(buffer, "a") as bundle:
        bundle.comment = b"c" * 40
    content = buffer.getvalue() if valid_archive else b"bad archive"
    attempts = []

    def respond(request):
        attempts.append(request.url.host)
        return httpx.Response(200, content=content)

    client = httpx.AsyncClient
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    cache = tmp_path / "cache"
    if valid_archive:
        distribution = await bootstrap._resolve_source_distribution("v0.6.0", "", cache)
        result = await bootstrap._download_verified_source(distribution, tmp_path / "instance", cache, "", None)
        assert result.ok, result.detail
        assert distribution.commit == "c" * 40
        assert bootstrap.source_matches_release(tmp_path / "instance", "v0.6.0")
        def offline(*args, **kwargs):
            raise AssertionError("官方恢复记录和已验归档应支持离线续装")
        monkeypatch.setattr(bootstrap.httpx, "AsyncClient", offline)
        distribution = await bootstrap._resolve_source_distribution("v0.6.0", "", cache)
        result = await bootstrap._download_verified_source(distribution, tmp_path / "fresh", cache, "", None)
        assert result.ok, result.detail
    else:
        with pytest.raises(zipfile.BadZipFile):
            await bootstrap._resolve_source_distribution("v0.6.0", "", cache)
        assert not list(cache.glob("*.zip"))
    assert attempts == ["codeload.github.com"]
