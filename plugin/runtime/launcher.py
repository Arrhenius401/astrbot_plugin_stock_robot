"""独立分析服务的单任务准备和自有进程生命周期。"""

from __future__ import annotations

import asyncio
import codecs
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO
from urllib.parse import urlsplit

import httpx
import yaml
from astrbot.api import logger

from ..disk_support import FileLock, RotatingLog
from .bootstrap import (
    INSTALL_TIMEOUT_SECONDS,
    InstallProgress,
    Runner,
    StepResult,
    confirm_runtime,
    ensure_instance,
    instance_ready,
    prune_legacy_runtime,
    prune_runtimes,
    reap_process,
    redact,
    rollback_runtime,
    runtime_path,
    runtime_pending,
    source_matches_release,
    source_release_tag,
    spawn_process,
    venv_launcher,
    write_config,
)

State = Literal["idle", "starting", "ready", "failed", "stopped"]


@dataclass(frozen=True)
class ReadyOutcome:
    ok: bool
    reason: str = ""
    pending: bool = False


async def probe_health(base_url: str) -> bool:
    """仅接受分析服务的结构化健康响应。"""
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(f"{base_url.rstrip('/')}/health")
        payload = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


async def probe_service_version(base_url: str) -> str | None:
    """读取真实健康版本；无法确认版本时不视作绑定版本。"""
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(f"{base_url.rstrip('/')}/health")
        payload = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    version = payload.get("version")
    return version.strip() if isinstance(version, str) and version.strip() else None


