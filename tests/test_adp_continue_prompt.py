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


def _run(sse_results):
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
        patch.object(adp, "extract_adp_results", side_effect=_fake_extract),
        patch.object(adp, "save_adp_local", return_value=""),
        patch.object(adp, "upload_adp_raw_json", return_value=""),
        patch.object(adp, "_publish_md_to_feishu", return_value=""),
        patch.object(adp, "_run_trace_skill", return_value=("", "", "")),
        patch.object(adp, "_get_adp_cfg", return_value={
            "max_continues": 6,
            "save_dir": "docs/adp_results",
            "report_folder": "",
            "trace_report_base": "http://127.0.0.1:8060",
        }),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        out = adp.run_adp_single("TEST-1", "描述", "2026-12-18 10:00:00", skip_feishu=True)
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
    """已收案：3 次定向追链接无果 → 不判失败，改发「继续」推进交付"""
    calls, _out = _run([_sse_result(_CASE_CLOSED_TEXT)])
    assert len(calls) == 7                     # 首轮 + 6 轮续接
    assert "FileToURL" in calls[1]             # 前 3 轮仍走定向上传话术
    assert "FileToURL" in calls[3]
    assert calls[4] == "继续"                  # 第 4 轮起转「继续」
    assert calls[5] == "继续"
    assert calls[6] == "继续"


# ===== 8.1 无进展兜底 =====

def test_no_new_content_switches_to_direct_report_prompt():
    """本轮续接无新内容返回 → 不再发「继续」，改发「停止继续取证…」话术"""
    calls, _out = _run([
        _sse_result("正在整理证据材料"),
        _sse_result(""),
        _sse_result("又补了一些线索"),
    ])
    assert calls[1] == "继续"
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
    assert calls[1] == "继续"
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
    assert calls[1] == "继续"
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
    assert calls[1] == "继续"
    assert calls[2] == "继续"
    assert calls[3] == "继续"
    assert not any(c.startswith("停止继续取证") for c in calls)


# ===== 11.3 续接总轮数上限 =====

def test_continue_rounds_capped_at_six():
    """单条续接总轮数上限 6 轮"""
    calls, _out = _run([_sse_result("正在整理证据材料，逐步补充")])
    assert len(calls) == 7                     # 首轮 + 6 轮续接
