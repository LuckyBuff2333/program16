# -*- coding: utf-8 -*-
import asyncio
import json

import src.api.routes.testing as testing
from src.clients import feishu_client


class _FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_batch_quality_assess_uses_field_search(monkeypatch):
    """兼容旧调用时按 Jira 字段索引查询，避免全量扫描数据沉淀表"""
    called = {}

    def _search(app_token, table_id, field_name, values, field_names=None, timeout=30, max_workers=4):
        called.update({
            "app_token": app_token, "table_id": table_id, "field_name": field_name,
            "values": values, "field_names": field_names,
        })
        return [
            {"record_id": "rec1", "fields": {
                "jira号": "VCU-1", "分析开始时间": "2026-12-24 01:00:00", "分析问题时间": "",
            }},
            {"record_id": "rec2", "fields": {
                "jira号": "VCU-2", "分析开始时间": "2026-12-24 02:00:00", "分析问题时间": "2026-12-24 02:00:00",
            }},
        ]

    updates = []

    def _update(app_token, table_id, records):
        updates.extend(records)

    monkeypatch.setattr(testing, "load_config", lambda: {
        "feishu_bitable": {"app_token": "app-token", "table_id": "table-id"}
    })
    monkeypatch.setattr(feishu_client, "search_bitable_records_by_field", _search)
    monkeypatch.setattr(feishu_client, "update_bitable_records", _update)

    resp = asyncio.run(testing.test_batch_quality_assess(
        _FakeRequest({"bugids": ["VCU-1", "VCU-2"], "doc_created_time": "2026-12-24 03:00:00"})
    ))
    body = json.loads(resp.body)
    assert body["data"]["assessment"]["total"] == 2
    assert body["data"]["assessment"]["missing_count"] == 1
    assert body["data"]["assessment"]["backfilled"] == 1
    assert called["field_name"] == "jira号"
    assert set(called["values"]) == {"VCU-1", "VCU-2"}
    assert set(called["field_names"]) == {"jira号", "分析开始时间", "分析问题时间"}
    assert updates == [{"record_id": "rec1", "fields": {"分析问题时间": "2026-12-24 03:00:00"}}]


def test_batch_quality_assess_uses_frontend_rows_without_query(monkeypatch):
    """前端已加载批次数据时直接评估，不再重复查询数据沉淀表"""
    def _unexpected_search(*args, **kwargs):
        raise AssertionError("不应再次查询数据沉淀表")

    updates = []

    def _update(app_token, table_id, records):
        updates.extend(records)

    monkeypatch.setattr(testing, "load_config", lambda: {
        "feishu_bitable": {"app_token": "app-token", "table_id": "table-id"}
    })
    monkeypatch.setattr(feishu_client, "search_bitable_records_by_field", _unexpected_search)
    monkeypatch.setattr(feishu_client, "update_bitable_records", _update)
    rows = [
        {"jira号": "VCU-1", "_record_id": "rec1", "分析开始时间": "2026-12-24 01:00:00", "分析问题时间": ""},
        {"jira号": "VCU-2", "_record_id": "rec2", "分析开始时间": "2026-12-24 02:00:00", "分析问题时间": "2026-12-24 02:00:00"},
        {"jira号": "VCU-3", "_record_id": "", "分析开始时间": "", "分析问题时间": ""},
    ]
    resp = asyncio.run(testing.test_batch_quality_assess(
        _FakeRequest({
            "bugids": ["VCU-1", "VCU-2", "VCU-3"], "rows": rows,
            "doc_created_time": "2026-12-24 03:00:00",
        })
    ))
    body = json.loads(resp.body)
    assessment = body["data"]["assessment"]
    assert assessment["total"] == 3
    assert assessment["missing_count"] == 1
    assert assessment["backfilled"] == 1
    assert assessment["latest_done"] == "2026-12-24 02:00:00"
    assert updates == [{"record_id": "rec1", "fields": {"分析问题时间": "2026-12-24 03:00:00"}}]
