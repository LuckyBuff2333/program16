"""文本路径时间提取单元测试（黄金测试集）

覆盖 src/clients/jira_client.py 文本路径的时间识别能力：

    _parse_datetime_string     多格式日期时间解析（含「时分在前、日期在后」）
    _extract_times_from_text   文本时间提取主干（日期在前 / 时分在前 / 独立时分）

设计约束：
1. 全部为纯函数级测试，不访问网络/磁盘/数据库，可在 CI 独立运行；
2. 用例分三类组织：新增格式、既有格式回归、非法输入；
3. 断言值以实现的真实行为校准，非法输入用显式特征化断言标注。
"""
from datetime import datetime

import pytest

from src.clients import jira_client as jc


def _times(text, date_str="", year=""):
    """提取文本中的全部时间，返回标准化时间字符串列表"""
    return [t[0] for t in jc._extract_times_from_text(text, year=year, date_str=date_str)]


# ══════════════════════════════════════════════════════════════════════════════
# 1. 新增格式：时分在前、日期在后
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("text,expected", [
    ("15:14 2026/12/17", "2026-12-17 15:14:00"),
    ("15:14 2026-12-17", "2026-12-17 15:14:00"),
    ("15:14 2026.12.17", "2026-12-17 15:14:00"),
    ("15:14:30 2026/12/17", "2026-12-17 15:14:30"),
    ("15：14 2026/12/17", "2026-12-17 15:14:00"),        # 全角冒号
    ("复现时间：15：14 2026/12/17", "2026-12-17 15:14:00"),  # 中文标签 + 全角冒号
    ("触发时间 15:14, 2026/12/17", "2026-12-17 15:14:00"),   # 逗号分隔
    ("15:14\n2026/12/17", "2026-12-17 15:14:00"),            # 换行分隔
])
def test_time_first_format_recognized(text, expected):
    """新增格式：时分在前、日期在后应解析为完整日期时间"""
    assert expected in _times(text)


def test_time_first_beats_created_date():
    """新格式自带日期，优先于工单创建日期补全的结果"""
    assert _times("15:14 2026/12/17", date_str="2026-11-01") == ["2026-12-17 15:14:00"]


def test_time_first_parse_datetime_string():
    """解析函数直接支持「时分在前、日期在后」格式"""
    parsed = jc._parse_datetime_string("15:14 2026/12/17")
    assert parsed is not None
    assert parsed[0] == "2026-12-17 15:14:00"
    assert parsed[1] == datetime(2026, 12, 17, 15, 14, 0)


def test_time_first_in_description():
    """整单描述链路：描述中的新格式应被识别为完整时间"""
    issue = {"fields": {
        "created": "2026-12-17T09:00:00.000+0800",
        "summary": "VCU 复现问题",
        "description": "复现时间：15：14 2026/12/17\n其他描述",
        "attachment": [],
    }}
    time_str, source = jc.extract_trigger_time_from_issue(issue, return_source=True)
    assert time_str == "2026-12-17 15:14:00"
    assert source == "描述"


def test_time_first_in_summary_not_treated_as_time_only():
    """标题含新格式时带完整日期，不再走“仅时间+创建日期补全”的模糊路径"""
    issue = {"fields": {
        "created": "2026-12-17T09:00:00.000+0800",
        "summary": "VCU 15:14 2026/12/17 复现问题",
        "attachment": [],
    }}
    time_str, source = jc.extract_trigger_time_from_issue(issue, return_source=True)
    assert time_str == "2026-12-17 15:14:00"
    assert source == "标题"


# ══════════════════════════════════════════════════════════════════════════════
# 2. 既有格式回归
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("text,expected", [
    ("2026-12-17 15:14:00", "2026-12-17 15:14:00"),
    ("2026/12/17 15:14", "2026-12-17 15:14:00"),
    ("2026.12.17 15:14", "2026-12-17 15:14:00"),
])
def test_date_first_format_unchanged(text, expected):
    """回归：日期在前的既有格式识别结果不变"""
    assert expected in _times(text)


def test_time_only_still_uses_created_date():
    """回归：只有时分的文本仍按工单创建日期补全"""
    assert _times("15:14", date_str="2026-12-17") == ["2026-12-17 15:14:00"]


def test_no_time_text_returns_empty():
    """回归：无时间文本不产出候选"""
    assert _times("无时间文本", date_str="2026-12-17") == []


# ══════════════════════════════════════════════════════════════════════════════
# 3. 非法输入
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("text", [
    "15:70 2026/12/17",   # 分钟越界
    "25:14 2026/12/17",   # 小时越界
])
def test_time_first_invalid_clock_produces_nothing(text):
    """非法时刻不产出任何候选"""
    assert _times(text, date_str="2026-12-17") == []
    assert jc._parse_datetime_string(text) is None


@pytest.mark.parametrize("text", [
    "15:14 2026/13/45",   # 日期越界
    "15:14 20261217",     # 日期缺少分隔符（紧凑写法未纳入本次支持范围）
])
def test_time_first_invalid_date_falls_back_to_created_date(text):
    """非法日期不采用，按创建日期补全时分（与既有宽松行为一致）"""
    assert _times(text, date_str="2026-12-17") == ["2026-12-17 15:14:00"]
    assert jc._parse_datetime_string(text) is None
