"""ADP 降级判定单测：只以报告 HTML 的可见正文为准

背景：早期实现拿智能体回复正文判“降级”，而回复正文是分析过程叙述，会引用
被分析代码里的“降级”字样（如“扫描被降级为只调度不扫描”），导致正常分析被
误标成“降级完成”。现在只认报告本身的可见正文。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services.adp_ops import (
    _report_is_degraded, _report_visible_text, _report_html_is_degraded,
)


def test_visible_text_strips_script_style_and_tags():
    html = ("<html><head><style>.a{color:red}</style>"
            "<script>var x='降级';</script></head>"
            "<body><h1>报告标题</h1><p>正文内容</p></body></html>")
    vis = _report_visible_text(html)
    assert "报告标题" in vis and "正文内容" in vis
    assert "color:red" not in vis
    assert "var x" not in vis
    # script 里的“降级”不是报告正文
    assert "降级" not in vis


def test_html_degraded_only_from_visible_text():
    # 报告可见正文里出现“降级”才算降级交付
    assert _report_html_is_degraded("<html><body><p>本次降级交付</p></body></html>") is True
    # 只有 script 里有“降级”不算
    assert _report_html_is_degraded(
        "<html><script>var s='降级';</script><body>正常报告</body></html>") is False
    # 正常报告不算降级
    assert _report_html_is_degraded("<html><body><h1>现象级归因</h1></body></html>") is False


def test_agent_reply_text_is_not_the_judge():
    """智能体回复正文里的“降级”不再参与判定（历史误判来源）"""
    agent_reply = ('断点 = `start: reuse cached scan results`'
                   '（断开后切页，扫描被降级为"只调度不扫描"）')
    report_html = "<html><body><h1>完整分析报告</h1><h2>现象级归因</h2></body></html>"
    # 规则本身：出现“降级”即算（但只对报告可见正文调用）
    assert _report_is_degraded(agent_reply) is True
    # 报告本身没有“降级” → 不判降级
    assert _report_html_is_degraded(report_html) is False


def test_empty_input_not_degraded():
    assert _report_html_is_degraded("") is False
    assert _report_is_degraded("") is False
    assert _report_visible_text("") == ""
