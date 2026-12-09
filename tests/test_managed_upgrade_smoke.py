"""离线真实 venv/入口程序/HTTP 子进程升级回滚；不等同于 AstrBot 平台验收。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import os
import socket
import zipfile

import httpx
import pytest

bootstrap = importlib.import_module("stock_robot_plugin_test.plugin.runtime.bootstrap")
launcher = importlib.import_module("stock_robot_plugin_test.plugin.runtime.launcher")

pytestmark = pytest.mark.skipif(
    not os.environ.get("STOCK_ROBOT_SMOKE_BUILD_PATH"),
    reason="显式提供已有 setuptools/wheel 路径才运行离线真实环境冒烟",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_failure", ["exit", "version"])
async def test_real_venv_candidate_failure_restores_legacy_http_service(
    tmp_path, monkeypatch, caplog, candidate_failure,
):
    def fixture_archive(version, *, exits=False):
        contents = io.BytesIO()
        with zipfile.ZipFile(contents, "w") as archive:
            archive.writestr("probe/requirements-core.lock.txt", "")
            archive.writestr(
                "probe/pyproject.toml",
                '[build-system]\nrequires=["setuptools", "wheel"]\n'
                'build-backend="setuptools.build_meta"\n'
                '[project]\nname="stock-robot-upgrade-probe"\nversion="0.0.1"\n'
                '[project.scripts]\nstock-robot="probe_cli:main"\n'
                '[tool.setuptools]\npy-modules=["probe_cli"]\n',
            )
            archive.writestr(
                "probe/probe_cli.py",
                "import sys\nfrom http.server import BaseHTTPRequestHandler, HTTPServer\n"
                f"BODY={json.dumps({'status': 'ok', 'version': version}).encode()!r}\n"
                "def main():\n"
                " if '--help' in sys.argv:\n"
                "  print('probe'); return\n"
                f" if {exits!r}:\n"
                "  print('candidate startup failure', flush=True); raise SystemExit(2)\n"
                " class H(BaseHTTPRequestHandler):\n"
                "  def do_GET(self):\n"
                "   self.send_response(200); self.end_headers(); self.wfile.write(BODY)\n"
                " host=sys.argv[sys.argv.index('--host')+1]\n"
                " port=int(sys.argv[sys.argv.index('--port')+1])\n"
                " HTTPServer((host,port),H).serve_forever()\n",
            )
        return contents.getvalue()

    legacy = fixture_archive("0.1.0")
    candidate = fixture_archive("9.9.9", exits=candidate_failure == "exit")
    metadata = tmp_path / "release.json"
    metadata.write_text(json.dumps({"tag": "v0.2.0", "commit": "c" * 40,
                                    "sha256": hashlib.sha256(candidate).hexdigest()}))
    monkeypatch.setattr(bootstrap, "SOURCE_METADATA_PATH", metadata)
    candidate_requests = []

    def respond(request):
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=legacy)
        assert request.url.host == "mirror.example", request.url
        candidate_requests.append(request.url.path)
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json={
                "tag": "v0.2.0", "commit": "c" * 40,
                "sha256": hashlib.sha256(candidate).hexdigest(),
            })
        return httpx.Response(200, content=candidate)

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", lambda **kwargs: client(
        mounts={f"https://{host}": transport for host in ("mirror.example", "codeload.github.com", "github.com")},
        **kwargs,
    ))

    async def offline_runner(cmd, cwd):
        # 只对测试小包复用已有构建后端；真实 venv 与入口脚本由 pip 安装。
        arguments = list(cmd)
        if "install" in arguments:
            arguments += ["--no-index"]
            if "--no-deps" in arguments:
                arguments += ["--no-build-isolation"]
        env = dict(os.environ, PYTHONPATH=os.environ["STOCK_ROBOT_SMOKE_BUILD_PATH"])
        process = await asyncio.create_subprocess_exec(
            *arguments, cwd=cwd, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), 90)
        return process.returncode or 0, output.decode("utf-8", errors="replace")

    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: None)
    instance = tmp_path / "instance"
    result = await bootstrap.ensure_instance(instance, None, "", runner=offline_runner,
                                             expected_release_tag="v0.1.0")
    assert result.ok, result.detail
    (instance / ".stock_robot").mkdir()
    config = instance / ".stock_robot/config.yaml"
    config.write_text("llm: {enabled: false}\n")
    (instance / "reports").mkdir()
    report = instance / "reports/retained.md"
    report.write_text("retained report")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    service = launcher.ServiceLauncher(
        base_url=f"http://127.0.0.1:{port}", archive_url=None, extras="",
        auto_install=True, timeout=15, data_dir=tmp_path,
        runner=offline_runner, managed_release_tag="v0.2.0", published_source=True,
        source_mirror="https://mirror.example",
    )
    try:
        outcome = await service._prepare(allow_install=True)
        assert outcome.ok, outcome.reason
        assert bootstrap.runtime_path(instance) == instance
        assert service._process is not None and service._process.returncode is None
        async with httpx.AsyncClient() as client:
            health = (await client.get(service.base_url + "/health")).json()
        assert health == {"status": "ok", "version": "0.1.0"}
        assert candidate_requests == ["/v0.2.0/stock-robot-v0.2.0.zip"]
        assert config.read_text() == "llm: {enabled: false}\n"
        assert report.read_text() == "retained report"
        assert not list((instance / ".releases").glob("release-*"))
        if candidate_failure == "exit":
            assert "candidate startup failure" in (tmp_path / "service.log").read_text("utf-8")
        else:
            assert any("预期 v0.2.0，实际 9.9.9" in record.message for record in caplog.records)
        assert any("已恢复旧版本" in record.message for record in caplog.records)
    finally:
        await service.stop()
    assert service._process is None
