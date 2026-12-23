"""ADP 续接策略单测（离线，不触网）

口径来源：docs/ADP接口问题判别与处理策略.md
- 8.1 智能体收口无报告 → 不发"继续"，改发定向请求；连续 3 次仍无链接才判失败；
     新增增量：若智能体已输出"收案成功"（报告已渲染、只差上传），3 次定向追链接无果后
     不判失败，改发"继续"推进交付；
- 8.1 无进展兜底：连续 2 轮新增 <200 字 → 改发"停止继续取证，直接输出最终结论和 HTML 报告"；
     新增增量：本轮续接无任何新内容返回 → 不再发"继续"，同样切"直接出报告"话术；
- 11.3 单条续接总轮数上限 6 轮。
"""
import os
import sys
from contextlib import ExitStack
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.services.adp_ops as adp

_SIG = {
    "conversation_id": "conv-1", "record_id": "rec-1", "error_code": "",
    "reply_method": "", "response_status": "success", "has_cards": False,
    "request_ack": True, "stream_exc": "",
}

# 智能体已收案：报告已渲染、只差上传
_CASE_CLOSED_TEXT = (
    "收案成功，分析完成，报告已渲染并交付产物同步云盘。\n"
    "/workdir/case_20261217_221729_VCU-549471/\n"
    "- 分析报告：out/report_full_case.html"
)
# 智能体收口但未收案：不会产出可下载链接
_CONCLUDED_TEXT = "分析完成，结论如下：根因是蓝牙协议栈未处理超时，修复建议已给出。"


def _sse_result(text, urls=None):
    """构造一次 SSE 调用的返回元组"""
    return (text, urls or [], None, 1700000000000, 1700000060000, "trace-1", dict(_SIG))


def _fake_extract(full_text, closeout_data, start_ts, end_ts, file_urls):
    """始终判定为「未完成且无报告」，触发续接循环"""
    return {"完成状态": "分析失败", "分析失败归因": "未完成（疑似流中断）"}


