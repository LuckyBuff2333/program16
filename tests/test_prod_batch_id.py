"""线上批次号生成回归测试：max+1 扫描、占位文档、异常不静默、多机冲突仲裁"""
from datetime import datetime

import pytest

from src.api.routes import shared


@pytest.fixture(autouse=True)
def _reset_batch_state(monkeypatch):
    """重置批次号模块状态并关闭重试等待，避免用例间污染"""
    shared._LOCAL_USED_BATCH_NOS.clear()
    shared._BATCH_PLACEHOLDER_DOCS.clear()
    monkeypatch.setattr(shared, "_BATCH_ID_SCAN_RETRY_WAIT", 0)
    monkeypatch.setattr(shared, "_BATCH_ID_VERIFY_WAIT", 0)
    monkeypatch.setattr(shared, "_BATCH_ID_SCAN_RETRIES", 2)
    monkeypatch.setattr(shared, "_BATCH_ID_CONFLICT_RETRIES", 2)
    monkeypatch.setattr(shared, "load_config", lambda: {"feishu_bitable": {"batch_folder_token": "root_tok"}})
    monkeypatch.setattr("src.services.report_ops._get_or_create_date_folder",
                        lambda root, date_str: "date_tok")
    yield
    shared._LOCAL_USED_BATCH_NOS.clear()
    shared._BATCH_PLACEHOLDER_DOCS.clear()


def _today_compact() -> str:
    return datetime.now().strftime("%Y%m%d")


def test_next_batch_id_uses_max_across_all_doc_types(monkeypatch):
    """取号取当天所有含批次号文档的最大号+1，兼容 auto_add/动态队列/回归等前缀"""
    today = _today_compact()
    files = [
        {"token": "a", "name": f"线上批量执行 {today}-001 (3/3)", "type": "docx", "created_time": "1"},
        {"token": "b", "name": f"线上批量执行 {today}-003 回归执行 线上 (2/2, 1轮)", "type": "docx", "created_time": "2"},
        {"token": "c", "name": f"auto_add {today}-002 (5/5)", "type": "docx", "created_time": "3"},
        {"token": "d", "name": f"动态队列 {today}-007 (9/9)", "type": "docx", "created_time": "4"},
        {"token": "e", "name": "线上批量执行 20200101-999 (1/1)", "type": "docx", "created_time": "5"},
    ]
    created = []

    def _create(title, md, folder_token=""):
        created.append(title)
        return {"document_id": f"ph_{len(created)}", "url": "https://x/docx/ph"}

    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", lambda *a, **k: list(files))
    monkeypatch.setattr(feishu_client, "create_docx_document", _create)
    monkeypatch.setattr(feishu_client, "delete_drive_file", lambda *a, **k: True)

    bid = shared._next_prod_batch_id()
    assert bid == f"{today}-008"
    # 取号即建占位文档，标题带批次号且标记 (0/0) 供去重扫描跳过
    assert created == [f"线上批量执行 {today}-008 (0/0)"]
    assert shared._BATCH_PLACEHOLDER_DOCS[bid]["document_id"] == "ph_1"


def test_no_count_cache_and_local_placeholder_guard(monkeypatch):
    """去掉 120s 计数缓存；云端列表延迟时靠本地占号继续递增，不产生重复号"""
    today = _today_compact()
    files = [{"token": "a", "name": f"线上批量执行 {today}-004 (1/1)", "type": "docx", "created_time": "1"}]
    created = []

    def _create(title, md, folder_token=""):
        created.append(title)
        # 模拟飞书列表索引延迟：占位文档未立即出现在列表中
        return {"document_id": f"ph{len(created)}", "url": "u"}

    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", lambda *a, **k: list(files))
    monkeypatch.setattr(feishu_client, "create_docx_document", _create)
    monkeypatch.setattr(feishu_client, "delete_drive_file", lambda *a, **k: True)

    assert shared._next_prod_batch_id() == f"{today}-005"
    assert shared._next_prod_batch_id() == f"{today}-006"
    assert created == [f"线上批量执行 {today}-005 (0/0)", f"线上批量执行 {today}-006 (0/0)"]


