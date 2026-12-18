"""触发时间子表清单以云端为准：已删除子表剔除、新增子表纳入、失效表不再发请求"""
import time as _time

import allure
import pytest

from src.services import trigger_ops as t


@pytest.fixture(autouse=True)
def _reset_state():
    """每个用例前重置模块级表清单缓存与失效表集合"""
    t._trigger_time_table_cache.update(
        {"app_token": "", "table_ids": [], "inited": False, "synced_ts": 0.0})
    t._invalid_trigger_tables.clear()
    yield
    t._trigger_time_table_cache.update(
        {"app_token": "", "table_ids": [], "inited": False, "synced_ts": 0.0})
    t._invalid_trigger_tables.clear()


def _stub_cloud_tables(monkeypatch, tables):
    """桩掉云端表列表与 config 读取"""
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_bitable_tables", lambda app: list(tables))
    monkeypatch.setattr(t, "load_config", lambda: {"feishu_bitable": {
        "trigger_time_app_token": "APP1",
        "trigger_time_table_ids": list(cfg_ids),
    }})


# config 中记录的子表（含一张云端已删除的旧表）
cfg_ids = ["tbl_old", "tbl_keep"]


@allure.title("云端已删除的子表被剔除并回写 config")
def test_deleted_cloud_table_is_removed(monkeypatch):
    _stub_cloud_tables(monkeypatch, [{"table_id": "tbl_keep", "name": "触发时间_1"}])
    written = {}
    monkeypatch.setattr(t, "_update_config_table_ids",
                        lambda app, ids: written.update({"ids": list(ids)}))

    app, ids = t._get_trigger_time_table_cfg()

    assert app == "APP1"
    assert ids == ["tbl_keep"]
    assert "tbl_old" in t._invalid_trigger_tables
    assert written["ids"] == ["tbl_keep"]


@allure.title("云端新增的子表自动纳入清单")
def test_new_cloud_table_is_added(monkeypatch):
    _stub_cloud_tables(monkeypatch, [
        {"table_id": "tbl_keep", "name": "触发时间_1"},
        {"table_id": "tbl_new", "name": "触发时间_2"},
    ])
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)

    _app, ids = t._get_trigger_time_table_cfg()

    assert ids == ["tbl_keep", "tbl_new"]


@allure.title("非触发时间子表不纳入清单")
def test_non_trigger_tables_are_ignored(monkeypatch):
    _stub_cloud_tables(monkeypatch, [
        {"table_id": "tbl_keep", "name": "触发时间_1"},
        {"table_id": "tbl_other", "name": "其它数据"},
    ])
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)

    _app, ids = t._get_trigger_time_table_cfg()

    assert "tbl_other" not in ids


@allure.title("清单有效期内的缓存直接复用，不重复请求云端")
def test_cache_ttl_avoids_repeated_cloud_query(monkeypatch):
    from src.clients import feishu_client
    calls = []
    monkeypatch.setattr(feishu_client, "list_bitable_tables",
                        lambda app: calls.append(app) or [{"table_id": "tbl_keep", "name": "触发时间_1"}])
    monkeypatch.setattr(t, "load_config", lambda: {"feishu_bitable": {
        "trigger_time_app_token": "APP1", "trigger_time_table_ids": ["tbl_keep"]}})
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)

    t._get_trigger_time_table_cfg()
    t._get_trigger_time_table_cfg()

    assert len(calls) == 1


@allure.title("搜索遇到已删除子表时剔除该表并跳过")
def test_search_drops_deleted_table(monkeypatch):
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_bitable_tables", lambda app: [
        {"table_id": "tbl_keep", "name": "触发时间_1"},
        {"table_id": "tbl_gone", "name": "触发时间_2"},
    ])
    monkeypatch.setattr(t, "load_config", lambda: {"feishu_bitable": {
        "trigger_time_app_token": "APP1", "trigger_time_table_ids": ["tbl_keep", "tbl_gone"]}})
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)

    def _fake_query(app, tid, chunk):
        if tid == "tbl_gone":
            raise RuntimeError("Bitable search: WrongTableId (code=1254004)")
        return []

    monkeypatch.setattr(t, "_query_trigger_records", _fake_query)

    result, found = t._search_trigger_time_batch(["VCU-9001"])

    assert result == {}
    assert found == set()
    assert "tbl_gone" in t._invalid_trigger_tables
    assert "tbl_gone" not in t._trigger_time_table_cache["table_ids"]


