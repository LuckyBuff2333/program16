"""轻量诊断脚本：分析33条Jira的权威时间池和文本提取情况（不做OCR）"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from src.config import setup_logger
logger = setup_logger("diag_33")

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


def main():
    from src.services.server_legacy import _jira_att_auth, _has_log_attachments
    from src.core.attachment_guard import begin_batch
    from src.clients import jira_client as _jc
    from scripts.verify_33_extract import _probe_archive_times
    from datetime import datetime
    import io

    begin_batch()
    headers, timeout = _jira_att_auth()

    # 写入文件，避免stdout缓冲问题
    _out_path = os.path.join(os.path.dirname(__file__), "..", "data", "diag_33_result.txt")
    out = open(_out_path, "w")

    out.write(f"{'Jira':<15} {'附件':6} {'ref_pool':8} {'main时间':20} {'txt时间':20} {'文本提取':22} {'视频数':4} {'诊断'}\n")
    out.write("-" * 130 + "\n")

    for bugid, old_val, correct_val in CASES:
        try:
            issue = _jc.fetch_issue(bugid)
            atts = (issue.get("fields") or {}).get("attachment") or []
            has_log = _has_log_attachments(atts)
            videos = [a for a in atts if (a.get("filename", "") or "").lower().endswith(
                (".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".3gp", ".m4v"))]

            if not has_log:
                out.write(f"{bugid:<15} {'无日志附件':<6}\n")
                continue

            # 探测权威时间
            inner = _probe_archive_times(atts, headers, timeout, bugid)
            main_times = [t for t in inner]
            ref_count = len(inner)

            # 文本提取
            text_time = ""
            try:
                text_time = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True) or ""
            except Exception:
                pass

            # 分析ref_pool时间与correct_val的匹配度
            correct_dt = None
            try:
                correct_dt = datetime.strptime(correct_val[:16], "%Y-%m-%d %H:%M")
            except Exception:
                pass

            main_strs = [t[0] for t in main_times[:3]]
            main_display = ", ".join(main_strs) if main_strs else "(空)"

            # 判断ref_pool是否有正确时间
            pool_has_correct = False
            if correct_dt and inner:
                for _, dt in inner:
                    diff = abs((dt - correct_dt).total_seconds())
                    if diff <= 300:  # 5分钟内
                        pool_has_correct = True
                        break

            # 诊断
            if ref_count == 0:
                diag = "无权威时间→需扩大探测范围"
            elif not pool_has_correct and correct_val != "1970-01-01 08:00:00":
                diag = "ref_pool不含正确时间→探测不够深"
            elif not text_time and ref_count > 0:
                diag = "有ref但文本未提取→OCR/文本链路待验证"
            else:
                diag = "ref_pool正常→看OCR链路"

            out.write(f"{bugid:<15} {len(atts):<6} {ref_count:<8} {main_display[:20]:<20} "
                  f"{'':20} {text_time[:22] or '(空)':<22} {len(videos):<4} {diag}\n")

        except Exception as e:
            out.write(f"{bugid:<15} 异常: {str(e)[:80]}\n")

    out.close()
    print(f"诊断结果已写入: {_out_path}")


if __name__ == "__main__":
    main()
