"""触发时间管理路由：批量读取、更新、重新提取、云端缓存批量操作"""
import asyncio
import os
import re
import threading
import time

from fastapi import APIRouter, Request, UploadFile, File, Form
from fastapi.responses import StreamingResponse

from src.config import PROJECT_ROOT, load_config, setup_logger
from src.core.attachment_guard import begin_batch as _begin_attach_batch
from src.api.routes.shared import run_blocking as _run_blocking
from src.services.trigger_ops import remember_ref_time as _remember_ref_time
from src.services.server_legacy import _diag_gmlogger_times as _gm_times_of
from src.services.server_legacy import _comment_time_hits_main
from src.schemas.common import ApiResponse
from src.schemas.trigger import (
    BugidListRequest, UpdateTriggerTimeRequest, BatchUpdateRequest,
    ReExtractScanRequest, CacheBatchScanRequest, CacheBatchExtractRequest,
)

logger = setup_logger("web.trigger")
router = APIRouter()


def _comment_time_match_text(comment_tt: str, attachments: list) -> str:
    """评论区时间与 txt/log/logcat 内容命中：
    带年份的评论去掉年份匹配，命中后把原年份加回；
    只有时分的评论，命中内容后才补当前年份。
    """
    import re as _re
    from datetime import datetime as _dtnow
    from src.services.server_legacy import _diag_read_logcat_text, _jira_att_auth
    s = str(comment_tt or "").strip()
    if not s:
        return s
    headers, timeout = _jira_att_auth()
    text = ""
    for a in attachments or []:
        fn = (a.get("filename") or "").lower()
        if not (fn.endswith(".txt") or fn.endswith(".log") or fn.endswith("logcat")):
            continue
        try:
            text += "\n" + (_diag_read_logcat_text(a, headers, min(timeout, 60)) or "")
        except Exception:
            continue
    if not text.strip():
        return s
    text = text.replace("/", "-")
    lines = text.splitlines()
    _year_re = _re.compile(r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}")
    _en_re = _re.compile(r"\b[A-Za-z]{3,9}\.?\s+\d{1,2}(?:,?\s+\d{4})?\s+\d{1,2}:\d{2}")
    m_full = _re.match(r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?::(\d{2}))?", s)
    if m_full:
        year, mo, dd, hh, mi, ss = m_full.groups()
        # 秒不参与匹配
        for line in reversed(lines):
            if _en_re.search(line):
                return s
            if _year_re.search(line):
                continue
            if _re.search(rf"(?<!\d){mo}-{dd}\s+{hh}:{mi}(?::\d{{2}})?", line):
                return f"{year}-{mo}-{dd} {hh}:{mi}:{ss or '00'}"
        return s
    m_time = _re.search(r"(\d{1,2}):(\d{2})", s)
    if m_time:
        hh, mi = m_time.groups()
        now = _dtnow.now()
        for line in reversed(lines):
            if _en_re.search(line):
                return s
            if _year_re.search(line):
                continue
            m = _re.search(rf"(?<!\d)(\d{{1,2}})-(\d{{1,2}})\s+{hh}:{mi}(?::\d{{2}})?", line)
            if m:
                return f"{now.year}-{int(m.group(1)):02d}-{int(m.group(2)):02d} {hh}:{mi}:00"
        return s
    return s


def _main_time_in_video_window(candidate: str, attachments: list, headers: dict,
                               timeout: int, bugid: str) -> str:
    """视频起始时间 + 视频时长范围内命中 main，返回命中的 main 时间。"""
    import math
    from datetime import timedelta as _td
    from src.services.server_legacy import (
        _diag_gmlogger_main_times, _ts_parse_datetime, _LAST_VIDEO_DURATION_SEC)
    cdt = _ts_parse_datetime(str(candidate)[:19])
    if not cdt or not _LAST_VIDEO_DURATION_SEC:
        return ""
    try:
        probe = _diag_gmlogger_main_times(
            attachments, headers, timeout, bugid, include_non_gmlogger=True,
            ignore_archive_limit=True)
        times = sorted((probe.get("main_times") or []) + (probe.get("all_times") or []),
                       key=lambda x: x[1])
        end = cdt + _td(minutes=math.ceil(_LAST_VIDEO_DURATION_SEC / 60.0))
        for _, dt in times:
            if cdt <= dt <= end:
                return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return ""


def _expand_time_range(issue: dict, base_tt: str) -> list:
    """把字段里的 HH:MM--HH:MM 范围展开成范围内每个整分时间。"""
    from src.services.server_legacy import _ts_parse_datetime
    from datetime import timedelta as _td
    text = "\n".join(str(v) for v in (issue.get("fields") or {}).values()
                     if isinstance(v, str))
    m = re.search(
        r"(?<![\d:])(\d{1,2}):(\d{2})(?![:\d])\s*[-~—至到]{1,3}\s*"
        r"(\d{1,2}):(\d{2})(?![:\d])", text)
    if not m:
        return []
    base = _ts_parse_datetime(str(base_tt)[:19])
    if not base:
        return []
    sh, sm, eh, em = map(int, m.groups())
    start = base.replace(hour=sh, minute=sm, second=0)
    end = base.replace(hour=eh, minute=em, second=0)
    out, cur = [], start
    while cur <= end:
        out.append(cur.strftime("%Y-%m-%d %H:%M:%S"))
        cur += _td(minutes=1)
    return out


def _extract_time_common(issue: dict, attachments: list, img_headers: dict,
                         img_to: int, bugid: str, stop_event=None,
                         ignore_archive_limit: bool = False,
                         skip_log_download: bool = False) -> tuple:
    """JQL/手动提取与链接提取共用的触发时间提取链路。

    优先级：Closed 评论 → 视频 OCR → 文本 → 图片 OCR → 附件名；
    命中后统一对齐 gmlogger。返回 (time, source)。
    """
    from src.clients import jira_client as _jc
    from src.services.server_legacy import (
        _diag_extract_time_from_video_simple, _diag_extract_time_from_images,
        _align_time_to_gmlogger, _VIDEO_SUFFIXES, _latest_gmlogger_upload_dt,
        _ts_parse_datetime, _diag_read_logcat_text, _jira_att_auth,
        _is_verification_round, _extract_time_from_archive_video,
        _extract_raw_time_without_logs, _main_hit_best, _MAIN_HIT_TOLERANCE,
    )
    from src.clients.jira_client import extract_logcat_time

    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过常规提取链路
    field_tt = _jc.extract_problem_time_field(issue)
    if field_tt:
        logger.info("工单 %s 命中 Jira 问题发生时间字段: %s", bugid, field_tt)
        return field_tt, "JIRA字段"

    def _stopped():
        return bool(stop_event is not None and stop_event.is_set())

    if skip_log_download:
        if _stopped():
            return "", "stopped"
        return _extract_raw_time_without_logs(
            issue, attachments, max(30, min(120, int(img_to or 60))), bugid)

    tt, source = "", ""
    # Closed：评论时间优先级最高，前提是日志文件内容命中该时分
    try:
        if (_jc.extract_status(issue) or "").lower() == "closed":
            tt = _jc.extract_latest_comment_time(issue)
            if tt:
                # Closed 的人工评论时间直接采用，优先于视频
                tt = _align_time_to_gmlogger(issue, tt, attachments)
                return tt, "评论"
            if tt:
                # 在直接上传的 .txt/.log 文件内容中验证评论时间的 HH:MM
                _log_confirmed = False
                _headers, _timeout = _jira_att_auth()
                for _a in attachments:
                    _fn = (_a.get("filename") or "").lower()
                    if not (_fn.endswith(".txt") or _fn.endswith(".log")):
                        continue
                    _text = _diag_read_logcat_text(_a, _headers, min(_timeout, 60))
                    if _text:
                        _matched, _has_date = extract_logcat_time(_text, tt)
                        if _matched:
                            _log_confirmed = True
                            logger.info("Closed 评论时间 %s 在日志 %s 中命中",
                                        tt, _a.get("filename", ""))
                            break
                if not _log_confirmed:
                    # 没有直接 txt/log 时，用压缩包 main 校验
                    try:
                        _log_confirmed = _comment_time_hits_main(
                            issue, tt, attachments, _headers, _timeout, bugid)
                    except Exception:
                        _log_confirmed = False
                if not _log_confirmed:
                    logger.info("Closed 评论时间 %s 未在日志文件内容中命中，降级到其他提取方式", tt)
                    tt = ""
            if tt:
                # 如果存在“最新日志包上传日 + 同天上传视频”，评论区旧日期不能覆盖它
                # 但验证轮次（评论含 PASS/关闭/通过/成功）时，评论时间是人工确认的，优先采用
                _latest_upload = _latest_gmlogger_upload_dt(attachments)
                _comment_dt = _ts_parse_datetime(str(tt))
                _same_day_video = False
                if _latest_upload:
                    for _a in attachments:
                        if not (_a.get("filename") or "").lower().endswith(_VIDEO_SUFFIXES):
                            continue
                        _vd = _ts_parse_datetime(str(_a.get("created") or "")[:19])
                        if _vd and _vd.date() == _latest_upload.date():
                            _same_day_video = True
                            break
                if (_latest_upload and _same_day_video and _comment_dt
                        and _comment_dt.date() != _latest_upload.date()
                        and not _is_verification_round(issue)):
                    logger.info("Closed 评论时间 %s 早于最新日志包日 %s，改用视频/日志包",
                                tt, _latest_upload.date())
                    tt = ""
                if tt:
                    tt = _align_time_to_gmlogger(issue, tt, attachments)
                    return tt, "评论"
            tt = ""
    except Exception:
        tt = ""
    if _stopped():
        return "", "stopped"
    has_video = any((a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES)
                    for a in (attachments or []))
    # 1. 视频 OCR
    if not tt and has_video:
        tt = _diag_extract_time_from_video_simple(
            issue, stop_event=stop_event, ignore_archive_limit=ignore_archive_limit)
        if tt:
            source = "视频拼接"
    if _stopped():
        return "", "stopped"
    # 2. 评论区优先（高于 Initial Setting 等自定义字段）
    if not tt:
        try:
            comment_tt = _jc.extract_latest_comment_time(issue)
        except Exception:
            comment_tt = ""
        if comment_tt:
            # 评论时间晚于 gmlogger 抓包时间太多，说明不是本次问题时间
            try:
                _gmts = [d for _, d in (_gm_times_of(attachments) or []) if d]
                _cdt = _ts_parse_datetime(str(comment_tt)[:19])
                if _gmts and _cdt and (_cdt - max(_gmts)).total_seconds() > 6 * 3600:
                    logger.info("评论时间 %s 晚于最新 gmlogger %s，舍弃", comment_tt, max(_gmts))
                    comment_tt = ""
            except Exception:
                pass
        if comment_tt:
            try:
                _ch, _ct = _jira_att_auth()
                _main_hit = _comment_time_hits_main(
                    issue, comment_tt, attachments, _ch, _ct, bugid)
            except Exception:
                _main_hit = True
            if _main_hit:
                tt = _comment_time_match_text(comment_tt, attachments)
                source = "评论"
            else:
                logger.info("评论时间 %s 未命中压缩包 main，继续其他方式", comment_tt)
    # 评论/自定义字段都没拿到时，尝试压缩包第一层视频
    if not tt:
        try:
            _ah, _at = _jira_att_auth()
            _arc_video_tt = _extract_time_from_archive_video(
                issue, attachments, _ah, _at, bugid)
        except Exception:
            _arc_video_tt = ""
        if _arc_video_tt:
            tt, source = _arc_video_tt, "压缩包视频"
    # 3. 其他文本/标题/描述/自定义字段（拿到后仍需 main 命中）
    if not tt:
        _text_tt = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
        if _text_tt:
            try:
                _th, _ttm = _jira_att_auth()
                _range_cands = _expand_time_range(issue, _text_tt)
                if _range_cands:
                    for _rc in _range_cands:
                        if _comment_time_hits_main(issue, _rc, attachments, _th, _ttm, bugid):
                            tt, source = _rc, "文本"
                            break
                    if tt:
                        return tt, source
                if _comment_time_hits_main(issue, _text_tt, attachments, _th, _ttm, bugid):
                    tt, source = _text_tt, "文本"
                else:
                    _win_tt = _main_time_in_video_window(
                        _text_tt, attachments, _th, _ttm, bugid)
                    if _win_tt:
                        tt, source = _win_tt, "文本"
                    else:
                        logger.info("文本时间 %s 未命中压缩包 main，舍弃", _text_tt)
            except Exception:
                tt, source = _text_tt, "文本"
    if _stopped():
        return "", "stopped"
    # 3. 图片 OCR（多图候选：与 main 分卷时分相差 2 分钟内即命中，取差距最小的，命中后再用分卷日期补全）
    if not tt and img_headers:
        _img_cands = []
        img_tt, _ = _diag_extract_time_from_images(
            issue, img_headers, img_to, bugid, stop_event=stop_event,
            candidates_out=_img_cands)
        if img_tt:
            _img_pick = img_tt
            try:
                _ih, _it = _jira_att_auth()
                # 优先用原始候选（时分原样）参与命中，避免拿补全后的日期去比日期
                _pick_ts, _pick_diff = _main_hit_best(
                    issue, _img_cands or [img_tt], attachments, _ih, _it, bugid)
                if _pick_ts:
                    _img_pick = _pick_ts
                    logger.info("图片时间命中压缩包 main: %s（相差 %.0f 秒，容差 %d 秒）",
                                _pick_ts, _pick_diff or 0, _MAIN_HIT_TOLERANCE)
                else:
                    _img_pick = ""
                    logger.info("图片时间 %s 未命中压缩包 main，舍弃", img_tt)
            except Exception:
                _img_pick = img_tt
            if _img_pick:
                tt, source = _img_pick, "图片拼接"
    # 4. 文件名只作校验基准，不能作为最终结果；不再做附件名兜底
    if tt:
        if not isinstance(tt, str):
            tt = tt.strftime("%Y-%m-%d %H:%M:%S") if hasattr(tt, "strftime") else str(tt)
        tt = _align_time_to_gmlogger(issue, tt, attachments)
    return tt, source


