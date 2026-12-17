"""迟到报告检测改造测试：第 1 轮用续接话术、第 2 轮全量重发兜底、460502 让位外层

背景：VCU-526902 单条耗时 3044s（约 50 分钟），根因是 SSE 层内层「迟到报告检测」
用 payload2 = dict(payload) 全量重发原始消息，导致平台重新拉附件、重复整轮推理
（339 万 input token），在首轮 23.9 分钟之外又叠加 21.9 分钟 + 300 秒空等。
"""
import json

import allure
import pytest

from src.services import adp_ops

# 事件时间戳（毫秒）：首轮 start→end 间隔 400 秒，需 > 300 秒才触发迟到检测
_TS_START = 1_000_000
_TS_MID = 1_100_000
_TS_END = 1_400_000
_TS_CONT = 1_500_000

_CONV = "conv-test-0001"
_TRACE = "trace-test-0001"
_ORIGINAL_MSG = "原始分析消息：请根据附件日志定位问题根因并生成 HTML 报告"


def _evt(ts, etype, **extra):
    """构造一行 SSE data 文本"""
    return "data: " + json.dumps({"Type": etype, "Timestamp": ts, **extra})


def _first_stream_lines(with_content_safety=False, end_ts=_TS_END):
    """首轮 SSE 事件：无报告（正文 600+ 字），可选叠加 460502 拦截错误"""
    lines = [
        _evt(_TS_START, "response.created",
             Response={"ConversationId": _CONV, "RecordId": "rcd-1",
                       "ExtraInfo": {"TraceId": _TRACE}}),
        _evt(_TS_MID, "text.delta", Text="分析过程正文。" * 100),
    ]
    if with_content_safety:
        lines.append(_evt(_TS_MID + 1, "error",
                           Error={"Code": "460502", "Message": "抱歉，您这个问题我暂时无法回答"}))
    lines.append(_evt(end_ts, "response.completed",
                      Response={"Status": "success", "ExtraInfo": {}}))
    return lines


def _continue_stream_lines(with_report=False):
    """内层续接轮 SSE 事件"""
    lines = [_evt(_TS_CONT, "response.created",
                  Response={"ConversationId": _CONV, "ExtraInfo": {"TraceId": _TRACE}})]
    if with_report:
        lines.append(_evt(_TS_CONT + 1, "content.added",
                          Content={"Type": "file",
                                   "File": {"FileName": "report_full_case_x.html",
                                            "FileUrl": "https://agent.adp-cos.com/x/report.html"}}))
        lines.append(_evt(_TS_CONT + 2, "text.delta", Text="报告已生成"))
    lines.append(_evt(_TS_CONT + 3, "response.completed",
                      Response={"Status": "success", "ExtraInfo": {}}))
    return lines


class _FakeResp:
    """模拟 httpx 流式响应"""

    def __init__(self, lines):
        self.status_code = 200
        self.headers = {}
        self._lines = lines

    def iter_lines(self):
        return iter(self._lines)


class _FakeStreamCtx:
    """模拟 httpx.stream / client.stream 的上下文管理器"""

    def __init__(self, resp):
        self._resp = resp

    def __enter__(self):
        return self._resp

    def __exit__(self, *args):
        return False


@pytest.fixture()
def adp_env(monkeypatch):
    """打桩 httpx：主流程走 httpx.stream，内层续接走 httpx.Client

    env["first"] 为首轮事件行；env["rounds"] 为内层各轮事件行；
    env["payloads"] 记录内层续接请求的 payload
    """
    env = {"first": [], "rounds": [], "payloads": []}
    monkeypatch.setattr(adp_ops, "_get_adp_cfg", lambda: {
        "url": "https://adp.test/adp/v2/chat",
        "app_key": "test-key",
        "timeout": 60,
        "sse_read_timeout": 180,
        "late_report_wait": 0,
        "late_report_wait2": 0,
        "late_report_max_rounds": 2,
    })
    monkeypatch.setattr(adp_ops.httpx, "stream",
                        lambda *a, **k: _FakeStreamCtx(_FakeResp(env["first"])))

    def _make_client(*args, **kwargs):
        class _Client:
            def stream(self, method, url, json=None, headers=None):
                env["payloads"].append(json)
                idx = len(env["payloads"]) - 1
                lines = env["rounds"][idx] if idx < len(env["rounds"]) else _continue_stream_lines()
                return _FakeStreamCtx(_FakeResp(lines))

            def close(self):
                pass
        return _Client()

    monkeypatch.setattr(adp_ops.httpx, "Client", _make_client)
    return env


