"""附件缓存周计划清理测试

背景：附件缓存清理原先是「距上次成功清理 ≥ 7 天」才触发，且只在发生下载时顺带执行，
导致缓存长期堆积（实测一度达 99G）。现改为固定周计划：
- 每周三上午 10:00 清理一次
- 每周日晚上 18:00 清理一次

覆盖点：
- 计划点计算（跨周边界正确）
- 每个计划点只清理一次，未到点不清理
- 清理失败不推进时间戳，改为记录重试标记，30 分钟后补偿重试
- 无失败标记时不重复清理（修复原先每次下载都会空跑一遍清理的问题）
"""
import datetime as dt
import os

import allure
import pytest

from src.core import attachment_guard as g

# 2026-12-16 是周三，2026-12-13 是周日，2026-12-09 是上一周三（固定日期，避免依赖运行当天）
WED_10 = dt.datetime(2026, 12, 16, 10, 0).timestamp()
SUN_18 = dt.datetime(2026, 12, 13, 18, 0).timestamp()
PREV_WED_10 = dt.datetime(2026, 12, 9, 10, 0).timestamp()


def _ts(year, month, day, hour=0, minute=0):
    """构造指定时刻的时间戳"""
    return dt.datetime(year, month, day, hour, minute).timestamp()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """把清理相关路径重定向到临时目录，并放开主机限定"""
    monkeypatch.setattr(g, "_cleanup_enabled_on_host", lambda: True)
    monkeypatch.setattr(g, "_CLEANUP_TS_FILE", str(tmp_path / ".last_maintenance_ts"))
    monkeypatch.setattr(g, "_CLEANUP_RETRY_TS_FILE", str(tmp_path / ".last_cleanup_retry_ts"))
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(g, "CACHE_DIR", str(cache_dir))
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(g, "PROJECT_TEMP_DIR", str(temp_dir))
    return tmp_path


def _make_cached_file(cache_dir, name, age_seconds):
    """在缓存目录里造一个指定「年龄」的缓存文件"""
    path = os.path.join(cache_dir, name)
    with open(path, "wb") as f:
        f.write(b"x" * 1024)
    old = dt.datetime.now().timestamp() - age_seconds
    os.utime(path, (old, old))
    return path


@allure.title("计划点：周三 10:00 当刻即为本轮计划点")
def test_schedule_point_wednesday_10():
    with allure.step("周三 10:00 的最近计划点就是周三 10:00"):
        assert g._last_schedule_point(WED_10) == WED_10
    with allure.step("周三 11:00 仍归属周三 10:00"):
        assert g._last_schedule_point(WED_10 + 3600) == WED_10


@allure.title("计划点：周三上午未到点时归属上一个周日 18:00")
def test_schedule_point_before_wednesday():
    before = dt.datetime(2026, 12, 16, 9, 0).timestamp()
    with allure.step("周三 09:00 的最近计划点是上周日 18:00"):
        assert g._last_schedule_point(before) == SUN_18


@allure.title("计划点：周日 18:00 当刻切换到周日计划点")
def test_schedule_point_sunday_evening():
    with allure.step("周日 17:00 仍归属上一周三 10:00"):
        assert g._last_schedule_point(SUN_18 - 3600) == PREV_WED_10
    with allure.step("周日 18:00 切换为周日计划点"):
        assert g._last_schedule_point(SUN_18) == SUN_18
    with allure.step("周日 23:00 仍归属周日 18:00"):
        assert g._last_schedule_point(SUN_18 + 5 * 3600) == SUN_18


@allure.title("计划点：周一归属于上周日 18:00")
def test_schedule_point_monday():
    monday = dt.datetime(2026, 12, 14, 9, 0).timestamp()
    with allure.step("周一 09:00 的最近计划点是上周日 18:00"):
        assert g._last_schedule_point(monday) == SUN_18


@allure.title("计划点：跨月与跨年边界正确")
def test_schedule_point_month_and_year_boundary():
    # 2026-12-31 是周四，其最近计划点是 2026-12-30（周三）10:00
    end_of_year = dt.datetime(2026, 12, 31, 12, 0).timestamp()
    with allure.step("年末周四归属当周周三 10:00"):
        assert g._last_schedule_point(end_of_year) == dt.datetime(2026, 12, 30, 10, 0).timestamp()
    # 2027-01-01 是周五，最近计划点是 2026-12-30（周三）10:00
    new_year = dt.datetime(2027, 1, 1, 12, 0).timestamp()
    with allure.step("元旦周五归属上周三 10:00"):
        assert g._last_schedule_point(new_year) == dt.datetime(2026, 12, 30, 10, 0).timestamp()


@allure.title("计划描述可读且包含两个时点")
def test_schedule_desc():
    desc = g._schedule_desc()
    with allure.step("描述包含周三 10:00 与周日 18:00"):
        assert "周三 10:00" in desc and "周日 18:00" in desc


@allure.title("到达计划点会清理过期缓存，且同一计划点只清理一次")
def test_maintenance_runs_once_per_schedule_point(env):
    expired = _make_cached_file(g.CACHE_DIR, "old.bin", age_seconds=8 * 86400)   # 超 7 天 TTL
    fresh = _make_cached_file(g.CACHE_DIR, "new.bin", age_seconds=3600)
    with allure.step("首次调用（未清理过）应删除过期缓存"):
        g.maintenance()
        assert not os.path.exists(expired)
        assert os.path.exists(fresh)
    with allure.step("同一计划点再次调用不应重复清理"):
        g.maintenance()
        assert os.path.exists(fresh)
    with allure.step("已记录维护时间戳"):
        assert os.path.isfile(g._CLEANUP_TS_FILE)


