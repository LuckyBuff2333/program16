"""ADP 表内批次号与按批次重算总耗时测试（离线，不触网）。"""
from datetime import datetime

from src.clients import feishu_client
from src.services import adp_ops


def _stub_feishu(monkeypatch, records, calls):
    def _list(app_token, table_id, *args, **kwargs):
        calls["list"] = calls.get("list", 0) + 1
        return records

    def _update(app_token, table_id, updates, *args, **kwargs):
        calls.setdefault("updates", []).extend(updates)
        return {"records": []}

    monkeypatch.setattr(feishu_client, "list_bitable_records", _list)
    monkeypatch.setattr(feishu_client, "list_bitable_fields", lambda *a, **k: [
        {"field_name": "总耗时(分)"}, {"field_name": "批次总耗时"}, {"field_name": "批次号"}])
    monkeypatch.setattr(feishu_client, "update_bitable_records", _update)


def test_next_table_batch_no_uses_date_and_max_sequence(monkeypatch):
    """同一天按表内已有最大序号递增，日期变化后从 01 开始。"""
    records = [
        {"fields": {"批次号": "1223-01"}},
        {"fields": {"批次号": "1223-02"}},
        {"fields": {"批次号": "1222-09"}},
    ]
    calls = {}
    _stub_feishu(monkeypatch, records, calls)
    assert adp_ops.next_adp_table_batch_no("app", "tbl", datetime(2026, 12, 23)) == "1223-03"
    assert adp_ops.next_adp_table_batch_no("app", "tbl", datetime(2026, 12, 24)) == "1224-01"


def test_table_total_sums_batches_and_excludes_failed(monkeypatch):
    """总耗时按批次墙钟求和，分析失败/无法分析记录不参与。"""
    records = [
        {"record_id": "r1", "fields": {"批次号": "1223-01", "完成状态": "完成",
                                         "start_time": "2026-12-23 10:00:00", "end_time": "2026-12-23 10:30:00"}},
        {"record_id": "r2", "fields": {"批次号": "1223-01", "完成状态": "分析失败",
                                         "start_time": "2026-12-23 09:00:00", "end_time": "2026-12-23 11:00:00"}},
        {"record_id": "r3", "fields": {"批次号": "1223-02", "完成状态": "降级完成",
                                         "start_time": "2026-12-23 12:00:00", "end_time": "2026-12-23 12:20:00"}},
        {"record_id": "r4", "fields": {"批次号": "1223-02", "完成状态": "无法分析",
                                         "start_time": "2026-12-23 11:00:00", "end_time": "2026-12-23 13:00:00"}},
    ]
    calls = {}
    _stub_feishu(monkeypatch, records, calls)
    total = adp_ops.recompute_adp_table_total("app", "tbl", records)
    assert total == 50.0
    assert {u["fields"]["总耗时(分)"] for u in calls["updates"]} == {"50.0"}
    assert {u["fields"]["批次总耗时"] for u in calls["updates"]} == {"30.0", "20.0"}
    assert len(calls["updates"]) == 4


def test_table_total_without_batch_no_does_not_write(monkeypatch):
    """历史表没有批次号时不重算、不覆盖已有总耗时。"""
    records = [{"record_id": "r1", "fields": {"总耗时(分)": "12.0"}}]
    calls = {}
    _stub_feishu(monkeypatch, records, calls)
    assert adp_ops.recompute_adp_table_total("app", "tbl", records) == 0.0
    assert calls.get("updates") is None
