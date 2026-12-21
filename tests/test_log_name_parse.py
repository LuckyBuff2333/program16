"""日志包文件名识别：仅 gmlogger/GMLog 外层文件名作为参考时间

pataclogger / 哈希前缀压缩包仍保留文件名时间解析能力（供包内 main 提取/校验），
但不再作为 `_diag_gmlogger_times` 的外层参考时间（2026-11-25 口径收紧）。
"""
from src.clients.jira_client import parse_log_filename_time
from src.services.server_legacy import _diag_gmlogger_times


def test_common_gmlogger_name():
    times = _diag_gmlogger_times([{"filename": "gmlogger_2026_10_19_21_14_43.tar.gz"}])
    assert times and times[0][0] == "2026-10-19 21:14:43"


def test_gmlog_compact_name():
    times = _diag_gmlogger_times([{"filename": "GMLog_20261027_152355.7z"}])
    assert times and times[0][0] == "2026-10-27 15:23:55"


def test_pataclogger_split_volume_not_reference():
    """pataclogger 外层文件名不作为参考时间，但文件名时间解析能力保留"""
    assert _diag_gmlogger_times([{"filename": "pataclogger_2026_10_27_17_15_0.part01.rar"}]) == []
    parsed = parse_log_filename_time("pataclogger_2026_10_27_17_15_0.part01.rar")
    assert parsed and parsed[0] == "2026-10-27 17:15:00"


def test_hash_prefixed_archive_not_reference():
    """哈希前缀压缩包外层名不作为参考时间，但文件名时间解析能力保留"""
    assert _diag_gmlogger_times([{"filename": "784da062_20261027_173855.7z"}]) == []
    parsed = parse_log_filename_time("784da062_20261027_173855.7z")
    assert parsed and parsed[0] == "2026-10-27 17:38:55"


def test_video_not_treated_as_log():
    assert _diag_gmlogger_times([{"filename": "20261027-170955.mp4"}]) == []


def test_no_timestamp_returns_empty():
    assert _diag_gmlogger_times([{"filename": "gmlogger.7z"}]) == []
