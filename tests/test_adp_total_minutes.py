"""ADP 总耗时口径单测（离线，不触网）

口径：总耗时(分) = 表内当前总耗时 + 本批次实际耗时
其中本批次实际耗时 = 批次内最早 start_time ~ 最晚 end_time 的差值（批次墙钟）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clients import feishu_client
from src.services import adp_ops


def _stub_feishu(monkeypatch, records, calls):
    """打桩飞书表格接口：记录 list/update 调用"""
    def _list(app_token, table_id, *args, **kwargs):
        calls["list"] = calls.get("list", 0) + 1
        return records

    def _update(app_token, table_id, updates, *args, **kwargs):
        calls.setdefault("updates", []).extend(updates)
        return {"records": []}

    monkeypatch.setattr(feishu_client, "list_bitable_records", _list)
    monkeypatch.setattr(feishu_client, "update_bitable_records", _update)


def test_batch_wall_uses_earliest_start_and_latest_end():
    """批次实际耗时 = 批次内最早 start_time ~ 最晚 end_time 的差值"""
    results = [
        {"start_time": "2026-11-19 13:15:58", "end_time": "2026-11-19 13:54:00"},
        {"start_time": "2026-11-19 13:16:10", "end_time": "2026-11-19 13:54:26"},
        {"start_time": "2026-11-19 13:20:00", "end_time": "2026-11-19 13:40:00"},
    ]
    # 13:15:58 → 13:54:26 = 38 分 28 秒 ≈ 38.5 分（不是各条耗时之和）
    assert adp_ops.batch_wall_minutes(results) == 38.5


def test_batch_wall_ignores_missing_or_bad_time():
    """没有/非法起止时间的记录不参与计算"""
    results = [{"start_time": "", "end_time": ""},
               {"start_time": "2026-11-19 10:00:00", "end_time": "2026-11-19 10:10:00"}]
    assert adp_ops.batch_wall_minutes(results) == 10.0
    assert adp_ops.batch_wall_minutes([]) == 0.0
    assert adp_ops.batch_wall_minutes([{"start_time": "x", "end_time": "y"}]) == 0.0


def test_total_accumulates_batch_wall_on_current_value(monkeypatch):
    """总耗时 = 表内当前总耗时 + 本批次实际耗时，整表统一写同一个值"""
    calls = {}
    _stub_feishu(monkeypatch, [
        {"record_id": "r1", "fields": {"总耗时(分)": "34.3"}},
        {"record_id": "r2", "fields": {"总耗时(分)": "34.3"}},
    ], calls)
    adp_ops.apply_adp_batch_total("app", "tbl1", 38.5, True)
    written = {u["fields"]["总耗时(分)"] for u in calls["updates"]}
    assert written == {"72.8"}
    assert len(calls["updates"]) == 2


def test_total_on_empty_table_equals_batch_wall(monkeypatch):
    """表内没有历史总耗时 → 总耗时 = 本批次实际耗时"""
    calls = {}
    _stub_feishu(monkeypatch, [{"record_id": "r1", "fields": {}}], calls)
    adp_ops.apply_adp_batch_total("app", "tbl1", 38.5, True)
    assert {u["fields"]["总耗时(分)"] for u in calls["updates"]} == {"38.5"}


def test_total_does_not_use_row_duration_sum(monkeypatch):
    """总耗时与各行「耗时(分)」之和无关，只按批次墙钟累加"""
    calls = {}
    _stub_feishu(monkeypatch, [
        {"record_id": "r1", "fields": {"耗时(分)": 19.7, "总耗时(分)": "0.0"}},
        {"record_id": "r2", "fields": {"耗时(分)": 21.0, "总耗时(分)": "0.0"}},
    ], calls)
    adp_ops.apply_adp_batch_total("app", "tbl1", 38.5, True)
    # 行求和会得到 40.7，新口径只加批次墙钟 38.5
    assert {u["fields"]["总耗时(分)"] for u in calls["updates"]} == {"38.5"}


def test_batch_total_only_touches_selected_table(monkeypatch):
    """只读写本次选中的表，不触碰其它子表/主表"""
    calls = {}

    def _list(app_token, table_id, *args, **kwargs):
        calls.setdefault("listed", []).append(table_id)
        return [{"record_id": "b1", "fields": {"总耗时(分)": "10.0"}}]

    def _update(app_token, table_id, updates, *args, **kwargs):
        calls.setdefault("written", []).append((table_id, updates))
        return {"records": []}

    monkeypatch.setattr(feishu_client, "list_bitable_records", _list)
    monkeypatch.setattr(feishu_client, "update_bitable_records", _update)

    adp_ops.apply_adp_batch_total("app", "batch", 20.0, True)
    written = {tid: {u["fields"]["总耗时(分)"] for u in ups}
               for tid, ups in calls.get("written", [])}
    assert written == {"batch": {"30.0"}}
    assert calls.get("listed") == ["batch"]


def test_batch_total_skipped_when_all_failed(monkeypatch):
    """全失败批次不写总耗时"""
    calls = {}
    _stub_feishu(monkeypatch, [{"record_id": "r1", "fields": {"总耗时(分)": "10"}}], calls)
    adp_ops.apply_adp_batch_total("app", "batch", 50.0, False)
    assert calls.get("list", 0) == 0
    assert calls.get("updates") is None


def test_batch_total_zero_wall_skips_write(monkeypatch):
    """本批次实际耗时为 0（无可用起止时间）时不写总耗时"""
    calls = {}
    _stub_feishu(monkeypatch, [{"record_id": "r1", "fields": {"总耗时(分)": "10"}}], calls)
    adp_ops.apply_adp_batch_total("app", "batch", 0.0, True)
    assert calls.get("list", 0) == 0
    assert calls.get("updates") is None