def _run(sse_results, fake_extract=None, stop_event=None, max_continues=6):
    """跑一遍 run_adp_single（外部依赖全部 mock），返回 (SSE 调用入参列表, 结果)"""
    calls = []

    def _fake_sse(message, keepalive_cb=None, stop_event=None, conversation_id=None):
        calls.append(message)
        idx = min(len(calls) - 1, len(sse_results) - 1)
        return sse_results[idx]

    patches = [
        patch.object(adp, "query_attachments", return_value=[{"filename": "a.log"}]),
        patch.object(adp, "get_attach_root_cause", return_value=""),
        patch.object(adp, "_is_valid_attachment", return_value=True),
        patch.object(adp, "build_adp_message", return_value="原始消息"),
        patch.object(adp, "call_adp_sse_stream", side_effect=_fake_sse),
        patch.object(adp, "extract_adp_results", side_effect=fake_extract or _fake_extract),
        patch.object(adp, "download_adp_report", return_value={"file_token": "tok", "local_path": "", "error_code": ""}),
        patch.object(adp, "save_adp_local", return_value=""),
        patch.object(adp, "upload_adp_raw_json", return_value=""),
        patch.object(adp, "_publish_md_to_feishu", return_value=""),
        patch.object(adp, "_run_trace_skill", return_value=("", "", "")),
        patch.object(adp, "_get_adp_cfg", return_value={
            "max_continues": max_continues,
            "save_dir": "docs/adp_results",
            "report_folder": "",
            "trace_report_base": "http://127.0.0.1:8060",
        }),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        out = adp.run_adp_single("TEST-1", "描述", "2026-12-18 10:00:00",
                                 skip_feishu=True, stop_event=stop_event)
    return calls, out


# ===== 收案信号判定 =====

def test_case_closed_marker_detected():
    """出现「收案成功/收案完成」→ 已收案，报告已渲染、只差上传"""
    assert adp._looks_case_closed("收案成功！ok=true，报告已渲染") is True
    assert adp._looks_case_closed("收案完成，交付产物齐备") is True


def test_case_closed_marker_not_triggered():
    """未出现收案信号 → 不判已收案"""
    assert adp._looks_case_closed("正在收案中，稍等") is False
    assert adp._looks_case_closed("") is False


# ===== 8.1 收口无报告：定向追链接 =====

def test_concluded_without_case_closed_fails_after_three_requests():
    """未收案的收口：连续 3 次定向追链接无果 → 判「智能体收口无报告」"""
    calls, out = _run([_sse_result(_CONCLUDED_TEXT)])
    assert len(calls) == 4                     # 首轮 + 3 次定向请求
    assert "生成 HTML 分析报告" in calls[1]
    assert "生成 HTML 分析报告" in calls[3]
    assert out["results"]["完成状态"] == "分析失败"


def test_case_closed_switches_to_continue_after_three_requests():
    """已收案：3 次定向追链接无果 → 转「继续」，连续 2 轮无进展后停止"""
    calls, out = _run([_sse_result(_CASE_CLOSED_TEXT)])
    assert len(calls) == 6                     # 首轮 + 3 次上传话术 + 2 次继续
    assert "FileToURL" in calls[1]
    assert "FileToURL" in calls[3]
    assert calls[4] == adp.CONTINUE_STEP_PROMPT
    assert calls[5] == adp.CONTINUE_STEP_PROMPT
    assert out["results"]["分析失败归因"] == "无有效进展"


# ===== 8.1 无进展兜底 =====

def test_no_new_content_switches_to_direct_report_prompt():
    """本轮续接无新内容返回 → 不再发「继续」，改发「停止继续取证…」话术"""
    calls, _out = _run([
        _sse_result("正在整理证据材料"),
        _sse_result(""),
        _sse_result("又补了一些线索"),
    ])
    assert calls[1] == adp.CONTINUE_STEP_PROMPT
    assert calls[2].startswith("停止继续取证")


# ===== 结尾被硬切断的半句 → 判截断 → 发「继续」 =====

# 正文末尾停在半句上（流被中断，而非正常收尾）
_CUT_OFF_TEXT = (
    "数据层准备已启动，日志附件体积较大，分卷下载作业\n"
    "仍在下"
)


def test_cut_off_tail_detected():
    """末行是被硬切断的半句 → 判为没写完"""
    assert adp._ends_with_cut_off("下载作业\n仍在下") is True
    assert adp._ends_with_cut_off("仍在下") is True
    # 括号未成对由既有「结尾不完整」规则覆盖
    assert adp._ends_with_incomplete_sentence("数据层准备（档 0 下") is True
    # 完整句子 / 列表项 / 链接行 / 耗时行 → 不判
    assert adp._ends_with_cut_off("分析已完成，结论如下。") is False
    assert adp._ends_with_cut_off("修复建议：更新依赖版本") is False
    assert adp._ends_with_cut_off("见 https://example.com/a.html") is False
    assert adp._ends_with_cut_off("已处理 22m49s") is False
    assert adp._ends_with_cut_off("") is False
    # 末字是实词的完整短语（只是没写句末标点）→ 不判半句
    assert adp._ends_with_cut_off("正在整理证据材料") is False
    assert adp._ends_with_cut_off("修复建议") is False


def test_cut_off_tail_judged_as_truncated():
    """末行被硬切断 → _looks_truncated 命中 → 走「继续」分支"""
    assert adp._looks_truncated(_CUT_OFF_TEXT) is True


def test_cut_off_tail_sends_continue_not_report_request():
    """正文没写完 → 发「继续」，不发「只补报告」话术"""
    calls, _out = _run([_sse_result(_CUT_OFF_TEXT)])
    assert calls[1] == adp.CONTINUE_TAIL_PROMPT
    assert "生成 HTML 分析报告" not in calls[1]
    assert "请基于当前会话已完成的分析结论" not in calls[1]


# ===== 句子完整性前置：没写完 → 先发「继续」，不走其它续接话术 =====

# 正文既像"已收口"（含"分析完成"）又停在半句上
_MIXED_TEXT = (
    "分析完成，结论如下：根因是蓝牙协议栈未处理超时，修复建议已给出。\n"
    "详见下"
)


def test_incomplete_sentence_takes_priority_over_report_request():
    """正文结尾没成完整句子 → 优先发「继续」，不发「只补报告」话术"""
    calls, _out = _run([_sse_result(_MIXED_TEXT)])
    assert calls[1] == adp.CONTINUE_TAIL_PROMPT
    assert "生成 HTML 分析报告" not in calls[1]
    assert "FileToURL" not in calls[1]


def test_complete_sentence_still_uses_report_request():
    """正文结尾是完整句子 → 走原有正常逻辑（只补报告话术）"""
    calls, _out = _run([_sse_result(_CONCLUDED_TEXT)])
    assert "生成 HTML 分析报告" in calls[1]


def test_incomplete_tail_blocks_force_final_prompt():
    """正文仍是半句 → 不切「停止继续取证」，持续发「继续」"""
    calls, _out = _run([
        _sse_result(_CUT_OFF_TEXT),
        _sse_result(""),
        _sse_result(""),
    ])
    assert calls[1] == adp.CONTINUE_TAIL_PROMPT
    assert calls[2] == adp.CONTINUE_TAIL_PROMPT
    assert calls[3] == adp.CONTINUE_TAIL_PROMPT
    assert not any(c.startswith("停止继续取证") for c in calls)


# ===== 11.3 续接总轮数上限 =====

def test_continue_rounds_capped_at_six_with_structured_progress():
    """有结构化进展时仍受 6 轮续接上限保护"""
    calls, _out = _run([_sse_result("断点定位结果更新，证据行 E1 已确认")])
    assert len(calls) == 7                     # 首轮 + 6 轮续接


def test_no_structured_progress_stops_after_two_rounds():
    """连续 2 轮无结构化进展 → 停止续接，不再续满 6 轮"""
    calls, out = _run([_sse_result("正在整理证据材料，逐步补充")])
    assert len(calls) == 3                     # 首轮 + 2 轮继续
    assert out["results"]["分析失败归因"] == "无有效进展"


def test_evidence_blocker_stops_continuation():
    """证据不可达/链接过期返回 → 不再续接，归因为证据不可达"""
    bad_text = (
        "日志包因下载链接过期而从未下载成功，分卷缺失无法解包。"
        "我不能执行这个请求，本会话没有产生任何结论。"
    )
    calls, out = _run([_sse_result(bad_text)])
    assert len(calls) == 1
    assert out["results"]["分析失败归因"] == "证据不可达"
    assert "下载链接过期" in out.get("failure_detail", "")


def test_explicit_no_conclusion_stops_continuation():
    """智能体明确说没有分析结论 → 不再自动续接"""
    no_conclusion = (
        "当前会话的分析尚未完成，目前不存在任何分析结论可供渲染报告。"
    )
    calls, out = _run([_sse_result(no_conclusion)])
    assert len(calls) == 1
    assert out["results"]["分析失败归因"] in ("报告未产出", "智能体拒答")


def test_captured_report_skips_questionnaire_auto_reply():
    """已捕获报告且收到追问信号 → 不再自动发“继续分析”"""
    sig = dict(_SIG)
    sig["has_cards"] = True
    sse = ("已输出报告", [{"name": "report_full_case.html", "url": "https://agent.adp-cos.com/x/report_full_case.html"}],
           None, 1700000000000, 1700000060000, "trace-1", sig)

    def _extract_with_report(*args, **kwargs):
        return {"完成状态": "完成", "_report_url": "https://agent.adp-cos.com/x/report_full_case.html",
                "_html_file": "report_full_case.html", "agent分析的问题模块": "DemoModule",
                "置信度": "0.8"}

    calls, out = _run([sse], fake_extract=_extract_with_report)
    assert len(calls) == 1
    assert out["results"]["完成状态"] in ("完成", "降级完成", "降级完成-但没模块信息")
    assert not out["results"].get("analysis_failed")


def test_report_identity_guard_rejects_other_jira():
    """报告文件名含其他 Jira 时必须拒绝，防止串案"""
    results = {"_html_file": "VCU-999999_report.html", "_report_url": "https://example.com/VCU-999999_report.html"}
    assert adp._apply_report_identity_guard("VCU-123456", results) is False
    assert results["_report_url"] == ""
    assert results["_report_identity_rejected"] is True


def test_stop_event_blocks_initial_adp_call():
    """开始前已有停止信号 → 不调用 ADP"""
    import threading
    ev = threading.Event()
    ev.set()
    calls, out = _run([_sse_result("不会调用")], stop_event=ev)
    assert calls == []
    assert out["results"]["分析失败归因"] == "流式中断"


def test_continuation_round_evidence_saved():
    """每轮续接需保存 prompt/返回摘要/字符数等证据"""
    calls, out = _run([_sse_result("正在整理证据材料，逐步补充")])
    assert len(calls) >= 2
    rounds = out.get("continuation_rounds") or []
    assert rounds
    assert rounds[0]["jira_key"] == "TEST-1"
    assert rounds[0]["prompt"] == adp.CONTINUE_STEP_PROMPT
    assert "整理证据材料" in rounds[0]["response_excerpt"]


def test_platform_error_code_overrides_text_shape():
    """平台错误码优先于正文形态（如工具标签未闭合）"""
    sig = dict(_SIG)
    sig["error_code"] = "460701"
    sig["error_msg"] = "请求失败，触发当前企业的模型TPM上限。"
    sse = ("<invoke name=\"Bash\">未闭合", [], None, 1700000000000, 1700000060000, "trace-1", sig)
    calls, out = _run([sse], max_continues=0)
    assert len(calls) == 1
    assert out["results"]["分析失败归因"] == "平台限流"


def test_prompt_wording_is_conditional():
    """续接/报告/强制收尾话术不再无条件断言“已有结论”或强迫出报告"""
    assert "如果当前会话已经形成明确结论" in adp.LATE_REPORT_CONTINUE_PROMPT
    assert "如果尚未形成结论" in adp.LATE_REPORT_CONTINUE_PROMPT
    assert "如果当前已经形成明确结论" in adp.REPORT_READY_PROMPT
    assert "如果尚未形成结论" in adp.REPORT_READY_PROMPT
    assert "如果当前尚未形成结论" in adp.FORCE_FINAL_PROMPT
    assert "不要编造结论" in adp.FORCE_FINAL_PROMPT
    assert "不要重复已输出内容" in adp.CONTINUE_TAIL_PROMPT
    assert "不要重复“继续等待”" in adp.CONTINUE_STEP_PROMPT
