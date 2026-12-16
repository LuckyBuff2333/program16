"""每日全量回归调度与 Allure 报告渲染测试

覆盖点：
- pytest 摘要行统计解析
- 回归结果与报告的保留期清理
- run_once 端到端：执行 pytest → 产出 allure 结果 → 生成 HTML 报告
- 调度器启停幂等与开关判定
- 报告渲染：状态统计、步骤展示、空结果兜底
"""
import os
import sys
import time

import allure
import pytest

from src.core import test_report
from src.services import daily_regression_job as job


@pytest.fixture
def tmp_roots(tmp_path, monkeypatch):
    """把结果/报告根目录重定向到临时目录，避免污染真实 reports"""
    monkeypatch.setattr(job, "RESULTS_ROOT", str(tmp_path / "results"))
    monkeypatch.setattr(job, "REPORT_ROOT", str(tmp_path / "report"))
    return tmp_path


@allure.title("统计解析：从 pytest 摘要行提取用例数")
def test_parse_counts():
    with allure.step("解析正常摘要行"):
        counts = job._parse_counts("4 failed, 588 passed, 1 warning in 366.92s")
        assert counts["passed"] == 588
        assert counts["failed"] == 4
    with allure.step("解析全通过摘要行"):
        counts = job._parse_counts("588 passed in 300.10s")
        assert counts["passed"] == 588 and counts["failed"] == 0
    with allure.step("空摘要行返回全零"):
        counts = job._parse_counts("")
        assert counts["passed"] == 0 and counts["failed"] == 0


@allure.title("保留期清理：过期目录被删、新目录保留")
def test_cleanup_expired(tmp_roots):
    old_dir = tmp_roots / "results" / "2020-01-01_000000"
    new_dir = tmp_roots / "results" / "2099-01-01_000000"
    for path in (old_dir, new_dir):
        path.mkdir(parents=True)
    stale = time.time() - 30 * 86400
    os.utime(old_dir, (stale, stale))
    with allure.step("清理 30 天前的结果目录"):
        removed = job.cleanup_expired(keep_days=7)
        assert removed == 1
    with allure.step("新目录保留"):
        assert new_dir.exists()
        assert not old_dir.exists()


@allure.title("run_once 端到端：跑用例并产出 HTML 报告")
def test_run_once_generates_report(tmp_roots):
    cmd = [sys.executable, "-m", "pytest", "tests/test_attachment_cleanup_schedule.py",
           "-q", "--no-header", "-p", "no:cacheprovider"]
    with allure.step("执行一次子集回归"):
        result = job.run_once(cmd=cmd)
    with allure.step("用例全部通过"):
        assert result["ok"] is True
        assert result["counts"]["passed"] == 14
        assert result["counts"]["failed"] == 0
    with allure.step("生成 allure 结果与 HTML 报告"):
        assert os.path.isdir(result["results_dir"])
        assert result["report_path"].endswith("index.html")
        assert os.path.isfile(result["report_path"])
    with allure.step("报告内容含用例数"):
        with open(result["report_path"], encoding="utf-8") as fh:
            page = fh.read()
        assert "14" in page and "每日全量回归" in page


@allure.title("run_once 失败用例时标记为不通过")
def test_run_once_detects_failure(tmp_roots, tmp_path):
    failing = tmp_path / "test_fail_demo.py"
    failing.write_text("def test_demo():\n    assert False\n", encoding="utf-8")
    cmd = [sys.executable, "-m", "pytest", str(failing), "-q", "--no-header",
           "-p", "no:cacheprovider"]
    with allure.step("执行含失败用例的回归"):
        result = job.run_once(cmd=cmd)
    with allure.step("结果标记为失败且统计到失败数"):
        assert result["ok"] is False
        assert result["counts"]["failed"] == 1
    with allure.step("报告仍然生成"):
        assert os.path.isfile(result["report_path"])


@allure.title("调度器：启停幂等且可停止")
def test_scheduler_start_stop(monkeypatch):
    monkeypatch.setattr(job, "_enabled", lambda: True)
    with allure.step("启动调度器"):
        job.start_scheduler()
        assert job._scheduler_started is True
    with allure.step("重复启动不报错"):
        job.start_scheduler()
        assert job._scheduler_started is True
    with allure.step("停止调度器"):
        job.stop_scheduler()
        assert job._scheduler_started is False


@allure.title("调度器：开关关闭时不启动")
def test_scheduler_disabled(monkeypatch):
    monkeypatch.setattr(job, "_enabled", lambda: False)
    with allure.step("开关关闭后启动调度器直接返回"):
        job.start_scheduler()
        assert job._scheduler_started is False


@allure.title("报告渲染：空结果也能生成可打开的页面")
def test_render_empty_report(tmp_path):
    results_dir = tmp_path / "empty_results"
    results_dir.mkdir()
    out_dir = tmp_path / "out"
    with allure.step("渲染空结果"):
        path = test_report.render_allure_report(str(results_dir), str(out_dir), title="空报告")
    with allure.step("产出 index.html 且提示无用例"):
        assert os.path.isfile(path)
        with open(path, encoding="utf-8") as fh:
            page = fh.read()
        assert "未采集到用例结果" in page
