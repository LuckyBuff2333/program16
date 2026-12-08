"""错误类型/错误分类最终归类测试：无日志类拆分"""
import pytest

from src.services.troubleshoot_service import _diag_pre_classify
from src.services.report_ops import _classify_failure, _review_category


@pytest.mark.parametrize(
    "error_class,error_type,expected",
    [
        ("没有可下载的日志附件", "NO_LOG_ATTACHMENT", "无日志附件"),
        ("无日志附件", "NO_LOG_ATTACHMENT", "无日志附件"),
        ("解压后未找到可识别的日志文件", "NO_LOG_ATTACHMENT", "压缩包损坏"),
        ("处理后未找到有效的日志文件", "EXTRACTION_NO_LOG", "日志不全"),
    ],
)
def test_pre_classify_no_log_splits(error_class, error_type, expected):
    assert _diag_pre_classify("", error_class, error_type) == expected


def test_error_type_default_without_error_class():
    assert _diag_pre_classify("", "", "NO_LOG_ATTACHMENT") == "无日志附件"
    assert _diag_pre_classify("", "", "EXTRACTION_NO_LOG") == "日志不全"


def test_error_class_wins_for_specific_no_log_description():
    # 数据里存在 EXTRACTION_NO_LOG + 解压后... 的组合，以错误分类的具体描述为准
    assert _diag_pre_classify("", "解压后未找到可识别的日志文件", "EXTRACTION_NO_LOG") == "压缩包损坏"
    assert _diag_pre_classify("", "处理后未找到有效的日志文件", "EXTRACTION_NO_LOG") == "日志不全"


def test_classify_failure_uses_new_categories():
    assert _classify_failure("VCU-1", {"错误分类": "解压后未找到可识别的日志文件", "错误类型": "NO_LOG_ATTACHMENT"}) == "压缩包损坏"
    assert _classify_failure("VCU-2", {"错误分类": "处理后未找到有效的日志文件", "错误类型": "EXTRACTION_NO_LOG"}) == "日志不全"


def test_review_category_keeps_new_categories():
    assert _review_category("无日志附件") == "无日志附件"
    assert _review_category("压缩包损坏") == "压缩包损坏"
    assert _review_category("日志不全") == "日志不全"
