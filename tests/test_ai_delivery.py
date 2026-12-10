"""客观报告任务的超时、隔离、重读、重启与回收。"""
import asyncio
import json
import sqlite3
import time

import pytest
from stock_robot_plugin_test.plugin.reports.ai_delivery import AIDelivery


@pytest.mark.asyncio
async def test_timeout_reuses_request_and_restores_exact_report_after_restart(tmp_path):
    release = asyncio.Event()
    calls, notices, budget = [], [], []

    async def start():
        calls.append("analyze")
        await release.wait()
        return {"status": "ready", "complete": True, "report_id": "original-A"}

    async def read(report_id):
        assert report_id == "original-A"
        return {"status": "ready", "complete": True, "report_id": report_id, "sections": []}

    async def notify(message):
        notices.append(message)

    def reserve():
        budget.append(1)
        return True

    path = tmp_path / "ai.sqlite3"
    delivery = AIDelivery(path, reserve, lambda: budget.pop())
    options = {"owner": "group-A", "kind": "stock", "symbol": "600519", "timeout": 0.01,
               "start": start, "read": read, "notify": notify}
    first = json.loads(await delivery.call(**options, request_id=""))
    request_id = first["request_id"]
    assert first["status"] == "pending" and not first["complete"]
    second = json.loads(await delivery.call(**options, request_id=""))
    assert second["request_id"] == request_id and calls == ["analyze"] and budget == [1]
    foreign = {**options, "owner": "other"}
    assert json.loads(await delivery.call(**foreign, request_id=request_id))["status"] == "unavailable"
    release.set()
    await asyncio.gather(*list(delivery.tasks.values()))
    assert not budget and len(notices) == 1
    content = json.loads(await delivery.call(**options, request_id=request_id))
    assert content["content_included"] and content["report_id"] == "original-A"
    status = json.loads(await delivery.call(**options, request_id=request_id))
    assert not status["content_included"] and "sections" not in status
    await delivery.close()
    restored = AIDelivery(path, reserve, lambda: budget.pop())
    content = json.loads(await restored.call(**options, request_id=request_id, reread=True))
    assert content["report_id"] == "original-A" and content["content_included"]
    assert calls == ["analyze"]
    await restored.close()


@pytest.mark.asyncio
async def test_busy_interrupted_and_prune_never_restart_analysis(tmp_path):
    async def unexpected(*_):
        pytest.fail("状态查询不能重跑分析")

    async def notice(_):
        return None

    path = tmp_path / "ai.sqlite3"
    delivery = AIDelivery(path, lambda: False, lambda: None)
    options = {"owner": "owner", "kind": "gold", "symbol": "GOLD", "timeout": 0.01,
               "start": unexpected, "read": unexpected, "notify": notice}
    assert json.loads(await delivery.call(**options, request_id=""))["status"] == "busy"
    await delivery.close()
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO ai_reports(id,owner,kind,symbol,state,created) VALUES(?, 'owner','gold','GOLD','ready',?)",
                       [(str(i), i) for i in range(66)])
        db.execute("INSERT INTO ai_reports(id,owner,kind,symbol,state,created) VALUES('running','owner','gold','GOLD','pending',100)")
    delivery = AIDelivery(path, lambda: False, lambda: None)
    assert json.loads(await delivery.call(**options, request_id="running"))["status"] == "interrupted"
    assert json.loads(await delivery.call(**options, request_id="0"))["status"] == "unavailable"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM ai_reports").fetchone()[0] == 64
    await delivery.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), OSError("network")])
async def test_terminal_failures_do_not_read_another_report(tmp_path, failure):
    async def start():
        raise failure

    async def read(_):
        pytest.fail("失败不能读取其他报告")

    async def notify(_):
        pytest.fail("失败不能通知成功")

    budget = [1]
    delivery = AIDelivery(tmp_path / "ai.sqlite3", lambda: True, lambda: budget.pop())
    result = json.loads(await delivery.call(owner="owner", kind="index", symbol="N225", request_id="",
                                           timeout=1, start=start, read=read, notify=notify))
    assert result["status"] == ("indeterminate" if isinstance(failure, TimeoutError) else "failed")
    assert not budget and not result["complete"]
    await delivery.close()


@pytest.mark.asyncio
async def test_cancelled_foreground_notifies_and_recent_finish_survives_pruning(tmp_path):
    ready = asyncio.Event()
    notices = []
    budget = []
    path = tmp_path / "ai.sqlite3"

    def reserve():
        budget.append(1)
        return True

    async def start():
        await ready.wait()
        return {"status": "ready", "complete": True, "report_id": "long-report"}

    async def read(_):
        pytest.fail("首次结果应直接取原响应")

    async def notify(message):
        notices.append(message)

    delivery = AIDelivery(path, reserve, lambda: budget.pop())
    task = asyncio.create_task(delivery.call(owner="owner", kind="stock", symbol="AAPL", request_id="",
                                            timeout=10, start=start, read=read, notify=notify))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    request_id = next(iter(delivery.tasks))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE ai_reports SET created=0 WHERE id=?", (request_id,))
        db.executemany("INSERT INTO ai_reports(id,owner,kind,symbol,state,created,finished) VALUES(?, 'owner','stock','AAPL','ready',?,?)",
                       [(str(i), time.time(), time.time() - 1) for i in range(64)])
    ready.set()
    await asyncio.gather(*list(delivery.tasks.values()))
    assert len(notices) == 1 and request_id in notices[0] and not budget
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT state FROM ai_reports WHERE id=?", (request_id,)).fetchone()
        assert row[0] == "ready"
        assert db.execute("SELECT COUNT(*) FROM ai_reports").fetchone()[0] == 64
    await delivery.close()
