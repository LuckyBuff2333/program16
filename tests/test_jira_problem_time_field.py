"""Jira「问题发生时间」字段优先短路测试

背景：Jira 新增自定义字段 customfield_14115（问题发生时间，datetime 类型），由人工填写。
所有时间提取入口第一步先读该字段：
- 有值：直接作为问题发生时间，跳过常规提取链路（视频/评论/文本/图片/附件名）；
- 值为「无」/空、或历史工单根本没有该字段：继续走原有时间提取链路。
"""
import asyncio
import json
import threading
from unittest.mock import patch

import allure

from src.clients.jira_client import PROBLEM_TIME_FIELD_ID, extract_problem_time_field

FIELD_TIME = "2026-12-15 08:17:00"
FIELD_RAW = "2026-12-15T08:17:00.000+0800"


def _make_issue(field_value=None, with_field=True, attachments=None):
    """构造最小 issue 结构：fields 含自定义字段与附件列表"""
    fields = {"attachment": attachments or []}
    if with_field:
        fields[PROBLEM_TIME_FIELD_ID] = field_value
    return {"key": "VCU-582924", "fields": fields}


class _FakeRequest:
    """最小 Request 替身：仅提供批量提取端点用到的接口"""

    def __init__(self, body=None):
        self._body = body or {}
        self.client = type("Client", (), {"host": "127.0.0.1"})()
        self.headers = {"user-agent": "pytest"}

    async def json(self):
        return self._body

    async def is_disconnected(self):
        return False


def _parse_sse(text):
    """把 SSE 文本解析成事件字典列表"""
    events = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            events.append(json.loads(line[6:]))
        except json.JSONDecodeError:
            continue
    return events


# ── 字段取值单元测试 ──


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_field_with_value_returns_standard_time():
    """字段有值时返回标准时间字符串（JIRA datetime 带时区，截断时区后解析）"""
    issue = _make_issue("2026-12-15T08:17:00.000+0800")
    assert extract_problem_time_field(issue) == "2026-12-15 08:17:00"


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_field_none_treated_as_empty():
    """字段为 None（JIRA 页面显示「无」）时按无值处理"""
    assert extract_problem_time_field(_make_issue(None)) == ""


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_field_placeholder_text_treated_as_empty():
    """字段值为「无」等占位文案时按无值处理"""
    for text in ("无", "", "None", "null", "-"):
        assert extract_problem_time_field(_make_issue(text)) == ""


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_field_absent_treated_as_empty():
    """历史工单不存在该字段键时按无值处理，继续走常规提取"""
    assert extract_problem_time_field(_make_issue(with_field=False)) == ""


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_field_invalid_value_treated_as_empty():
    """字段值无法解析为时间时按无值处理，不阻断提取"""
    assert extract_problem_time_field(_make_issue("not-a-time")) == ""


# ── 批量提取主链路（/api/trigger/batch_extract_time）──


def _run_batch_extract(issue, bugid="VCU-582924"):
    """跑一次批量提取，返回 (逐条结果列表, 写入云端的时间字典)"""
    from src.api.routes import trigger as trigger_api

    saved = {}

    def _fake_batch_save(batch_buf, sources_buf):
        saved.update(batch_buf)
        return True

    async def _drive():
        resp = await trigger_api.batch_extract_time(
            _FakeRequest({"bugids": [bugid]}))
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
        return "".join(chunks)

    with patch("src.clients.jira_client.fetch_issue", return_value=issue), \
            patch("src.services.trigger_ops._batch_save_trigger_times_to_cloud",
                  _fake_batch_save), \
            patch("src.services.trigger_ops._save_trigger_time_to_csv",
                  lambda *a, **k: None):
        text = asyncio.run(_drive())

    items = []
    for evt in _parse_sse(text):
        if evt.get("type") == "progress_batch":
            items.extend(evt.get("items") or [])
    return items, saved


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_batch_extract_uses_field_and_skips_normal_chain():
    """字段有值时直接采用并跳过常规提取（即使没有日志附件也要命中）"""
    items, saved = _run_batch_extract(_make_issue("2026-12-15T08:17:00.000+0800"))
    assert len(items) == 1
    assert items[0]["source"] == "JIRA字段"
    assert items[0]["time"] == "2026-12-15 08:17:00"
    assert saved.get("VCU-582924") == "2026-12-15 08:17:00"


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_batch_extract_falls_back_when_field_empty():
    """字段为「无」时继续走原有提取链路（无日志附件 → no_log）"""
    items, saved = _run_batch_extract(_make_issue(None))
    assert len(items) == 1
    assert items[0]["source"] != "JIRA字段"
    assert items[0]["source"] == "no_log"
    assert not saved


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_batch_extract_falls_back_when_field_absent():
    """历史工单无该字段时继续走原有提取链路"""
    items, saved = _run_batch_extract(_make_issue(with_field=False))
    assert len(items) == 1
    assert items[0]["source"] == "no_log"
    assert not saved


