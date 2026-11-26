"""33条验证用例测试脚本（内网高速版）

用法：
    .venv/bin/python scripts/test_33_cases.py

功能：
    - 3路并行执行33条Jira时间提取
    - 使用ROI+GLM-OCR + 压缩包探测 + 文本提取
    - 自动利用本地附件缓存（不重复下载）
    - 输出详细对比报告
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.config import setup_logger
logger = setup_logger("test_33")

# 33条数据：Jira号, 云端错误值, 正确值
CASES = [
    ("VCU-562169", "2026-11-12 15:08:00", "2026-11-10 21:44:00"),
    ("VCU-562147", "2026-10-28 17:47:29", "1970-01-01 08:00:00"),
    ("VCU-561958", "2026-10-22 15:42:51", "2026-10-28 16:29:00"),
    ("VCU-561880", "2026-10-27 04:13:00", "2026-10-20 14:38:00"),
    ("VCU-561871", "2026-10-27 14:41:00", "2026-10-20 14:41:00"),
    ("VCU-561865", "2026-10-28 14:22:15", "2026-10-28 14:16:00"),
    ("VCU-561855", "2026-10-20 13:52:32", "2026-10-20 13:54:00"),
    ("VCU-561854", "2026-10-28 09:54:31", "2026-10-28 09:50:00"),
    ("VCU-561843", "2026-01-01 00:00:18", "2026-10-26 23:53:00"),
    ("VCU-561836", "2026-10-27 20:00:00", "2026-10-27 19:50:00"),
    ("VCU-561799", "2026-10-29 10:06:06", "2026-10-29 10:04:00"),
    ("VCU-561788", "2026-10-28 13:23:27", "2026-10-28 13:27:00"),
    ("VCU-561757", "2026-10-25 17:01:37", "2026-10-26 18:55:00"),
    ("VCU-561756", "2026-11-09 17:05:06", "2026-10-26 19:12:00"),
    ("VCU-561755", "2026-10-28 14:55:45", "2026-10-26 00:59:00"),
    ("VCU-561752", "2026-10-28 15:24:00", "2026-10-28 13:37:00"),
    ("VCU-561746", "2026-10-28 14:50:10", "2026-10-28 14:44:00"),
    ("VCU-561744", "2026-10-28 16:29:42", "2026-10-28 17:18:00"),
    ("VCU-561743", "2026-09-12 04:52:11", "2026-09-11 19:55:00"),
    ("VCU-561737", "2026-10-28 14:25:30", "2026-10-26 00:29:00"),
    ("VCU-561735", "2026-10-28 14:29:00", "2026-10-26 01:05:00"),
    ("VCU-561734", "2026-10-28 02:36:39", "2026-09-11 11:55:00"),
    ("VCU-561720", "2026-10-28 14:08:52", "2026-10-26 00:11:00"),
    ("VCU-561713", "2026-10-28 13:59:54", "2026-10-26 00:03:00"),
    ("VCU-561700", "2026-10-28 13:42:00", "2026-10-28 13:34:00"),
    ("VCU-561682", "2026-10-28 13:14:00", "2026-10-28 13:13:00"),
    ("VCU-561680", "2026-10-28 11:26:00", "2026-10-25 21:30:00"),
    ("VCU-561679", "2026-10-30 13:40:00", "2026-10-29 13:07:00"),
    ("VCU-561666", "2018-03-10 06:31:55", "2018-03-10 06:31:00"),
    ("VCU-561653", "2026-10-28 11:26:00", "2026-10-25 21:30:00"),
    ("VCU-561623", "2026-10-28 10:32:51", "2026-10-31 13:18:00"),
    ("VCU-561592", "2026-10-27 17:58:56", "2026-10-27 17:55:00"),
    ("VCU-561576", "2026-10-28 09:26:42", "2026-10-28 09:23:00"),
]


def _diff_minutes(a: str, b: str) -> int:
    """两个时间字符串相差分钟数"""
    from datetime import datetime
    try:
        da = datetime.strptime(a[:16], "%Y-%m-%d %H:%M")
        db = datetime.strptime(b[:16], "%Y-%m-%d %H:%M")
        return abs(int((da - db).total_seconds()) // 60)
    except Exception:
        return 99999


def _process_case(bugid, old_val, correct_val, headers, timeout):
    """处理单条Jira，返回 (bugid, old_val, correct_val, best_time, status, source)"""
    from src.clients import jira_client as jc
    from src.services.server_legacy import (
        _diag_extract_time_from_video, _diag_extract_time_from_images,
        _diag_gmlogger_times, _diag_gmlogger_main_times,
        _diag_read_logcat_text, _has_log_attachments,
    )
    from src.clients.jira_client import is_suffixless_logcat
    from datetime import datetime
    import re as _re

    try:
        issue = jc.fetch_issue(bugid)
        attachments = (issue.get("fields") or {}).get("attachment") or []

        if not _has_log_attachments(attachments):
            return (bugid, old_val, correct_val, "", "无日志附件", "")

        # 1. 构建 ref_pool（压缩包 main 时间 + 文本附件时间）
        _inner_times = []
        _known = set()

        # 1a. 压缩包探测
        try:
            _gm_probe = _diag_gmlogger_main_times(
                attachments, headers, timeout, bugid,
                include_non_gmlogger=True)
            if _gm_probe.get("status") == "ok":
                _probe_times = (_gm_probe.get("main_times") or []) + (_gm_probe.get("all_times") or [])
                for _ts, _dt in _probe_times:
                    if _dt not in _known:
                        _inner_times.append((_ts, _dt))
                        _known.add(_dt)
                logger.info("[%s] 压缩包探测: %d 个时间", bugid, len(_probe_times))
            else:
                logger.info("[%s] 压缩包探测失败: %s", bugid, _gm_probe.get("reason", ""))
        except Exception as e:
            logger.warning("[%s] 压缩包探测异常: %s", bugid, e)

        # 1b. 文本附件时间提取
        _this_year = str(datetime.now().year)
        for att in attachments:
            fn = (att.get("filename", "") or "").strip()
            if not fn:
                continue
            fn_lower = fn.lower()
            if not (fn_lower.endswith(".txt") or fn_lower.endswith(".log")
                    or is_suffixless_logcat(fn_lower)):
                continue
            try:
                _raw_text = _diag_read_logcat_text(att, headers, timeout=60)
                if not _raw_text:
                    continue
                _text_slice = _raw_text[:20000]
                # 完整时间（带年份）
                for _fm in _re.finditer(
                    r'(20\d{2}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}[:\uff1a]\d{2}(?:[:\uff1a]\d{2})?)',
                    _text_slice):
                    _ft_str = _fm.group(1).replace('\uff1a', ':')
                    _ft_dt = jc._parse_datetime_string(_ft_str)
                    if _ft_dt and _ft_dt not in _known:
                        _inner_times.append((_ft_str, _ft_dt))
                        _known.add(_ft_dt)
                # 短格式（无年份，补今年）
                _extracted = jc._extract_times_from_text(_text_slice, year=_this_year)
                for _t_str, _t_dt in _extracted:
                    if _t_dt not in _known:
                        _inner_times.append((_t_str, _t_dt))
                        _known.add(_t_dt)
            except Exception as e:
                logger.warning("[%s] 文本附件 %s 读取失败: %s", bugid, fn, e)

        ref_pool = list(_inner_times)
        if not ref_pool:
            return (bugid, old_val, correct_val, "", "无权威时间", "")

        # 2. 视频 OCR 提取
        gm_times = _diag_gmlogger_times(attachments)
        gm_dates = [(dt.year, dt.month, dt.day) for _, dt in gm_times] if gm_times else []
        gm_ref_dt = gm_times[0][1] if gm_times else None

        video_time = ""
        if headers:
            try:
                _vid_result, _ = _diag_extract_time_from_video(
                    issue, headers, timeout, gm_dates, ref_pool, gm_ref_dt, gm_times)
                if _vid_result:
                    video_time = _vid_result
            except Exception as e:
                logger.warning("[%s] 视频OCR异常: %s", bugid, e)

        # 3. 图片 OCR 提取
        img_time = ""
        if headers:
            try:
                img_time, _ = _diag_extract_time_from_images(issue, headers, timeout, bugid)
            except Exception as e:
                logger.warning("[%s] 图片OCR异常: %s", bugid, e)

        # 4. 文本提取（评论/描述）
        text_time = ""
        try:
            text_time = jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
        except Exception:
            pass

        # 5. 取最佳时间（优先视频 > 图片 > 文本）
        best_time = video_time or img_time or text_time
        source = "视频OCR" if video_time else ("图片OCR" if img_time else ("文本" if text_time else "无"))

        if not best_time:
            return (bugid, old_val, correct_val, "", "未提取", "")

        # 6. 对比正确值
        is_no_time = (correct_val == "1970-01-01 08:00:00")
        if is_no_time:
            diff_new = 99999
            is_correct = False
        else:
            diff_new = _diff_minutes(best_time, correct_val)
            is_correct = diff_new <= 2

        diff_old = _diff_minutes(old_val, correct_val) if not is_no_time else (0 if not old_val else 99999)

        if is_correct:
            status = "✓正确"
        elif diff_new < diff_old:
            status = "↑更接近"
        elif best_time == old_val:
            status = "=相同"
        else:
            status = "✗仍错"

        return (bugid, old_val, correct_val, best_time, f"{status} 差{diff_new}min", source)

    except Exception as e:
        return (bugid, old_val, correct_val, "", f"异常:{str(e)[:50]}", "")


def main():
    from src.services.server_legacy import _jira_att_auth
    from src.core.attachment_guard import begin_batch
    from concurrent.futures import ThreadPoolExecutor, as_completed

    begin_batch()
    headers, timeout = _jira_att_auth()
    _PARALLEL = 3

    print(f"{'='*80}")
    print(f"开始验证 33 条（{_PARALLEL}路并行）...")
    print(f"{'='*80}")

    results = [None] * len(CASES)

    with ThreadPoolExecutor(max_workers=_PARALLEL) as pool:
        futures = {}
        for i, (bugid, old_val, correct_val) in enumerate(CASES):
            f = pool.submit(_process_case, bugid, old_val, correct_val, headers, timeout)
            futures[f] = i

        done = 0
        for f in as_completed(futures):
            idx = futures[f]
            results[idx] = f.result()
            done += 1
            r = results[idx]
            print(f"[{done:2d}/33] {r[0]:<14} {r[4]:<20} {r[5]}")

    # ── 汇总报告 ──
    correct = sum(1 for r in results if "✓正确" in r[4])
    closer = sum(1 for r in results if "↑更接近" in r[4])
    same = sum(1 for r in results if "=相同" in r[4])
    wrong = sum(1 for r in results if "✗仍错" in r[4])
    empty = sum(1 for r in results if r[3] == "" and r[4] not in ("异常",))
    error = sum(1 for r in results if "异常" in r[4])
    extracted = len(CASES) - sum(1 for r in results if r[4] == "无日志附件")

    print(f"\n{'='*120}")
    print(f"{'Jira号':<14} {'旧值(错误)':<22} {'正确值':<22} {'新提取值':<22} {'来源':<10} {'状态'}")
    print(f"{'-'*120}")
    for bugid, old_val, correct_val, new_val, status, source in results:
        print(f"{bugid:<14} {old_val:<22} {correct_val:<22} {(new_val or '(空)'):<22} {source:<10} {status}")

    print(f"\n{'='*120}")
    print(f"总计: {len(CASES)} 条 | 可提取: {extracted}")
    print(f"  ✓ 正确(≤2min):  {correct}/{extracted} ({correct*100//extracted}%)")
    print(f"  ↑ 更接近:       {closer}/{extracted}")
    print(f"  = 相同:         {same}/{extracted}")
    print(f"  ✗ 仍错:         {wrong}/{extracted}")
    print(f"  空(无权威时间): {empty}/{extracted}")
    print(f"  异常:           {error}/{extracted}")

    # 写入文件
    out = os.path.join(os.path.dirname(__file__), "..", "data", "test_33_result.txt")
    with open(out, "w") as f:
        f.write(f"{'Jira号':<14} {'旧值':<22} {'正确值':<22} {'新提取值':<22} {'来源':<10} {'状态'}\n")
        f.write("-" * 120 + "\n")
        for bugid, old_val, correct_val, new_val, status, source in results:
            f.write(f"{bugid:<14} {old_val:<22} {correct_val:<22} {(new_val or '(空)'):<22} {source:<10} {status}\n")
        f.write(f"\n正确: {correct} | 更接近: {closer} | 相同: {same} | 仍错: {wrong} | 空: {empty} | 异常: {error}\n")
    print(f"\n结果已保存: {out}")


if __name__ == "__main__":
    main()
