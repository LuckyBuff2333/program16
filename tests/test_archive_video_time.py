"""压缩包第一层视频的时间提取：main 分卷为唯一权威来源，附件名时间不作兜底

VCU-576218 / VCU-576214 场景：压缩包 20261201_104548.zip 第一层有视频，包内
gmlogger 目录有 main 分卷（2026_11_29_17_56_37 等）。原实现用通用文件名解析器
解析 main 分卷路径，误取路径前缀里的压缩包名时间（2026-12-01 10:45:48），
把日期拼成 2026-12-01 17:56:00，比真实发生时间早两天。
"""
import os
import shutil
import zipfile

import allure

from src.services import server_legacy as sl

# 真实包内结构（VCU-576218 的 20261201_104548.zip）
NAMES = [
    "20261201_104548/20261201_10_33_40_to_10_35_53.mp4",
    "20261201_104548/gmlogger/0-main.log_2026_11_29_17_54_27.gz",
    "20261201_104548/gmlogger/1-main.log_2026_11_29_17_56_37.gz",
    "20261201_104548/gmlogger/2-main.log_2026_11_29_17_58_7.gz",
]
ATTACHMENTS = [{"filename": "20261201_104548.zip",
                "content": "https://example.invalid/20261201_104548.zip", "size": 1024}]


def _setup(monkeypatch, tmp_path, names, ocr_text):
    """构造真实 zip 并桩掉下载/抽帧/OCR，只保留解析与选型逻辑"""
    zp = tmp_path / "archive.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        for n in names:
            zf.writestr(n, b"x" * 32)

    def _fake_download(_url, _headers, dest, **_kw):
        shutil.copy(str(zp), dest)

    monkeypatch.setattr(sl, "_stream_download", _fake_download)
    monkeypatch.setattr(sl, "_extract_video_frames_gpu", lambda *a, **k: [(0, None)])
    monkeypatch.setattr(sl, "_ocr_image_text", lambda *a, **k: ocr_text)
    return sl._extract_time_from_archive_video(
        {"fields": {}}, ATTACHMENTS, {}, 30, "VCU-576218")


@allure.title("仅时分命中 main 分卷后用分卷日期补全，不用压缩包名日期")
def test_hhmm_filled_with_main_date_not_archive_name(monkeypatch, tmp_path):
    """仅时分命中 main 分卷后用分卷日期补全，不用压缩包名上的日期"""
    out = _setup(monkeypatch, tmp_path, NAMES, "登录 五恒 17:56 宁夏回族自治区")
    assert out == "2026-11-29 17:56:00"


@allure.title("时分超出容差时返回空，不用附件名时间兜底")
def test_hhmm_unmatched_returns_empty(monkeypatch, tmp_path):
    """时分与所有 main 分卷都超出 2 分钟容差 → 返回空，不用附件名时间兜底"""
    out = _setup(monkeypatch, tmp_path, NAMES, "登录 五恒 18:30 宁夏回族自治区")
    assert out == ""


@allure.title("压缩包名上的时间不参与结果")
def test_archive_name_time_never_used(monkeypatch, tmp_path):
    """压缩包名 20261201_104548 的时间不参与结果（修复前会得到 2026-12-01 17:56:00）"""
    out = _setup(monkeypatch, tmp_path, NAMES, "17:56")
    assert out != "2026-12-01 17:56:00"
    assert out.startswith("2026-11-29")


@allure.title("完整日期时间与 main 分卷完整比对，命中即采用")
def test_full_datetime_matched_with_main(monkeypatch, tmp_path):
    """OCR 读到完整日期时间时与 main 分卷做完整比对，命中即采用"""
    out = _setup(monkeypatch, tmp_path, NAMES, "2026-11-29 17:56")
    assert out == "2026-11-29 17:56:00"


@allure.title("完整日期时间与 main 分卷不符则舍弃")
def test_full_datetime_unmatched_dropped(monkeypatch, tmp_path):
    """完整日期时间与 main 分卷差两天 → 舍弃，不写回"""
    out = _setup(monkeypatch, tmp_path, NAMES, "2026-12-01 17:56")
    assert out == ""


@allure.title("包内无 main 分卷时仅时分直接放弃")
def test_no_main_volume_hhmm_returns_empty(monkeypatch, tmp_path):
    """包内无 main 分卷时无法校验日期，仅时分直接放弃"""
    names = ["20261201_104548/20261201_10_33_40_to_10_35_53.mp4"]
    out = _setup(monkeypatch, tmp_path, names, "17:56")
    assert out == ""


@allure.title("main 专用解析器只认 main.log 后缀时间")
def test_main_time_parser_ignores_path_prefix():
    """main 专用解析器只认 main.log 后缀时间，不受路径前缀里的压缩包名影响"""
    entry = "20261201_104548/gmlogger/1-main.log_2026_11_29_17_56_37.gz"
    parsed = sl._diag_parse_main_time(os.path.basename(entry))
    assert parsed and parsed[0] == "2026-11-29 17:56:37"
