# -*- coding: utf-8 -*-
import src.api.routes.trigger as trigger
from src.clients import feishu_client


def test_latest_error_mapping_only_reads_failed_records(monkeypatch):
    monkeypatch.setattr("src.config.load_config", lambda: {
        "feishu_bitable": {"app_token": "app-token", "table_id": "table-id"}
    })
    records = [
        # 同一 Jira：最新记录成功，必须忽略，取较早的失败记录
        {"fields": {
            "jira号": " VCU-1 ", "分析结果": "成功", "分析开始时间": "2026-12-23 10:00:00",
            "错误类型": "NO_PROBLEM_TIME", "错误分类": "成功记录不应命中",
            "分析问题时间": "2026-12-23 09:00:00",
        }},
        {"fields": {
            "jira号": "VCU-1", "分析结果": "失败", "分析开始时间": "2026-12-22 10:00:00",
            "错误类型": "NO_PROBLEM_TIME", "错误分类": "无时间信息",
            "分析问题时间": "2026-12-22 09:00:00",
        }},
        # 只有成功记录：不应产生映射
        {"fields": {
            "jira号": "VCU-2", "分析结果": "成功", "分析开始时间": "2026-12-23 11:00:00",
            "错误类型": "NO_LOG_ATTACHMENT", "错误分类": "不应命中",
            "分析问题时间": "2026-12-23 10:00:00",
        }},
        # 带空白的失败值也应正常命中
        {"fields": {
            "jira号": "VCU-3", "分析结果": " 失败 ", "分析开始时间": "2026-12-23 12:00:00",
            "错误类型": "NO_PROBLEM_TIME", "错误分类": "无时间信息",
            "分析问题时间": "2026-12-23 11:00:00",
        }},
    ]
    monkeypatch.setattr(feishu_client, "list_bitable_records", lambda *a, **k: records)
    trigger._ERROR_MAP_CACHE.clear()

    result = trigger._query_latest_error_mappings(["VCU-1", "VCU-2", "VCU-3"], with_meta=True)

    assert result["VCU-1"]["mapping"] == "无时间信息"
    assert result["VCU-1"]["analysis_problem_time"] == "2026-12-22 09:00:00"
    assert "VCU-2" not in result
    assert result["VCU-3"]["mapping"] == "无时间信息"
    trigger._ERROR_MAP_CACHE.clear()
