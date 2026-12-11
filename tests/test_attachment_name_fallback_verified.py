"""附件名时间兜底命中校验测试。

背景：gmlogger 附件文件名里的时间是"抓包时刻"，并非问题发生时刻。
批量提取链路原先直接采信，导致写表时间失真。现统一改为
extract_attachment_time_verified：必须命中包内 main 时间或文本类附件内容
才允许兜底。
"""
import pathlib

from src.clients import jira_client as jc

_GMLOGGER_ATT = {"filename": "gmlogger_2026_10_27_15_23_55.tar.gz", "size": 1}


def _issue(*extra):
    return {"fields": {"attachment": [dict(_GMLOGGER_ATT), *extra]}}


def test_verified_no_gmlogger_attachment_returns_empty():
    """没有 gmlogger 附件名时间时直接返回空串"""
    assert jc.extract_attachment_time_verified(
        {"fields": {"attachment": [{"filename": "log_20261027_152355.log"}]}}) == ""


def test_verified_hit_main_returns_time(monkeypatch):
    """命中压缩包内 main 时间时允许兜底"""
    from src.services import server_legacy
    monkeypatch.setattr(server_legacy, "_comment_time_hits_main", lambda *a, **k: True)
    assert jc.extract_attachment_time_verified(_issue()) == "2026-10-27 15:23:55"


def test_verified_miss_main_without_text_attachment_returns_empty(monkeypatch):
    """既未命中 main、也没有文本类附件内容可佐证时不做兜底"""
    from src.services import server_legacy
    monkeypatch.setattr(server_legacy, "_comment_time_hits_main", lambda *a, **k: False)
    assert jc.extract_attachment_time_verified(_issue()) == ""


def test_verified_hit_text_attachment_content_returns_time(monkeypatch):
    """文本类附件内容中的时间命中时允许兜底"""
    from src.services import server_legacy
    monkeypatch.setattr(server_legacy, "_comment_time_hits_main", lambda *a, **k: False)
    monkeypatch.setattr(server_legacy, "_diag_read_logcat_text",
                        lambda *a, **k: "2026-10-27 15:23:55 some log line")
    issue = _issue({"filename": "logcat", "content": "https://example.invalid/logcat", "size": 1})
    assert jc.extract_attachment_time_verified(issue) == "2026-10-27 15:23:55"


def test_verified_text_attachment_content_mismatch_returns_empty(monkeypatch):
    """文本附件内容时间与附件名时间对不上时不做兜底"""
    from src.services import server_legacy
    monkeypatch.setattr(server_legacy, "_comment_time_hits_main", lambda *a, **k: False)
    monkeypatch.setattr(server_legacy, "_diag_read_logcat_text",
                        lambda *a, **k: "2026-10-27 09:11:22 some log line")
    issue = _issue({"filename": "logcat", "content": "https://example.invalid/logcat", "size": 1})
    assert jc.extract_attachment_time_verified(issue) == ""


def test_batch_paths_use_verified_entry():
    """批量提取链路的附件名兜底调用点必须走带校验的入口"""
    root = pathlib.Path(__file__).resolve().parent.parent / "src"
    targets = {
        "api/routes/testing.py": 7,
        "api/routes/trigger.py": 1,
        "services/trigger_service.py": 1,
    }
    for rel, expect in targets.items():
        text = (root / rel).read_text(encoding="utf-8")
        assert text.count("extract_attachment_time_verified") == expect, rel
        # 批量链路里不应残留未校验的裸调用
        assert "extract_attachment_time(" not in text, rel
