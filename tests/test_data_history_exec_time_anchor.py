"""数据面板批次历史：以「执行时间」为锚点匹配分析记录的回归测试。

覆盖场景：
1. 有执行时间锚点 → 取「分析开始时间」不早于锚点的最早一条记录
2. 锚点晚于全部记录 → 该 Jira 不出现在结果中（不再拿批次执行前的旧记录兜底）
3. 无执行时间 → 回退取「分析开始时间」最新的一条记录
4. 同一文档多行 → 以行内执行时间为准，无行内时间时用文档首行时间兜底
"""
import json

import pytest

from src.api.routes import data as data_routes
from src.api.routes import report as report_routes
from src.clients import feishu_client


def _md(*rows: str) -> str:
    """构造批次文档 Markdown 表格（表头含 jira 即可被解析器识别）"""
    head = "| Jira号 | 执行结果 | 执行时间 | 备注 |\n| --- | --- | --- | --- |\n"
    return head + "\n".join(rows) + "\n"


def _rec(jira: str, start: str, result: str = "成功", problem_time: str = "") -> dict:
    """构造一条数据沉淀表记录"""
    return {
        "record_id": f"rec-{jira}-{start}",
        "fields": {
            "jira号": jira,
            "分析开始时间": start,
            "分析结果": result,
            "分析问题时间": problem_time,
            "触发来源": "parseFullTicket",
            "AI分析结果(飞书链接)": {"link": f"https://example.com/{jira}"},
        },
    }


def _setup(monkeypatch, md: str, records: list) -> None:
    """打桩：文档读取、主表查询、配置加载（全程不触网）"""
    monkeypatch.setattr(feishu_client, "fetch_docx_as_markdown", lambda tk: md)
    monkeypatch.setattr(report_routes, "_get_main_table_records_for_range",
                        lambda start, end: records)
    monkeypatch.setattr(report_routes, "_get_main_table_records", lambda: records)
    monkeypatch.setattr(data_routes, "load_config", lambda: {
        "feishu_bitable": {
            "app_token": "app_test", "table_id": "tbl_test",
            "bugid_field": "jira号", "report_field": "AI分析结果(飞书链接)",
        }
    })


def _rows(md: str, records: list, monkeypatch) -> list:
    """调用数据面板接口并返回结果行列表

    注意：路由参数默认值是 fastapi 的 Query 对象，直接调用时恒为真值，
    必须显式传入 exclude_same_source_success=False，否则会误触发同来源成功过滤。
    """
    _setup(monkeypatch, md, records)
    resp = data_routes.data_history_jira(batch_token="doc_token",
                                         batch_name="", batch_created="",
                                         exclude_same_source_success=False)
    return json.loads(resp.body)["data"]["rows"]


def test_按执行时间锚点取之后最早的一条记录(monkeypatch):
    """锚点之后的记录里应取最早的一条，而不是最新或最早的全部"""
    md = _md("| VCU-100 | 失败 | 2026-12-10 10:00:00 | 备注 |")
    records = [
        _rec("VCU-100", "2026-12-10 09:00:00", "失败"),   # 锚点之前，不应命中
        _rec("VCU-100", "2026-12-10 10:30:00", "失败"),   # 应命中
        _rec("VCU-100", "2026-12-10 11:00:00", "成功"),   # 更晚，不应命中
    ]
    rows = _rows(md, records, monkeypatch)
    assert len(rows) == 1
    assert rows[0]["分析开始时间"] == "2026-12-10 10:30:00"
    assert rows[0]["分析结果"] == "失败"


def test_锚点晚于全部记录时不挂旧记录(monkeypatch):
    """没有锚点之后的记录时，该 Jira 不应退而使用批次执行前的旧记录"""
    md = _md("| VCU-101 | 失败 | 2026-12-10 10:00:00 | 备注 |")
    records = [_rec("VCU-101", "2026-12-10 09:00:00", "成功")]
    rows = _rows(md, records, monkeypatch)
    assert len(rows) == 1
    # 该行仍在结果里，但分析字段为空，没有挂上锚点之前的旧记录
    assert rows[0]["分析开始时间"] == ""
    assert rows[0]["分析结果"] == ""


def test_无执行时间时回退取最新记录(monkeypatch):
    """批次文档没有执行时间时，回退为取分析开始时间最新的一条"""
    md = _md("| VCU-102 | 失败 |  | 备注 |")
    records = [
        _rec("VCU-102", "2026-12-10 09:00:00", "失败"),
        _rec("VCU-102", "2026-12-10 11:00:00", "成功"),
    ]
    rows = _rows(md, records, monkeypatch)
    assert len(rows) == 1
    assert rows[0]["分析开始时间"] == "2026-12-10 11:00:00"


def test_行内执行时间优先于文档首行兜底(monkeypatch):
    """同一文档内某行无执行时间时，用文档首行执行时间作兜底锚点"""
    md = _md(
        "| VCU-103 | 失败 | 2026-12-10 10:00:00 | 首行有锚点 |",
        "| VCU-104 | 失败 |  | 次行无锚点 |",
    )
    records = [
        _rec("VCU-103", "2026-12-10 10:30:00", "失败"),
        _rec("VCU-104", "2026-12-10 10:40:00", "失败"),
        _rec("VCU-104", "2026-12-10 09:00:00", "成功"),
    ]
    rows = _rows(md, records, monkeypatch)
    by_jira = {r["jira号"]: r for r in rows}
    assert by_jira["VCU-103"]["分析开始时间"] == "2026-12-10 10:30:00"
    # VCU-104 用文档首行锚点 10:00，命中 10:40 那条，09:00 那条不参与
    assert by_jira["VCU-104"]["分析开始时间"] == "2026-12-10 10:40:00"
