"""管理客观报告任务、原会话续取和重启后的终态引用。"""
from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from astrbot.api import logger

BACKGROUND_SECONDS = 600
REFERENCE_CAPACITY = 64


class AIDelivery:
    def __init__(self, path: Path, reserve: Callable[[], bool], release: Callable[[], None]):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.reserve = reserve
        self.release = release
        self.tasks: dict[str, asyncio.Task] = {}
        self.closed = False
        self.waiting: set[str] = set()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS ai_reports (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL,
                state TEXT NOT NULL, report_id TEXT, message TEXT NOT NULL DEFAULT '',
                delivered INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, finished REAL)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(ai_reports)")}
            if "finished" not in columns:
                db.execute("ALTER TABLE ai_reports ADD COLUMN finished REAL")
            db.execute("UPDATE ai_reports SET state='interrupted', message='插件已重启，在途结果未确认，请明确要求后再发起新分析。' WHERE state='pending'")
            db.execute("UPDATE ai_reports SET finished=? WHERE state!='pending' AND finished IS NULL", (time.time(),))
            self._prune(db)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _prune(db: sqlite3.Connection) -> None:
        db.execute("""DELETE FROM ai_reports WHERE id IN (
            SELECT id FROM ai_reports WHERE state!='pending' ORDER BY finished DESC, rowid DESC LIMIT -1 OFFSET ?
        )""", (REFERENCE_CAPACITY,))

    async def call(
        self, *, owner: str, kind: str, symbol: str, request_id: str, timeout: float,
        start: Callable[[], Awaitable[dict[str, Any]]], read: Callable[[str], Awaitable[dict[str, Any]]],
        notify: Callable[[str], Awaitable[None]], reread: bool = False,
    ) -> str:
        if self.closed:
            return self._json({"status": "interrupted", "complete": False, "message": "插件正在停用。"})
        with self._db() as db:
            if request_id:
                row = db.execute("SELECT * FROM ai_reports WHERE id=? AND owner=? AND kind=?", (request_id, owner, kind)).fetchone()
                if row is None or (symbol and symbol != row["symbol"]):
                    return self._json({"status": "unavailable", "complete": False, "message": "该任务不属于本会话、工具或标的，或引用已回收。"})
            else:
                row = db.execute("SELECT * FROM ai_reports WHERE owner=? AND kind=? AND symbol=? AND state='pending'", (owner, kind, symbol)).fetchone()
                if row is None:
                    if not self.reserve():
                        return self._json({"status": "busy", "complete": False, "message": "报告任务已满，请稍后再试。"})
                    request_id = secrets.token_urlsafe(24)
                    try:
                        db.execute("INSERT INTO ai_reports(id,owner,kind,symbol,state,created) VALUES(?,?,?,?,'pending',?)",
                                   (request_id, owner, kind, symbol, time.time()))
                    except sqlite3.Error:
                        self.release()
                        raise
                    task = asyncio.create_task(self._run(request_id, start, notify))
                    self.tasks[request_id] = task
                    task.add_done_callback(lambda done, key=request_id: self._finished(key, done))
                else:
                    request_id = row["id"]
        task = self.tasks.get(request_id)
        fresh_report = None
        deadline = asyncio.get_running_loop().time() + max(0.01, timeout)
        if task is not None:
            try:
                fresh_report = await asyncio.wait_for(asyncio.shield(task), timeout=max(0.01, timeout))
            except asyncio.CancelledError:
                self.waiting.add(request_id)
                raise
            except TimeoutError:
                self.waiting.add(request_id)
                return self._json({"status": "pending", "complete": False, "request_id": request_id,
                                   "message": "尚未取得报告。稍后使用原工具携带 request_id 续取，不要重新发起分析或连续轮询。"})
        with self._db() as db:
            row = db.execute("SELECT * FROM ai_reports WHERE id=? AND owner=? AND kind=?", (request_id, owner, kind)).fetchone()
        if row is None:
            return self._json({"status": "unavailable", "complete": False, "message": "任务引用已回收。"})
        result = {"status": row["state"], "complete": False, "request_id": request_id}
        if row["state"] != "ready":
            return self._json({**result, "message": row["message"]})
        if row["delivered"] and not reread:
            return self._json({**result, "report_id": row["report_id"], "content_included": False,
                               "message": "报告已返回，请使用已有上下文。需要重读时传 reread=true。"})
        try:
            if isinstance(fresh_report, dict) and fresh_report.get("report_id") == row["report_id"]:
                report = fresh_report
            else:
                async with asyncio.timeout(max(0.01, deadline - asyncio.get_running_loop().time())):
                    report = await read(row["report_id"])
        except TimeoutError:
            return self._json({**result, "status": "pending", "message": "本轮读取时间已耗尽，稍后携带同一 request_id 续取。"})
        except (OSError, ValueError) as exc:
            logger.warning("客观报告读取失败：%s", type(exc).__name__)
            return self._json({**result, "status": "unavailable", "message": "原报告已清理、损坏或暂时无法读取，请勿使用其他报告代替。"})
        with self._db() as db:
            db.execute("UPDATE ai_reports SET delivered=1 WHERE id=?", (request_id,))
        return self._json({**report, "request_id": request_id, "content_included": True})

    async def _run(self, request_id: str, start: Callable, notify: Callable) -> dict | None:
        state, report_id, message = "failed", None, "分析失败，请明确要求后再重试。"
        try:
            # start 的 HTTP 客户端负责从实际分析请求起计 600 秒。
            report = await start()
            if report.get("status") != "ready" or not report.get("report_id") or report.get("complete") is not True:
                raise ValueError("客观报告响应缺失身份或内容")
            state, report_id, message = "ready", report["report_id"], ""
        except asyncio.CancelledError:
            state, message = "interrupted", "插件已停用，在途结果未确认。"
            raise
        except TimeoutError:
            state, message = "indeterminate", "后台等待已达600秒，结果未确认。请明确要求后再发起新分析。"
        except Exception as exc:  # noqa: BLE001 — 后台工具边界，失败持久化，禁止自动重跑
            logger.warning("客观报告任务失败：%s", type(exc).__name__)
            message = "客观分析未完成，请检查配套服务版本及插件日志。"
        finally:
            try:
                with self._db() as db:
                    db.execute("UPDATE ai_reports SET state=?, report_id=?, message=?, finished=? WHERE id=?", (state, report_id, message, time.time(), request_id))
                    self._prune(db)
            finally:
                self.release()

        # 仅对已向调用方返回 pending 的任务发通知，由前台调用登记。
        waiting = request_id in self.waiting
        self.waiting.discard(request_id)
        if state == "ready" and waiting:
            try:
                await asyncio.wait_for(notify(f"客观报告已就绪，可以继续读取。任务标识 {request_id}"), timeout=5)
            except Exception as exc:  # noqa: BLE001 — 消息投递边界，结果仍可续取
                logger.warning("客观报告完成通知失败：%s", type(exc).__name__)
        return report if state == "ready" else None

    def _finished(self, request_id, task):
        self.tasks.pop(request_id, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error("客观报告任务状态保存失败：%s", type(task.exception()).__name__)

    @staticmethod
    def _json(value: dict) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    async def close(self) -> None:
        self.closed = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