@allure.title("未到计划点不执行清理")
def test_maintenance_skips_when_already_cleaned(env):
    fresh = _make_cached_file(g.CACHE_DIR, "keep.bin", age_seconds=3600)
    expired = _make_cached_file(g.CACHE_DIR, "old.bin", age_seconds=8 * 86400)
    # 写入「刚刚清理过」的时间戳：晚于最近计划点 → 本轮无需再清
    with open(g._CLEANUP_TS_FILE, "w") as f:
        f.write(str(dt.datetime.now().timestamp()))
    with allure.step("调用后过期文件仍在（未到计划点）"):
        g.maintenance()
        assert os.path.exists(expired)
        assert os.path.exists(fresh)


@allure.title("清理失败不推进时间戳，改写重试标记")
def test_maintenance_failure_writes_retry_marker(env, monkeypatch):
    def _boom():
        raise OSError("模拟清理失败")

    monkeypatch.setattr(g, "prune_cache", _boom)
    monkeypatch.setattr(g, "CLEANUP_MAX_ATTEMPTS", 1)
    with allure.step("清理失败后不写维护时间戳"):
        g.maintenance()
        assert not os.path.isfile(g._CLEANUP_TS_FILE)
    with allure.step("写入重试时间戳"):
        assert os.path.isfile(g._CLEANUP_RETRY_TS_FILE)


@allure.title("失败后 30 分钟内不重复重试，超时后补偿重试")
def test_maintenance_retry_compensation(env, monkeypatch):
    cache_calls = []
    temp_calls = []

    def _count_cache():
        cache_calls.append(1)
        return 0

    def _count_temp():
        temp_calls.append(1)
        return 0

    monkeypatch.setattr(g, "prune_cache", _count_cache)
    monkeypatch.setattr(g, "cleanup_stale_temp", _count_temp)
    # 模拟上次失败：只有重试标记，没有维护时间戳
    failed_at = dt.datetime.now().timestamp() - 600     # 10 分钟前失败
    with open(g._CLEANUP_RETRY_TS_FILE, "w") as f:
        f.write(str(failed_at))

    with allure.step("失败后 30 分钟内不重试"):
        g.maintenance()
        assert len(cache_calls) == 0
    with allure.step("超过 30 分钟后执行补偿重试"):
        with open(g._CLEANUP_RETRY_TS_FILE, "w") as f:
            f.write(str(dt.datetime.now().timestamp() - 1900))
        g.maintenance()
        assert len(cache_calls) == 1
    with allure.step("重试成功后重试标记被清除"):
        assert not os.path.isfile(g._CLEANUP_RETRY_TS_FILE)


@allure.title("无失败标记时不重复空跑清理")
def test_maintenance_no_repeat_without_retry_marker(env, monkeypatch):
    cache_calls = []

    def _count_cache():
        cache_calls.append(1)
        return 0

    def _count_temp():
        return 0

    monkeypatch.setattr(g, "prune_cache", _count_cache)
    monkeypatch.setattr(g, "cleanup_stale_temp", _count_temp)
    with open(g._CLEANUP_TS_FILE, "w") as f:
        f.write(str(dt.datetime.now().timestamp()))
    with allure.step("已清理且无失败标记时直接返回，不重复遍历缓存"):
        g.maintenance()
        assert len(cache_calls) == 0


@allure.title("非白名单主机不执行任何清理")
def test_maintenance_skipped_on_other_host(env, monkeypatch):
    monkeypatch.setattr(g, "_cleanup_enabled_on_host", lambda: False)
    expired = _make_cached_file(g.CACHE_DIR, "old.bin", age_seconds=8 * 86400)
    with allure.step("其他电脑调用维护时缓存不被删除"):
        g.maintenance()
        assert os.path.exists(expired)
    with allure.step("其他电脑也不会写入维护时间戳"):
        assert not os.path.isfile(g._CLEANUP_TS_FILE)


@allure.title("调度线程可启动与停止")
def test_cleanup_scheduler_start_stop(env, monkeypatch):
    monkeypatch.setattr(g, "_CLEANUP_CHECK_INTERVAL", 1)
    with allure.step("启动调度线程"):
        g.start_cleanup_scheduler()
        assert g._cleanup_scheduler_thread is not None
        assert g._cleanup_scheduler_thread.is_alive()
    with allure.step("重复启动不产生第二个线程"):
        first = g._cleanup_scheduler_thread
        g.start_cleanup_scheduler()
        assert g._cleanup_scheduler_thread is first
    with allure.step("停止调度线程"):
        g.stop_cleanup_scheduler()
        assert g._cleanup_scheduler_thread is None


@allure.title("未启用清理的主机不启动调度线程")
def test_scheduler_not_started_on_disabled_host(monkeypatch):
    monkeypatch.setattr(g, "_cleanup_enabled_on_host", lambda: False)
    with allure.step("非清理主机启动调度器应直接返回"):
        g.start_cleanup_scheduler()
        assert g._cleanup_scheduler_thread is None