@allure.title("触发频率超限时退避重试")
def test_search_retries_on_rate_limit(monkeypatch):
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_bitable_tables",
                        lambda app: [{"table_id": "tbl_keep", "name": "触发时间_1"}])
    monkeypatch.setattr(t, "load_config", lambda: {"feishu_bitable": {
        "trigger_time_app_token": "APP1", "trigger_time_table_ids": ["tbl_keep"]}})
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    attempts = {"n": 0}

    def _fake_query(app, tid, chunk):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("HTTP 400: request trigger frequency limit (code=99991400)")
        return [{"record_id": "r1", "fields": {"jira号": "VCU-9002", "问题发生时间": "2026-12-17 10:00:00"}}]

    monkeypatch.setattr(t, "_query_trigger_records", _fake_query)

    result, found = t._search_trigger_time_batch(["VCU-9002"])

    assert attempts["n"] == 3
    assert result.get("VCU-9002") == "2026-12-17 10:00:00"
    assert "VCU-9002" in found


@allure.title("新建记录时子表已被删除则剔除该表并返回失败")
def test_safe_create_drops_missing_table(monkeypatch):
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "batch_create_records",
                        lambda app, tid, recs: (_ for _ in ()).throw(
                            RuntimeError("批量创建记录失败: TableIdNotFound (code=1254041)")))
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)
    t._trigger_time_table_cache["table_ids"] = ["tbl_gone"]

    ok = t._safe_create_records("APP1", "tbl_gone", [{"fields": {"jira号": "VCU-9003"}}])

    assert ok is False
    assert "tbl_gone" in t._invalid_trigger_tables
    assert "tbl_gone" not in t._trigger_time_table_cache["table_ids"]


@allure.title("更新记录时子表已被删除则剔除该表并返回失败")
def test_safe_update_drops_missing_table(monkeypatch):
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "update_bitable_records",
                        lambda app, tid, recs: (_ for _ in ()).throw(
                            RuntimeError("批量更新记录失败: TableIdNotFound (code=1254041)")))
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)
    t._trigger_time_table_cache["table_ids"] = ["tbl_gone"]

    ok = t._safe_update_records("APP1", "tbl_gone", [{"record_id": "r1", "fields": {}}])

    assert ok is False
    assert "tbl_gone" in t._invalid_trigger_tables


@allure.title("统计行数时跳过已删除子表，不把它选为写入目标")
def test_refresh_counts_skips_missing_table(monkeypatch):
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_bitable_tables", lambda app: [
        {"table_id": "tbl_keep", "name": "触发时间_1"},
        {"table_id": "tbl_gone", "name": "触发时间_2"},
    ])
    monkeypatch.setattr(t, "load_config", lambda: {"feishu_bitable": {
        "trigger_time_app_token": "APP1", "trigger_time_table_ids": ["tbl_keep", "tbl_gone"]}})
    monkeypatch.setattr(t, "_update_config_table_ids", lambda app, ids: None)

    def _fake_count(app, tid):
        if tid == "tbl_gone":
            raise RuntimeError("获取 Bitable 字段失败: TableIdNotFound")
        return 12

    monkeypatch.setattr(t, "_count_table_records", _fake_count)
    t._table_counts_cache.clear()
    t._table_counts_ts[0] = 0.0

    counts = t._refresh_table_counts()

    assert "tbl_gone" not in counts
    assert counts.get("tbl_keep") == 12
    assert "tbl_gone" in t._invalid_trigger_tables