# ── 云端缓存批量提取链路（/api/trigger_time/cache_batch_extract）──


def _run_cache_batch(issue, bugid="VCU-582924"):
    """跑一次缓存批量提取，返回 (逐条结果列表, 写入云端的时间字典, 视频提取调用次数)"""
    from src.services import trigger_service

    saved = {}
    video_calls = []

    def _fake_video_extractor(_issue):
        video_calls.append(1)
        return "2020-01-01 00:00:00"

    async def _drive():
        gen = trigger_service.generate_extract_events(
            bugids=[bugid],
            old_times={},
            video_first=True,
            stop_event=threading.Event(),
            progress_loader=lambda: {},
            progress_saver=lambda _p: None,
            video_extractor=_fake_video_extractor,
            cloud_saver=lambda bid, tt: saved.update({bid: tt}),
            video_suffixes=(".mp4", ".mkv"),
            request=_FakeRequest(),
        )
        chunks = []
        async for chunk in gen:
            chunks.append(chunk)
        return "".join(chunks)

    with patch("src.clients.jira_client.fetch_issue", return_value=issue):
        text = asyncio.run(_drive())

    results = []
    for evt in _parse_sse(text):
        if evt.get("type") == "progress":
            results.append(evt)
    return results, saved, video_calls


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_cache_batch_extract_uses_field():
    """缓存批量提取链路同样优先采用字段值，且不再走视频提取"""
    results, saved, video_calls = _run_cache_batch(
        _make_issue("2026-12-15T08:17:00.000+0800"))
    assert len(results) == 1
    assert results[0]["source"] == "JIRA字段"
    assert results[0]["time"] == "2026-12-15 08:17:00"
    assert saved.get("VCU-582924") == "2026-12-15 08:17:00"
    assert not video_calls


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_cache_batch_extract_falls_back_when_field_empty():
    """缓存批量提取链路字段为空时继续走原有提取链路"""
    results, saved, _ = _run_cache_batch(_make_issue(None))
    assert len(results) == 1
    assert results[0]["source"] != "JIRA字段"
    assert not saved


# ── 公共提取入口（文本/字段总入口）──


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_public_extract_entry_prefers_field():
    """jira_client 公共提取入口优先采用字段值，并返回对应来源"""
    from src.clients import jira_client
    issue = _make_issue(FIELD_RAW)
    assert jira_client.extract_trigger_time_from_issue(issue) == FIELD_TIME
    assert jira_client.extract_trigger_time_from_issue(issue, return_source=True) == (FIELD_TIME, "JIRA字段")


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_public_extract_entry_falls_back_when_field_empty():
    """字段为空时公共提取入口仍走原有文本提取链路"""
    from src.clients import jira_client
    issue = _make_issue(None)
    issue["fields"]["summary"] = "无时间线索的标题"
    assert jira_client.extract_trigger_time_from_issue(issue) == ""