def _extract_failure_reason(attachments: list, bugid: str = "") -> str:
    """区分“无有效附件”和“有附件但没提取到时间”，并带上压缩包失败原因。"""
    names = [(a.get("filename", "") or "").lower() for a in (attachments or [])]
    has_video = any(n.endswith((".mp4", ".mov", ".avi", ".mkv")) for n in names)
    has_image = any(n.endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp")) for n in names)
    has_log = any(("gmlogger" in n or ".log" in n or ".txt" in n or
                   n.endswith((".zip", ".rar", ".7z", ".tar.gz"))) for n in names)
    if not (has_video or has_image or has_log):
        return "无有效附件（无视频/图片/日志包）"
    reason = "未提取到时间（视频/图片/文本均未命中）"
    try:
        from src.services.server_legacy import _get_video_failure_reason
        detail = _get_video_failure_reason(bugid) if bugid else ""
        if detail:
            reason += f"；{detail}"
    except Exception:
        pass
    return reason


def _to_minute(ts: str) -> str:
    """人工保存触发时间时统一到分：秒补 00（云端提取缓存仍保留原始秒）"""
    import re
    s = str(ts or "").strip().replace("/", "-")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?$", s)
    return f"{m.group(1)} {m.group(2)}:00" if m else s


_ERROR_MAP_CACHE = {}
_ERROR_MAP_LOCK = threading.Lock()
_ERROR_MAP_TTL = 600


def _query_latest_error_mappings(bugids: list, with_meta: bool = False) -> dict:
    """查询数据沉淀表中每个 bugid 最新失败记录的分类结果

    取该行「错误类型」(ErrorType 英文枚举) 对照 wrongstudy/error_classification_logic.md
    表格第三列「分类结果」展示；未命中时取「错误分类」字段原值，最后兜底错误类型。

    with_meta=True 时返回 {bugid: {"mapping": 分类, "analysis_problem_time": 分析问题时间}}，
    否则保持原行为返回 {bugid: 分类}。
    """
    from src.config import load_config
    from src.clients import feishu_client
    from src.api.routes.shared import bitable_text as _bitable_text
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # ErrorType → 分类结果（取自 error_classification_logic.md 表格第三列）
    _ERROR_TYPE_RESULT_MAP = {
        "JIRA_API_ERROR": "待重试",
        "NO_PROBLEM_TIME": "无时间信息",
        "NO_LOG_ATTACHMENT": "无日志附件",
        "ATTACHMENT_INCOMPLETE": "日志不全",
        "EXTRACTION_NO_LOG": "日志不全",
        "EXTRACTION_TIME_FILTERED": "触发时间问题",
        "TIME_FILTER_EMPTY": "触发时间问题",
        "LLM_CALL_FAILED": "待重试",
        "REPORT_EMPTY": "待重试",
        "ANALYSIS_PARTIAL": "待重试",
        "REPORT_DELIVERY_FAILED": "待重试",
        "POST_RESULT_FAILED": "待重试",
        "TASK_TIMEOUT": "待重试",
        "TASK_CANCELLED": "待重试",
        "NETWORK_TIMEOUT": "待重试",
        "NETWORK_ERROR": "待重试",
        "UNEXPECTED_ERROR": "待重试",
    }
    cfg = load_config().get("feishu_bitable", {})
    app_token = cfg.get("app_token", "")
    table_id = cfg.get("table_id", "")
    if not app_token or not table_id:
        return {}

    def _query_chunk(chunk: list):
        key = tuple(chunk)
        now = time.time()
        with _ERROR_MAP_LOCK:
            cached = _ERROR_MAP_CACHE.get(key)
            if cached and now - cached["ts"] < _ERROR_MAP_TTL:
                data = cached["data"]
                if data and isinstance(next(iter(data.values())), str):
                    if with_meta:
                        return {k: {"mapping": v, "analysis_problem_time": ""} for k, v in data.items()}, True
                    return data, True
                if with_meta:
                    return data, True
                return {k: v.get("mapping", "") for k, v in data.items()}, True
        conditions = [f'CurrentValue.[jira号] = "{b}"' for b in chunk]
        expr = conditions[0] if len(conditions) == 1 else "OR(" + ",".join(conditions) + ")"
        out = {}
        try:
            records = feishu_client.list_bitable_records(
                app_token, table_id, filter_expr=expr,
                timeout=40, max_network_retries=1, deadline_seconds=100)
        except Exception as e:
            logger.warning("查询数据沉淀错误映射失败(chunk=%d): %s", len(chunk), e)
            return out, False
        # 按 bugid 分组，只取分析结果为失败的
        bt_map = {}
        chunk_set = set(chunk)
        for rec in records:
            fields = rec.get("fields", {})
            jira_no = _bitable_text(fields.get("jira号", ""))
            if not jira_no or jira_no not in chunk_set:
                continue
            analysis_result = _bitable_text(fields.get("分析结果", ""))
            if analysis_result != "失败":
                continue
            done_time = _bitable_text(fields.get("分析开始时间", ""))
            bt_map.setdefault(jira_no, []).append((done_time, fields))
        # 取最新一条失败记录
        for jira_no, entries in bt_map.items():
            entries.sort(key=lambda x: x[0], reverse=True)
            latest_fields = entries[0][1]
            error_type = _bitable_text(latest_fields.get("错误类型", "")).strip()
            error_class = _bitable_text(latest_fields.get("错误分类", "")).strip()
            et = error_type.upper()
            # 同一 ErrorType 在 md 中对应多行时，按「错误分类」的具体描述区分（md 无日志类拆分优先级）
            if et == "NO_LOG_ATTACHMENT" and "解压后未找到可识别的日志文件" in error_class:
                result = "压缩包损坏"
            else:
                result = _ERROR_TYPE_RESULT_MAP.get(et, "")
            # ErrorType 对照分类结果优先，未命中取「错误分类」字段原值，最后兜底错误类型
            mapping = result or error_class or error_type
            out[jira_no] = {
                "mapping": mapping,
                "analysis_problem_time": _bitable_text(latest_fields.get("分析问题时间", "")).strip(),
            }
        with _ERROR_MAP_LOCK:
            if len(_ERROR_MAP_CACHE) > 512:
                _ERROR_MAP_CACHE.pop(next(iter(_ERROR_MAP_CACHE)))
            _ERROR_MAP_CACHE[key] = {"ts": time.time(), "data": out}
        if with_meta:
            return out, True
        return {k: v.get("mapping", "") for k, v in out.items()}, True

    # 实测 3 路并发会争抢飞书 Bitable 过滤查询，触发 ReadTimeout，反而更慢；
    # 保留 40 条/块 + 顺序查询 + 结果缓存，减少请求次数且更稳定。
    chunk_size = 40
    chunks = [bugids[i:i + chunk_size] for i in range(0, len(bugids), chunk_size)]
    if not chunks:
        return {}
    result = {}
    failed_chunks = []
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="error-map") as pool:
        futures = [pool.submit(_query_chunk, c) for c in chunks]
        for fut in as_completed(futures):
            try:
                data, ok = fut.result()
                result.update(data)
                if not ok:
                    failed_chunks.append(next(c for c, f in zip(chunks, futures) if f is fut))
            except Exception as e:
                logger.warning("错误映射分块异常: %s", e)
    # 并行失败的分块顺序补查，保证结果完整
    for c in failed_chunks:
        data, ok = _query_chunk(c)
        result.update(data)
        if not ok:
            logger.warning("错误映射分块补查仍失败(chunk=%d)", len(c))
    return result


