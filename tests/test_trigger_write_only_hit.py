"""触发时间写入语义单元测试

需求：
1. 批量提取只写入命中的触发时间，未命中的不写入云端触发时间记录表
   （不新建、不更新、不刷新历史空标记行）。
2. 未命中时不得清空 VCS BUG 档案里已有的有效时间；清空只允许由「时间修改」功能触发。
"""
import asyncio
import pytest

from src.services import trigger_ops

APP = "APP_TOKEN_TEST"
TBL = "tbl_test"
VCS_TBL = "tblr4oboVbKsV6y1"


class _Recorder:
    """记录云端写调用，用于断言写入内容"""

    def __init__(self):
        self.created = []      # batch_create_records 的 (app, table, records)
        self.tt_updated = []   # 触发时间表 update_bitable_records 的 (app, table, recs)
        self.vcs_updated = []  # VCS BUG 表 update_bitable_records 的 (app, table, recs)
        self.csv_saved = []    # 本地 CSV 保存记录


def _setup(monkeypatch, rec=None):
    """构造被测环境：全部云端调用打桩，只记录不落库"""
    rec = rec or _Recorder()
    monkeypatch.setattr(trigger_ops, "_ensure_fields_once", lambda *a, **k: None)
    monkeypatch.setattr(trigger_ops, "_invalidate_trigger_cloud_cache", lambda *a, **k: None)
    monkeypatch.setattr(trigger_ops, "_get_trigger_time_table_cfg", lambda *a, **k: (APP, [TBL]))
    monkeypatch.setattr(trigger_ops, "_refresh_table_counts", lambda *a, **k: {TBL: 0})
    monkeypatch.setattr(trigger_ops, "_count_tables_realtime", lambda app, tids: {tid: 0 for tid in tids})
    monkeypatch.setattr(trigger_ops, "_search_trigger_time_batch", lambda *a, **k: ({}, set()))
    monkeypatch.setattr(trigger_ops, "_create_trigger_time_subtable", lambda *a, **k: "tbl_new")
    # 扩展列计算不参与本用例断言，直接打桩避免依赖配置/缓存
    monkeypatch.setattr(trigger_ops, "_trigger_time_meta",
                        lambda tt, source="", ref=None, precision="", self_check=False: {"时间来源": source})
    monkeypatch.setattr(trigger_ops, "_lookup_ref", lambda *a, **k: "")
    monkeypatch.setattr(trigger_ops, "_resolve_time_precision", lambda *a, **k: "minute")
    monkeypatch.setattr(trigger_ops, "_save_trigger_time_to_csv",
                        lambda bugid, tt: rec.csv_saved.append((bugid, tt)))
    # 清空缓存状态，避免用例间互相污染
    monkeypatch.setattr(trigger_ops, "_trigger_time_bugid_cache", {})

    def _fake_create(app_token, table_id, records, *a, **k):
        rec.created.append((app_token, table_id, records))
        return {"code": 0}

    def _fake_update(app_token, table_id, recs, *a, **k):
        # 触发时间表与 VCS BUG 表用的是同一个接口，按 table_id 区分
        if table_id == VCS_TBL:
            rec.vcs_updated.append((app_token, table_id, recs))
        else:
            rec.tt_updated.append((app_token, table_id, recs))
        return {"code": 0}

    def _fake_search(app_token, table_id, field, values, **k):
        return []

    monkeypatch.setattr("src.clients.feishu_client.batch_create_records", _fake_create)
    monkeypatch.setattr("src.clients.feishu_client.update_bitable_records", _fake_update)
    monkeypatch.setattr("src.clients.feishu_client.search_bitable_records_by_field", _fake_search)
    return rec


def test_empty_only_not_written(monkeypatch):
    """全部未命中时不得向云端触发时间表写入任何记录"""
    rec = _setup(monkeypatch)
    trigger_ops._batch_save_trigger_times_to_cloud({"VCU-1": "", "VCU-2": ""})
    assert rec.created == []
    assert rec.tt_updated == []


def test_mixed_only_hit_written(monkeypatch):
    """混合命中与未命中时，只把命中的写入云端"""
    rec = _setup(monkeypatch)
    trigger_ops._batch_save_trigger_times_to_cloud(
        {"VCU-1": "2026-01-01 10:00:00", "VCU-2": ""})
    assert len(rec.created) == 1
    _, _, records = rec.created[0]
    assert len(records) == 1
    fields = records[0]["fields"]
    assert fields["jira号"] == "VCU-1"
    assert fields[trigger_ops._TT_FIELD] == "2026-01-01 10:00:00"


