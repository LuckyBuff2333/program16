"""批量应用触发时间：新建记录必须写入 jira号 字段

历史缺陷：/api/trigger_time/batch_update 在云端无记录时新建记录，只写了
「问题发生时间」与自检元数据，遗漏 jira号。飞书按 jira号 建索引，缺该字段的
记录无法被检索到，导致"写入成功但读取恒为空"，并在表中留下孤儿记录。
"""
from unittest.mock import patch

from src.api.routes import trigger as trigger_api
from src.schemas.trigger import BatchUpdateRequest


def _run_batch_update(items):
    """执行批量应用，返回新建记录列表"""
    captured = {}

    def _fake_create(app_token, table_id, records):
        captured["table_id"] = table_id
        captured["records"] = records
        return {"code": 0, "records": [{"record_id": f"rec_{i}"} for i in range(len(records))]}

    with patch("src.clients.feishu_client.batch_create_records", _fake_create), \
            patch("src.clients.feishu_client.update_bitable_records",
                  lambda *a, **k: {"code": 0}), \
            patch("src.services.trigger_ops._get_trigger_time_table_cfg",
                  return_value=("app_tok", ["tbl_first", "tbl_second"])), \
            patch("src.services.trigger_ops._count_tables_realtime",
                  return_value={"tbl_first": 0, "tbl_second": 0}), \
            patch("src.clients.feishu_client.list_bitable_tables", return_value=[]), \
            patch("src.services.trigger_ops._search_trigger_time_batch",
                  return_value=({}, set())), \
            patch("src.services.trigger_ops._trigger_time_bugid_cache", {}), \
            patch("src.services.report_ops._load_diagnose_cache", return_value=None):
        trigger_api.batch_update_trigger_time(BatchUpdateRequest(items=items))
    return captured


def test_new_record_contains_jira_number():
    """新建记录必须带 jira号，否则读取侧按 jira号 检索永远查不到"""
    captured = _run_batch_update([{"bugid": "VCU-123456", "new_time": "2026-12-09 15:30:00"}])
    fields = captured["records"][0]["fields"]
    assert fields["jira号"] == "VCU-123456"
    assert fields["问题发生时间"] == "2026-12-09 15:30:00"
    assert fields.get("提取时间")


def test_new_record_written_to_first_table():
    """新建记录写入首表（与既有实现保持一致）"""
    captured = _run_batch_update([{"bugid": "VCU-123456", "new_time": "2026-12-09 15:30:00"}])
    assert captured["table_id"] == "tbl_first"


def test_batch_new_records_all_have_jira_number():
    """批量场景下每条新建记录都要带 jira号"""
    captured = _run_batch_update([
        {"bugid": "VCU-1", "new_time": "2026-12-09 15:30:00"},
        {"bugid": "VCU-2", "new_time": "2026-12-09 16:00:00"},
        {"bugid": "VCU-3", "new_time": "2026-12-09 16:30:00"},
    ])
    jiras = [r["fields"]["jira号"] for r in captured["records"]]
    assert jiras == ["VCU-1", "VCU-2", "VCU-3"]
