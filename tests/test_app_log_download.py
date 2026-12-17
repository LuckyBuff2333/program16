"""app.log 下载代理测试：日期范围参数、错误透传、文件命名与清单回传

下游 /api/logs/download 支持 start_date/end_date（可选，缺省=当天），多天按日期升序拼接。
本测试覆盖代理层的日期校验、参数透传、错误 detail 透传、X-Log-Files 清单回传与落盘命名。
"""
import json
import os
from datetime import date, timedelta

import allure
import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.routes import system as system_mod

_TODAY = date.today()
_D1 = (_TODAY - timedelta(days=2)).isoformat()
_D2 = (_TODAY - timedelta(days=1)).isoformat()


class _FakeResp:
    """模拟 httpx 流式响应"""

    def __init__(self, status_code=200, headers=None, body=b"", chunks=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body
        self._chunks = chunks if chunks is not None else ([body] if body else [])

    async def aiter_bytes(self, chunk_size=1024 * 1024):
        for c in self._chunks:
            yield c

    async def aread(self):
        return self._body


class _FakeStreamCtx:
    """模拟 client.stream() 返回的异步上下文管理器"""

    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False


class _FakeClient:
    """记录最后一次请求 URL，并返回预设响应"""

    last_url = ""
    resp = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url):
        _FakeClient.last_url = url
        return _FakeStreamCtx(_FakeClient.resp)


@pytest.fixture()
def client(monkeypatch, tmp_path):
    """FastAPI 客户端：httpx 打桩 + 落盘目录重定向到临时路径"""
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(system_mod, "PROJECT_ROOT", str(tmp_path))
    return TestClient(create_app())


@allure.feature("app.log 下载")
@allure.story("日期范围解析")
def test_range_defaults_to_today():
    """不传日期：走下游默认（当天）"""
    assert system_mod._parse_app_log_range("", "") == ("", "", 1, True)


@allure.feature("app.log 下载")
@allure.story("日期范围解析")
def test_range_clamps_end_to_today():
    """end 晚于今天时钳制到今天（与下游行为一致）"""
    future = (_TODAY + timedelta(days=3)).isoformat()
    start, end, days, is_today = system_mod._parse_app_log_range(_TODAY.isoformat(), future)
    assert end == _TODAY.isoformat()
    assert days == 1
    assert is_today is True


@allure.feature("app.log 下载")
@allure.story("日期范围解析")
def test_range_rejects_start_after_today():
    """start 晚于今天：直接报错"""
    future = (_TODAY + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError) as exc:
        system_mod._parse_app_log_range(future, future)
    assert "晚于今天" in str(exc.value)


@allure.feature("app.log 下载")
@allure.story("下载代理")
def test_download_without_dates_uses_default(client):
    """不传日期：URL 不带 query，落盘沿用 app.log，回传文件清单"""
    _FakeClient.resp = _FakeResp(headers={"x-log-files": "app.log"}, chunks=[b"hello\n"])
    body = client.get("/api/applog/download?source=pc").json()
    assert body["ok"] is True
    assert "?" not in _FakeClient.last_url
    data = body["data"]
    assert os.path.basename(data["path"]) == "app.log"
    assert data["files"] == ["app.log"]
    assert data["days"] == 1
    with open(data["path"], "rb") as f:
        assert f.read() == b"hello\n"


@allure.feature("app.log 下载")
@allure.story("下载代理")
def test_download_with_range_passes_params(client):
    """指定日期范围：参数透传给下游，跨天文件按日期命名"""
    _FakeClient.resp = _FakeResp(
        headers={"x-log-files": f"app.log.{_D1},app.log.{_D2}"}, chunks=[b"a", b"b"])
    body = client.get(
        f"/api/applog/download?source=online&start_date={_D1}&end_date={_D2}").json()
    assert body["ok"] is True
    assert f"start_date={_D1}" in _FakeClient.last_url
    assert f"end_date={_D2}" in _FakeClient.last_url
    data = body["data"]
    assert os.path.basename(data["path"]) == f"app_online_{_D1}_{_D2}.log"
    assert data["files"] == [f"app.log.{_D1}", f"app.log.{_D2}"]
    assert data["days"] == 2


@allure.feature("app.log 下载")
@allure.story("日期范围校验")
def test_start_after_end_rejected(client):
    """开始日期晚于结束日期：返回可读提示，且不请求下游"""
    _FakeClient.last_url = ""
    body = client.get(f"/api/applog/download?start_date={_D2}&end_date={_D1}").json()
    assert body["ok"] is False
    assert "晚于结束日期" in body["message"]
    assert _FakeClient.last_url == ""


@allure.feature("app.log 下载")
@allure.story("日期范围校验")
def test_start_after_today_rejected(client):
    """开始日期晚于今天：返回可读提示"""
    future = (_TODAY + timedelta(days=1)).isoformat()
    body = client.get(f"/api/applog/download?start_date={future}&end_date={future}").json()
    assert body["ok"] is False
    assert "晚于今天" in body["message"]


@allure.feature("app.log 下载")
@allure.story("日期范围校验")
def test_invalid_date_format_rejected(client):
    """日期格式非法：返回可读提示"""
    body = client.get("/api/applog/download?start_date=2026/12/15").json()
    assert body["ok"] is False
    assert "日期格式非法" in body["message"]


@allure.feature("app.log 下载")
@allure.story("错误透传")
def test_downstream_404_detail_forwarded(client):
    """下游 404：detail 透传，提示范围内没有文件"""
    _FakeClient.resp = _FakeResp(
        status_code=404,
        body=json.dumps({"detail": "2026-12-15 ~ 2026-12-15 范围内没有可下载的 app.log 文件"}).encode())
    body = client.get("/api/applog/download").json()
    assert body["ok"] is False
    assert "没有可下载" in body["message"]


@allure.feature("app.log 下载")
@allure.story("错误透传")
def test_downstream_400_detail_forwarded(client):
    """下游 400：detail 透传为日期范围非法"""
    _FakeClient.resp = _FakeResp(
        status_code=400,
        body=json.dumps({"detail": "开始日期 2026-12-18 晚于结束日期 2026-12-17"}).encode())
    body = client.get("/api/applog/download").json()
    assert body["ok"] is False
    assert "日期范围非法" in body["message"]


@allure.feature("app.log 下载")
@allure.story("错误透传")
def test_failed_download_leaves_no_partial_file(client, tmp_path):
    """下载失败：不残留半成品文件"""
    _FakeClient.resp = _FakeResp(status_code=500, body=b"boom")
    body = client.get("/api/applog/download").json()
    assert body["ok"] is False
    logs_dir = tmp_path / "logs"
    assert not logs_dir.exists() or list(logs_dir.glob("*.part")) == []
