"""ADP 表格查找执行：并行数（动态队列大小）单测（离线，不触网）

口径：
- 前端传入 batch_size 即并行数，后端按该值建立动态队列（一个完成立即补位）
- 未传时默认 6；上限 20；非法值回退 6；小于 1 归一为 1
"""
import asyncio
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.requests import Request

from src.api.routes import testing as testing_routes
from src.clients import feishu_client, jira_client
from src.services import adp_ops


def _make_request(payload):
    """构造一个可读取 JSON body 的 POST Request"""
    body = json.dumps(payload).encode("utf-8")
    scope = {
        "type": "http", "method": "POST", "path": "/api/test/adp_lookup",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"", "app": None,
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _stub_env(monkeypatch, task_delay=0.15, sync_sink=None):
    """打桩外部依赖：表格读取、Jira 补全、ADP 分析、写回、批次记录与总耗时"""
    monkeypatch.setattr(feishu_client, "list_bitable_records",
                        lambda *a, **k: [])
    monkeypatch.setattr(feishu_client, "update_bitable_records",
                        lambda *a, **k: {"records": []})
    monkeypatch.setattr(jira_client, "fetch_issue",
                        lambda *a, **k: {"fields": {"summary": "desc"}})
    # 批次记录会真实上传飞书文件，单测必须打桩
    monkeypatch.setattr(adp_ops, "save_adp_batch_log", lambda *a, **k: {})
    # 总耗时累加统一走 apply_adp_batch_total，在这里拦下来只记录不落库
    monkeypatch.setattr(adp_ops, "apply_adp_batch_total",
                        sync_sink or (lambda app_token, table_id, batch_minutes,
                                      batch_has_success: 0.0))

    state = {"active": 0, "max_active": 0, "done": 0}
    lock = threading.Lock()

    def _fake_run_adp(bugid, desc, tt, *a, **k):
        with lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            time.sleep(task_delay)
            with lock:
                state["done"] += 1
            return {
                "ok": True, "jira_key": bugid, "attachment_count": 1,
                "results": {"完成状态": "完成", "agent分析的问题模块": "模块",
                            "置信度": "高", "_report_file_token": "tok",
                            "耗时(分)": 1.0},
            }
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(adp_ops, "run_adp_single", _fake_run_adp)
    return state


def _collect_events(payload, monkeypatch, task_delay=0.15, sync_sink=None):
    """执行一次查找流程，返回 (SSE 事件列表, 并发状态)"""
    state = _stub_env(monkeypatch, task_delay, sync_sink)

    async def _run():
        resp = await testing_routes.test_adp_lookup(_make_request(payload))
        events = []
        async for chunk in resp.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            for line in text.split("\n"):
                if not line.startswith("data: "):
                    continue
                try:
                    events.append(json.loads(line[6:]))
                except json.JSONDecodeError:
                    pass
        return events

    events = asyncio.new_event_loop().run_until_complete(_run())
    return events, state


def _start_event(events):
    for e in events:
        if e.get("type") == "start":
            return e
    return {}


def test_parallel_size_passed_to_backend(monkeypatch):
    """前端设置的并行数原样传给后端，并真正作为动态队列大小生效"""
    events, state = _collect_events(
        {"bugids": ["VCU-1", "VCU-2", "VCU-3"], "batch_size": 3}, monkeypatch)
    assert _start_event(events).get("batch_size") == 3
    # 3 个任务并行执行时，并发峰值应达到 3（说明按设置的并行数铺开）
    assert state["max_active"] == 3
    assert state["done"] == 3


def test_parallel_size_one_is_serial(monkeypatch):
    """并行数为 1 时退化为串行"""
    events, state = _collect_events(
        {"bugids": ["VCU-1", "VCU-2"], "batch_size": 1}, monkeypatch)
    assert _start_event(events).get("batch_size") == 1
    assert state["max_active"] == 1


def test_default_parallel_size_is_six(monkeypatch):
    """未传 batch_size 时默认 6"""
    events, _ = _collect_events({"bugids": ["VCU-1"]}, monkeypatch)
    assert _start_event(events).get("batch_size") == 6


def test_parallel_size_clamped_to_max(monkeypatch):
    """超过上限时按 20 归一，防止误设打爆平台"""
    events, _ = _collect_events(
        {"bugids": ["VCU-1"], "batch_size": 999}, monkeypatch)
    assert _start_event(events).get("batch_size") == 20


def test_parallel_size_invalid_fallback(monkeypatch):
    """非法值回退默认 6，0 视为未设置走默认，负数归一为 1"""
    events, _ = _collect_events(
        {"bugids": ["VCU-1"], "batch_size": "abc"}, monkeypatch)
    assert _start_event(events).get("batch_size") == 6

    events, _ = _collect_events(
        {"bugids": ["VCU-1"], "batch_size": 0}, monkeypatch)
    assert _start_event(events).get("batch_size") == 6

    events, _ = _collect_events(
        {"bugids": ["VCU-1"], "batch_size": -3}, monkeypatch)
    assert _start_event(events).get("batch_size") == 1


def test_total_sync_touches_only_selected_table(monkeypatch):
    """总耗时只累加本次选中的表，不读取、不修改主表或其它子表"""
    synced = []
    _collect_events(
        {"bugids": ["VCU-1", "VCU-2"], "batch_size": 2}, monkeypatch,
        sync_sink=lambda app_token, table_id, batch_minutes, batch_has_success:
            synced.append((table_id, batch_minutes)) or 0.0)
    selected = adp_ops._get_adp_cfg()["bitable_table_id"]
    assert synced, "应累加当前表的总耗时"
    assert {t for t, _ in synced} == {selected}
