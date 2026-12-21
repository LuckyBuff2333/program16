# -*- coding: utf-8 -*-
"""触发时间表 12000 行上限严格校验单元测试

覆盖：
- _refresh_table_counts 返回共享缓存对象（回归：刷新后返回副本导致计数不回写）
- _create_records_with_limit：按剩余容量填表 / 全满循环建新表 / 新表默认空行计入容量
- 连续两次写入不超限（回归：5 分钟缓存滞后导致超限）
- 写入失败不推进计数、不丢剩余记录
- 子表被删除时剔除并换表继续写
- batch_update_trigger_time 在表全满时新建子表承接，不写进已满表
"""
from src.services import trigger_ops
from src.clients import feishu_client
from src.api.routes import trigger as trigger_api
from src.schemas.trigger import BatchUpdateRequest

APP = "app_tok"
LIMIT = trigger_ops._TRIGGER_TIME_TABLE_LIMIT


class FakeCloud:
    """模拟云端触发时间表：记录每张表真实行数与写入次数"""

    def __init__(self, counts, default_rows=0, fail_tables=None):
        self.counts = dict(counts)
        self.default_rows = default_rows
        self.fail_tables = set(fail_tables or [])
        self.creates = []  # [(tid, n)]
        self._new_id = 0
        self.new_tables = []

    def count(self, app, tid):
        return self.counts.get(tid, 0)

    def create(self, app, tid, records, *a, **k):
        if tid in self.fail_tables:
            raise RuntimeError("批量创建记录失败: server error")
        self.creates.append((tid, len(records)))
        self.counts[tid] = self.counts.get(tid, 0) + len(records)
        return {"code": 0, "records": [{"record_id": f"rec_{tid}_{i}"} for i in range(len(records))]}

    def new_table(self, app, index, existing=None):
        tid = f"tbl_new_{self._new_id}"
        self._new_id += 1
        self.new_tables.append(tid)
        self.counts[tid] = self.default_rows
        return tid


def _patch_common(monkeypatch, cloud):
    """打桩所有云端/配置依赖，仅保留被测的分配与上限逻辑"""
    monkeypatch.setattr(trigger_ops, "_count_table_records", cloud.count)
    monkeypatch.setattr(trigger_ops, "_create_trigger_time_subtable", cloud.new_table)
    monkeypatch.setattr(trigger_ops, "_update_config_table_ids", lambda app, tids: None)
    monkeypatch.setattr(trigger_ops, "ensure_trigger_time_fields", lambda *a, **k: {"created": []})
    monkeypatch.setattr(trigger_ops, "_trigger_time_table_cache",
                        {"app_token": APP, "table_ids": [], "inited": True, "synced_ts": 9e18})
    monkeypatch.setattr(trigger_ops, "_invalid_trigger_tables", set())
    monkeypatch.setattr(trigger_ops, "_table_counts_cache", {})
    monkeypatch.setattr(trigger_ops, "_table_counts_ts", [0.0])
    monkeypatch.setattr(feishu_client, "batch_create_records", cloud.create)
    monkeypatch.setattr(feishu_client, "list_bitable_tables", lambda app: [])
    monkeypatch.setattr(feishu_client, "update_bitable_records", lambda *a, **k: {"code": 0})


def _keyed(prefix, n):
    return [(f"{prefix}-{i}", {"fields": {"jira号": f"{prefix}-{i}"}}) for i in range(n)]


def test_refresh_table_counts_returns_shared_cache(monkeypatch):
    """回归：刷新后必须返回 _table_counts_cache 本体，写入方累加才能回写缓存"""
    cloud = FakeCloud({"t1": 12})
    _patch_common(monkeypatch, cloud)
    monkeypatch.setattr(trigger_ops, "load_config", lambda *a, **k: {
        "feishu_bitable": {"trigger_time_app_token": APP, "trigger_time_table_ids": ["t1"]}})
    monkeypatch.setattr(feishu_client, "list_bitable_tables",
                        lambda app: [{"table_id": "t1", "name": "触发时间_3"}])
    counts = trigger_ops._refresh_table_counts()
    assert counts is trigger_ops._table_counts_cache
    counts["t1"] = 999
    assert trigger_ops._table_counts_cache["t1"] == 999


def test_create_records_fills_remaining_capacity(monkeypatch):
    """按剩余容量从大到小填满各表，剩余进入新表，每表不超 12000"""
    cloud = FakeCloud({"t3": 11970, "t4": 10260, "t5": 11990})
    _patch_common(monkeypatch, cloud)
    ok, created = trigger_ops._create_records_with_limit(APP, ["t3", "t4", "t5"], _keyed("A", 2500))
    assert ok is True and len(created) == 2500
    assert all(v <= LIMIT for v in cloud.counts.values())
    by_tid = {}
    for tid, n in cloud.creates:
        by_tid[tid] = by_tid.get(tid, 0) + n
    assert by_tid["t4"] == 1740 and by_tid["t3"] == 30 and by_tid["t5"] == 10
    assert cloud.counts["t4"] == LIMIT and cloud.counts["t3"] == LIMIT and cloud.counts["t5"] == LIMIT
    assert len(cloud.new_tables) == 1
    assert cloud.counts[cloud.new_tables[0]] == 2500 - 1740 - 30 - 10