def test_scan_error_raises_instead_of_fallback_001(monkeypatch):
    """扫描异常必须重试后抛错，禁止静默回落到 001"""
    attempts = {"n": 0}

    def _boom(*a, **k):
        attempts["n"] += 1
        raise RuntimeError("feishu down")

    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", _boom)

    with pytest.raises(RuntimeError, match="扫描云端批次号失败"):
        shared._next_prod_batch_id()
    assert attempts["n"] == 2
    assert shared._LOCAL_USED_BATCH_NOS == {}


def test_empty_cloud_list_raises(monkeypatch):
    """云端列表返回空（疑似接口失败）也按扫描异常抛错，不回落 001"""
    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", lambda *a, **k: [])

    with pytest.raises(RuntimeError, match="扫描云端批次号失败"):
        shared._next_prod_batch_id()


def test_placeholder_failure_raises_and_rolls_back(monkeypatch):
    """占位文档创建失败时抛错并回滚本地占号，不占用编号"""
    today = _today_compact()
    files = [{"token": "a", "name": f"线上批量执行 {today}-002 (1/1)", "type": "docx", "created_time": "1"}]

    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", lambda *a, **k: list(files))
    monkeypatch.setattr(feishu_client, "create_docx_document", lambda *a, **k: {"document_id": "", "url": ""})

    with pytest.raises(RuntimeError, match="创建批次占位文档失败"):
        shared._next_prod_batch_id()
    assert shared._LOCAL_USED_BATCH_NOS.get(today, set()) == set()

    monkeypatch.setattr(feishu_client, "create_docx_document",
                        lambda *a, **k: {"document_id": "ph1", "url": "u"})
    monkeypatch.setattr(feishu_client, "delete_drive_file", lambda *a, **k: True)
    assert shared._next_prod_batch_id() == f"{today}-003"


def test_multi_machine_conflict_loser_retries_next(monkeypatch):
    """多机并发取到同号时：按创建时间最早者胜出，落败方删占位重新取下一个号"""
    today = _today_compact()
    base = [{"token": "d4", "name": f"线上批量执行 {today}-004 (1/1)", "type": "docx", "created_time": "50"}]
    state = {"phase": 0, "deleted": []}
    cloud_after_first = []

    def _list(folder_token, recursive=False, **kw):
        if state["phase"] == 0:
            return list(base)
        return list(base) + list(cloud_after_first)

    def _create(title, md, folder_token=""):
        if "005" in title:
            state["phase"] = 1
            # 竞品机器先创建的占位（created_time 更早）与本机占位同时存在
            cloud_after_first.extend([
                {"token": "comp5", "name": f"线上批量执行 {today}-005 (0/0)", "type": "docx", "created_time": "100"},
                {"token": "mine5", "name": title, "type": "docx", "created_time": "200"},
            ])
            return {"document_id": "mine5", "url": "u"}
        cloud_after_first.append({"token": "mine6", "name": title, "type": "docx", "created_time": "300"})
        return {"document_id": "mine6", "url": "u"}

    def _delete(token, file_type="docx"):
        state["deleted"].append(token)
        for i, f in enumerate(list(cloud_after_first)):
            if f.get("token") == token:
                cloud_after_first.pop(i)
                break
        return True

    from src.clients import feishu_client
    monkeypatch.setattr(feishu_client, "list_folder_files", _list)
    monkeypatch.setattr(feishu_client, "create_docx_document", _create)
    monkeypatch.setattr(feishu_client, "delete_drive_file", _delete)

    bid = shared._next_prod_batch_id()
    assert bid == f"{today}-006"
    assert state["deleted"] == ["mine5"]


def test_cleanup_batch_placeholder_after_final_upload(monkeypatch):
    """正式文档上传后按标题批次号清理占位文档登记并删除云端占位"""
    today = _today_compact()
    shared._BATCH_PLACEHOLDER_DOCS[f"{today}-001"] = {"document_id": "ph_tok", "url": "u"}
    deleted = []

    from src.clients import feishu_client
    from src.services import report_ops
    monkeypatch.setattr(feishu_client, "delete_drive_file",
                        lambda token, file_type="docx": deleted.append((token, file_type)) or True)

    report_ops._cleanup_batch_placeholder(f"线上批量执行 {today}-001 (5/5)")
    assert deleted == [("ph_tok", "docx")]
    assert f"{today}-001" not in shared._BATCH_PLACEHOLDER_DOCS

    # 已消费过的占位不重复删除
    report_ops._cleanup_batch_placeholder(f"线上批量执行 {today}-001 (5/5)")
    assert len(deleted) == 1
