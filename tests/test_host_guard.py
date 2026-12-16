"""本机白名单测试：本地自动化任务（附件清理、每日回归测试）仅在指定电脑执行

背景：附件缓存清理与每日全量回归都会明显占用本机磁盘与 CPU，
不允许在其它部署环境自动执行，因此统一由 host_guard 的主机白名单收口。
"""
import allure

from src.core import attachment_guard as g
from src.core import host_guard
from src.services import daily_regression_job as job


@allure.title("白名单内容：仅登记当前这台电脑")
def test_whitelist_content():
    with allure.step("白名单只包含本机主机名"):
        assert host_guard.ENABLED_HOSTS == {"aiagentladt-HP-Z8-G5-Workstation-Desktop-PC"}


@allure.title("本机判定：白名单内主机返回 True")
def test_enabled_on_whitelisted_host():
    with allure.step("当前主机在白名单内，判定为启用"):
        assert host_guard.is_enabled_host() is True


@allure.title("本机判定：非白名单主机返回 False")
def test_disabled_on_other_host(monkeypatch):
    monkeypatch.setattr(host_guard.socket, "gethostname", lambda: "other-workstation")
    with allure.step("其他电脑判定为不启用"):
        assert host_guard.is_enabled_host() is False


@allure.title("本机判定：获取主机名异常时保守返回 False")
def test_disabled_when_hostname_error(monkeypatch):
    def _boom():
        raise OSError("无法获取主机名")

    monkeypatch.setattr(host_guard.socket, "gethostname", _boom)
    with allure.step("拿不到主机名时不启用任何本地任务"):
        assert host_guard.is_enabled_host() is False


@allure.title("附件清理复用同一份主机白名单")
def test_attachment_guard_shares_whitelist():
    with allure.step("附件清理的白名单来源一致"):
        assert g.CLEANUP_ENABLED_HOSTS is host_guard.ENABLED_HOSTS
    with allure.step("附件清理的判定走公共模块"):
        assert g._cleanup_enabled_on_host() is host_guard.is_enabled_host()


@allure.title("每日回归：非本机不启用、不启动调度器")
def test_daily_regression_local_only(monkeypatch):
    monkeypatch.setattr(job.host_guard, "is_enabled_host", lambda: False)
    with allure.step("非本机时开关判定为关闭"):
        assert job._enabled() is False
    with allure.step("非本机启动调度器直接返回，不产生测试负载"):
        job.start_scheduler()
        assert job._scheduler_started is False