@router.post("/api/trigger_time/batch_read", response_model=ApiResponse)
async def batch_read_trigger_times(req: BugidListRequest):
    """批量读取指定 jira 号的当前触发时间，少量用 filter 搜索，批量用全量缓存"""
    from src.services.trigger_ops import (
        _load_trigger_times_from_cloud, _save_trigger_time_to_csv,
        _batch_save_trigger_times_to_cloud, _search_trigger_time_batch,
        _FILTER_SEARCH_THRESHOLD,
    )
    from src.api.routes.shared import ok as _ok, fail as _fail
    bugids = [b.strip() for b in req.bugids if b.strip()]
    if not bugids:
        return _fail("请输入 jira 号列表")
    cache_only = req.cache_only
    include_error_mapping = bool(req.include_error_mapping)
    loop = asyncio.get_event_loop()
    # 自动选择策略：少量用 filter 搜索，批量用全量缓存
    if len(bugids) <= _FILTER_SEARCH_THRESHOLD:
        logger.info("触发时间读取: %d 个 bugid，使用 filter 搜索策略", len(bugids))
        local_times, _ = await loop.run_in_executor(None, _search_trigger_time_batch, bugids)
    else:
        logger.info("触发时间读取: %d 个 bugid，使用全量缓存策略", len(bugids))
        local_times = await loop.run_in_executor(None, _load_trigger_times_from_cloud)
    result, extracted_count, batch_to_cloud = [], 0, {}
    batch_refs = {}
    # 查询数据沉淀中每个 bugid 的最新失败记录错误映射；
    # 大数量缓存查询（Jira 全量结果）默认不查，时间修改勾选后再单独查。
    if include_error_mapping and not (cache_only and len(bugids) > 500):
        error_meta = await loop.run_in_executor(None, _query_latest_error_mappings, bugids, True)
    else:
        error_meta = {}
    for bugid in bugids:
        current_time = local_times.get(bugid, "")
        if not current_time and not cache_only:
            try:
                from src.clients import jira_client as _jc
                issue = await loop.run_in_executor(None, _jc.fetch_issue, bugid)
                tt = await loop.run_in_executor(None, _jc.extract_trigger_time_from_issue, issue)
                if tt:
                    current_time = tt
                    _save_trigger_time_to_csv(bugid, tt)
                    batch_to_cloud[bugid] = tt
                    try:
                        from src.services.server_legacy import _diag_gmlogger_times as _gm_times
                        _gm = _gm_times((issue.get("fields") or {}).get("attachment") or []) or []
                        if _gm:
                            _d = _gm[0][1]
                            batch_refs[bugid] = (_d.strftime("%Y-%m-%d %H:%M:%S")
                                                 if hasattr(_d, "strftime") else str(_d)[:19])
                    except Exception:
                        pass
                    extracted_count += 1
            except Exception as e:
                logger.warning("批量读取触发时间-提取失败 %s: %s", bugid, e)
        meta = error_meta.get(bugid) or {}
        result.append({
            "bugid": bugid,
            "current_time": current_time,
            "error_mapping": meta.get("mapping", ""),
            "analysis_problem_time": meta.get("analysis_problem_time", ""),
        })
    if batch_to_cloud:
        await loop.run_in_executor(
            None, _batch_save_trigger_times_to_cloud,
            batch_to_cloud, {k: "时间对比(读取)" for k in batch_to_cloud},
            {k: v for k, v in batch_refs.items() if v})
    hit_count = sum(1 for r in result if r["current_time"])
    strategy = "搜索" if len(bugids) <= _FILTER_SEARCH_THRESHOLD else "全量"
    return _ok({"rows": result, "total": len(result), "hit": hit_count},
               f"查询完成({strategy})：{len(result)} 个 Jira 号，{hit_count} 个有记录（本地命中 {hit_count - extracted_count}，新提取 {extracted_count}）")


@router.post("/api/trigger_time/error_mappings")
async def query_trigger_error_mappings(req: BugidListRequest):
    """按需查询数据沉淀中每个 Jira 的最新错误映射（时间修改勾选后使用）"""
    from src.api.routes.shared import ok as _ok, fail as _fail
    bugids = list(dict.fromkeys(b.strip() for b in req.bugids if b.strip()))
    if not bugids:
        return _fail("请输入 jira 号列表")
    loop = asyncio.get_event_loop()
    error_meta = await loop.run_in_executor(None, _query_latest_error_mappings, bugids, True)
    mappings = {k: v.get("mapping", "") for k, v in error_meta.items()}
    analysis_times = {k: v.get("analysis_problem_time", "") for k, v in error_meta.items()}
    return _ok({"mappings": mappings, "analysis_problem_times": analysis_times},
               f"错误映射查询完成：{len(bugids)} 个 Jira")


@router.post("/api/trigger_time/update", response_model=ApiResponse)
def update_trigger_time(req: UpdateTriggerTimeRequest):
    """修改指定bugid的触发时间"""
    from src.api.routes.shared import (
        ok as _ok,
        fail as _fail,
    )
    from src.services.report_ops import (
        _load_diagnose_cache,
        _save_diagnose_cache,
    )
    from src.services.trigger_ops import _save_trigger_time_to_cloud
    bugid = req.bugid.strip()
    new_time = _to_minute(req.new_time)
    if not bugid:
        return _fail("请输入 bugid/jira号")
    if not new_time:
        return _fail("请输入新的触发时间")
    try:
        _save_trigger_time_to_cloud(bugid, new_time, source="人工修改")
        cached = _load_diagnose_cache(bugid)
        if cached:
            cached["verify_status"] = "corrected"
            cached["suggested_time"] = new_time
            _save_diagnose_cache(bugid, cached)
        return _ok({"bugid": bugid, "new_time": new_time, "updated": True},
                   f"已更新 {bugid} 的触发时间为 {new_time}（云端+本地+诊断缓存）")
    except Exception as e:
        logger.warning("更新触发时间失败 %s: %s", bugid, e)
        return _fail(f"更新失败: {e}")