@allure.feature("ADP 迟到报告检测")
@allure.story("续接话术替代全量重发")
def test_first_round_uses_continue_prompt(adp_env):
    """第 1 轮续接用我们的续接话术，不再全量重发原始消息；同一会话复用"""
    adp_env["first"] = _first_stream_lines()
    adp_env["rounds"] = [_continue_stream_lines(with_report=True)]

    _full_text, file_urls, _closeout, _s, _e, _tid, _sig = adp_ops.call_adp_sse_stream(
        _ORIGINAL_MSG)

    assert len(adp_env["payloads"]) == 1
    sent = adp_env["payloads"][0]
    # 关键断言：发的是续接话术，不是整段原始消息
    assert sent["Contents"][0]["Text"] == adp_ops.LATE_REPORT_CONTINUE_PROMPT
    assert sent["Contents"][0]["Text"] != _ORIGINAL_MSG
    # 同一会话复用（平台侧保留上下文，不重拉附件）
    assert sent["ConversationId"] == _CONV
    # 报告已落地
    assert any(f["name"].endswith(".html") for f in file_urls)


@allure.feature("ADP 迟到报告检测")
@allure.story("全量重发兜底")
def test_second_round_falls_back_to_full_resend(adp_env):
    """第 1 轮续接话术无产出时，第 2 轮回退全量重发，保证报告最终能落地"""
    adp_env["first"] = _first_stream_lines()
    # 第 1 轮无报告且无新内容 → 触发第 2 轮
    adp_env["rounds"] = [_continue_stream_lines(with_report=False),
                         _continue_stream_lines(with_report=True)]

    adp_ops.call_adp_sse_stream(_ORIGINAL_MSG)

    assert len(adp_env["payloads"]) == 2
    # 第 1 轮：续接话术
    assert adp_env["payloads"][0]["Contents"][0]["Text"] == adp_ops.LATE_REPORT_CONTINUE_PROMPT
    # 第 2 轮：全量重发兜底（原始消息原样重发）
    assert adp_env["payloads"][1]["Contents"][0]["Text"] == _ORIGINAL_MSG


@allure.feature("ADP 迟到报告检测")
@allure.story("内容安全拦截让位外层")
def test_content_safety_skips_inner_detection(adp_env):
    """460502 内容安全拦截不在内层处理：让位给外层脱敏续接，避免重复整轮推理"""
    adp_env["first"] = _first_stream_lines(with_content_safety=True)
    adp_env["rounds"] = []

    _txt, _fu, _co, _s, _e, _tid, sig = adp_ops.call_adp_sse_stream(_ORIGINAL_MSG)

    assert sig["error_code"] == "460502"
    # 内层未发起任何续接请求（无全量重发）
    assert adp_env["payloads"] == []


@allure.feature("ADP 迟到报告检测")
@allure.story("短流不触发")
def test_short_stream_skips_detection(adp_env):
    """首轮耗时 <= 300 秒时不触发迟到检测"""
    adp_env["first"] = _first_stream_lines(end_ts=_TS_START + 200_000)
    adp_env["rounds"] = []

    adp_ops.call_adp_sse_stream(_ORIGINAL_MSG)

    assert adp_env["payloads"] == []


@allure.feature("ADP 迟到报告检测")
@allure.story("续接轮不重复检测")
def test_continue_call_skips_inner_detection(adp_env):
    """传入 conversation_id 的续接轮不再触发内层迟到检测

    续接轮由外层 run_adp_single 统一做续接决策，内层再检测会形成内外嵌套、放大耗时
    """
    adp_env["first"] = _first_stream_lines()
    adp_env["rounds"] = []

    adp_ops.call_adp_sse_stream("继续", conversation_id=_CONV)

    assert adp_env["payloads"] == []
