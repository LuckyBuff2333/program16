"""触发时间表配置自愈逻辑单元测试

覆盖 _get_trigger_time_table_cfg 的自动发现分支：
- 剔除云端已删除的表 id
- 补全云端新增的触发时间表
- 云端列表为空时保守处理（不剔除）
- 表集合与配置一致时不写回配置
"""
import pytest

from src.services import trigger_ops

APP = "APP_TOKEN_TEST"


def _reset_cache():
    trigger_ops._trigger_time_table_cache = {"app_token": "", "table_ids": [], "inited": False}


def _setup(monkeypatch, cfg_ids, cloud_tables, cloud_error=None):
    """构造被测环境：假配置 + 假云端表清单，返回写回记录列表"""
    _reset_cache()
    written = []

    monkeypatch.setattr(
        trigger_ops, "load_config",
        lambda *a, **k: {"feishu_bitable": {
            "trigger_time_app_token": APP,
            "trigger_time_table_ids": list(cfg_ids),
        }})
    monkeypatch.setattr(trigger_ops, "_update_config_table_ids",
                        lambda app_token, tids: written.append((app_token, list(tids))))

    def _fake_list(app_token):
        if cloud_error:
            raise cloud_error
        return [{"table_id": t["table_id"], "name": t.get("name", "")} for t in cloud_tables]

    monkeypatch.setattr("src.clients.feishu_client.list_bitable_tables", _fake_list)
    return written


def test_dead_table_ids_removed(monkeypatch):
    """云端已删除的表 id 应从配置中剔除并写回"""
    written = _setup(
        monkeypatch,
        cfg_ids=["tbl_dead1", "tbl_live1", "tbl_live2"],
        cloud_tables=[{"table_id": "tbl_live1", "name": "触发时间_3"},
                      {"table_id": "tbl_live2", "name": "触发时间_4"}])
    app_token, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert app_token == APP
    assert table_ids == ["tbl_live1", "tbl_live2"]
    assert written == [(APP, ["tbl_live1", "tbl_live2"])]


def test_new_trigger_table_discovered(monkeypatch):
    """云端新增的触发时间表应被自动补全并写回"""
    written = _setup(
        monkeypatch,
        cfg_ids=["tbl_live1"],
        cloud_tables=[{"table_id": "tbl_live1", "name": "触发时间_3"},
                      {"table_id": "tbl_new", "name": "触发时间_5"}])
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live1", "tbl_new"]
    assert written == [(APP, ["tbl_live1", "tbl_new"])]


def test_dead_and_new_together(monkeypatch):
    """同时存在失效表与新增表时，剔除后追加，写回结果为存活表全集"""
    written = _setup(
        monkeypatch,
        cfg_ids=["tbl_dead", "tbl_live"],
        cloud_tables=[{"table_id": "tbl_live", "name": "触发时间_4"},
                      {"table_id": "tbl_new", "name": "触发时间_5"}])
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live", "tbl_new"]
    assert written == [(APP, ["tbl_live", "tbl_new"])]


def test_no_change_no_writeback(monkeypatch):
    """表集合与配置完全一致时不应写回配置（避免无意义的文件改写）"""
    written = _setup(
        monkeypatch,
        cfg_ids=["tbl_live1", "tbl_live2"],
        cloud_tables=[{"table_id": "tbl_live1", "name": "触发时间_3"},
                      {"table_id": "tbl_live2", "name": "触发时间_4"}])
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live1", "tbl_live2"]
    assert written == []


def test_empty_cloud_list_keeps_config(monkeypatch):
    """云端表清单为空时保守处理：不剔除任何表、不写回"""
    written = _setup(monkeypatch, cfg_ids=["tbl_live1"], cloud_tables=[])
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live1"]
    assert written == []


def test_cloud_query_error_keeps_config(monkeypatch):
    """查询云端表清单失败时沿用配置中的表 id，不剔除、不写回"""
    written = _setup(monkeypatch, cfg_ids=["tbl_live1"],
                     cloud_tables=[], cloud_error=RuntimeError("network down"))
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live1"]
    assert written == []


def test_non_trigger_table_not_added(monkeypatch):
    """非「触发时间」开头的表不纳入触发时间表列表"""
    written = _setup(
        monkeypatch,
        cfg_ids=["tbl_live1"],
        cloud_tables=[{"table_id": "tbl_live1", "name": "触发时间_3"},
                      {"table_id": "tbl_other", "name": "数据表"}])
    _, table_ids = trigger_ops._get_trigger_time_table_cfg()
    assert table_ids == ["tbl_live1"]
    assert written == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])