@router.post("/api/trigger_time/batch_update", response_model=ApiResponse)
def batch_update_trigger_time(req: BatchUpdateRequest):
    """批量应用修正时间，支持空时间删除云端记录（仅限时间批量提取面板）"""
    from src.services.trigger_ops import (
        _get_trigger_time_table_cfg, _trigger_time_bugid_cache,
        _search_trigger_time_batch, _TT_FIELD,
    )
    from src.services.report_ops import _load_diagnose_cache, _save_diagnose_cache
    from src.clients import feishu_client
    from src.api.routes.shared import ok as _ok, fail as _fail
    items = req.items
    if not items:
        return _fail("待应用列表为空")
    app_token, _ = _get_trigger_time_table_cfg()
    # 仅对缓存未命中的 bugid 做针对性搜索（大多数情况全部命中，0 额外 API 调用；
    # 覆盖「读取→保存」间隔内提取流水线新建了云端记录的场景）
    all_bugids = [it.bugid.strip() for it in items if it.bugid.strip()]
    missing = [b for b in all_bugids
               if not (_trigger_time_bugid_cache.get(b) and
                       isinstance(_trigger_time_bugid_cache[b], tuple))]
    if missing:
        _search_trigger_time_batch(missing)
    success = 0
    deleted = 0
    _update_by_table: dict[str, list] = {}   # {table_id: [{record_id, fields}]}
    _create_recs: list[dict] = []              # 新建记录列表
    _diag_saves: list[tuple] = []              # [(bugid, diag_data)] 延迟保存
    _delete_by_table: dict[str, list[str]] = {}  # {table_id: [record_id]}
    for item in items:
        bugid = item.bugid.strip()
        new_time = _to_minute(item.new_time)
        if not bugid:
            continue
        # 查找已有记录（缓存已由 batch_read 填充，直接命中即可）
        cached = _trigger_time_bugid_cache.get(bugid)
        if cached and isinstance(cached, tuple) and len(cached) >= 3:
            tid, rec_id, _ = cached
        else:
            tid, rec_id = "", ""
        try:
            if new_time:
                # 更新问题发生时间（聚合后批量提交）
                if rec_id:
                    _update_by_table.setdefault(tid, []).append(
                        {"record_id": rec_id, "fields": {_TT_FIELD: new_time}})
                    _trigger_time_bugid_cache[bugid] = (tid, rec_id, new_time)
                else:
                    # 无现有记录，新建一条：必须写入 jira号，否则该记录无法被按 jira号 检索到
                    from src.services.trigger_ops import _build_trigger_write_fields
                    fields = {"jira号": bugid,
                              "提取时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                              **_build_trigger_write_fields(new_time, "人工修改", "")}
                    _create_recs.append({"bugid": bugid, "fields": fields})
                success += 1
                cached_diag = _load_diagnose_cache(bugid)
                if cached_diag:
                    cached_diag["verify_status"] = "corrected"
                    cached_diag["suggested_time"] = new_time
                    _diag_saves.append((bugid, cached_diag))
            else:
                # 删除云端记录（聚合后批量删除）
                if rec_id:
                    _delete_by_table.setdefault(tid, []).append(rec_id)
                    _trigger_time_bugid_cache.pop(bugid, None)
                    deleted += 1
                cached_diag = _load_diagnose_cache(bugid)
                if cached_diag:
                    cached_diag.pop("suggested_time", None)
                    _diag_saves.append((bugid, cached_diag))
        except Exception as e:
            logger.warning("时间应用失败 %s: %s", bugid, e)
    # 批量更新问题发生时间（按表聚合，减少 API 调用次数）
    for tid, recs in _update_by_table.items():
        try:
            feishu_client.update_bitable_records(app_token, tid, recs)
            logger.info("批量更新问题发生时间: 表 %s，共 %d 条", tid[:8], len(recs))
        except Exception as e:
            logger.warning("批量更新问题发生时间失败(表 %s): %s", tid[:8], e)
    # 批量新建记录：按各表剩余容量选表（单表上限 12000 行，不能写进已满的表）
    if _create_recs:
        from src.services.trigger_ops import (
            _refresh_table_counts, _TRIGGER_TIME_TABLE_LIMIT,
            _create_trigger_time_subtable, _update_config_table_ids)
        counts = _refresh_table_counts()
        tids = _get_trigger_time_table_cfg()[1]
        # 剩余容量从大到小分配，先填空位最多的表
        avail = sorted([(tid, _TRIGGER_TIME_TABLE_LIMIT - counts.get(tid, 0))
                        for tid in tids if counts.get(tid, 0) < _TRIGGER_TIME_TABLE_LIMIT],
                       key=lambda x: x[1], reverse=True)
        groups = []
        pending = list(_create_recs)
        for tid, space in avail:
            if not pending:
                break
            take = pending[:space]
            pending = pending[space:]
            groups.append((tid, take))
        if pending:
            # 所有表均已满：新建子表承接剩余记录，保证不突破单表行数上限
            cloud_tids = {t["table_id"] for t in feishu_client.list_bitable_tables(app_token)}
            new_tid = _create_trigger_time_subtable(app_token, len(tids) + 1, cloud_tids)
            tids.append(new_tid)
            _update_config_table_ids(app_token, tids)
            groups.append((new_tid, pending))
        for tid, recs in groups:
            try:
                created = feishu_client.batch_create_records(app_token, tid, recs)
                # 回填缓存：新建记录的 record_id 可直接复用，避免后续再次全表搜索
                for rec, item in zip(created.get("records", []), recs):
                    rec_id = rec.get("record_id", "")
                    if rec_id:
                        _trigger_time_bugid_cache[item["bugid"]] = (
                            tid, rec_id, item["fields"].get(_TT_FIELD, ""))
                logger.info("批量新建问题发生时间: 表 %s，共 %d 条", tid[:8], len(recs))
            except Exception as e:
                logger.warning("批量新建问题发生时间失败(表 %s): %s", tid, e)
    # 批量删除云端记录（按表聚合）
    for tid, rec_ids in _delete_by_table.items():
        try:
            feishu_client.batch_delete_records(app_token, tid, rec_ids)
            logger.info("批量删除问题发生时间: 表 %s，共 %d 条", tid[:8], len(rec_ids))
        except Exception as e:
            logger.warning("批量删除问题发生时间失败(表 %s): %s", tid[:8], e)
    # 批量保存诊断缓存
    for bugid, diag_data in _diag_saves:
        _save_diagnose_cache(bugid, diag_data)
    parts = []
    if success: parts.append(f"更新 {success} 条")
    if deleted: parts.append(f"删除 {deleted} 条")
    msg = f"批量应用完成：{'，'.join(parts)}"
    return _ok({"success": success, "deleted": deleted}, msg)


@router.post("/api/trigger_time/writeback_vcs_bug", response_model=ApiResponse)
async def writeback_vcs_bug(req: BatchUpdateRequest):
    """将问题发生时间写回 VCS BUG 多维表格（按 jira号 匹配记录并更新，支持空时间清空）"""
    from src.clients import feishu_client as _fc
    from src.api.routes.shared import ok as _ok, fail as _fail, bitable_text as _bitable_text
    items = req.items
    if not items:
        return _fail("待写回列表为空")
    valid_items = {}
    for item in items:
        bugid = item.bugid.strip()
        new_time = item.new_time.strip()
        if bugid:
            valid_items[bugid] = new_time
    if not valid_items:
        return _fail("无有效的写回数据")
    app_token = "HOARbsrB0aSViFs5AjNchSQ0nAf"
    table_id = "tblr4oboVbKsV6y1"
    loop = asyncio.get_event_loop()
    # 查询 record_id：search 接口按 50 个条件分批并发，比 GET 表达式过滤快一个量级
    bugids = list(valid_items.keys())
    record_map = {}  # {record_id: new_time}
    try:
        records = await loop.run_in_executor(
            None, lambda: _fc.search_bitable_records_by_field(
                app_token, table_id, "jira号", bugids,
                field_names=["jira号"], timeout=30))
        for rec in records:
            jira_no = _bitable_text(rec.get("fields", {}).get("jira号", ""))
            if jira_no in valid_items:
                record_map[rec["record_id"]] = valid_items[jira_no]
    except Exception as e:
        logger.warning("查询 VCS BUG 记录失败: %s", e)
    if not record_map:
        return _fail("未找到任何匹配的 VCS BUG 记录")
    # 分批更新（每批 200 条，batch_update 接口单次上限 500 条）
    updated = 0
    update_recs = [{"record_id": rid, "fields": {"问题发生时间": t}} for rid, t in record_map.items()]
    batch_size = 200
    for i in range(0, len(update_recs), batch_size):
        batch = update_recs[i:i + batch_size]
        try:
            await loop.run_in_executor(
                None, lambda b=batch: _fc.update_bitable_records(app_token, table_id, b))
            updated += len(batch)
        except Exception as e:
            logger.warning("VCS BUG 写回失败(batch %d): %s", i // batch_size + 1, e)
    cleared = sum(1 for t in record_map.values() if not t)
    logger.info("VCS BUG 问题发生时间写回完成: %d/%d（清空 %d 条）", updated, len(valid_items), cleared)
    return _ok({"updated": updated, "total": len(valid_items)},
               f"写回 VCS BUG 完成：{updated}/{len(valid_items)} 条")


@router.post("/api/trigger_time/re_extract_scan", response_model=ApiResponse)
async def re_extract_scan(req: ReExtractScanRequest, request: Request):
    """扫描云端触发时间记录，找出触发时间为空的候选项"""
    from src.api.routes.shared import (
        bitable_text as _bitable_text,
        ok as _ok,
        fail as _fail,
    )
    from src.services.trigger_ops import _load_all_cloud_trigger_records
    cache_only = req.cache_only
    try:
        loop = asyncio.get_event_loop()
        all_records = await loop.run_in_executor(None, _load_all_cloud_trigger_records)
        empty_records = [r for r in all_records if not r["trigger_time"]]
        if not empty_records:
            return _ok({"candidates": [], "total_empty": 0, "total_cloud": len(all_records)},
                       "云端所有记录均已提取到触发时间")
        if cache_only:
            candidates = [{"bugid": r["jira_no"], "jira_status": "", "table_id": r["table_id"], "record_id": r["record_id"]} for r in empty_records]
            return _ok({"candidates": candidates, "total_empty": len(empty_records), "total_cloud": len(all_records)},
                       f"缓存扫描完成: 云端共 {len(all_records)} 条，触发时间为空 {len(candidates)} 条")
        from src.clients import jira_client as _jc
        candidates = []
        for i, rec in enumerate(empty_records):
            if await request.is_disconnected():
                break
            await asyncio.sleep(0)
            try:
                issue = await loop.run_in_executor(None, _jc.fetch_issue, rec["jira_no"])
                status = ((issue.get("fields") or {}).get("status") or {}).get("name", "")
                if status.lower() != "closed":
                    candidates.append({"bugid": rec["jira_no"], "jira_status": status, "table_id": rec["table_id"], "record_id": rec["record_id"]})
            except Exception as e:
                candidates.append({"bugid": rec["jira_no"], "jira_status": f"查询失败: {e}", "table_id": rec["table_id"], "record_id": rec["record_id"]})
        return _ok({"candidates": candidates, "total_empty": len(empty_records), "total_cloud": len(all_records)},
                    f"扫描完成: 云端共 {len(all_records)} 条，空触发时间 {len(empty_records)} 条，可重新提取（非 Closed）{len(candidates)} 条")
    except Exception as e:
        logger.error("重新提取扫描失败: %s", e)
        return _fail(f"扫描失败: {e}")


@router.post("/api/trigger_time/re_extract", response_model=ApiResponse)
async def re_extract(req: BugidListRequest, request: Request):
    """对指定的 bugid 列表重新提取触发时间（视频优先）"""
    from src.services.server_legacy import _diag_extract_time_from_video_simple, _diag_extract_time_from_images
    from src.services.trigger_ops import _save_trigger_time_to_cloud
    from src.api.routes.shared import ok as _ok, fail as _fail
    from src.clients import jira_client as _jc
    from src.config import load_config
    bugids = req.bugids
    if not bugids:
        return _fail("待重新提取列表为空")
    try:
        loop = asyncio.get_event_loop()
        results = []
        for i, bugid in enumerate(bugids):
            if await request.is_disconnected():
                break
            await asyncio.sleep(0)
            try:
                issue = await loop.run_in_executor(None, _jc.fetch_issue, bugid)
                # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过常规提取
                tt = _jc.extract_problem_time_field(issue)
                if not tt:
                    tt = await loop.run_in_executor(None, _diag_extract_time_from_video_simple, issue)
                if not tt:
                    tt = await loop.run_in_executor(None, lambda iss=issue: _jc.extract_trigger_time_from_issue(iss, skip_attachment=True))
                # 图片 OCR 兑底
                if not tt:
                    cfg_api = load_config().get("jira_api", {})
                    img_h, img_tok = {}, cfg_api.get("token", "")
                    if img_tok:
                        img_h["Authorization"] = f"Bearer {img_tok}"
                    img_to = max(int(cfg_api.get("timeout", 30)), 120)
                    img_result = await loop.run_in_executor(None, _diag_extract_time_from_images, issue, img_h, img_to, bugid)
                    img_tt = img_result[0] if isinstance(img_result, tuple) else img_result
                    if img_tt:
                        tt = img_tt
                # 附件文件名最终兑底（需命中包内 main 时间/文本附件内容）
                if not tt:
                    tt = await loop.run_in_executor(None, _jc.extract_attachment_time_verified, issue)
                status = ((issue.get("fields") or {}).get("status") or {}).get("name", "")
                if tt:
                    await loop.run_in_executor(None, _save_trigger_time_to_cloud, bugid, tt)
                    results.append({"bugid": bugid, "trigger_time": tt, "status": status, "success": True})
                else:
                    results.append({"bugid": bugid, "trigger_time": "", "status": status, "success": False, "error": "未提取到时间"})
            except Exception as e:
                results.append({"bugid": bugid, "trigger_time": "", "success": False, "error": str(e)})
        success_count = sum(1 for r in results if r["success"])
        return _ok({"results": results, "success_count": success_count, "total": len(bugids)},
                    f"重新提取完成: {success_count}/{len(bugids)} 成功")
    except Exception as e:
        logger.error("重新提取失败: %s", e)
        return _fail(f"重新提取失败: {e}")


@router.post("/api/trigger_time/cache_batch_scan", response_model=ApiResponse)
async def cache_batch_scan(req: CacheBatchScanRequest):
    """云端缓存批量更新：扫描需要重新提取触发时间的候选记录"""
    from src.api.routes.shared import (
        ok as _ok,
        fail as _fail,
    )
    from src.services.trigger_ops import _load_all_cloud_trigger_records
    from src.services import trigger_service as svc
    exclude_bitable_success = req.exclude_bitable_success
    exclude_corrected = req.exclude_corrected
    try:
        loop = asyncio.get_event_loop()
        all_records = await loop.run_in_executor(None, _load_all_cloud_trigger_records)
        result = svc.scan_candidates(all_records, exclude_bitable_success, exclude_corrected)
        return _ok({
            "candidates": result["candidates"],
            "total_cloud": result["total_cloud"],
            "total_cached": result["total_cached"],
            "bitable_success_count": result["bitable_success_count"],
            "corrected_count": result["corrected_count"],
        }, result["message"])
    except Exception as e:
        logger.error("云端缓存批量扫描失败: %s", e)
        return _fail(f"扫描失败: {e}")


@router.post("/api/trigger_time/cache_batch_extract/stop", response_model=ApiResponse)
def stop_cache_batch_extract():
    """触发云端缓存批量提取停止信号"""
    from src.api.routes.shared import cache_batch_stop_event as _cache_batch_stop_event, ok
    _cache_batch_stop_event.set()
    logger.info("收到云端缓存批量提取停止信号")
    return ok(None, "停止信号已发送，当前条目完成后停止")


@router.post("/api/trigger_time/cache_batch_load_progress", response_model=ApiResponse)
def cache_batch_load_progress():
    """加载本地缓存批量提取进度"""
    from src.api.routes.shared import ok as _ok
    from src.services.trigger_ops import _load_cache_batch_progress
    data = _load_cache_batch_progress()
    return _ok({"progress": data}, f"本地进度: {len(data)} 条记录")


@router.post("/api/trigger_time/cache_batch_clear_progress", response_model=ApiResponse)
def cache_batch_clear_progress():
    """清除本地缓存批量提取进度"""
    from src.api.routes.shared import (
        ok as _ok,
        fail as _fail,
    )
    from src.services.trigger_ops import _CACHE_BATCH_PROGRESS_FILE
    try:
        if os.path.exists(_CACHE_BATCH_PROGRESS_FILE):
            os.remove(_CACHE_BATCH_PROGRESS_FILE)
        return _ok({}, "本地进度已清除")
    except Exception as e:
        return _fail(f"清除失败: {e}")


@router.post("/api/trigger_time/cache_batch_extract")
def cache_batch_extract(req: CacheBatchExtractRequest, request: Request):
    """云端缓存批量更新：SSE 流式推送进度，重新提取触发时间"""
    from src.api.routes.shared import cache_batch_stop_event as _cache_batch_stop_event, fail as _fail
    from src.services.trigger_ops import (
        _load_cache_batch_progress, _save_cache_batch_progress,
        _save_trigger_time_to_cloud,
    )
    from src.services.server_legacy import _diag_extract_time_from_video_simple, _VIDEO_SUFFIXES
    from src.services import trigger_service as svc
    bugids = req.bugids
    old_times = req.old_times
    video_first = req.video_first
    if not bugids:
        return _fail("待提取列表为空")

    gen = svc.generate_extract_events(
        bugids=bugids,
        old_times=old_times,
        video_first=video_first,
        stop_event=_cache_batch_stop_event,
        progress_loader=_load_cache_batch_progress,
        progress_saver=_save_cache_batch_progress,
        video_extractor=_diag_extract_time_from_video_simple,
        cloud_saver=_save_trigger_time_to_cloud,
        video_suffixes=_VIDEO_SUFFIXES,
        request=request,
    )
    # 注册作业：/api/jobs 可查进度，/api/jobs/{id}/stop 可单独停止本作业
    from src.core.job_registry import JOBS as _JOBS
    from src.api.routes.jobs import job_stream as _job_stream
    from src.api.routes.shared import cache_batch_stop_event as _job_stop
    _job = _JOBS.create("cache_batch", "缓存批处理作业")
    return StreamingResponse(_job_stream(_job, gen, _job_stop), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/api/trigger_time/rebalance", response_model=ApiResponse)
def rebalance_trigger_time_tables_endpoint():
    """再平衡触发时间表：把超过500的表中多余记录搬运到不足500的表中"""
    from src.services.trigger_ops import rebalance_trigger_time_tables
    from src.api.routes.shared import ok as _ok, fail as _fail
    try:
        result = rebalance_trigger_time_tables()
        if result["moved"] > 0:
            return _ok(result, f"再平衡完成：搬运 {result['moved']} 条记录\n" + "\n".join(result["details"]))
        else:
            return _ok(result, result["details"][0] if result["details"] else "无需再平衡")
    except Exception as e:
        logger.error("触发时间表再平衡失败: %s", e, exc_info=True)
        return _fail(f"再平衡失败: {e}")


@router.post("/api/trigger/batch_extract_time")
async def batch_extract_time(request: Request):
    """批量提取触发时间（SSE 流式）：支持 JQL 查询或直接传入 bugid 列表

    提取链路：视频OCR → 评论/描述 → 图片OCR
    并行数 2，缓冲 20 条批量写入云端
    """
    import json as _json
    import concurrent.futures
    from src.api.routes.shared import batch_extract_stop_event as _stop_event, fail as _fail
    from src.clients import jira_client as _jc
    from src.services.server_legacy import (
        _diag_extract_time_from_video_simple, _diag_extract_time_from_images,
        _align_time_to_gmlogger, _VIDEO_SUFFIXES,
    )
    from src.services.trigger_ops import (
        _load_trigger_times_from_cloud,
        _batch_save_trigger_times_to_cloud,
        _save_trigger_time_to_csv,
    )
    body = await request.json() or {}
    logger.info("时间批量提取请求: client=%s ua=%s",
                getattr(request.client, "host", ""),
                str(request.headers.get("user-agent", ""))[:120])
    jql = str(body.get("jql", "")).strip()
    bugids = body.get("bugids") or []
    skip_cached = body.get("skip_cached", False)
    filter_ai_preliminary = body.get("filter_ai_preliminary", False)
    ignore_archive_limit = bool(body.get("ignore_archive_limit", False))
    skip_log_download = bool(body.get("skip_log_download", False))
    # ── 解析输入（JQL 放到 SSE 生成器里执行，先让前端收到 preparing）──
    if not jql and not bugids:
        return _fail("无待提取的 Jira 号（JQL 未匹配或 bugids 为空）")
    # 去重，避免同一 Jira 被并行提取两次
    bugids = list(dict.fromkeys(str(b).strip() for b in bugids if str(b).strip()))

    # 单批次锁：已有 time_extract 在跑时拒绝新批次，避免页面对应一批、后台还在跑另一批
    from src.core.job_registry import JOBS as _JOBS_ALL
    _running_jobs = [j for j in _JOBS_ALL.list(50)
                     if j.get("type") == "time_extract" and j.get("status") == "running"]
    if _running_jobs:
        return _fail("已有批量提取任务在运行，请等待完成或先点“停止”")

    _stop_event.clear()
    _begin_attach_batch()  # 新批次：重置附件下载预算
    # 提取并发：默认 4，可在 config.params.trigger_parallel 调整，限制 1~8
    try:
        _extract_workers = max(1, min(8, int(load_config().get("params", {}).get("trigger_parallel", 4))))
    except Exception:
        _extract_workers = 4
    logger.info("时间批量提取并发数: %d", _extract_workers)

    def _event_generator_sync():
        nonlocal bugids
        yield f"data: {_json.dumps({'type': 'preparing', 'message': '正在查询 Jira...'}, ensure_ascii=False)}\n\n"
        if jql:
            try:
                issues = _jc.search_issues(jql, max_results=5000)
                bugids = [(i.get("key") or "").strip() for i in issues if i.get("key")]
                bugids = list(dict.fromkeys(b for b in bugids if b))
            except Exception as e:
                yield f"data: {_json.dumps({'type': 'error', 'message': f'JQL 查询失败: {e}'}, ensure_ascii=False)}\n\n"
                return
            if not bugids:
                yield f"data: {_json.dumps({'type': 'error', 'message': '无待提取的 Jira 号（JQL 未匹配）'}, ensure_ascii=False)}\n\n"
                return
            if _stop_event.is_set():
                return
            yield f"data: {_json.dumps({'type': 'preparing', 'message': f'JQL 返回 {len(bugids)} 条，正在加载云端缓存...'}, ensure_ascii=False)}\n\n"
        # 跳过已有缓存时，预加载云端缓存
        cloud_cache = {}
        if _stop_event.is_set():
            return
        if skip_cached:
            cloud_cache = _load_trigger_times_from_cloud()
        # 分离需要提取的和可跳过的（缓存跳过）
        to_extract = []
        cache_skip_count = 0
        for b in bugids:
            if skip_cached and cloud_cache.get(b):
                cache_skip_count += 1
                continue
            to_extract.append(b)

        # 过滤AI初步分析结果：预先检查 Jira 自定义字段
        ai_skip_count = 0
        if filter_ai_preliminary and to_extract:
            import concurrent.futures as _cf
            _AI_INIT_FIELD_ID = "customfield_13714"
            ai_has = set()

            def _check_ai(bid):
                try:
                    iss = _jc.fetch_issue(bid)
                    f = (iss.get("fields") or {}).get(_AI_INIT_FIELD_ID)
                    if f and str(f).strip() and str(f).strip().lower() not in ("none", "null"):
                        return bid
                except Exception:
                    pass
                return None

            with _cf.ThreadPoolExecutor(max_workers=10) as pool:
                for result in pool.map(_check_ai, to_extract):
                    if result:
                        ai_has.add(result)
            ai_skip_count = len(ai_has)
            if ai_has:
                to_extract = [b for b in to_extract if b not in ai_has]

        total = len(to_extract)
        cfg = load_config().get("jira_api", {})
        img_tok = cfg.get("token", "")
        img_to = max(int(cfg.get("timeout", 30)), 120)
        _img_headers = {}
        if img_tok:
            _img_headers["Authorization"] = f"Bearer {img_tok}"

        start_evt = {'type': 'start', 'total': total}
        skip_parts = []
        if ai_skip_count:
            start_evt['ai_skipped'] = ai_skip_count
            skip_parts.append(f'{ai_skip_count} 个已有AI分析')
        if cache_skip_count:
            start_evt['cache_skipped'] = cache_skip_count
            skip_parts.append(f'{cache_skip_count} 个已有缓存')
        if skip_parts:
            start_evt['message'] = f'跳过 {"、".join(skip_parts)}，实际提取 {total} 个'
        try:
            _JOBS.update(_job.id, total=total, done=0, message=f'共 {total} 条待提取')
        except Exception:
            pass
        yield f"data: {_json.dumps(start_evt, ensure_ascii=False)}\n\n"

        done_count = 0
        hit_count = 0
        batch_buf = {}  # 每 20 条批量写入云端，供批量执行阶段读取
        sources_buf = {}  # 缓冲触发时间来源
        progress_buf = []  # 每 20 条进度一次推送

        def extract_one(bugid: str):
            """单个 bugid 的提取链路：视频 → 评论/描述 → 图片优先级"""
            if _stop_event.is_set():
                return bugid, "", "stopped", "已停止"
            try:
                issue = _jc.fetch_issue(bugid)
                if _stop_event.is_set():
                    return bugid, "", "stopped", "已停止"
                # 优先采用 Jira「问题发生时间」字段（人工填写）：有值即作为问题发生时间，跳过常规提取；
                # 字段为「无」/空/历史工单无此字段时，继续走原有时间提取链路
                _field_tt = _jc.extract_problem_time_field(issue)
                if _field_tt:
                    logger.info("工单 %s 命中 Jira 问题发生时间字段: %s", bugid, _field_tt)
                    return bugid, _field_tt, "JIRA字段", None
                fields = issue.get("fields") or {}
                attachments = fields.get("attachment") or []
                # 预检：无任何可提取日志的附件则直接跳过，节省时间
                _att_names = [(a.get("filename", "") or "").lower() for a in attachments]
                _has_log_att = any(
                    "gmlogger" in n or ".log" in n or n.endswith(".txt")
                    or n.endswith((".zip", ".rar", ".7z", ".tar.gz", ".tgz",
                                   ".zip.001", ".zip.002", ".zip.003"))
                    for n in _att_names
                )
                if not _has_log_att:
                    return bugid, "", "no_log", "无日志附件"
                try:
                    _gmt = _gm_times_of(attachments) or []
                    if _gmt:
                        _g0 = _gmt[0][0] if isinstance(_gmt[0], tuple) else _gmt[0]
                        _remember_ref_time(bugid, _g0.strftime("%Y-%m-%d %H:%M:%S") if hasattr(_g0, "strftime") else str(_g0)[:19])
                except Exception:
                    pass
                tt, source = _extract_time_common(
                    issue, attachments, _img_headers, img_to, bugid, _stop_event,
                    ignore_archive_limit=ignore_archive_limit,
                    skip_log_download=skip_log_download)
                if source == "stopped":
                    return bugid, "", "stopped", "已停止"
                if tt:
                    return bugid, tt, source, None
                return bugid, "", "failed", _extract_failure_reason(attachments, bugid)
            except Exception as e:
                return bugid, "", "error", str(e)

        # 并行提取（并发数由 config.params.trigger_parallel 控制）
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=_extract_workers)
        try:
            futures = {pool.submit(extract_one, b): b for b in to_extract}
            for future in concurrent.futures.as_completed(futures):
                if _stop_event.is_set():
                    # 取消未开始的任务
                    cancelled = sum(1 for f in futures if f.cancel())
                    # 把当前已完成的先批量写入，然后退出
                    if progress_buf:
                        yield f"data: {_json.dumps({'type': 'progress_batch', 'current': done_count, 'total': total, 'hit': hit_count, 'items': progress_buf}, ensure_ascii=False)}\n\n"
                        progress_buf = []
                    if batch_buf:
                        _saved = dict(batch_buf)
                        _ok = _batch_save_trigger_times_to_cloud(batch_buf, sources_buf)
                        if _ok:
                            for _bid, _btt in _saved.items():
                                _save_trigger_time_to_csv(_bid, _btt)
                        yield f"data: {_json.dumps({'type': 'batch_saved', 'count': len(batch_buf)}, ensure_ascii=False)}\n\n"
                        batch_buf.clear()
                        sources_buf.clear()
                    yield f"data: {_json.dumps({'type': 'stopped', 'current': done_count, 'total': total, 'hit': hit_count, 'message': f'已停止: {done_count}/{total} 完成, {hit_count} 命中, 取消{cancelled}个'}, ensure_ascii=False)}\n\n"
                    return
                try:
                    bugid, tt, source, error = future.result()
                except Exception as e:
                    bugid = futures[future]
                    tt, source, error = "", "error", str(e)

                # 跳过已停止的任务结果
                if source == "stopped":
                    continue

                done_count += 1
                if tt:
                    hit_count += 1
                    batch_buf[bugid] = tt
                    if source:
                        sources_buf[bugid] = source
                    # 缓冲 20 条后批量写入
                    if len(batch_buf) >= 20:
                        _saved = dict(batch_buf)
                        _ok = _batch_save_trigger_times_to_cloud(batch_buf, sources_buf)
                        if _ok:
                            for _bid, _btt in _saved.items():
                                _save_trigger_time_to_csv(_bid, _btt)
                        yield f"data: {_json.dumps({'type': 'batch_saved', 'count': len(batch_buf)}, ensure_ascii=False)}\n\n"
                        batch_buf.clear()
                        sources_buf.clear()
                # 每处理 20 条也落一次，避免命中不足 20 条时一直等到整批结束
                if done_count % 20 == 0 and batch_buf:
                    _saved = dict(batch_buf)
                    _ok = _batch_save_trigger_times_to_cloud(batch_buf, sources_buf)
                    if _ok:
                        for _bid, _btt in _saved.items():
                            _save_trigger_time_to_csv(_bid, _btt)
                    yield f"data: {_json.dumps({'type': 'batch_saved', 'count': len(batch_buf)}, ensure_ascii=False)}\n\n"
                    batch_buf.clear()
                    sources_buf.clear()
                progress_buf.append({
                    'bugid': bugid, 'time': tt or '',
                    'source': source, 'error': error or '',
                })
                # 每完成一个 Jira 立即推送，前端才能逐条展示结果
                if progress_buf:
                    try:
                        _JOBS.update(_job.id, done=done_count, total=total,
                                     message=f'提取中 {done_count}/{total}，命中 {hit_count}')
                    except Exception:
                        pass
                    yield f"data: {_json.dumps({'type': 'progress_batch', 'current': done_count, 'total': total, 'hit': hit_count, 'items': progress_buf}, ensure_ascii=False)}\n\n"
                    progress_buf = []
                    # 云端写入仍按 20 条批量，进度不跟着批量等待
        finally:
            # 等待工作线程真正结束，避免页面已显示完成、后台仍在提取/写云端
            pool.shutdown(wait=True, cancel_futures=True)

        # 余量进度
        if progress_buf:
            yield f"data: {_json.dumps({'type': 'progress_batch', 'current': done_count, 'total': total, 'hit': hit_count, 'items': progress_buf}, ensure_ascii=False)}\n\n"
            progress_buf = []
        # 余量写入
        if batch_buf:
            _saved = dict(batch_buf)
            _ok = _batch_save_trigger_times_to_cloud(batch_buf, sources_buf)
            if _ok:
                for _bid, _btt in _saved.items():
                    _save_trigger_time_to_csv(_bid, _btt)
            yield f"data: {_json.dumps({'type': 'batch_saved', 'count': len(batch_buf)}, ensure_ascii=False)}\n\n"
        done_msg = f'提取完成: {hit_count}/{total} 命中'
        if ai_skip_count:
            done_msg += f'，{ai_skip_count} 个已有AI分析跳过'
        yield f"data: {_json.dumps({'type': 'done', 'total': total, 'hit': hit_count, 'ai_skipped': ai_skip_count, 'message': done_msg}, ensure_ascii=False)}\n\n"

    async def event_generator():
        """同步生成器放线程生产，避免 OCR/阻塞操作卡住事件循环导致 SSE 到结束才返回。"""
        import queue as _queue
        import threading as _threading
        _q = _queue.Queue()

        def _produce():
            try:
                for _chunk in _event_generator_sync():
                    _q.put(_chunk)
            except Exception as _e:
                _q.put(f"data: {_json.dumps({'type': 'error', 'message': f'提取异常: {_e}'}, ensure_ascii=False)}\n\n")
            finally:
                _q.put(None)

        _threading.Thread(target=_produce, name="time-extract-sse", daemon=True).start()
        _loop = asyncio.get_event_loop()

        def _get_with_timeout():
            try:
                return _q.get(timeout=1)
            except _queue.Empty:
                return "__EMPTY__"

        while True:
            _chunk = await _loop.run_in_executor(None, _get_with_timeout)
            if _chunk is None:
                break
            if _chunk == "__EMPTY__":
                # 页面关闭/刷新后 SSE 断开，必须让服务端提取停止，不能继续下载/OCR
                if await request.is_disconnected():
                    logger.info("时间批量提取：客户端已断开，发送停止信号")
                    try:
                        _job.stop_event.set()
                    except Exception:
                        pass
                    _stop_event.set()
                    break
                continue
            yield _chunk

    # 注册作业：/api/jobs 可查进度，/api/jobs/{id}/stop 可单独停止本作业
    from src.core.job_registry import JOBS as _JOBS
    from src.api.routes.jobs import job_stream as _job_stream
    from src.api.routes.shared import batch_extract_stop_event as _job_stop
    _job = _JOBS.create("time_extract", "批量提取触发时间作业")
    try:
        _JOBS.update(_job.id, total=len(bugids))
    except Exception:
        pass
    return StreamingResponse(_job_stream(_job, event_generator, _job_stop), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/api/trigger/batch_extract_time/stop", response_model=ApiResponse)
def stop_batch_extract_time():
    """停止批量提取触发时间"""
    from src.api.routes.shared import batch_extract_stop_event as _stop_event, ok
    _stop_event.set()
    logger.info("收到批量提取触发时间停止信号")
    return ok(None, "停止信号已发送，当前提取完成后停止")


from datetime import datetime as _datetime, timedelta as _timedelta


def _parse_any_time(s):
    """宽松解析多种时间格式（表格里常见格式）"""
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M"):
        try:
            return _datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _ref_capture_time(attachments):
    """取日志包（gmlogger 等）文件名里的抓包时间，作为事件时间上限参考"""
    from src.clients import jira_client as _jira
    for a in attachments:
        fn = a.get("filename", "") or ""
        low = fn.lower()
        if any(h in low for h in ("gmlog", "logcat", "dltlog", "bllog", "pataclogger", "log_")):
            try:
                parsed = _jira.parse_log_filename_time(fn)
                if parsed:
                    return parsed[1]
            except Exception:
                continue
    return None


def _judge_compare_time(ext_time, table_time_str, ref_dt, created_dt):
    """判定提取时间/表格时间谁更可信

    返回 (判定, 说明)：正常 / 表格错误 / 提取错误 / 两边都错 / 日期待确认 / 待确认 / 提取失败
    - ref_dt：日志包抓包时间（事件不晚于它，通常在其前 15 分钟内）
    - created_dt：Jira 创建时间（事件不晚于它）
    """
    if not ext_time:
        return "提取失败", "未提取到时间"
    ext_dt = _parse_any_time(ext_time)
    tbl_dt = _parse_any_time(table_time_str)
    if ext_dt is None:
        return "提取错误", "提取时间无法解析"
    if str(ext_time).strip().endswith("00:00:00"):
        return "提取错误", "只有日期没有时分"
    ext_sane = None
    if ref_dt:
        ext_sane = (ext_dt <= ref_dt + _timedelta(minutes=5)
                    and (ref_dt - ext_dt) <= _timedelta(minutes=60))
    elif created_dt:
        ext_sane = ext_dt <= created_dt + _timedelta(minutes=1)
    tbl_sane = None
    if created_dt and tbl_dt:
        tbl_sane = tbl_dt <= created_dt + _timedelta(minutes=1)
    if tbl_dt is None:
        return ("正常" if ext_sane else "提取错误"), "表格时间无法解析"
    diff = abs((ext_dt - tbl_dt).total_seconds())
    # 整 1/2/3 天的差异：优先提示日期可能取错
    if diff > 3600 and diff % 86400 <= 120:
        return "日期待确认", f"相差约 {int(round(diff / 86400))} 天（日期可能取错）"
    # 抓包参考：事件通常落在抓包前 1 小时内
    ext_near = bool(ref_dt and ext_dt <= ref_dt + _timedelta(minutes=5)
                    and (ref_dt - ext_dt) <= _timedelta(minutes=60))
    tbl_near = bool(ref_dt and tbl_dt <= ref_dt + _timedelta(minutes=5)
                    and (ref_dt - tbl_dt) <= _timedelta(minutes=60))
    # 只有一侧靠近抓包时，才用“创建时间”判断另一侧是否明显越界
    if created_dt and (ext_near or tbl_near):
        if tbl_dt > created_dt + _timedelta(minutes=1) and ext_dt <= created_dt + _timedelta(minutes=1):
            return "表格错误", "表格时间晚于 Jira 创建时间，提取时间在创建前"
        if ext_dt > created_dt + _timedelta(minutes=1) and tbl_dt <= created_dt + _timedelta(minutes=1):
            return "提取错误", "提取时间晚于 Jira 创建时间，表格时间在创建前"
    if ext_near and not tbl_near:
        return "表格错误", "提取时间落在抓包前 1 小时内，表格时间偏离抓包"
    if tbl_near and not ext_near:
        return "提取错误", "表格时间落在抓包前 1 小时内，提取时间偏离抓包"
    if diff <= 300:
        return "正常", ""
    if ext_sane is False and tbl_sane is False:
        return "两边都错", f"差值 {int(diff)}s，且都偏离参考时间"
    if ext_sane is False:
        return "提取错误", f"差值 {int(diff)}s，提取时间偏离抓包/创建时间"
    if tbl_sane is False:
        return "表格错误", f"差值 {int(diff)}s，表格时间晚于 Jira 创建时间"
    return "待确认", f"差值 {int(diff)}s"


@router.post("/api/trigger/compare_extract_time")
async def compare_extract_time(file: UploadFile = File(...), filter_statuses: str = Form(default="")):
    """表格时间对比提取：上传 Excel/CSV，提取触发时间并与表格中的时间对比（SSE 流式）

    支持自动识别列：Jira号、问题描述、发生时间、完成状态
    filter_statuses: 逗号分隔的状态筛选，为空则全部处理
    不写入云端，仅保存本地 CSV。
    """
    import json as _json
    import csv
    import re
    import io
    import concurrent.futures
    from datetime import datetime, timedelta
    from src.clients import jira_client as _jc
    from src.services.server_legacy import (
        _diag_extract_time_from_video_simple, _diag_extract_time_from_images,
        _VIDEO_SUFFIXES,
    )
    from src.config import load_config

    # 读取上传文件（带大小限制，避免超大表格打爆内存）
    from src.api.routes.shared import read_upload_limited as _read_upload_limited
    try:
        content = await _read_upload_limited(file, "上传表格")
    except ValueError as e:
        from src.api.routes.shared import fail as _fail
        return _fail(str(e))
    filename = file.filename or "upload.xlsx"
    _begin_attach_batch()  # 新批次：重置附件下载预算

    def event_generator():
        # ── Step 1: 解析表格 ──
        yield f"data: {_json.dumps({'type': 'parsing'}, ensure_ascii=False)}\n\n"
        rows_data = []
        col_names = []
        try:
            if filename.endswith('.csv'):
                text = content.decode('utf-8-sig', errors='replace')
                reader = csv.reader(io.StringIO(text))
                col_names = next(reader, [])
                for row in reader:
                    if any(cell.strip() for cell in row):
                        rows_data.append(row)
            else:
                import openpyxl
                wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
                ws = wb.active
                header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
                col_names = [str(c or '') for c in (header_row or [])]
                for row in ws.iter_rows(min_row=2, values_only=True):
                    vals = [str(c or '') if c is not None else '' for c in row]
                    if any(v.strip() for v in vals):
                        rows_data.append(vals)
                wb.close()
        except Exception as e:
            yield f"data: {_json.dumps({'type': 'error', 'message': f'文件解析失败: {e}'}, ensure_ascii=False)}\n\n"
            return

        # ── Step 2: 识别列 ──
        jira_col_idx = -1
        time_col_idx = -1
        desc_col_idx = -1   # 问题描述列
        status_col_idx = -1  # 完成状态列
        jira_re = re.compile(r'[A-Z]+-\d+')
        time_keywords = ['问题发生时间', '触发时间', '时间锚点', '发生时间']
        jira_keywords = ['jira', 'Jira', 'JIRA', 'jira链接', 'Jira链接']
        desc_keywords = ['问题描述', '描述', 'summary', 'Summary']
        status_keywords = ['完成状态', '状态', 'status', 'Status']

        # 按列名匹配
        for i, name in enumerate(col_names):
            if jira_col_idx < 0 and any(kw.lower() in name.lower() for kw in jira_keywords):
                jira_col_idx = i
            if time_col_idx < 0 and any(kw in name for kw in time_keywords):
                time_col_idx = i
            if desc_col_idx < 0 and any(kw in name for kw in desc_keywords):
                desc_col_idx = i
            if status_col_idx < 0 and any(kw in name for kw in status_keywords):
                status_col_idx = i

        # 按内容匹配 Jira 列（兑底）
        if jira_col_idx < 0 and rows_data:
            for i in range(min(len(col_names), len(rows_data[0]))):
                if jira_re.search(str(rows_data[0][i] if i < len(rows_data[0]) else '')):
                    jira_col_idx = i
                    break

        if jira_col_idx < 0:
            yield f"data: {_json.dumps({'type': 'error', 'message': '未识别到 Jira 号列，请确保表格包含 Jira 链接列'}, ensure_ascii=False)}\n\n"
            return

        # 解析筛选条件
        filter_set = set(s.strip() for s in filter_statuses.split(',') if s.strip()) if filter_statuses else None

        # 提取所有 bugid + 表格时间 + 描述 + 状态
        items = []
        for row in rows_data:
            if jira_col_idx >= len(row):
                continue
            cell = str(row[jira_col_idx])
            m = jira_re.search(cell)
            if not m:
                continue
            bugid = m.group(0)
            table_time = ""
            desc = ""
            status = ""
            if time_col_idx >= 0 and time_col_idx < len(row):
                table_time = str(row[time_col_idx]).strip()
            if desc_col_idx >= 0 and desc_col_idx < len(row):
                desc = str(row[desc_col_idx]).strip()
            if status_col_idx >= 0 and status_col_idx < len(row):
                status = str(row[status_col_idx]).strip()
            items.append({"bugid": bugid, "table_time": table_time, "desc": desc, "status": status})

        if not items:
            yield f"data: {_json.dumps({'type': 'error', 'message': '未从表格中解析到有效 Jira 号'}, ensure_ascii=False)}\n\n"
            return

        # 按状态筛选
        if filter_set:
            items = [it for it in items if it["status"] in filter_set]
        filtered_info = f" (已按状态筛选: {filter_statuses})" if filter_set and filter_statuses else ""
        skipped_count = len(rows_data) - len(items) if filter_set else 0

        cfg = load_config().get("jira_api", {})
        img_tok = cfg.get("token", "")
        img_to = max(int(cfg.get("timeout", 30)), 120)
        _img_headers = {}
        if img_tok:
            _img_headers["Authorization"] = f"Bearer {img_tok}"

        yield f"data: {_json.dumps({'type': 'start', 'total': len(items), 'jira_col': col_names[jira_col_idx] if jira_col_idx < len(col_names) else '', 'time_col': col_names[time_col_idx] if 0 <= time_col_idx < len(col_names) else '', 'desc_col': col_names[desc_col_idx] if 0 <= desc_col_idx < len(col_names) else '', 'status_col': col_names[status_col_idx] if 0 <= status_col_idx < len(col_names) else '', 'filtered': skipped_count}, ensure_ascii=False)}\n\n"

        # ── Step 3: 并行提取时间并对比 ──
        def extract_one(bugid: str):
            """提取单个 bugid 的触发时间 + 问题描述"""
            try:
                issue = _jc.fetch_issue(bugid)
                fields = issue.get("fields") or {}
                # 提取问题描述（summary → description 兜底）
                desc = fields.get("summary", "")
                if not desc:
                    desc = (fields.get("description") or "")[:200]
                attachments = fields.get("attachment") or []
                try:
                    _gmt = _gm_times_of(attachments) or []
                    if _gmt:
                        _g0 = _gmt[0][0] if isinstance(_gmt[0], tuple) else _gmt[0]
                        _remember_ref_time(bugid, _g0.strftime("%Y-%m-%d %H:%M:%S") if hasattr(_g0, "strftime") else str(_g0)[:19])
                except Exception:
                    pass
                has_video = any((a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES) for a in attachments)
                tt, source = "", ""
                # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过常规提取
                field_tt = _jc.extract_problem_time_field(issue)
                if field_tt:
                    tt, source = field_tt, "JIRA字段"
                if not tt and has_video:
                    tt = _diag_extract_time_from_video_simple(issue)
                    if tt:
                        source = "视频拼接"
                if not tt:
                    tt = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
                    if tt:
                        source = "文本"
                if not tt and _img_headers:
                    img_tt, _ = _diag_extract_time_from_images(issue, _img_headers, img_to, bugid)
                    if img_tt:
                        tt = img_tt
                        source = "图片拼接"
                # 文件名为校验基准，不作为最终结果
                _created = None
                try:
                    _c = fields.get("created")
                    if _c:
                        _created = _jc._parse_datetime_string(str(_c).replace("T", " ")[:19])
                        _created = _created[1] if _created else None
                except Exception:
                    _created = None
                _ref = _ref_capture_time(attachments)
                if tt:
                    if not isinstance(tt, str):
                        tt = tt.strftime("%Y-%m-%d %H:%M:%S") if hasattr(tt, "strftime") else str(tt)
                    return bugid, tt, source, desc, None, _ref, _created
                return bugid, "", "failed", desc, _extract_failure_reason(attachments, bugid), _ref, _created
            except Exception as e:
                return bugid, "", "error", "", str(e), None, None

        def _parse_time(s: str):
            """尝试多种格式解析时间字符串"""
            if not s:
                return None
            s = s.strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                        "%Y/%m/%d %H:%M", "%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M"):
                try:
                    return datetime.strptime(s, fmt)
                except ValueError:
                    continue
            # 尝试 pandas Timestamp 或纯数字时间戳
            if s.isdigit() and len(s) >= 10:
                try:
                    ts = int(s)
                    if ts > 1e12:
                        ts = ts / 1000
                    return datetime.fromtimestamp(ts)
                except (ValueError, OSError):
                    pass
            return None

        done_count = 0
        matched = 0
        unmatched = 0
        failed = 0
        results_rows = []

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            futures = {pool.submit(extract_one, it["bugid"]): it for it in items}
            for future in concurrent.futures.as_completed(futures):
                item = futures[future]
                bugid = item["bugid"]
                table_time_str = item["table_time"]
                table_desc = item.get("desc", "")
                table_status = item.get("status", "")
                try:
                    _, ext_time, source, ext_desc, error, ref_dt, created_dt = future.result()
                except Exception as e:
                    ext_time, source, ext_desc, error, ref_dt, created_dt = "", "error", "", str(e), None, None

                done_count += 1
                # 对比逻辑
                match_result = ""
                remark = ""
                judge = ""
                # 只有日期没有时分：直接判失败
                _only_date = bool(ext_time) and ext_time.strip().endswith("00:00:00")
                if not ext_time or _only_date:
                    match_result = "失败"
                    remark = "只有日期没有时分" if _only_date else (error or "未提取到时间")
                    judge = "提取错误" if _only_date else "提取失败"
                    failed += 1
                else:
                    ext_dt = _parse_time(ext_time)
                    tbl_dt = _parse_time(table_time_str)
                    if ext_dt and tbl_dt:
                        diff = abs((ext_dt - tbl_dt).total_seconds())
                        judge, judge_reason = _judge_compare_time(ext_time, table_time_str, ref_dt, created_dt)
                        if diff <= 300:  # 5 分钟内视为一致
                            match_result = "成功"
                            matched += 1
                        else:
                            match_result = "不一致"
                            remark = judge_reason or f"差值 {int(diff)}s"
                            unmatched += 1
                        if judge_reason and match_result == "不一致":
                            remark = judge_reason
                    elif not tbl_dt:
                        match_result = "无法对比"
                        judge = "表格错误"
                        remark = "表格时间解析失败"
                        unmatched += 1
                    else:
                        match_result = "无法对比"
                        judge = "提取错误"
                        remark = "提取时间解析失败"
                        unmatched += 1

                results_rows.append({
                    "bugid": bugid, "table_time": table_time_str,
                    "extracted_time": ext_time, "match": match_result,
                    "source": source, "remark": remark, "judge": judge,
                    "ref_time": ref_dt.strftime("%Y-%m-%d %H:%M:%S") if ref_dt else "",
                    "created": created_dt.strftime("%Y-%m-%d %H:%M:%S") if created_dt else "",
                    "desc": table_desc or ext_desc, "status": table_status,
                })
                evt = {
                    'type': 'progress', 'current': done_count, 'total': len(items),
                    'bugid': bugid, 'table_time': table_time_str,
                    'extracted_time': ext_time, 'match': match_result,
                    'source': source, 'remark': remark, 'judge': judge,
                    'ref_time': results_rows[-1]["ref_time"],
                    'created': results_rows[-1]["created"],
                    'desc': table_desc or ext_desc, 'status': table_status,
                }
                yield f"data: {_json.dumps(evt, ensure_ascii=False)}\n\n"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # ── Step 4: 保存本地 CSV ──
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        csv_name = f"time_compare_{ts_str}.csv"
        csv_path = os.path.join(PROJECT_ROOT, "data", csv_name)
        os.makedirs(os.path.dirname(csv_path), exist_ok=True)
        try:
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["Jira号", "问题描述", "完成状态", "表格时间", "提取时间", "对比结果", "时间判定", "提取来源", "抓包时间", "创建时间", "备注"])
                for r in results_rows:
                    writer.writerow([r["bugid"], r.get("desc", ""), r.get("status", ""), r["table_time"], r["extracted_time"],
                                     r["match"], r.get("judge", ""), r["source"], r.get("ref_time", ""),
                                     r.get("created", ""), r["remark"]])
        except Exception as e:
            logger.error("保存对比 CSV 失败: %s", e)
            csv_name = ""
        
        done_msg = f"对比完成: {matched} 成功, {unmatched} 不一致, {failed} 提取失败"
        if skipped_count:
            done_msg += f" (跳过 {skipped_count} 条)"
        yield f"data: {_json.dumps({'type': 'done', 'total': len(items), 'matched': matched, 'unmatched': unmatched, 'failed': failed, 'skipped': skipped_count, 'saved_path': csv_name, 'message': done_msg}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

def _parse_time_any(s: str):
    """宽松解析多种时间字符串（链接提取用）"""
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return _datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# ==================== 链接提取（云端多维表格） ====================

def _base_token_from_url(url: str) -> str:
    import re as _re
    m = _re.search(r"/base/([A-Za-z0-9]+)", url or "")
    return m.group(1) if m else ""


def _feishu_text(v) -> str:
    if isinstance(v, list):
        return " ".join(str((it.get("text") or it.get("link") or "")) if isinstance(it, dict) else str(it) for it in v)
    if isinstance(v, dict):
        return str(v.get("text") or v.get("link") or "")
    return str(v or "")


def _anchor_to_dt(v):
    from datetime import datetime as _dt
    if isinstance(v, (int, float)) and v > 0:
        return _dt.fromtimestamp(v / 1000)
    s = _feishu_text(v).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            return _dt.strptime(s, fmt)
        except ValueError:
            pass
    return None


@router.post("/api/trigger/link_tables")
async def link_tables(request: Request):
    from src.api.routes.shared import ok as _ok, fail as _fail
    from src.clients import feishu_client
    body = await request.json()
    app = _base_token_from_url(body.get("url", "")) or (body.get("app_token") or "").strip()
    if not app:
        return _fail("链接中未找到 base token（形如 /base/xxxx）")
    try:
        tables = feishu_client.list_bitable_tables(app)
    except Exception as e:
        return _fail(f"读取表格失败: {str(e)[:120]}")
    return _ok([{"table_id": t.get("table_id"), "name": t.get("name")} for t in tables])


@router.post("/api/trigger/link_compare")
async def link_compare(request: Request):
    from src.api.routes.shared import ok as _ok, fail as _fail
    from src.clients import feishu_client
    body = await request.json()
    app = (body.get("app_token") or "").strip()
    table = (body.get("table_id") or "").strip()
    filter_statuses = (body.get("status") or "").strip()
    if not app or not table:
        return _fail("缺少 app_token 或 table_id")

    def event_generator():
        import json as _json
        import csv
        from datetime import datetime
        from src.clients import jira_client as _jc
        from src.services.server_legacy import (_diag_extract_time_from_video_simple,
                                                _diag_extract_time_from_images, _VIDEO_SUFFIXES)
        filter_set = {s.strip() for s in filter_statuses.split(",") if s.strip()}
        try:
            recs = feishu_client.list_bitable_records(app, table)
        except Exception as e:
            yield f"data: {_json.dumps({'type': 'error', 'message': f'读取表格失败: {str(e)[:120]}'}, ensure_ascii=False)}\n\n"
            return
        items = []
        for r in recs:
            f = r.get("fields") or {}
            bugid = _feishu_text(f.get("Jira链接")).strip()
            if not bugid:
                continue
            dt = _anchor_to_dt(f.get("问题发生时间锚点"))
            status = _feishu_text(f.get("问题状态")).strip() or _feishu_text(f.get("完成状态")).strip()
            if filter_set and status not in filter_set:
                continue
            items.append({
                "record_id": r.get("record_id", ""), "bugid": bugid,
                "table_time": dt.strftime("%Y-%m-%d %H:%M") if dt else "",
                "desc": _feishu_text(f.get("问题描述")).strip(),
                "status": status,
            })
        if not items:
            yield f"data: {_json.dumps({'type': 'error', 'message': '未读取到有效 Jira 行'}, ensure_ascii=False)}\n\n"
            return
        yield f"data: {_json.dumps({'type': 'start', 'total': len(items)}, ensure_ascii=False)}\n\n"

        cfg = load_config().get("jira_api", {})
        img_tok = cfg.get("token", "")
        img_to = max(int(cfg.get("timeout", 30)), 120)
        img_headers = {"Authorization": f"Bearer {img_tok}"} if img_tok else {}

        def extract_one(bugid: str):
            try:
                issue = _jc.fetch_issue(bugid)
                fields = issue.get("fields") or {}
                desc = fields.get("summary", "") or (fields.get("description") or "")[:200]
                attachments = fields.get("attachment") or []
                tt, source = _extract_time_common(
                    issue, attachments, img_headers, img_to, bugid)
                created = None
                try:
                    c = fields.get("created")
                    if c:
                        parsed = _jc._parse_datetime_string(str(c).replace("T", " ")[:19])
                        created = parsed[1] if parsed else None
                except Exception:
                    created = None
                ref = _ref_capture_time(attachments)
                return tt, source, desc, ref, created
            except Exception as e:
                return "", "error", "", None, None

        import concurrent.futures
        matched = unmatched = failed = 0
        rows = []
        done = 0
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            futures = {pool.submit(extract_one, it["bugid"]): it for it in items}
            for fut in concurrent.futures.as_completed(futures):
                it = futures[fut]
                ext, source, ext_desc, ref_dt, created_dt = fut.result()
                done += 1
                match, judge, remark = "", "", ""
                ext_dt = _parse_time_any(ext) if ext else None
                tbl_dt = _parse_time_any(it["table_time"]) if it["table_time"] else None
                if not ext or (ext.strip().endswith("00:00:00")):
                    match, judge = "失败", "提取错误"
                    remark = "未提取到时间"
                    failed += 1
                elif ext_dt and tbl_dt:
                    diff = abs((ext_dt - tbl_dt).total_seconds())
                    judge, jr = _judge_compare_time(ext, it["table_time"], ref_dt, created_dt)
                    if diff <= 300:
                        match = "成功"; matched += 1
                    else:
                        match = "不一致"; unmatched += 1
                        remark = jr or f"差值 {int(diff)}s"
                else:
                    match, judge = "无法对比", "表格错误"
                    remark = "表格时间解析失败" if not tbl_dt else "提取时间解析失败"
                    unmatched += 1
                row = {
                    "record_id": it["record_id"], "bugid": it["bugid"],
                    "table_time": it["table_time"], "extracted_time": ext,
                    "match": match, "judge": judge, "source": source, "remark": remark,
                    "ref_time": ref_dt.strftime("%Y-%m-%d %H:%M:%S") if ref_dt else "",
                    "created": created_dt.strftime("%Y-%m-%d %H:%M:%S") if created_dt else "",
                    "desc": it["desc"] or ext_desc, "status": it["status"],
                }
                rows.append(row)
                yield f"data: {_json.dumps({'type': 'progress', 'current': done, 'total': len(items), **row}, ensure_ascii=False)}\n\n"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        csv_name = f"time_compare_{ts_str}.csv"
        try:
            csv_path = os.path.join(PROJECT_ROOT, "data", csv_name)
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["Jira号", "问题描述", "完成状态", "表格时间", "提取时间", "对比结果", "时间判定", "提取来源", "抓包时间", "创建时间", "备注"])
                for r in rows:
                    writer.writerow([r["bugid"], r.get("desc", ""), r.get("status", ""), r["table_time"],
                                     r["extracted_time"], r["match"], r.get("judge", ""), r["source"],
                                     r.get("ref_time", ""), r.get("created", ""), r["remark"]])
        except Exception as e:
            logger.error("保存链接提取 CSV 失败: %s", e)
            csv_name = ""
        yield f"data: {_json.dumps({'type': 'done', 'total': len(items), 'matched': matched, 'unmatched': unmatched, 'failed': failed, 'saved_path': csv_name, 'rows': rows}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/api/trigger/link_writeback")