# ── 视频/图片提取入口 ──


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_video_entry_prefers_field():
    """视频提取入口优先采用字段值，跳过视频 OCR"""
    from src.services.server_legacy import _diag_extract_time_from_video_simple
    assert _diag_extract_time_from_video_simple(_make_issue(FIELD_RAW)) == FIELD_TIME


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_image_entry_prefers_field():
    """图片提取入口优先采用字段值，跳过图片 OCR"""
    from src.services.server_legacy import _diag_extract_time_from_images
    tt, detail = _diag_extract_time_from_images(_make_issue(FIELD_RAW), {}, 30, "VCU-582924")
    assert tt == FIELD_TIME
    assert detail == "JIRA字段"


# ── trigger.py 共用提取链路 ──


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_extract_time_common_prefers_field():
    """共用提取链路（JQL/手动提取与链接提取）优先采用字段值"""
    from src.api.routes import trigger as trigger_api
    tt, source = trigger_api._extract_time_common(_make_issue(FIELD_RAW), [], {}, 60, "VCU-582924")
    assert tt == FIELD_TIME
    assert source == "JIRA字段"


# ── 重新提取接口 ──


def _run_re_extract(issue, bugid="VCU-582924"):
    """跑一次重新提取接口，返回 (响应体, 写入云端的时间字典)"""
    from src.api.routes import trigger as trigger_api
    from src.schemas.trigger import BugidListRequest

    saved = {}

    def _fake_save(bid, tt, **_kwargs):
        saved[bid] = tt

    with patch("src.clients.jira_client.fetch_issue", return_value=issue), \
            patch("src.services.trigger_ops._save_trigger_time_to_cloud", _fake_save):
        resp = asyncio.run(trigger_api.re_extract(
            BugidListRequest(bugids=[bugid]), _FakeRequest()))
    return json.loads(resp.body), saved


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_re_extract_prefers_field():
    """重新提取接口优先采用字段值并写入云端"""
    body, saved = _run_re_extract(_make_issue(FIELD_RAW))
    results = body["data"]["results"]
    assert len(results) == 1
    assert results[0]["trigger_time"] == FIELD_TIME
    assert results[0]["success"] is True
    assert saved.get("VCU-582924") == FIELD_TIME


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_re_extract_falls_back_when_field_empty():
    """字段为空时重新提取仍走原有链路（无视频/附件时提取失败）"""
    body, saved = _run_re_extract(_make_issue(None))
    results = body["data"]["results"]
    assert results[0]["success"] is False
    assert not saved


# ── 单条提取接口（/api/test/trigger_time）──


def _run_single_trigger_time(issue, bugid="VCU-582924"):
    """跑一次单条触发时间提取接口，返回 (响应体, 写入云端的时间字典)"""
    from src.api.routes import testing as testing_api

    saved = {}

    def _fake_save(bid, tt, **_kwargs):
        saved[bid] = tt

    with patch("src.clients.jira_client.fetch_issue", return_value=issue), \
            patch("src.services.trigger_ops._load_trigger_times_from_cloud", return_value={}), \
            patch("src.services.trigger_ops._save_trigger_time_to_cloud", _fake_save):
        resp = asyncio.run(testing_api.test_trigger_time(_FakeRequest({"bugid": bugid})))
    return json.loads(resp.body), saved


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_single_trigger_time_prefers_field():
    """单条提取接口优先采用字段值，来源标注为 JIRA字段"""
    body, saved = _run_single_trigger_time(_make_issue(FIELD_RAW))
    assert body["ok"] is True
    assert body["data"]["trigger_time"] == FIELD_TIME
    assert body["data"]["source"] == "JIRA字段"
    assert saved.get("VCU-582924") == FIELD_TIME


@allure.feature("触发时间提取")
@allure.story("Jira问题发生时间字段")
def test_single_trigger_time_falls_back_when_field_empty():
    """字段为空时单条提取仍走原有链路（无 gmlogger 附件直接跳过）"""
    body, saved = _run_single_trigger_time(_make_issue(None))
    assert body["ok"] is False
    assert not saved
