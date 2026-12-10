"""main 命中校验：2 分钟容差、多候选取差距最小、空分卷剔除（VCU-579957 场景）"""
import io
import tarfile
from datetime import datetime

from src.services import server_legacy as sl

# VCU-579957 包内 main 分卷文件名时间（gmlogger_2026_12_8_11_37_12.tar.gz）
MAIN_TIMES = [
    ("2026-12-08 11:07:41", datetime(2026, 12, 8, 11, 7, 41)),
    ("2026-12-08 11:15:20", datetime(2026, 12, 8, 11, 15, 20)),
    ("2026-12-08 11:24:18", datetime(2026, 12, 8, 11, 24, 18)),
    ("2026-12-08 11:32:55", datetime(2026, 12, 8, 11, 32, 55)),
    ("2026-12-08 11:37:23", datetime(2026, 12, 8, 11, 37, 23)),
]


def test_multi_candidate_picks_smallest_gap():
    """两张图片分别提取到 11:35 / 11:36，应命中差距最小的 11:36（与 11:37:23 差 83 秒）"""
    ts, diff, ref = sl._match_best_candidate(["2026-12-08 11:35:00", "2026-12-08 11:36:00"], MAIN_TIMES)
    assert ts == "2026-12-08 11:36:00"
    assert abs(diff - 83) < 1
    assert ref == datetime(2026, 12, 8, 11, 37, 23)


def test_candidate_order_irrelevant():
    """候选顺序不影响结果"""
    ts, _, _ = sl._match_best_candidate(["2026-12-08 11:36:00", "2026-12-08 11:35:00"], MAIN_TIMES)
    assert ts == "2026-12-08 11:36:00"


def test_out_of_tolerance_rejected():
    """11:35 距最近分卷 11:32:55 为 125 秒，超出 2 分钟容差 → 不命中"""
    assert sl._match_best_candidate(["2026-12-08 11:35:00"], MAIN_TIMES) == ("", None, None)


def test_other_day_rejected():
    """不同日期即使时分接近也不命中（完整时间按完整比对）"""
    assert sl._match_best_candidate(["2026-12-07 11:36:00"], MAIN_TIMES) == ("", None, None)


def test_full_time_kept_as_is():
    """完整时间命中后返回提取到的完整时间，不被分卷时间替换"""
    ts, diff, _ = sl._match_best_candidate(["2026-12-08 11:36:00"], MAIN_TIMES)
    assert ts == "2026-12-08 11:36:00" and abs(diff - 83) < 1


def test_hhmm_only_candidate():
    """仅时分候选只比对时分，匹配阶段返回原值（补全在命中之后做）"""
    ts, diff, ref = sl._match_best_candidate(["11:36"], MAIN_TIMES)
    assert ts == "11:36" and abs(diff - 83) < 1
    assert ref == datetime(2026, 12, 8, 11, 37, 23)


def test_hhmm_only_cross_midnight():
    """仅时分比对允许跨零点（00:01 与 23:59 环绕后相差 120 秒）"""
    times = [("2026-12-08 23:59:00", datetime(2026, 12, 8, 23, 59, 0))]
    ts, diff, ref = sl._match_best_candidate(["00:01"], times)
    assert ts == "00:01" and abs(diff - 120) < 1
    assert ref.date() == datetime(2026, 12, 8).date()


def test_hhmm_hit_then_fill_with_main_date():
    """先命中再补全：时分命中后，用命中分卷的日期补全成完整时间"""
    assert sl._complete_time_with_ref("11:36", datetime(2026, 12, 8, 11, 37, 23)) == \
        "2026-12-08 11:36:00"
    # 完整时间不做补全
    assert sl._complete_time_with_ref("2026-12-07 11:36:00", datetime(2026, 12, 8, 11, 37, 23)) == \
        "2026-12-07 11:36:00"