def test_cache_hit_empty_not_updated(monkeypatch):
    """缓存命中且云端已有有效时间时，空值不得覆盖"""
    rec = _setup(monkeypatch)
    trigger_ops._trigger_time_bugid_cache["VCU-3"] = (TBL, "rec3", "2026-01-01 10:00:00")
    trigger_ops._batch_save_trigger_times_to_cloud({"VCU-3": ""})
    assert rec.tt_updated == []
    assert rec.created == []


def test_cache_hit_empty_marker_not_refreshed(monkeypatch):
    """缓存命中且云端是历史空标记行时，空值不得再刷新该行（不再产生空行）"""
    rec = _setup(monkeypatch)
    trigger_ops._trigger_time_bugid_cache["VCU-4"] = (TBL, "rec4", "")
    trigger_ops._batch_save_trigger_times_to_cloud({"VCU-4": ""})
    assert rec.tt_updated == []
    assert rec.created == []


def test_cache_hit_hit_value_updated(monkeypatch):
    """回归：命中的时间仍能正常更新已有记录"""
    rec = _setup(monkeypatch)
    trigger_ops._trigger_time_bugid_cache["VCU-5"] = (TBL, "rec5", "2026-01-01 10:00:00")
    trigger_ops._batch_save_trigger_times_to_cloud({"VCU-5": "2026-01-02 11:00:00"})
    assert len(rec.tt_updated) == 1
    _, _, recs = rec.tt_updated[0]
    assert recs[0]["fields"][trigger_ops._TT_FIELD] == "2026-01-02 11:00:00"


def test_save_single_empty_writes_nothing(monkeypatch):
    """单条写入空值时：不写触发时间表、不写本地 CSV、不动 VCS BUG"""
    rec = _setup(monkeypatch)
    trigger_ops._save_trigger_time_to_cloud("VCU-6", "")
    assert rec.created == []
    assert rec.tt_updated == []
    assert rec.csv_saved == []
    assert rec.vcs_updated == []


def test_save_single_hit_writes_cloud_and_csv(monkeypatch):
    """回归：单条写入命中值时云端与本地 CSV 都写入"""
    rec = _setup(monkeypatch)
    trigger_ops._save_trigger_time_to_cloud("VCU-7", "2026-01-01 10:00:00")
    assert len(rec.created) == 1
    assert rec.csv_saved == [("VCU-7", "2026-01-01 10:00:00")]


def test_vcs_bug_sync_skips_empty(monkeypatch):
    """提取链路的 VCS BUG 同步只写命中值，空值不清空档案里已有的有效时间"""
    rec = _setup(monkeypatch)
    assert trigger_ops._write_vcs_bug_times({"VCU-8": ""}) == 0
    assert rec.vcs_updated == []


def test_vcs_bug_sync_writes_hit(monkeypatch):
    """回归：命中的时间仍会同步到 VCS BUG 表"""
    rec = _setup(monkeypatch)
    monkeypatch.setattr("src.clients.feishu_client.search_bitable_records_by_field",
                        lambda *a, **k: [{"record_id": "vcs1", "fields": {"jira号": "VCU-9"}}])
    trigger_ops._write_vcs_bug_times({"VCU-9": "2026-01-01 10:00:00"})
    assert len(rec.vcs_updated) == 1
    _, _, recs = rec.vcs_updated[0]
    assert recs[0]["fields"]["问题发生时间"] == "2026-01-01 10:00:00"


def test_migrate_skips_empty_local_rows(monkeypatch):
    """本地 CSV 迁移到云端时跳过空值（历史提取失败标记）"""
    rec = _setup(monkeypatch)
    monkeypatch.setattr(trigger_ops, "_load_trigger_times_from_local",
                        lambda: {"VCU-10": "2026-01-01 10:00:00", "VCU-11": ""})
    trigger_ops._migrate_local_trigger_times_to_cloud(APP, TBL)
    assert len(rec.created) == 1
    _, _, records = rec.created[0]
    assert len(records) == 1
    assert records[0]["fields"]["jira号"] == "VCU-10"


def test_time_edit_clears_vcs_bug_only(monkeypatch):
    """「时间修改」是唯一允许清空 VCS BUG 问题发生时间的入口"""
    from src.api.routes import trigger as trigger_route

    rec = _setup(monkeypatch)
    monkeypatch.setattr("src.clients.feishu_client.search_bitable_records_by_field",
                        lambda *a, **k: [{"record_id": "vcs2", "fields": {"jira号": "VCU-12"}}])
    req = trigger_route.BatchUpdateRequest(items=[{"bugid": "VCU-12", "new_time": ""}])
    asyncio.run(trigger_route.writeback_vcs_bug(req))
    assert len(rec.vcs_updated) == 1
    _, _, recs = rec.vcs_updated[0]
    assert recs[0]["fields"]["问题发生时间"] == ""


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
