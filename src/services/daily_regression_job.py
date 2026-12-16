"""每日全量回归：每天 18:00 自动执行一次全量测试并生成报告

背景：每次代码改动都跑全量回归耗时约 6 分钟（588 用例），验证成本过高。
改为分层验证：
- 日常改动：只跑受影响模块的用例，快速反馈；
- 全量回归：由本任务在每天 18:00 统一执行，结果沉淀为 HTML 报告。

执行要点：
- 仅本机执行：主机不在 host_guard.ENABLED_HOSTS 白名单内时不启动调度器，
  其它电脑不产生任何测试负载
- 触发时点：每天 18:00；服务在时点未运行，则当天启动后补跑一次
- 执行方式：子进程调用当前解释器跑 pytest，产出 allure 标准结果
- 报告产物：reports/allure-report/daily_regression/<时间戳>/index.html（仅本地，不进版本库）
- 保留策略：最近 7 天，超期结果与报告自动删除
- 开关：params.daily_regression_enabled（默认启用）
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta

from src.config import PROJECT_ROOT, load_config, setup_logger
from src.core import host_guard, test_report

logger = setup_logger("daily_regression")

RUN_HOUR = 18
RUN_MINUTE = 0
KEEP_DAYS = 7
TIMEOUT_SECONDS = 3600

RESULTS_ROOT = os.path.join(PROJECT_ROOT, "reports", "allure-results", "daily_regression")
REPORT_ROOT = os.path.join(PROJECT_ROOT, "reports", "allure-report", "daily_regression")


def _enabled() -> bool:
    """是否启用每日全量回归。

    双重条件：本机在白名单内（仅这台电脑跑），且配置未显式关闭。
    """
    if not host_guard.is_enabled_host():
        return False
    try:
        params = load_config().get("params") or {}
        return bool(params.get("daily_regression_enabled", True))
    except Exception:
        return True


def _parse_counts(summary_line: str) -> dict:
    """从 pytest 摘要行解析用例统计"""
    def _num(pattern):
        matched = re.search(pattern, summary_line or "")
        return int(matched.group(1)) if matched else 0

    return {
        "passed": _num(r"(\d+) passed"),
        "failed": _num(r"(\d+) failed"),
        "error": _num(r"(\d+) error"),
        "skipped": _num(r"(\d+) skipped"),
    }


def cleanup_expired(keep_days: int = KEEP_DAYS) -> int:
    """清理超过保留期的回归结果与报告，返回删除的目录数"""
    cutoff = datetime.now() - timedelta(days=keep_days)
    removed = 0
    for root in (RESULTS_ROOT, REPORT_ROOT):
        if not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if not os.path.isdir(path):
                continue
            try:
                if datetime.fromtimestamp(os.path.getmtime(path)) < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    if removed:
        logger.info("已清理过期回归报告 %d 个", removed)
    return removed


def run_once(cmd=None) -> dict:
    """执行一次回归测试并生成报告，返回执行摘要。

    :param cmd: 可选的 pytest 命令（默认跑全量 tests/），便于手动跑子集
    """
    started = datetime.now()
    stamp = started.strftime("%Y-%m-%d_%H%M%S")
    results_dir = os.path.join(RESULTS_ROOT, stamp)
    report_dir = os.path.join(REPORT_ROOT, stamp)
    if cmd is None:
        cmd = [sys.executable, "-m", "pytest", "tests/", "-q", "--no-header",
               "-p", "no:cacheprovider", f"--alluredir={results_dir}"]
    else:
        cmd = list(cmd) + [f"--alluredir={results_dir}"]

    logger.info("每日全量回归开始: %s", " ".join(cmd))
    summary_line = ""
    exit_code = -1
    try:
        proc = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True,
                              text=True, timeout=TIMEOUT_SECONDS)
        exit_code = proc.returncode
        lines = [x for x in (proc.stdout or "").strip().splitlines() if x.strip()]
        summary_line = lines[-1] if lines else ""
        if exit_code != 0:
            logger.warning("每日全量回归存在失败用例: %s", summary_line)
    except subprocess.TimeoutExpired:
        summary_line = f"执行超时（>{TIMEOUT_SECONDS}s）"
        logger.error("每日全量回归超时: %s", summary_line)
    except Exception as e:
        summary_line = f"执行异常: {e}"
        logger.error("每日全量回归执行异常: %s", e)

    counts = _parse_counts(summary_line)
    try:
        html_path = test_report.render_allure_report(
            results_dir, report_dir, title=f"每日全量回归 {started:%Y-%m-%d %H:%M}")
    except Exception as e:
        html_path = ""
        logger.warning("回归报告渲染失败: %s", e)
    cleanup_expired()

    elapsed = (datetime.now() - started).total_seconds()
    result = {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "summary": summary_line,
        "counts": counts,
        "elapsed": round(elapsed, 1),
        "results_dir": results_dir,
        "report_path": html_path,
    }
    logger.info("每日全量回归结束: 通过 %d，失败 %d，耗时 %.1fs，报告 %s",
                counts["passed"], counts["failed"], elapsed, html_path or "无")
    return result


_scheduler_started = False
_stop_event = threading.Event()


def _loop():
    """调度循环：每天 18:00 触发一次全量回归（测试放独立线程，不阻塞调度）"""
    last_date = ""
    while not _stop_event.is_set():
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if now.hour * 60 + now.minute >= RUN_HOUR * 60 + RUN_MINUTE and last_date != today:
                last_date = today
                threading.Thread(target=_run_safe, name="daily-regression-runner",
                                 daemon=True).start()
        except Exception as e:
            logger.warning("每日回归调度异常: %s", e)
        _stop_event.wait(60)


def _run_safe():
    """执行一次回归，异常不外泄（线程内）"""
    try:
        run_once()
    except Exception as e:
        logger.error("每日全量回归异常终止: %s", e)


def start_scheduler():
    """启动每日全量回归调度器（幂等）"""
    global _scheduler_started
    if not _enabled():
        logger.info("每日全量回归未启用（params.daily_regression_enabled=false）")
        return
    if _scheduler_started:
        return
    _scheduler_started = True
    _stop_event.clear()
    threading.Thread(target=_loop, name="daily-regression-scheduler", daemon=True).start()
    logger.info("每日全量回归调度器已启动（每天 %02d:%02d）", RUN_HOUR, RUN_MINUTE)


def stop_scheduler():
    """停止每日全量回归调度器"""
    global _scheduler_started
    _stop_event.set()
    _scheduler_started = False
