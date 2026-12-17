"""ADP 回复形态「截断」判定单测（离线，不触网）

口径：
1) 长文 + 无收尾章节 + 非终止符结尾（原三条件）；
2) 结尾没有形成完整的一句话（停在连接符/未闭合符号/引导词处）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services.adp_ops import _ends_with_incomplete_sentence, _looks_truncated

_LONG = "分析过程正文" * 400  # 超过 2000 字，触发长文分支


def test_long_text_without_terminator_is_truncated():
    """长文 + 无收尾章节 + 非终止符结尾 → 截断"""
    assert _looks_truncated(_LONG + "定位到问题位于蓝牙模块") is True


def test_text_ending_with_dangling_connector_is_truncated():
    """结尾停在连接符上 → 一眼没写完 → 截断"""
    assert _looks_truncated("已经完成日志下载与初步分析，结论如下：") is True
    assert _looks_truncated("分析步骤一共三步，第一步") is True


def test_text_ending_with_dangling_word_is_truncated():
    """结尾以引导词收尾（后面本该有内容却没有）→ 截断"""
    assert _looks_truncated("根因定位到蓝牙协议栈，具体") is True
    assert _looks_truncated("修复建议分为以下几点，例如") is True


def test_text_with_unclosed_bracket_is_truncated():
    """括号/引号不成对 → 断在半截"""
    assert _looks_truncated("调用栈如下（BluetoothService::onStateChanged") is True
    assert _looks_truncated("结论已生成，详见报告（report_full.html") is True


def test_complete_text_is_not_truncated():
    """以完整句号收尾 → 不判截断"""
    assert _looks_truncated("已经完成分析，根因是蓝牙协议栈未处理超时，修复建议已给出。") is False


def test_complete_list_tail_is_not_truncated():
    """正常列表收尾（每条都是完整句子）→ 不判截断"""
    text = "分析结论：\n1. 蓝牙模块未处理连接超时。\n2. 建议增加重试机制。\n3. 需要补充日志。"
    assert _looks_truncated(text) is False


def test_short_text_not_judged_truncated():
    """过短的回复不判截断"""
    assert _looks_truncated("好的，我来分析") is False
    assert _looks_truncated("") is False


def test_clarify_text_not_judged_truncated():
    """澄清/索取信息话术不是截断，不应触发“继续”"""
    assert _looks_truncated("请提供完整的日志附件，我可以继续分析：") is False


def test_has_closing_section_but_tail_broken():
    """已有收尾章节但结尾明显残缺 → 仍判截断"""
    text = ("归因：蓝牙模块连接超时未重试。" * 100) + "\n修复建议如下："
    assert _looks_truncated(text) is True


def test_has_closing_section_and_complete_tail():
    """已有收尾章节且结尾完整 → 不判截断"""
    text = ("归因：蓝牙模块连接超时未重试。" * 100) + "\n修复建议：增加重试机制并补充日志。"
    assert _looks_truncated(text) is False


def test_incomplete_sentence_helper_only_looks_at_last_line():
    """只看最后一行：前面的行有连接符不影响判定"""
    text = "第一步，下载附件\n第二步，解析日志\n第三步，定位根因"
    assert _ends_with_incomplete_sentence(text) is False
    text2 = "第一步，下载附件\n第二步，解析日志\n第三步，定位根因："
    assert _ends_with_incomplete_sentence(text2) is True
