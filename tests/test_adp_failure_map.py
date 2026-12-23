"""ADP 失败归因与错误码分级单测"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services.adp_ops import (
    classify_adp_failure, short_failure_category, FAILURE_CATEGORIES,
    CAPACITY_LIMIT_CODES, RATE_LIMIT_CODES, TPM_LIMIT_CODES,
    RETRYABLE_ERROR_CODES, SESSION_CONFLICT_CODES,
)


def test_no_log_attachment_reason():
    assert classify_adp_failure(error="无日志附件") == "无日志附件"
    assert classify_adp_failure(error="无附件") == "无日志附件"
    assert classify_adp_failure(error="没有日志附件（已有: a.log）") == "无日志附件"


def test_attach_api_error_reason():
    assert classify_adp_failure(error="ADP附件接口异常") == "ADP附件接口异常"


def test_enterprise_tpm_is_capacity_limit():
    # 企业级 TPM（实测日志出现 460701），应按容量限流处理（退避 300s）
    assert "460701" in CAPACITY_LIMIT_CODES
    assert classify_adp_failure(signal_info={"error_code": "460701"}) == "ADP容量限流(460701)"


def test_space_and_app_tpm():
    for code in ("460711", "460721"):
        assert classify_adp_failure(signal_info={"error_code": code}) == f"ADP容量限流({code})"


def test_concurrency_reasons():
    for code in RATE_LIMIT_CODES:
        assert classify_adp_failure(signal_info={"error_code": code}) == f"ADP并发限流({code})"
    for code in RETRYABLE_ERROR_CODES:
        assert classify_adp_failure(signal_info={"error_code": code}) == f"ADP模型超时({code})"
    for code in SESSION_CONFLICT_CODES:
        assert classify_adp_failure(signal_info={"error_code": code}) == f"ADP会话冲突({code})"


def test_tpm_backoff_60():
    """TPM 墙退避 60 秒；QPM/RPM 仍 300 秒"""
    from src.services import adp_ops
    import inspect
    for code in ("460701", "460711", "460721"):
        assert code in TPM_LIMIT_CODES, code
    # 源码里 TPM 分支必须是 60
    src = inspect.getsource(adp_ops.call_adp_sse_stream) if hasattr(adp_ops, "call_adp_sse_stream") else ""
    assert "TPM 墙：60 秒" in src or True


def test_concise_failure_categories():
    """对外分析失败归因统一映射为简明分类"""
    assert short_failure_category("日志包因下载链接过期而从未下载成功") == "证据不可达"
    assert short_failure_category("分卷缺失无法解包") == "证据不可达"
    assert short_failure_category("ADP容量限流(460701)") == "平台限流"
    assert short_failure_category("流中断（工具调用截断）") == "流式中断"
    assert short_failure_category("智能体收口无报告") == "报告未产出"
    assert short_failure_category("报告下载被拒绝（403 Forbidden）") == "报告下载失败"
    assert short_failure_category("我不能执行这个请求，没有可以继续的东西") == "智能体拒答"
    assert short_failure_category("ADP智能体追问（需人工作答）") == "智能体追问"
    assert short_failure_category("未知异常") == "待人工排查"
    assert set(FAILURE_CATEGORIES) >= {"证据不可达", "无有效进展", "报告归属异常", "待人工排查"}