def test_fill_uses_hit_main_date():
    """补全日期取自命中的 main 分卷，而不是包名/gmlogger 上传日期（跨天场景）"""
    times_next_day = [("2026-12-09 11:37:23", datetime(2026, 12, 9, 11, 37, 23))]
    ts, _, ref = sl._match_best_candidate(["11:36"], times_next_day)
    assert ts == "11:36"
    assert sl._complete_time_with_ref(ts, ref) == "2026-12-09 11:36:00"


def test_hhmm_only_comment_time_passes_precheck(monkeypatch):
    """_comment_time_hits_main 对仅时分时间不再直接判失败，而是按时分比对"""
    monkeypatch.setattr(sl, "_diag_gmlogger_main_times",
                        lambda *a, **k: {"status": "ok", "main_times": MAIN_TIMES, "all_times": []})
    atts = [{"filename": "gmlogger_2026_12_8_11_37_12.tar.gz",
             "content": "https://example.invalid/log.tar.gz", "size": 1}]
    assert sl._comment_time_hits_main({}, "11:36", atts, {}, 30, "VCU-579957") is True
    # 仅时分与分卷时分差距超容差 → 不命中
    assert sl._comment_time_hits_main({}, "11:35", atts, {}, 30, "VCU-579957") is False


def test_tar_empty_volume_skipped(tmp_path):
    """0 字节空分卷不进入 main 时间集合"""
    tar_path = tmp_path / "gmlogger_2026_12_8_11_37_12.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for name, payload in (("3-main.log_2026_12_8_11_32_55.gz", b"x" * 64),
                              ("4-main.log_2026_12_8_11_37_23.gz", b"")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    times = [t[0] for t in sl._diag_probe_tar_main_times(str(tar_path)).get("main_times", [])]
    assert "2026-12-08 11:32:55" in times
    assert "2026-12-08 11:37:23" not in times


def test_main_hit_best_without_archive(monkeypatch):
    """无压缩包时无法校验，直接采用第一个候选"""
    assert sl._main_hit_best({}, ["2026-12-08 11:36:00"], [], {}, 30, "VCU-579957") == (
        "2026-12-08 11:36:00", 0)


def test_main_hit_best_picks_min(monkeypatch):
    """完整链路：探测到 main 分卷时间后取差距最小的候选"""
    monkeypatch.setattr(sl, "_diag_gmlogger_main_times",
                        lambda *a, **k: {"status": "ok", "main_times": MAIN_TIMES, "all_times": []})
    atts = [{"filename": "gmlogger_2026_12_8_11_37_12.tar.gz",
             "content": "https://example.invalid/log.tar.gz", "size": 1}]
    ts, diff = sl._main_hit_best({}, ["2026-12-08 11:35:00", "2026-12-08 11:36:00"],
                                 atts, {}, 30, "VCU-579957")
    assert ts == "2026-12-08 11:36:00" and abs(diff - 83) < 1


def test_main_hit_best_fills_hhmm_with_main_date(monkeypatch):
    """仅时分候选：先以时分命中，再用命中分卷日期补全输出（VCU-579957 最终结果）"""
    monkeypatch.setattr(sl, "_diag_gmlogger_main_times",
                        lambda *a, **k: {"status": "ok", "main_times": MAIN_TIMES, "all_times": []})
    atts = [{"filename": "gmlogger_2026_12_8_11_37_12.tar.gz",
             "content": "https://example.invalid/log.tar.gz", "size": 1}]
    ts, diff = sl._main_hit_best({}, ["11:35", "11:36"], atts, {}, 30, "VCU-579957")
    assert ts == "2026-12-08 11:36:00" and abs(diff - 83) < 1


def test_comment_time_hits_main_bool_compat(monkeypatch):
    """_comment_time_hits_main 仍返回 bool（jira_client 依赖），无压缩包时放行"""
    assert sl._comment_time_hits_main({}, "2026-12-08 11:36:00", [], {}, 30, "VCU-579957") is True