async def link_writeback(request: Request):
    from src.api.routes.shared import ok as _ok, fail as _fail
    from src.clients import feishu_client
    body = await request.json()
    app = (body.get("app_token") or "").strip()
    table = (body.get("table_id") or "").strip()
    items = body.get("items") or []
    if not app or not table or not items:
        return _fail("缺少参数")
    updates = []
    for it in items:
        t = (it.get("time") or "").strip()
        if not t or not it.get("record_id"):
            continue
        dt = _parse_time_any(t)
        if not dt:
            continue
        updates.append({"record_id": it["record_id"],
                        "fields": {"问题发生时间锚点": int(dt.timestamp() * 1000)}})
    if not updates:
        return _fail("没有可写回的时间")
    try:
        resp = feishu_client.update_bitable_records(app, table, updates)
    except Exception as e:
        return _fail(f"写回失败: {str(e)[:120]}")
    return _ok({"count": len(updates), "code": resp.get("code")}, f"已写回 {len(updates)} 条")


@router.post("/api/trigger/link_to_trigger")
async def link_to_trigger(request: Request):
    import re
    from src.api.routes.shared import ok as _ok, fail as _fail
    from src.clients import feishu_client
    body = await request.json()
    items = body.get("items") or []
    if not items:
        return _fail("没有可写入的时间")
    fb = load_config().get("feishu_bitable", {})
    app = fb.get("trigger_time_app_token", "")
    if not app:
        return _fail("未配置 trigger_time_app_token")

    fields_def = [{"field_name": n, "type": 1} for n in
                  ("jira号", "触发时间", "提取时间", "时间来源", "参考时间", "时间差秒", "窗口命中", "时间状态")]
    tables = feishu_client.list_bitable_tables(app)
    numbered = []
    for t in tables:
        m = re.match(r"^触发时间_(\d+)$", (t.get("name") or "").strip())
        if m:
            numbered.append((int(m.group(1)), t.get("table_id")))
    numbered.sort()
    target = ""
    if numbered:
        last_n, last_tid = numbered[-1]
        if len(feishu_client.list_bitable_records(app, last_tid)) < 500:
            target = last_tid
        else:
            target = feishu_client.create_bitable_table(app, f"触发时间_{last_n + 1}", fields_def)
    else:
        target = feishu_client.create_bitable_table(app, "触发时间_1", fields_def)

    rows = [{"fields": {
        "jira号": (it.get("bugid") or "").strip(),
        "触发时间": (it.get("time") or "").strip(),
        "提取时间": (it.get("time") or "").strip(),
        "时间来源": "ADP链接提取", "参考时间": "", "时间差秒": "0",
        "窗口命中": "是", "时间状态": "已确认"}}
        for it in items if (it.get("bugid") or "").strip() and (it.get("time") or "").strip()]
    count = 0
    for i in range(0, len(rows), 100):
        resp = feishu_client.batch_create_records(app, target, rows[i:i + 100])
        count += len(rows[i:i + 100])
    return _ok({"table_id": target, "count": count}, f"已写入云端触发表 {count} 条")