def test_create_records_creates_multiple_new_tables(monkeypatch):
    """全部表满时循环建新表，每张新表最多 12000，剩余继续建下一张"""
    cloud = FakeCloud({"t3": LIMIT, "t4": LIMIT, "t5": LIMIT})
    _patch_common(monkeypatch, cloud)
    ok, created = trigger_ops._create_records_with_limit(APP, ["t3", "t4", "t5"], _keyed("B", 25000))
    assert ok is True and len(created) == 25000
    assert len(cloud.new_tables) == 3
    assert [cloud.counts[t] for t in cloud.new_tables] == [12000, 12000, 1000]


def test_new_table_default_row_counts_toward_limit(monkeypatch):
    """新表自带默认空行时按真实 total 计算容量：1 行默认 + 11999 条 = 12000"""
    cloud = FakeCloud({"t1": LIMIT}, default_rows=1)
    _patch_common(monkeypatch, cloud)
    ok, created = trigger_ops._create_records_with_limit(APP, ["t1"], _keyed("C", 11999))
    assert ok is True and len(created) == 11999
    nid = cloud.new_tables[0]
    assert cloud.counts[nid] == LIMIT


def test_consecutive_writes_do_not_exceed_limit(monkeypatch):
    """回归：连续两次写入（5 分钟缓存窗口内）也必须实时计数，不超 12000"""
    cloud = FakeCloud({"t1": 11990, "t2": 11990})
    _patch_common(monkeypatch, cloud)
    ok1, _ = trigger_ops._create_records_with_limit(APP, ["t1", "t2"], _keyed("D", 50))
    assert ok1 is True
    # 第二次使用最新表清单（含刚建的子表）
    tids2 = list(trigger_ops._trigger_time_table_cache["table_ids"])
    ok2, _ = trigger_ops._create_records_with_limit(APP, tids2, _keyed("E", 20))
    assert ok2 is True
    assert all(v <= LIMIT for v in cloud.counts.values())
    assert cloud.counts["t1"] == LIMIT and cloud.counts["t2"] == LIMIT
    assert cloud.counts[cloud.new_tables[0]] == 50


def test_create_failure_does_not_count_or_drop(monkeypatch):
    """写入失败时不推进计数、不丢弃剩余记录，返回失败"""
    cloud = FakeCloud({"t1": 11990}, fail_tables={"t1"})
    _patch_common(monkeypatch, cloud)
    ok, created = trigger_ops._create_records_with_limit(APP, ["t1"], _keyed("F", 5))
    assert ok is False and created == []
    assert cloud.counts["t1"] == 11990
    assert trigger_ops._table_counts_cache["t1"] == 11990


def test_create_skips_deleted_table_and_retries(monkeypatch):
    """子表被云端删除时剔除并换表继续写"""
    cloud = FakeCloud({"t1": 0, "t2": 0})

    def create(app, tid, records, *a, **k):
        if tid == "t1":
            raise RuntimeError("批量创建记录失败: TableIdNotFound (code=1254041)")
        return cloud.create(app, tid, records, *a, **k)

    _patch_common(monkeypatch, cloud)
    monkeypatch.setattr(feishu_client, "batch_create_records", create)
    ok, created = trigger_ops._create_records_with_limit(APP, ["t1", "t2"], _keyed("G", 3))
    assert ok is True and len(created) == 3
    assert created[0]["table_id"] == "t2"
    assert cloud.counts["t2"] == 3
    assert "t1" in trigger_ops._invalid_trigger_tables


def test_batch_update_creates_new_table_when_all_full(monkeypatch):
    """批量应用新建：表全满时新建子表承接，不写入已满表，且回填 record_id 缓存"""
    cloud = FakeCloud({"tbl_full": LIMIT})
    _patch_common(monkeypatch, cloud)
    monkeypatch.setattr(trigger_ops, "_get_trigger_time_table_cfg", lambda *a, **k: (APP, ["tbl_full"]))
    monkeypatch.setattr(trigger_ops, "_search_trigger_time_batch", lambda *a, **k: ({}, set()))
    monkeypatch.setattr(trigger_ops, "_trigger_time_bugid_cache", {})
    monkeypatch.setattr(trigger_ops, "_build_trigger_write_fields",
                        lambda tt, source="", ref="", precision="": {"问题发生时间": tt})
    monkeypatch.setattr("src.services.report_ops._load_diagnose_cache", lambda *a, **k: None)
    items = [{"bugid": f"VCU-{i}", "new_time": "2026-12-09 15:30:00"} for i in range(5)]
    trigger_api.batch_update_trigger_time(BatchUpdateRequest(items=items))
    assert all(tid != "tbl_full" for tid, _ in cloud.creates)
    nid = cloud.new_tables[0]
    assert cloud.counts[nid] == 5
    assert trigger_ops._trigger_time_bugid_cache["VCU-0"][0] == nid
