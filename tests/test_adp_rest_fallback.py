"""ADP Jira REST 附件兜底测试：默认 dpportal、单 Jira fallback、签名 URL 与失败清理。"""
import os
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import adp_files
from src.clients import jira_client
from src.core import attachment_guard
from src.services import adp_attachment_fallback as fallback
from src.services import adp_ops


def _cfg(tmp_path):
    return {
        "enabled": True,
        "public_base_url": "http://testserver",
        "sign_secret": "unit-test-secret",
        "cache_dir": str(tmp_path / "cache"),
        "url_ttl_seconds": 3600,
        "download_timeout_seconds": 60,
        "max_file_bytes": 10 * 1024 * 1024,
        "max_total_bytes": 20 * 1024 * 1024,
    }


def _rest_issue():
    return {"fields": {"attachment": [
        {"id": "1", "filename": "gmlogger_test.tar.gz", "size": 12,
         "mimeType": "application/gzip", "content": "https://jira.test/secure/attachment/1/a.tar.gz"},
        {"id": "2", "filename": "screen.MOV", "size": 8,
         "mimeType": "video/quicktime", "content": "https://jira.test/secure/attachment/2/a.MOV"},
    ]}}


def _patch_fallback(monkeypatch, cfg, issue=None, download=None):
    monkeypatch.setattr(fallback, "get_config", lambda: cfg)
    monkeypatch.setattr(jira_client, "fetch_issue", lambda bugid: issue or _rest_issue())
    monkeypatch.setattr(adp_ops, "_get_adp_cfg", lambda: {"attach_api_key": "dpportal-key"})
    if download is None:
        def download(url, headers, dest_path, **kwargs):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(b"x" * 12)
            return 12
    monkeypatch.setattr(attachment_guard, "stream_download", download)


def test_dpportal_success_does_not_trigger_rest(monkeypatch, tmp_path):
    """用例1：dpportal 正常时保持原链路，不调用 Jira REST。"""
    cfg = _cfg(tmp_path)
    _patch_fallback(monkeypatch, cfg)
    primary = [{"filename": "gmlogger.tar.gz", "size": 12,
                "downloadUrl": "https://dpportal.test/a.tar.gz"}]
    monkeypatch.setattr(adp_ops, "_query_attachments_dpportal", lambda bugid: primary)
    monkeypatch.setattr(adp_ops, "_query_attachments_jira_rest",
                        lambda *a, **k: pytest.fail("不应触发 REST fallback"))
    assert adp_ops.query_attachments("VCU-536981") == primary


def test_dpportal_failure_triggers_rest_for_single_jira(monkeypatch, tmp_path):
    """用例2：dpportal 返回 None 时，仅当前 Jira 走 REST fallback。"""
    cfg = _cfg(tmp_path)
    _patch_fallback(monkeypatch, cfg)
    monkeypatch.setattr(adp_ops, "_query_attachments_dpportal", lambda bugid: None)
    result = adp_ops.query_attachments("VCU-536981")
    assert len(result) == 1
    assert result[0]["source"] == "jira_rest_fallback"
    assert "jira.test" not in result[0]["downloadUrl"]


def test_rest_filters_non_log_attachments(monkeypatch, tmp_path):
    """用例3：REST 附件按现有日志规则过滤，视频不下载。"""
    cfg = _cfg(tmp_path)
    calls = []

    def _download(url, headers, dest_path, **kwargs):
        calls.append(url)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with open(dest_path, "wb") as f:
            f.write(b"x" * 12)
        return 12

    _patch_fallback(monkeypatch, cfg, download=_download)
    monkeypatch.setattr(adp_ops, "_query_attachments_dpportal", lambda bugid: None)
    result = adp_ops.query_attachments("VCU-536981")
    assert [a["filename"] for a in result] == ["gmlogger_test.tar.gz"]
    assert len(calls) == 1


def test_rest_downloads_and_registers_signed_url(monkeypatch, tmp_path):
    """用例4：下载后登记本地文件，ADP 消息只使用签名 URL。"""
    cfg = _cfg(tmp_path)
    _patch_fallback(monkeypatch, cfg)
    monkeypatch.setattr(adp_ops, "_query_attachments_dpportal", lambda bugid: None)
    result = adp_ops.query_attachments("VCU-536981")
    url = result[0]["downloadUrl"]
    assert url.startswith("http://testserver/adp-fallback/")
    message = adp_ops.build_adp_message("VCU-536981", "描述", "2026-01-01 00:00:00", result)
    assert url in message
    assert "jira.test" not in message
    assert "expires=" in url and "sig=" in url


def test_signed_url_route_serves_file(monkeypatch, tmp_path):
    """用例5：有效签名 URL 可由公网路由流式下载。"""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(fallback, "get_config", lambda: cfg)
    path = tmp_path / "cache" / "source.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fallback-data")
    registered = fallback.register_file(str(path), "source.bin", "VCU-536981", cfg=cfg)
    parsed = urlparse(registered["url"])
    app = FastAPI()
    app.include_router(adp_files.router)
    response = TestClient(app).get(parsed.path + "?" + parsed.query)
    assert response.status_code == 200
    assert response.content == b"fallback-data"


def test_signed_url_rejects_tampered_and_expired(monkeypatch, tmp_path):
    """用例6：篡改签名或过期 URL 均不可下载。"""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(fallback, "get_config", lambda: cfg)
    path = tmp_path / "cache" / "source.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fallback-data")
    registered = fallback.register_file(str(path), "source.bin", "VCU-536981", cfg=cfg)
    parsed = urlparse(registered["url"])
    query = parse_qs(parsed.query)
    app = FastAPI()
    app.include_router(adp_files.router)
    client = TestClient(app)
    tampered = parsed.path + "?expires=" + query["expires"][0] + "&sig=bad"
    assert client.get(tampered).status_code == 403
    expired = parsed.path + "?expires=" + str(int(time.time()) - 1) + "&sig=" + query["sig"][0]
    assert client.get(expired).status_code == 410


def test_rest_failure_cleans_files_and_reports_reason(monkeypatch, tmp_path):
    """用例7：下载失败时清理已登记文件，并返回明确兜底失败原因。"""
    cfg = _cfg(tmp_path)

    def _download(*args, **kwargs):
        raise RuntimeError("模拟下载失败")

    _patch_fallback(monkeypatch, cfg, download=_download)
    monkeypatch.setattr(adp_ops, "_query_attachments_dpportal", lambda bugid: None)
    assert adp_ops.query_attachments("VCU-536981") is None
    assert "Jira REST 附件兜底失败" in adp_ops.get_attach_fallback_error("VCU-536981")
    assert not list((tmp_path / "cache").glob("*.json"))