class ServiceLauncher:
    def __init__(
        self,
        base_url: str,
        archive_url: str | None,
        extras: str,
        auto_install: bool,
        timeout: float,
        data_dir: Path,
        llm: dict[str, Any] | None = None,
        runner: Runner | None = None,
        llm_loader: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        install_timeout: float = INSTALL_TIMEOUT_SECONDS,
        package_index_url: str = "",
        progress: InstallProgress | None = None,
        managed_release_tag: str | None = None,
        published_source: bool = False,
        source_mirror: str = "",
        settings_sync: Callable[[Path], Any] | None = None,
    ):
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("base_url 必须是有效 HTTP/HTTPS 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("base_url 不能包含认证信息、查询串或片段")
        self._host = parsed.hostname
        self._port = (
            parsed.port
            if parsed.port is not None
            else (443 if parsed.scheme == "https" else 80)
        )
        if not 1 <= self._port <= 65535:
            raise ValueError("服务端口必须位于 1 到 65535")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("启动等待上限必须大于 0")
        if not math.isfinite(install_timeout) or install_timeout <= 0:
            raise ValueError("install_timeout_seconds 必须为大于 0 的有限秒数")
        if package_index_url:
            index = urlsplit(package_index_url)
            if index.scheme not in {"http", "https"} or not index.hostname:
                raise ValueError("package_index_url 必须是有效 HTTP/HTTPS 包源地址")
        self._can_start = (
            parsed.scheme == "http"
            and self._host in {"localhost", "127.0.0.1", "::1"}
            and parsed.path in {"", "/"}
        )
        self.base_url = base_url.rstrip("/")
        self.archive_url = archive_url
        self.extras = extras
        self.auto_install = auto_install
        self.timeout = timeout
        self.install_timeout = install_timeout
        self.package_index_url = package_index_url
        self.progress = progress or InstallProgress(data_dir / "service.log")
        self.managed_release_tag = managed_release_tag
        self.published_source = published_source
        self.source_mirror = source_mirror
        self._settings_sync = settings_sync
        self.data_dir = data_dir
        self.instance = data_dir / "instance"
        self._llm = llm
        self._llm_loader = llm_loader
        self._runner = runner
        self._task: asyncio.Task[ReadyOutcome] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._log: TextIO | None = None
        self._log_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._state: State = "idle"
        self._failure_outcome: ReadyOutcome | None = None
        self._stop_lock = asyncio.Lock()
        self._service_lock = FileLock(data_dir / "managed-service.lock")

    @property
    def owns_process(self) -> bool:
        """网页管理只连接本启动器持有的存活进程。"""
        return self._process is not None and self._process.returncode is None

    @property
    def state(self) -> State:
        return self._state

    def _get_or_create_task(
        self, allow_install: bool
    ) -> asyncio.Task[ReadyOutcome] | None:
        """同一事件循环内，无 await 的区段保证只创建一个准备任务。"""
        if self._stopped:
            return None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._prepare(allow_install))
            self._task.add_done_callback(self._observe_task)
        return self._task

    def start_background(self) -> None:
        self._get_or_create_task(allow_install=True)

    @staticmethod
    def _observe_task(task: asyncio.Task[ReadyOutcome]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("服务准备任务异常：%s", type(error).__name__)

    async def ensure_ready(self, *, wait_timeout: float) -> ReadyOutcome:
        if self._stopped:
            return ReadyOutcome(False, "插件已停用")
        if wait_timeout <= 0:
            return ReadyOutcome(False, "本次工具调用没有剩余等待时间")
        task = self._get_or_create_task(allow_install=False)
        if task is None:
            return ReadyOutcome(False, "插件已停用")
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=wait_timeout)
        except TimeoutError:
            return ReadyOutcome(
                False,
                f"{self.progress.describe()}；本次等待结束，后台继续准备，请稍后再试；详见 service.log",
                pending=True,
            )

    def _failure(self, reason: str, *, timed_out: bool = False) -> ReadyOutcome:
        message = redact(reason)
        # 安装总时限的诊断在中断时已经冻结。
        if not timed_out:
            if self.progress.stage:
                message = f"{self.progress.describe()}；{message}"
            if self.progress.stage == 1:
                message += (
                    "；请检查源码发布清单、下载源与网络后重载；详见插件日志和 service.log"
                )
            elif self.progress.stage == 3:
                message += (
                    "；请检查 package_index_url 和安装输出后重载；详见 service.log"
                )
            else:
                message += "；详见插件日志和 service.log"
        if not self._stopped:
            self._state = "failed"
        logger.warning("服务未就绪：%s", message)
        self._failure_outcome = ReadyOutcome(False, message)
        return self._failure_outcome

    async def _cleanup_runtimes(self, *, legacy: bool) -> None:
        """删除未使用的自举目录；拿不到服务锁时跳过，避免删除他实例候选。"""
        if not self._can_start or not self.auto_install:
            return
        try:
            if self._stopped or runtime_pending(self.instance):
                return
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("活动版本指针无效，跳过旧版本清理：%s", type(exc).__name__)
            return
        acquired = False
        if self._service_lock.file is None:
            if not self._service_lock.acquire():
                logger.debug("另一个插件实例正在准备服务，跳过旧版本清理")
                return
            acquired = True
        try:
            # 等待锁期间指针可能变化，持锁后再次确认；健康复用不能确认未知候选。
            if self._stopped or runtime_pending(self.instance):
                return
            confirm_runtime(self.instance, drop_previous=True)
            if legacy:
                await asyncio.to_thread(prune_legacy_runtime, self.instance)
            await asyncio.to_thread(prune_runtimes, self.instance)
        except Exception as exc:  # noqa: BLE001 — 清理失败不阻止服务启动
            logger.warning("旧版本目录清理失败：%s", type(exc).__name__)
        finally:
            if acquired:
                self._service_lock.close()

    async def _load_llm(self) -> dict[str, Any] | None:
        if self._llm_loader is None:
            return self._llm
        try:
            async with asyncio.timeout(10):
                while True:
                    value = await self._llm_loader()
                    if value is not None:
                        return value
                    await asyncio.sleep(0.25)
        except TimeoutError:
            logger.warning("默认模型未在限时内就绪，将创建降级配置")
        except Exception as exc:  # noqa: BLE001 — 隔离第三方供应商配置接口
            logger.warning("读取默认模型失败：%s", type(exc).__name__)
        return None

    async def _configure(self, allow_install: bool) -> StepResult:
        path = self.instance / ".stock_robot" / "config.yaml"
        if not path.is_file():
            if not allow_install:
                return StepResult(False, "配置文件缺失，请重载插件准备首次配置")
            result = write_config(self.instance, await self._load_llm(), self._port)
            if not result.ok:
                return result
            if result.detail:
                logger.warning("%s；配置地址：%s", result.detail, self.base_url)
        try:
            config = yaml.safe_load(path.read_text("utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            return StepResult(
                False, f"配置文件无法解析，请修复原文件（{type(exc).__name__}）"
            )
        if not isinstance(config, dict):
            return StepResult(False, "配置文件必须为 YAML 对象，请修复原文件")
        for key in ("llm", "api"):
            if key in config and not isinstance(config[key], dict):
                return StepResult(False, f"配置文件 {key} 必须为对象，请修复原文件")
        if self._settings_sync is not None:
            try:
                await asyncio.to_thread(self._settings_sync, self.instance)
            except Exception as exc:  # noqa: BLE001 — 同步失败不阻止服务启动
                logger.warning("服务设置同步失败：%s", type(exc).__name__)
        return StepResult(True)

    async def _prepare(self, allow_install: bool) -> ReadyOutcome:
        heartbeat: asyncio.Task[None] | None = None
        original_runtime = self.instance
        keep_running = False
        if allow_install:
            self._failure_outcome = None
            self.progress.reset()
        try:
            original_runtime = runtime_path(self.instance)
            if self._stopped:
                return ReadyOutcome(False, "插件已停用")
            if await probe_health(self.base_url):
                reusable = True
                if self.managed_release_tag is not None and self.archive_url is None:
                    expected = self.managed_release_tag.removeprefix("v")
                    actual = await probe_service_version(self.base_url)
                    if actual != expected:
                        if actual is None or self._process is None or self._process.returncode is not None:
                            return self._failure(
                                f"当前分析服务版本为 {actual or '未知'}，插件绑定要求 {expected}；"
                                "未复用或终止来源未确认的服务，请停止旧服务后重载插件。"
                            )
                        # 请求路径沿用已就绪的自建旧版，允许安装时才停止它并尝试升级。
                        if allow_install:
                            logger.warning("自建服务版本 %s 与绑定 %s 不一致，准备升级", actual, expected)
                            keep_running = (
                                self.published_source
                                and instance_ready(self.instance, self.extras)
                                and source_matches_release(self.instance, f"v{actual}")
                            )
                            if not keep_running:
                                await self._cleanup_process()
                            reusable = False
                if reusable:
                    self._state = "ready"
                    self._failure_outcome = None
                    await self._cleanup_runtimes(legacy=False)
                    return ReadyOutcome(True)
            if not self._can_start or not self.auto_install:
                return self._failure(
                    "分析服务未启动，此地址或配置仅允许复用正在运行的服务"
                )
            if self._service_lock.file is None and not self._service_lock.acquire():
                return self._failure("另一插件实例正在准备或运行此服务，请等待其退出")
            original_runtime = runtime_path(self.instance)
            if self._process is not None and not keep_running:
                if self._process.returncode is None:
                    return self._failure("自建进程仍运行，健康探测失败")
                await self._cleanup_process()
            self._state = "starting"
            heartbeat = asyncio.create_task(self._report_progress())
            managed_release = self.managed_release_tag is not None and self.archive_url is None
            needs_upgrade = (
                managed_release
                and instance_ready(self.instance, self.extras)
                and not source_matches_release(self.instance, self.managed_release_tag)
            )
            if not instance_ready(self.instance, self.extras) or needs_upgrade:
                if not allow_install:
                    if self._failure_outcome is not None:
                        self._state = "failed"
                        logger.warning("服务未就绪：%s", self._failure_outcome.reason)
                        return self._failure_outcome
                    return self._failure("安装尚未完成，请重载插件")
                if self._runner is None:
                    return self._failure("未配置安装命令执行器")
                result = await ensure_instance(
                    self.instance,
                    self.archive_url,
                    self.extras,
                    runner=self._runner,
                    install_timeout=self.install_timeout,
                    package_index_url=self.package_index_url,
                    progress=self.progress,
                    expected_release_tag=(self.managed_release_tag if managed_release else None),
                    **({"published_source": True, "source_mirror": self.source_mirror}
                       if self.published_source and managed_release else {}),
                )
                if not result.ok:
                    if not needs_upgrade:
                        return self._failure(result.detail, timed_out=result.timed_out)
                    logger.warning("升级准备失败，将继续使用旧版本：%s", result.detail)
                    if keep_running:
                        self._state = "ready"
                        return ReadyOutcome(True)
            else:
                self.progress.emit("已复用安装环境，正在准备启动分析服务")
            self.progress.enter(4, "检查程序与配置")
            result = await self._configure(allow_install)
            if not result.ok:
                if runtime_pending(self.instance):
                    rollback_runtime(self.instance)
                if keep_running:
                    logger.warning("升级配置校验失败，继续使用已运行的旧版本：%s", result.detail)
                    self._state = "ready"
                    return ReadyOutcome(True)
                return self._failure(result.detail)
            if self._stopped:
                return ReadyOutcome(False, "插件已停用")
            if keep_running:
                await self._cleanup_process()
            self.progress.enter(5, "启动服务")
            startup_started = asyncio.get_running_loop().time()
            outcome = await self._start()
            if (
                not outcome.ok
                and (runtime_path(self.instance) != original_runtime or runtime_pending(self.instance))
                and rollback_runtime(self.instance)
            ):
                logger.warning("新版本健康检查失败，已恢复旧版本")
                if not self.published_source or instance_ready(self.instance, self.extras):
                    outcome = await self._start()
            if outcome.ok:
                try:
                    confirm_runtime(self.instance, drop_previous=True)
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning(
                        "活动版本确认失败，保留回滚指针：%s", type(exc).__name__
                    )
                else:
                    await self._cleanup_runtimes(legacy=True)
                duration = asyncio.get_running_loop().time() - startup_started
                self.progress.emit(f"分析服务已就绪，启动耗时 {duration:.1f} 秒")
            return outcome
        except asyncio.CancelledError:
            if self._service_lock.file is not None and (
                runtime_path(self.instance) != original_runtime or runtime_pending(self.instance)
            ):
                rollback_runtime(self.instance)
                logger.info("升级被中断，已恢复旧版本指针")
            raise
        except Exception as exc:  # noqa: BLE001 — 服务准备隔离边界，后台失败转为可见诊断
            if self._service_lock.file is not None and runtime_pending(self.instance):
                await self._cleanup_process()
                if rollback_runtime(self.instance):
                    logger.warning("候选启动异常，已恢复旧版本：%s", type(exc).__name__)
                    if not self.published_source or instance_ready(self.instance, self.extras):
                        return await self._start()
            return self._failure(
                f"服务准备失败：{type(exc).__name__}：{redact(str(exc))}"
            )
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    pass

    async def _report_progress(self) -> None:
        while True:
            await asyncio.sleep(30)
            self.progress.heartbeat()

    async def _cleanup_process(self) -> None:
        """只使用保存的句柄；退出未确认时保留所有权供再次清理。"""
        proc = self._process
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    logger.debug("自建服务已退出")
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), 5)
            else:
                await proc.wait()
            # 父进程先退出时，仍需回收封装持有的子进程树所有权。
            await reap_process(proc)
            self._process = None
        if self._log_task is not None:
            try:
                await asyncio.wait_for(self._log_task, 5)
            except TimeoutError:
                logger.warning("服务日志读取未及时结束，已取消日志任务")
            except OSError as exc:
                logger.warning("服务日志写入失败：%s", type(exc).__name__)
            finally:
                self._log_task = None
        if self._log is not None:
            self._log.close()
            self._log = None

    async def _pump_log(self, reader: asyncio.StreamReader, output: TextIO) -> None:
        """分块读取完整行再脱敏；过长行整行略去，避免凭据跨块漏出。"""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        dropping = False
        write_failed = False

        def write_line(line: str) -> None:
            nonlocal write_failed
            if write_failed:
                return
            try:
                self.progress.record(line)
                output.write(line + "\n")
                output.flush()
            except OSError as exc:
                # 写盘失败仍持续排空管道，避免子进程因 stdout 堵塞无法退出。
                write_failed = True
                logger.error("服务日志写入失败：%s", type(exc).__name__)

        def consume(text: str) -> None:
            nonlocal pending, dropping
            segments = text.split("\n")
            for index, segment in enumerate(segments):
                if not dropping:
                    pending += segment
                    if len(pending) > 8192:
                        pending = ""
                        dropping = True
                if index < len(segments) - 1:
                    write_line(
                        "[过长服务日志行已略去]" if dropping else redact(pending)
                    )
                    pending = ""
                    dropping = False

        while chunk := await reader.read(4096):
            consume(decoder.decode(chunk))
        consume(decoder.decode(b"", final=True))
        if dropping or pending:
            write_line("[过长服务日志行已略去]" if dropping else redact(pending))

    def _register_process(self, proc: asyncio.subprocess.Process) -> None:
        """取得创建结果后立即登记消费者，取消创建也走相同清理路径。"""
        self._process = proc
        if proc.stdout is None or self._log is None:
            raise RuntimeError("自建服务缺少日志管道")
        self._log_task = asyncio.create_task(self._pump_log(proc.stdout, self._log))
        self._log_task.add_done_callback(self._observe_log_task)

    @staticmethod
    def _observe_log_task(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("服务日志任务异常：%s", type(error).__name__)

    async def _start(self) -> ReadyOutcome:
        expected_tag = source_release_tag(self.instance) if self.published_source else None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._log = RotatingLog(self.data_dir / "service.log")
        creation = asyncio.create_task(
            spawn_process(
                str(venv_launcher(self.instance)),
                "run",
                "--host",
                self._host,
                "--port",
                str(self._port),
                cwd=self.instance,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        )
        try:
            try:
                proc = await asyncio.shield(creation)
            except asyncio.CancelledError:
                self._register_process(await creation)
                await self._cleanup_process()
                raise
            self._register_process(proc)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout
            while True:
                if proc.returncode is not None:
                    await self._cleanup_process()
                    return self._failure(
                        f"分析服务提前退出（退出码 {proc.returncode}）"
                    )
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await self._cleanup_process()
                    return self._failure(
                        f"分析服务启动超时（{self.timeout:g} 秒）"
                    )
                try:
                    healthy = await asyncio.wait_for(
                        probe_health(self.base_url), remaining
                    )
                except TimeoutError:
                    healthy = False
                if healthy:
                    if expected_tag is not None:
                        remaining = deadline - loop.time()
                        try:
                            actual = await asyncio.wait_for(probe_service_version(self.base_url), remaining)
                        except TimeoutError:
                            actual = None
                        if actual != expected_tag.removeprefix("v"):
                            await self._cleanup_process()
                            return self._failure(
                                f"分析服务版本检查失败：预期 {expected_tag}，实际 {actual or '未知'}"
                            )
                    self._state = "ready"
                    self._failure_outcome = None
                    return ReadyOutcome(True)
                await asyncio.sleep(min(0.2, max(0, deadline - loop.time())))
        except BaseException:  # 包括取消在内均先回收，随后原样传播
            await self._cleanup_process()
            raise

    async def stop(self) -> None:
        async with self._stop_lock:
            self._stopped = True
            self._state = "stopped"
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    logger.debug("已取消服务准备任务")
            await self._cleanup_process()
            self._service_lock.close()
