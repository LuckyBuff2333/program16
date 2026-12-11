"""评论无效信息屏蔽测试。

规则：
1. 构建信息块（含 BUILD_TIMESTAMP 等构建字段）整条评论无效；
2. 同步工具评论头部的 Date 行是同步时刻而非问题发生时刻，只屏蔽该行，
   同一评论内的人工描述与日志行仍然有效。
"""
from src.clients.jira_client import (_extract_latest_comment_time_raw, _is_dirty_comment,
                                     _strip_invalid_comment_lines,
                                     extract_trigger_time_from_comments)

# 纯构建信息块评论（王东洋手工贴的构建版本信息）
BUILD_COMMENT = """HW：B Sample

验证版本 ：

BUILD_ID=230
APP_BUILD_ID=
BM_BUILD_ID=
HSM_BUILD_ID=
RC_BUILD_ID=
DOMAIN_BUILD_ID=
BUILD_TIMESTAMP=2026-11-16 15:09:39 UTC
MANIFESTS_REVISION=bb03e3390635d6a67501a6906a7988dcb1e0b556
MANIFEST_FILE=rb-patac-8397.xml
BUILD_MODE=new
TARGET_PRODUCT=patacvxmmaxpro
TARGET_BUILD_VARIANT=userdebug
SECURE_BOOT=qcom
BUILD_TAG=jenkins-SeparateStepsForBuild-project_8397_l243-230
MAIN_VERSION=230
SOC_VERSION=230
PROJECT_ID=
Bosch.Baseline=rb-vxmmaxpro_hgy5170-rel1_main_dev_binary_2026.46.6
VIP_VERSION=6VB.188.1.79_Ultra-main-CLEA_U_164"""

# 同步工具评论：头部 Date 是同步时刻，正文是真实日志行（VCU-569073 场景）
SYNC_COMMENT = """(Comment from BOSCH _DATA_SYNC)
------------ BOSCH_SYNC_TOOL ------------
Created by: ZHAO Ansheng(BCSC/EPA4) (ZNO5WX)
Date: 2026-11-16 17:40:59 +08:00
------------ BOSCH_SYNC_TOOL ------------
蓝牙服务挂了，上层查看一下
    Line  35282: 11-11 00:57:08.698  3801  3801 E BluetoothAdapterExt: Bluetooth service(Ext) is null
    Line  37011: 11-11 00:57:08.727  2880  2880 F droid.bluetooth: runtime.cc:714]   at void android.app.ActivityThread.main(java.lang.String[])"""


def test_build_info_comment_is_fully_dirty():
    assert _is_dirty_comment(BUILD_COMMENT) is True


def test_sync_tool_comment_with_logcat_is_not_fully_dirty():
    # 只屏蔽 Date 行，不整条丢弃，评论正文里的日志证据仍然有效
    assert _is_dirty_comment(SYNC_COMMENT) is False


def test_strip_removes_only_date_line():
    cleaned = _strip_invalid_comment_lines(SYNC_COMMENT)
    assert "Date: 2026-11-16 17:40:59" not in cleaned
    assert "11-11 00:57:08.698" in cleaned
    assert "蓝牙服务挂了" in cleaned
    assert "BOSCH_SYNC_TOOL" in cleaned


def test_strip_keeps_normal_comment_untouched():
    normal = "主驾开门后，车机蓝牙搜索不到设备"
    assert _strip_invalid_comment_lines(normal) == normal


def test_comments_list_skips_build_info_block():
    # 构建块里的 BUILD_TIMESTAMP 不能被当成触发时间
    assert extract_trigger_time_from_comments([BUILD_COMMENT]) == ""


def test_latest_comment_time_uses_logcat_time_not_sync_date():
    issue = {"fields": {"comment": {"comments": [
        {"created": "2026-11-16T17:46:11.549+0800", "body": SYNC_COMMENT},
    ]}}}
    assert _extract_latest_comment_time_raw(issue) == "2026-11-11 00:57:08"


def test_latest_comment_time_skips_build_info_comment():
    issue = {"fields": {"comment": {"comments": [
        {"created": "2026-11-17T14:19:11.196+0800", "body": BUILD_COMMENT},
    ]}}}
    assert _extract_latest_comment_time_raw(issue) == ""
