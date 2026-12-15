"""ADP MCP 调用通道单测（离线，不触网）"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services import adp_ops
from src.services.adp_ops import _mcp_parse_body, _mcp_error_info, _call_adp


def test_parse_body_direct_json():
    """响应体是 application/json 时直接解析"""
    data = _mcp_parse_body(json.dumps({"result": {"content": [{"text": "hi"}]}}))
    assert data["result"]["content"][0]["text"] == "hi"


def test_parse_body_sse_frame():
    """响应体是 text/event-stream 时取最后一帧 data 行"""
    body = ('event: message\ndata: {"result": {"a": 1}}\n\n'
            'event: message\ndata: {"result": {"a": 2}}\n\n')
    data = _mcp_parse_body(body)
    assert data["result"]["a"] == 2


def test_parse_body_invalid_returns_raw():
    """无法解析时返回 _raw 兜底，不抛异常"""
    data = _mcp_parse_body("not a json")
    assert "_raw" in data


def test_error_info_from_content_text():
    """真实业务码在 content 文本里，需从 code=4505004 提取"""
    result = {"content": [{"text": "Error: type:business, code=4505004, msg=应用密钥无效"}]}
    print("SAME OBJ:", adp_ops._mcp_error_info is _mcp_error_info)
    print("VIA MODULE:", adp_ops._mcp_error_info(result))
    print("VIA IMPORT:", _mcp_error_info(result))
    code, msg = _mcp_error_info(result)
    assert code == "4505004"
    assert "应用密钥无效" in msg


def test_error_info_empty_when_no_error():
    code, msg = _mcp_error_info({"content": [{"text": "正常返回"}]})
    assert code == ""
    assert msg == ""


def test_dispatch_to_mcp_by_default(monkeypatch):
    """默认走 MCP 通道"""
    called = {}

    def _fake_mcp(message, **kwargs):
        called["mcp"] = message
        return ("t", [], None, 0, 0, "tid", {"conversation_id": "c1"})

    def _fake_sse(message, **kwargs):
        called["sse"] = message
        return ("t", [], None, 0, 0, "tid", {"conversation_id": "c1"})

    monkeypatch.setattr(adp_ops, "call_adp_mcp_chat", _fake_mcp)
    monkeypatch.setattr(adp_ops, "call_adp_sse_stream", _fake_sse)
    monkeypatch.setattr(adp_ops, "_get_adp_cfg", lambda: {"call_channel": "mcp"})

    _call_adp("hello")
    assert "mcp" in called and "sse" not in called


def test_dispatch_to_sse_when_configured(monkeypatch):
    """配置 sse 时切回旧方案（旧链路保留可用）"""
    called = {}

    def _fake_mcp(message, **kwargs):
        called["mcp"] = message
        return ("t", [], None, 0, 0, "tid", {})

    def _fake_sse(message, **kwargs):
        called["sse"] = message
        return ("t", [], None, 0, 0, "tid", {})

    monkeypatch.setattr(adp_ops, "call_adp_mcp_chat", _fake_mcp)
    monkeypatch.setattr(adp_ops, "call_adp_sse_stream", _fake_sse)
    monkeypatch.setattr(adp_ops, "_get_adp_cfg", lambda: {"call_channel": "sse"})

    _call_adp("hello")
    assert "sse" in called and "mcp" not in called


def test_mcp_channel_requires_config(monkeypatch):
    """缺配置时不发请求，直接返回错误信号"""
    monkeypatch.setattr(adp_ops, "_get_adp_cfg", lambda: {
        "call_channel": "mcp", "mcp_url": "", "mcp_api_key": "", "app_id": ""})
    full_text, file_urls, _, _, _, _, signal = adp_ops.call_adp_mcp_chat("x")
    assert full_text == ""
    assert file_urls == []
    assert signal["stream_exc"]
