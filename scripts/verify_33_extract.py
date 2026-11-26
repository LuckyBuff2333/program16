"""验证脚本：对33条已知错误的Jira重新提取触发时间（不写云端），对比正确值"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.config import setup_logger
logger = setup_logger("verify_33")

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


def _probe_archive_times(attachments, headers, timeout, bugid):
    """探测压缩包获取权威时间（main文件 + txt/log/logcat内容时间）"""
    from src.services.server_legacy import (
        _diag_gmlogger_main_times, _diag_read_logcat_text,
        _diag_parse_entry_time, _has_log_attachments,
    )
    from src.clients import jira_client as _jc
    from datetime import datetime

    _inner_times = []
    _known = set()

    # 1. 探测压缩包内 main 文件时间
    try:
        _gm_probe = _diag_gmlogger_main_times(
            attachments, headers, timeout, bugid,
            include_non_gmlogger=True)
        _gm_status = _gm_probe.get("status")
        if _gm_status == "ok":
            _probe_times = (_gm_probe.get("main_times") or []) + (_gm_probe.get("all_times") or [])
            for _ts, _dt in _probe_times:
                if _dt not in _known:
                    _inner_times.append((_ts, _dt))
                    _known.add(_dt)
            logger.info("[%s] 压缩包探测成功: %d 个时间", bugid, len(_probe_times))
        else:
            logger.info("[%s] 压缩包探测失败: %s", bugid, _gm_probe.get("reason", "未知原因"))
    except Exception as e:
        logger.warning("[%s] 压缩包探测异常: %s", bugid, e)

    # 2. 从直接上传的 .txt/.log/logcat 附件内容提取时间（无年份补今年）
    try:
        from src.clients.jira_client import is_suffixless_logcat as _is_logcat
        _this_year = str(datetime.now().year)
        for att in attachments:
            fn = (att.get("filename", "") or "").strip()
            if not fn:
                continue
            fn_lower = fn.lower()
            _is_text = (fn_lower.endswith(".txt") or fn_lower.endswith(".log")
                        or _is_logcat(fn_lower))
            if not _is_text:
                continue
            try:
                _raw_text = _diag_read_logcat_text(att, headers, timeout=60)
                if not _raw_text:
                    logger.info("[%s] 文本附件 %s 读取为空", bugid, fn)
                    continue
                import re as _re
                _text_slice = _raw_text[:20000]
                _found_count = 0
                # 收集带年份的时间（直接作为权威时间加入 ref_pool）
                for _fm in _re.finditer(
                    r'(20\d{2}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}[:\uff1a]\d{2}(?:[:\uff1a]\d{2})?)',
                    _text_slice):
                    _ft_str = _fm.group(1).replace('\uff1a', ':')
                    _ft_dt = _jc._parse_datetime_string(_ft_str)
                    if _ft_dt and _ft_dt not in _known:
                        _inner_times.append((_ft_str, _ft_dt))
                        _known.add(_ft_dt)
                        _found_count += 1
                # 再提取无年份时间（补今年）
                _extracted_times = _jc._extract_times_from_text(_text_slice, year=_this_year)
                for _t_str, _t_dt in _extracted_times:
                    if _t_dt not in _known:
                        _inner_times.append((_t_str, _t_dt))
                        _known.add(_t_dt)
                        _found_count += 1
                logger.info("[%s] 文本附件 %s 提取到 %d 个时间", bugid, fn, _found_count)
            except Exception as e:
                logger.warning("[%s] 文本附件 %s 读取失败: %s", bugid, fn, e)
    except Exception as e:
        logger.warning("[%s] 文本附件扫描异常: %s", bugid, e)

    return _inner_times


def _process_case(bugid, old_val, correct_val, headers, timeout):
    """处理单条 Jira，返回 (bugid, old_val, correct_val, best_time, status)"""
    from src.clients import jira_client as _jc
    from src.services.server_legacy import (
        _diag_extract_time_from_video, _diag_extract_time_from_images,
        _diag_gmlogger_times, _has_log_attachments,
    )
    try:
        issue = _jc.fetch_issue(bugid)
        attachments = (issue.get("fields") or {}).get("attachment") or []

        if not _has_log_attachments(attachments):
            return (bugid, old_val, correct_val, "", "无日志附件")

        # 1. 探测压缩包获取权威时间
        _inner_times = _probe_archive_times(attachments, headers, timeout, bugid)
        ref_pool = list(_inner_times)  # (str, datetime) 元组格式
        if not ref_pool:
            return (bugid, old_val, correct_val, "", "无权威时间")

        # 2. 视频 OCR 提取
        gm_times = _diag_gmlogger_times(attachments)
        gm_dates_for_video = [(dt.year, dt.month, dt.day) for _, dt in gm_times] if gm_times else []
        gm_ref_dt_for_video = gm_times[0][1] if gm_times else None

        video_time = ""
        if headers:
            _vid_result, _ = _diag_extract_time_from_video(
                issue, headers, timeout, gm_dates_for_video, ref_pool,
                gm_ref_dt_for_video, gm_times)
            if _vid_result:
                video_time = _vid_result

        # 3. 图片 OCR 提取
        img_time_str = ""
        if headers:
            img_time_str, _ = _diag_extract_time_from_images(issue, headers, timeout, bugid)

        # 4. 文本提取（评论/描述）
        text_time = ""
        try:
            text_time = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
        except Exception:
            pass

        # 5. 取最佳时间（优先视频，其次图片，最后文本）
        best_time = video_time or img_time_str or text_time
        source = "视频OCR" if video_time else ("图片OCR" if img_time_str else ("文本" if text_time else "无"))

        if not best_time:
            return (bugid, old_val, correct_val, "", "未提取")

        # 6. 对比正确值
        is_no_time = (correct_val == "1970-01-01 08:00:00")
        if is_no_time:
            diff_new = 99999
            is_correct = False
        else:
            diff_new = _diff_minutes(best_time, correct_val)
            is_correct = diff_new <= 2

        diff_old = _diff_minutes(old_val, correct_val) if not is_no_time else (0 if not old_val else 99999)
        is_closer = diff_new < diff_old and not is_correct

        if is_correct:
            status = "✓正确"
        elif is_closer:
            status = "↑更接近"
        elif best_time == old_val:
            status = "=相同"
        else:
            status = "✗仍错"
        return (bugid, old_val, correct_val, best_time, f"{status} [{source}] 差{diff_new}min")

    except Exception as e:
        return (bugid, old_val, correct_val, "", f"异常:{str(e)[:60]}")


def main():
    from src.services.server_legacy import _jira_att_auth
    from src.core.attachment_guard import begin_batch
    from concurrent.futures import ThreadPoolExecutor, as_completed

    begin_batch()
    headers, timeout = _jira_att_auth()

    results = [None] * len(CASES)
    _PARALLEL = 3

    print(f"开始验证 33 条（{_PARALLEL}路并行）...")
    with ThreadPoolExecutor(max_workers=_PARALLEL) as pool:
        futures = {}
        for i, (bugid, old_val, correct_val) in enumerate(CASES):
            f = pool.submit(_process_case, bugid, old_val, correct_val, headers, timeout)
            futures[f] = i

        done_count = 0
        for f in as_completed(futures):
            idx = futures[f]
            results[idx] = f.result()
            done_count += 1
            bugid = results[idx][0]
            status = results[idx][4]
            print(f"[{done_count}/33] {bugid} → {status}")

    # ── 汇总报告 ──
    correct_count = sum(1 for r in results if "✓正确" in r[4])
    closer_count = sum(1 for r in results if "↑更接近" in r[4])
    empty_count = sum(1 for r in results if r[3] == "" and r[4] in ("无权威时间", "未提取", "无日志附件"))
    skipped_count = sum(1 for r in results if r[4] == "无日志附件")
    extracted = len(CASES) - skipped_count

    print("\n" + "=" * 110)
    print(f"{'Jira号':<16} {'旧值(错误)':<22} {'正确值':<22} {'新提取值':<22} {'状态'}")
    print("-" * 110)
    for bugid, old_val, correct_val, new_val, status in results:
        print(f"{bugid:<16} {old_val:<22} {correct_val:<22} {(new_val or '(空)'):<22} {status}")

    print(f"\n{'=' * 110}")
    print(f"总计: {len(CASES)} 条 | 跳过: {skipped_count} | 实际提取: {extracted}")
    print(f"提取正确(≤2min): {correct_count}/{extracted}")
    print(f"更接近但未达标:  {closer_count}/{extracted}")
    print(f"提取为空:        {empty_count}/{extracted}")
    print(f"仍错误或相同:   {extracted - correct_count - closer_count - empty_count}/{extracted}")

    # 写入文件便于查看
    _out_path = os.path.join(os.path.dirname(__file__), "..", "data", "verify_33_result.txt")
    with open(_out_path, "w") as f:
        f.write(f"{'Jira号':<16} {'旧值(错误)':<22} {'正确值':<22} {'新提取值':<22} {'状态'}\n")
        f.write("-" * 110 + "\n")
        for bugid, old_val, correct_val, new_val, status in results:
            f.write(f"{bugid:<16} {old_val:<22} {correct_val:<22} {(new_val or '(空)'):<22} {status}\n")
        f.write(f"\n总计: {len(CASES)} 条 | 跳过: {skipped_count} | 实际提取: {extracted}\n")
        f.write(f"提取正确(≤2min): {correct_count}/{extracted}\n")
        f.write(f"更接近但未达标:  {closer_count}/{extracted}\n")
        f.write(f"提取为空:        {empty_count}/{extracted}\n")
        f.write(f"仍错误或相同:   {extracted - correct_count - closer_count - empty_count}/{extracted}\n")
    print(f"\n结果已写入: {_out_path}")


if __name__ == "__main__":
    main()
