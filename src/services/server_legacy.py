"""server.py 遗留函数：从 server.py 提取的全部业务逻辑

此模块包含原 server.py 中除信号处理和 app 装配之外的所有函数和全局变量。
server.py 通过 import alias 从本模块获取这些名称，保持向后兼容。

后续应逐步将本模块中的函数迁移到对应的 service 模块：
- 诊断相关 → src/services/diag_service.py
- 飞书机器人 → src/services/feishu_bot_service.py
- 报表相关 → src/services/report_ops.py（已部分迁移）
- 触发时间 → src/services/trigger_ops.py（已部分迁移）

迁移完成后删除本模块和 server.py。
"""
import asyncio
import json
import os
import re
import signal
import sys
import threading

# ── CUDA 库预加载（必须在 onnxruntime import 之前，ctypes.RTLD_GLOBAL 让后续 dlopen 能找到） ──
import ctypes as _ctypes
import glob as _glob
_nvidia_base = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                             ".venv", "lib", f"python{sys.version_info.major}.{sys.version_info.minor}",
                             "site-packages", "nvidia")
for _so in _glob.glob(os.path.join(_nvidia_base, "*", "lib", "*.so*")):
    try:
        _ctypes.CDLL(_so, mode=_ctypes.RTLD_GLOBAL)
    except OSError:
        pass
from datetime import datetime, timedelta

import pandas as pd
import yaml
import concurrent.futures as _futures
from fastapi import Request

from src import config as cfg_module
from src import pipeline
from src.clients import ai_log_client, bug_source, jira_client
from src.clients import diana_client as _diana_client
from src.config import get_path, load_config, setup_logger, PROJECT_ROOT
from src.core import audit as audit_module
from src.core import doc_generator
from src.core.text_utils import normalize_datetime_text
from src.core.attachment_guard import (
    BUDGET as _ATTACH_BUDGET,
    AttachmentLimitError as _AttachmentLimitError,
    MAX_ATTACHMENT_BYTES as _MAX_ATTACHMENT_BYTES,
    MAX_MEDIA_BYTES as _MAX_MEDIA_BYTES,
    MAX_RAR_VOLUME_BYTES as _MAX_RAR_VOLUME_BYTES,
    MAX_SINGLE_ENTRY_BYTES as _MAX_SINGLE_ENTRY_BYTES,
    filter_large_entries as _filter_large_entries,
    stream_download as _stream_download,
)

# 从共享模块导入公共工具和状态
from src.api.routes.shared import (
    bitable_text as _bitable_text,
    is_bitable_excluded as _is_bitable_excluded,
    flatten_bitable_record as _flatten_bitable_record,
    get_prod_ai_url as _get_prod_ai_url,
    get_prod_ai_cfg as _get_prod_ai_cfg,
    build_prod_ai_payload as _build_prod_ai_payload,
    _next_prod_batch_id as _next_prod_batch_id,
    ts_parse_datetime as _ts_parse_datetime,
    read_csv_rows as _read_csv_rows,
    parse_conf as _parse_conf,
    ok as _ok,
    fail as _fail,
    check_interrupt as _check_interrupt,
    check_diag_cancel as _check_diag_cancel,
    get_diag_executor as _get_diag_executor,
    flow_cancel as _flow_cancel,
    diag_cancel as _diag_cancel,
    batch_extract_stop_event as _batch_extract_stop_event,
    cache_batch_stop_event as _cache_batch_stop_event,
    uploaded_files as _uploaded_files,
    oauth_cache as _oauth_cache,
    bot_cancel_events as _bot_cancel_events,
    bot_running_tasks as _bot_running_tasks,
    get_cancel_event as _get_cancel_event,
    reset_cancel_event as _reset_cancel_event,
    set_running_task as _set_running_task,
    clear_running_task as _clear_running_task,
    is_cancelled as _is_cancelled,
)

# 从已迁移的 service 模块导入
from src.services.trigger_ops import (
    _timestudy_init_ctx, _timestudy_trace, _timestudy_update_ctx,
    _timestudy_get_ctx, _timestudy_record,
    remember_time_precision as _remember_time_precision,
    _infer_time_precision,
    _resolve_time_precision,
    _save_trigger_time_to_csv, _load_trigger_times_from_local,
    _get_trigger_time_table_cfg, _migrate_local_trigger_times_to_cloud,
    _load_cloud_trigger_cache, _load_trigger_times_from_cloud,
    _load_cloud_trigger_keys, _load_all_cloud_trigger_records,
    _ensure_trigger_time_bugid_cache, _save_trigger_time_to_cloud,
    _batch_save_trigger_times_to_cloud,
    _remove_local_trigger_entries, _refresh_trigger_time_bugid_cache,
    _create_trigger_time_subtable, _update_config_table_ids,
    _load_cache_batch_progress, _save_cache_batch_progress,
    _invalidate_bitable_cache,
)
from src.services.report_ops import (
    _batch_csv_to_markdown, _upload_batch_to_cloud,
    _get_or_create_date_folder, _save_bot_execution_results,
    _bot_send_batch_results,
    _load_daily_broadcast_config, _save_daily_broadcast_config,
    _auto_disable_daily_broadcast, get_daily_report_url,
    _parse_dur_sec, _format_dur,
    _generate_daily_report, _classify_failure,
    _format_daily_report_msg, _upload_daily_report_to_cloud,
    _sync_daily_stats_to_bitable,
    _get_week_dates, _generate_weekly_report, _generate_range_report,
    _format_weekly_report_msg, _upload_weekly_report_to_cloud,
    _is_chinese_workday, _get_prev_chinese_workday,
    _get_report_date_range,
    _read_today_batch_records, _read_multi_day_batch_records,
    _daily_csv_path, _spotcheck_csv_path,
    _load_all_doc_jira_keys,
    _flatten_bitable_record_all,
    _load_bitable_success_jiras,
    _generate_troubleshoot_report,
    _troubleshoot_cache_dir, _load_diagnose_cache, _save_diagnose_cache,
    _delete_default_bitable_table,
    _scan_all_batch_records,
)
from src.services.troubleshoot_service import (
    _SKIP_ANALYSIS_CATEGORIES,
    _diag_pre_classify,
)
from src.services.version_filter import is_chinese_version

logger = setup_logger("server_legacy")

# 文档图片资源目录
_DOC_IMAGES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "docs", "assets")

_feishu_recent_messages: list = []

_TRIGGER_ISSUE_FOLDER_TOKEN = "VmEcfznPUlV72VdUoPYc8rF0nBd"


_BOT_SESSION_TIMEOUT = 120

_bot_sessions: dict = {}

_timestudy_ctx: dict = {}

_EXCLUDE_REASONS = {"无gmlogger", "无gmlogger文件", "无gmlogger日志文件", "日志文件已损坏", "日志待补充", "日志不全", "问题重复", "问题重复，无需排查", "问题未复现", "触发时间无日志", "无日志附件", "该jira无日志附件，属于正常处理机制", "该Jira无日志附件，属于正常处理机制", "该jira无日志附件", "该Jira无日志附件", "日志里无对应触发时间相关文件，但是标题里明确说了触发时间", "解压问题，待排查", "解压问题", "压缩包损坏", "日志行数过多，手动分析", "待重试"}

_TIMESTUDY_DIR = os.path.join(PROJECT_ROOT, "data", "timestudy")
_TIMESTUDY_REPORT_DIR = os.path.join(PROJECT_ROOT, "reports", "timestudy")

_TIMESTUDY_RECORDS = os.path.join(_TIMESTUDY_DIR, "records.csv")

_TIMESTUDY_CSV_HEADERS = [
    "jira号", "记录时间", "提取来源", "提取结果", "是否正确",
    "错误类型", "错误详情", "修正后时间",
    "视频数量", "gmlogger数量", "参考时间",
    "OCR原文", "匹配差秒", "12h转换", "jira创建时间",
    "trace_steps"
]

_timestudy_lock = threading.Lock()

_record_write_lock = threading.Lock()

_DAILY_BROADCAST_CONFIG_PATH = os.path.join(PROJECT_ROOT, "data", "daily_broadcast_config.json")

_DAILY_BROADCAST_FOLDER = "I8Bwf17aAl9LR1dazOic7Q70nic"  # 云端每日结论文件夹

_daily_scheduler_thread = None
_daily_scheduler_stop = None
_broadcast_done_cache = set()  # {(chat_id, report_date)}：本进程已确认成功的播报，避免每30秒重复查云端

_cloud_batch_cache = {}  # {date_str: {"ts": float, "data": {jira_no: exec_info}}}

_CLOUD_CACHE_TTL = 300  # 5分钟缓存

_DEFAULT_TABLE_NAMES = {"数据表", "表格", "Table", "Sheet", "数据表1"}

_trigger_time_table_cache = {"app_token": "", "table_ids": [], "inited": False}

_trigger_time_bugid_cache = {}

_bitable_bulk_cache = {}  # key -> (timestamp, data)

_BITABLE_CACHE_TTL = 300  # 5分钟

_TRIGGER_TIME_TABLE_LIMIT = 500

_GMLOGGER_REVIEW_KEYWORDS = {"无gmlogger", "无gmlogger文件", "无gmlogger日志文件", "无日志附件",
                              "日志待补充",
                              "该jira无日志附件", "该Jira无日志附件", "该jira无日志附件，属于正常处理机制",
                              "该Jira无日志附件，属于正常处理机制"}

_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")

_video_time_cache_lock = threading.Lock()

# OCR ROI / 视频帧命中统计（供批次日志和调试使用）
_ROI_REGION_STATS = {
    "right_clock": 0, "right_upper": 0, "top_bar": 0,
    "center_right": 0, "right_lower": 0, "left_upper": 0, "left_lower": 0,
}
_VIDEO_OCR_STATS = {
    "videos": 0, "full_frames": 0, "roi_frames": 0,
    "skipped_frames": 0, "vote_hits": 0,
}

_ocr_cfg_cache = {}  # OCR 配置缓存
_nvidia_gpu_cache = None   # None=未检测, True=英伟达独显, False=AMD/无独显
_LAST_VIDEO_MAIN_TIME = {}  # bugid -> 压缩包 main 兆底时间（避免被外层附件名覆盖）
_LAST_VIDEO_MAIN_TIME_MAX = 10000  # 防止无界增长，超出时清空（仅用于单批次内的纠偏）
_LAST_VIDEO_FAILURE = {}  # bugid -> 视频/压缩包失败原因，供前端备注展示
_LAST_VIDEO_FAILURE_MAX = 10000


def _has_nvidia_gpu() -> bool:
    """检测是否为英伟达独立显卡（结果缓存）。"""
    global _nvidia_gpu_cache
    if _nvidia_gpu_cache is not None:
        return _nvidia_gpu_cache
    try:
        import torch
        if not torch.cuda.is_available():
            _nvidia_gpu_cache = False
            return False
        name = torch.cuda.get_device_name(0).lower()
        _nvidia_gpu_cache = "nvidia" in name or "geforce" in name or "quadro" in name or "rtx" in name or "gtx" in name
    except Exception:
        _nvidia_gpu_cache = False
    return _nvidia_gpu_cache


def _get_ocr_cfg() -> dict:
    """懒加载 OCR 配置（从 config.yaml 的 ocr 段读取，首次调用后缓存）"""
    if _ocr_cfg_cache:
        return _ocr_cfg_cache
    try:
        cfg = load_config()
        _ocr_cfg_cache.update(cfg.get("ocr", {}))
    except Exception:
        pass
    # 确保关键参数有默认值
    _ocr_cfg_cache.setdefault("max_pixels", 4_000_000)
    _ocr_cfg_cache.setdefault("box_thresh", 0.3)
    _ocr_cfg_cache.setdefault("text_score", 0.15)
    _ocr_cfg_cache.setdefault("mag_ratio", 1.5)
    _ocr_cfg_cache.setdefault("target_width", 2560)
    _ocr_cfg_cache.setdefault("max_mag", 2.5)
    _ocr_cfg_cache.setdefault("oom_cooldown_sec", 300)
    _ocr_cfg_cache.setdefault("engine", "v5")
    _ocr_cfg_cache.setdefault("time_only_dict", True)
    return _ocr_cfg_cache

_OCR_TIME_FULL_RE = re.compile(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2}[\s.,\-]?\d{1,2}[.:,;]\d{2}(?:[.:,;]\d{2})?)')

_OCR_TIME_ONLY_RE = re.compile(r'(?<!\d)(\d{1,2}[.:,;]\d{2}(?:[.:,;]\d{2})?)(?!\d)')

# 中文相对日期 + 时间：昨天/今天/前天/大前天 + HH:MM 或 HH:MM:SS
_OCR_RELATIVE_DATE_TIME_RE = re.compile(r'(昨天|今天|前天|大前天)[\s\-]*?(\d{1,2}[.:,;]\d{2}(?:[.:,;]\d{2})?)')

_OCR_BARE_TIME_RE = re.compile(r'(?<![a-zA-Z0-9\-/.])(\d{2})(\d{2})(?![a-zA-Z0-9\-/.])')
# 仅严格孤立的4位数字才补冒号：前后不能紧挨数字/字母/中文/单位
_OCR_ISOLATED_BARE_TIME_RE = re.compile(
    r'(?<![\w\u4e00-\u9fff])(\d{2})(\d{2})(?![\w\u4e00-\u9fff])')
# 缺冒号修复专用：排除 ASCII/文件路径边界，允许中文时间标签前缀（如“时间1435”），
# 右侧同时排除中文单位（如“1435公里”）与文件扩展名（如“1435.mp4”）
_OCR_FIX_BARE_TIME_RE = re.compile(
    r'(?<![A-Za-z0-9_./\-])(\d{2})(\d{2})(?![A-Za-z0-9_./\-\u4e00-\u9fff])')

# 视频播放器进度条：HH:MM:SS / HH:MM:SS 或 HH:MM / HH:MM（不是真实录制时间）
_OCR_PROGRESS_BAR_RE = re.compile(r'\d{1,2}[.:,;]\d{2}(?:[.:,;]\d{2})?\s*/\s*\d{1,2}[.:,;]\d{2}(?:[.:,;]\d{2})?')


def _strip_progress_bar(text: str) -> str:
    """移除视频播放器进度条文本（如 00:00:00 / 01:00:00），避免被误识别为录制时间"""
    if not text or '/' not in text:
        return text
    return _OCR_PROGRESS_BAR_RE.sub('', text)

_OCR_COMMA_TIME_RE = re.compile(r'(?<!\d)(\d{1,2}),(\d{2})(?![\d,.])')

_OCR_CHAR_MAP = {
    'O': '0', 'o': '0',  # O → 0
    'I': '1', 'l': '1', 'L': '1',  # I/l/L → 1
    'Z': '2', 'z': '2',  # Z → 2
    'S': '5', 's': '5',  # S → 5
    'B': '8',            # B → 8
}

# 英文月份缩写映射（含常见 OCR 误读变体）
# 车载 HMI / 手机状态栏常在时间上方显示英文月份，如 "Oct 9" "Nov 2026"
_OCR_MONTH_MAP = {
    # 标准缩写
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4,
    'may': 5, 'jun': 6, 'jul': 7, 'aug': 8,
    'sep': 9, 'sept': 9, 'oct': 10, 'nov': 11, 'dec': 12,
    # 完整拼写（常见于系统 UI）
    'january': 1, 'february': 2, 'march': 3, 'april': 4,
    'june': 6, 'july': 7, 'august': 8,
    'september': 9, 'october': 10, 'november': 11, 'december': 12,
    # OCR 误读: O→Q/0, c→e/t, n→r, v→u/y, p→q, 字母顺序颠倒
    'qan': 1, '1an': 1, 'lan': 1, 'jar': 1, 'jari': 1,
    'qct': 10, '0ct': 10, 'otc': 10, '0tc': 10, 'qtc': 10,
    '0et': 10, 'qet': 10, 'oet': 10, 'oc7': 10, '0c7': 10,
    'nou': 11, 'riov': 11, 'n0v': 11, 'hov': 11,
    'deo': 12, '0ec': 12, 'oec': 12, 'd3c': 12,
    'mau': 5, 'jur': 6, 'iun': 6, 'ju1': 6, 'jui': 7,
    'seq': 9, 'sept': 9, '5ep': 9, 'auq': 8, '4ug': 8,
    'teb': 2, 'fob': 2, 'fe6': 2, 'war': 3, 'm4r': 3,
    '4pr': 4, 'apn': 4,
}
# 构建月份正则（不区分大小写，优先匹配长词避免 "january" 被 "jan" 提前匹配）
_MONTH_KEYS = sorted(_OCR_MONTH_MAP.keys(), key=len, reverse=True)
_MONTH_RE = re.compile(
    r'\b(' + '|'.join(re.escape(k) for k in _MONTH_KEYS) + r')[.]?\s*(\d{1,2})(?!\d)(?:[,.]\s*(\d{4}))?',
    re.IGNORECASE
)
# 英文日期倒序：9 Oct / 9 Oct 2026 / 9-Oct-2026
_MONTH_DAY_RE = re.compile(
    r'\b(\d{1,2})\s*[-,/]?\s*(' + '|'.join(re.escape(k) for k in _MONTH_KEYS)
    + r')[.]?(?:[\s,/-]*(\d{4}))?',
    re.IGNORECASE
)


def _valid_ocr_time(time_str: str) -> bool:
    """验证 OCR 时间字符串是否在合理范围内（HH:MM 或 HH:MM:SS）

    过滤规则：
    - 小时 0-23，分钟 0-59，秒 0-59
    - 拒绝无效时间如 99:99、25:00
    - 超过 3 段（如 14:30:25:99）视为无效
    - 每段必须为纯数字（拒绝 +号、空格等 int() 宽松行为）
    """
    parts = time_str.strip().split(':')
    if len(parts) < 2 or len(parts) > 3:
        return False
    # 严格数字校验：拒绝 "+1"、" 1"、"1 " 等非纯数字段
    for p in parts:
        if not p.strip().isdigit():
            return False
    try:
        hh = int(parts[0].strip())
        mm = int(parts[1].strip())
        ss = int(parts[2].strip()) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        return False
    return 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59


_VIDEO_TIME_CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "video_time_cache.json")

_video_time_cache = {}  # {cache_key: {"time": "...", "extracted_at": "...", "precision": "minute|second"}}

_VIDEO_CACHE_MAX_SIZE = 50000  # 最大缓存条目数

_VIDEO_CACHE_MAX_AGE_DAYS = 90  # 缓存过期天数

_ARCHIVE_NAME_RE = re.compile(r"\.(zip|7z|rar|tar|tgz|gz|bz2|xz)(\.\d{2,3})?$", re.I)

_SPLIT_ARCHIVE_RE = re.compile(r"\.\d{2,3}$")

_LAST_VIDEO_DURATION_SEC = 0.0
_ARCHIVE_PROBE_MAX_BYTES = 20 * 1024 * 1024 * 1024  # gmlogger 大包也探测

# ── 压缩类型自动归纳库 ───────────────────────────────────────
_ARCHIVE_TYPE_STATS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "archive_type_stats.json")
_archive_type_stats = {}  # {key: {ext, split, probe, success, fail, count, samples, last_seen}}
_archive_stats_lock = threading.Lock()


def _flush_archive_type_stats():
    """持久化压缩类型统计到磁盘"""
    try:
        with open(_ARCHIVE_TYPE_STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(_archive_type_stats, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _load_archive_type_stats():
    """从磁盘加载压缩类型统计"""
    global _archive_type_stats
    try:
        if os.path.isfile(_ARCHIVE_TYPE_STATS_FILE):
            with open(_ARCHIVE_TYPE_STATS_FILE, "r", encoding="utf-8") as f:
                _archive_type_stats = json.load(f)
    except Exception:
        _archive_type_stats = {}


def _record_archive_type(filename: str, probe_method: str, outcome: str, bugid: str = ""):
    """记录一次压缩包探测，只统计后缀类型，每种类型保留一个典型案例

    :param filename: 附件文件名（只提取后缀）
    :param probe_method: range_zip / range_7z / stream_tar / full_extract / cmd_rar
    :param outcome: success / failed
    :param bugid: Jira 号，用于典型案例记录
    """
    if not filename:
        return
    fn_lower = filename.lower()
    # 提取后缀类型：.zip / .7z.001 / .tar.gz / .part01.rar 等
    suffix = "unknown"
    for cs in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if fn_lower.endswith(cs):
            suffix = cs
            break
        m = re.search(rf"({re.escape(cs)})\.(\d{{2,3}})$", fn_lower)
        if m:
            suffix = f"{cs}.{m.group(2)}"
            break
    else:
        # .part1.rar / .part01.rar 在通用模式之前检查
        m = re.search(r"\.part(\d+)\.rar$", fn_lower)
        if m:
            suffix = f".part{m.group(1)}.rar"
        else:
            m = re.search(r"\.(zip|7z|rar|tar|tgz|gz|bz2|xz)(?:\.(\d{2,3}))?$", fn_lower)
            if m:
                suffix = f".{m.group(1)}" + (f".{m.group(2)}" if m.group(2) else "")
    key = f"{suffix}|{probe_method}"
    with _archive_stats_lock:
        if key not in _archive_type_stats:
            _archive_type_stats[key] = {
                "suffix": suffix, "probe": probe_method,
                "success": 0, "fail": 0, "count": 0,
                "sample_file": "", "sample_bugid": "", "last_seen": "",
            }
        entry = _archive_type_stats[key]
        entry["count"] += 1
        if outcome == "success":
            entry["success"] += 1
        elif outcome == "failed":
            entry["fail"] += 1
        # 每种类型仅保留一个典型案例的文件名和 Jira 号
        if not entry.get("sample_file") and filename:
            entry["sample_file"] = filename
            entry["sample_bugid"] = bugid
        from datetime import datetime as _dt_mod
        entry["last_seen"] = _dt_mod.now().strftime("%Y-%m-%d %H:%M:%S")
    _flush_archive_type_stats()


_load_archive_type_stats()

# 视频文件后缀
_VIDEO_SUFFIXES = (".mp4", ".avi", ".mov", ".mkv")

_UNANALYZED_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "unanalyzed")

_AI_INIT_FIELD_ID = "customfield_13714"  # AI Init Analysis Result

_PROD_AI_URL_DEFAULT = "https://dpportal.apps.saic-gm.com/api/logAnalysis/parseFullTicket"

_auto_detect_stop = False

_AI_LOG_SERVICE_URL = "http://10.22.126.133:8001"

_STUDY_DIR = os.path.join(get_path("doc_dir"), "study")


def _save_user_token_to_config(user_token: str, refresh_token: str):
    """将 user_access_token 保存到 config.yaml"""
    config_path = cfg_module.CONFIG_PATH
    with open(config_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data.setdefault("feishu_bitable", {})["user_access_token"] = user_token
    if refresh_token:
        data["feishu_bitable"]["user_refresh_token"] = refresh_token
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, allow_unicode=True, default_flow_style=False)
    logger.info("user_access_token 已保存到配置文件")


def _save_user_token_to_config(user_token: str, refresh_token: str):
    """将 OAuth 授权获取的 user_access_token 保存到 config.yaml"""
    import yaml
    from src.config import CONFIG_PATH
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    config.setdefault("feishu_bitable", {})["user_access_token"] = user_token
    if refresh_token:
        config["feishu_bitable"]["user_refresh_token"] = refresh_token
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
    # 清除配置缓存，确保后续读取到新 token
    import src.config as _cfg_module
    _cfg_module._CONFIG = None
    logger.info("user_access_token 已保存到配置")


def _process_feishu_message_event(event_data: dict):
    """处理飞书 im.message.receive_v1 事件（HTTP回调 和 长连接 共用）"""
    import re as _re
    from src.clients import feishu_client as _fc
    msg = event_data.get("message", {})
    sender = event_data.get("sender", {})
    chat_id = msg.get("chat_id", "")
    msg_type = msg.get("message_type", "")
    content_str = msg.get("content", "")
    sender_id = sender.get("sender_id", {}).get("open_id", "")
    sender_type = sender.get("sender_type", "")
    create_time = msg.get("create_time", "")
    logger.info("飞书消息事件: chat_id=%s, type=%s, sender=%s(%s)", chat_id, msg_type, sender_id[:12], sender_type)
    # 记录所有收到的消息（调试用）
    content_preview = content_str[:200] if content_str else ""
    _feishu_recent_messages.append({
        "chat_id": chat_id, "msg_type": msg_type, "sender_id": sender_id,
        "sender_type": sender_type, "time": create_time, "content_preview": content_preview
    })
    if len(_feishu_recent_messages) > 50:
        _feishu_recent_messages.pop(0)
    # 解析卡片消息提取报告链接
    if msg_type != "interactive" or not content_str:
        return
    try:
        card = json.loads(content_str)
        card_header = card.get("header", {})
        title = ""
        if isinstance(card_header, dict):
            title_obj = card_header.get("title", {})
            title = title_obj.get("content", "") if isinstance(title_obj, dict) else str(title_obj)
        # 查找报告链接
        report_link = ""
        for element in card.get("elements", []):
            if element.get("tag") == "div":
                text_content = (element.get("text", {}) or {}).get("content", "")
                link_match = _re.search(r'\[([^\]]*报告[^\]]*)\]\(([^)]+)\)', text_content)
                if link_match:
                    report_link = link_match.group(2)
                else:
                    url_match = _re.search(r'https?://[^\s<>"\']+', text_content)
                    if url_match and "报告" in text_content:
                        report_link = url_match.group(0)
            if element.get("tag") == "action":
                for action in element.get("actions", []):
                    multi_url = action.get("multi_url", {})
                    if multi_url and multi_url.get("android_url"):
                        report_link = multi_url["android_url"]
        # 存储卡片事件（所有带报告链接的卡片，不限 bugid）
        if report_link:
            event_info = {
                "link": report_link, "time": msg.get("create_time", ""),
                "chat_id": chat_id, "title": title
            }
            # 按 bugid 存储（如果 URL 含 bugid）
            bugid_match = _re.search(r'([A-Z]+-\d+)', report_link)
            if bugid_match:
                bugid = bugid_match.group(1)
                _fc._feishu_events[bugid] = event_info
            # 同时存入时间排序列表，用于时间匹配
            _fc._feishu_card_events.append(event_info)
            if len(_fc._feishu_card_events) > 100:
                _fc._feishu_card_events.pop(0)
            _fc._save_persisted_events()  # 持久化到文件，防止重启丢失
            logger.info("飞书卡片事件存储: title=%s, link=%s", title[:30], report_link[:60])
    except Exception as e:
        logger.warning("解析飞书消息卡片失败: %s", e)


async def _feishu_msg_debug_impl(request):
    """调试用：尝试所有认证方式读取指定群聊的消息（供 feishu_router 调用）"""


async def test_feishu_msg_debug(request: Request):
    """调试用：尝试所有认证方式读取指定群聊的消息"""
    import httpx as _httpx
    from src.clients import feishu_client as _fc
    body = await request.json() or {}
    chat_id = body.get("chat_id", "").strip() or "oc_2f087e0e79118bbfcd9a56841d2e2b7a"
    results = []
    url = f"https://open.feishu.cn/open-apis/im/v1/messages"
    params = {"container_id_type": "chat", "container_id": chat_id, "page_size": 5, "sort_type": "ByCreateTimeDesc"}
    # 方式1: tenant_access_token
    try:
        t_token = _fc.get_tenant_access_token()
        r1 = _httpx.get(url, headers={"Authorization": f"Bearer {t_token}"}, params=params, timeout=15, verify=False)
        d1 = r1.json()
        results.append({"method": "tenant_access_token", "status": r1.status_code,
                        "code": d1.get("code"), "msg": d1.get("msg", ""),
                        "items_count": len(d1.get("data", {}).get("items", [])),
                        "items": d1.get("data", {}).get("items", [])[:3]})
    except Exception as e:
        results.append({"method": "tenant_access_token", "error": str(e)})
    # 方式2: user_access_token
    cfg = _fc._get_bitable_cfg()
    u_token = cfg.get("user_access_token", "").strip()
    if u_token:
        try:
            r2 = _httpx.get(url, headers={"Authorization": f"Bearer {u_token}"}, params=params, timeout=15, verify=False)
            d2 = r2.json()
            results.append({"method": "user_access_token", "status": r2.status_code,
                            "code": d2.get("code"), "msg": d2.get("msg", ""),
                            "items_count": len(d2.get("data", {}).get("items", [])),
                            "items": d2.get("data", {}).get("items", [])[:3]})
        except Exception as e:
            results.append({"method": "user_access_token", "error": str(e)})
    else:
        results.append({"method": "user_access_token", "error": "无 user_access_token"})
    # 方式3: Cookie 认证（飞书内部 API）
    cookie = cfg.get("cookie", "").strip()
    if cookie:
        try:
            internal_url = f"https://internal-api-lark-api.feishu.cn/mercury/im/messages"
            r3 = _httpx.get(internal_url, headers={"Cookie": cookie, "User-Agent": "Mozilla/5.0"},
                            params={"chat_id": chat_id, "count": 5}, timeout=15, verify=False, follow_redirects=True)
            results.append({"method": "cookie_internal_api", "status": r3.status_code,
                            "body_preview": r3.text[:500]})
        except Exception as e:
            results.append({"method": "cookie_internal_api", "error": str(e)})
    else:
        results.append({"method": "cookie_internal_api", "error": "无 cookie 配置"})
    return _ok({"chat_id": chat_id, "results": results}, f"测试完成，chat_id={chat_id}")


def _read_csv_rows(path: str) -> list:
    """读取 CSV 报表为字典行列表，文件不存在返回空列表，自动过滤批次分隔空行"""
    if not os.path.exists(path):
        return []
    df = pd.read_csv(path, encoding="utf-8-sig")
    # 过滤批次分隔空行（jira号 为空或 NaN 的行）
    first_col = df.columns[0] if len(df.columns) else "jira号"
    df = df[df[first_col].notna() & (df[first_col].astype(str).str.strip() != "")]
    return df.fillna("").astype(str).to_dict(orient="records")


def _feishu_ws_event_handler(data):
    """长连接统一事件回调：文本消息→机器人命令；卡片消息→复用现有报告链接解析"""
    try:
        msg = data.event.message
        msg_type = msg.message_type
        if msg_type == "text":
            content = json.loads(msg.content or "{}")
            raw_text = content.get("text", "")
            # 去除飞书回复引用（“| 回复 用户名: 引用内容”及后续引用行）
            if "| 回复" in raw_text:
                mention_match = re.search(r"@_user_\d+", raw_text)
                if mention_match:
                    # 有 @提及：提及后的文本是用户实际输入
                    raw_text = raw_text[mention_match.end():]
                else:
                    # 无 @提及：跳过所有以 | 开头的行
                    lines = raw_text.split("\n")
                    user_lines = [l for l in lines if not l.startswith("|")]
                    raw_text = "\n".join(user_lines)
            # 去除群聊 @机器人 的 mention 占位符与首尾标点，保留纯命令文本（兼容 "@机器人，1" 等输入）
            text = re.sub(r"@_user_\d+", "", raw_text).strip().strip(" \t,，.。!！")
            if "| \u56de\u590d" in content.get("text", ""):
                logger.info("\u56de\u590d\u6d88\u606f\u89e3\u6790: raw=%s, parsed=%s", content.get("text", "")[:100], text[:60])
            if text:
                # 支持分号分隔的链式命令（如 0;1;2026-09-20），中间命令静默，仅展示最后一级反馈
                # 静默用线程本地标记实现，多个群并发时互不影响
                parts = [p.strip() for p in re.split(r'[;；]', text) if p.strip()]
                if len(parts) > 1:
                    from src.clients import feishu_client as _fc
                    try:
                        for i, part in enumerate(parts):
                            _fc.set_bot_silent(i < len(parts) - 1)
                            _process_bot_command(msg.chat_id, part)
                    finally:
                        _fc.set_bot_silent(False)
                else:
                    _process_bot_command(msg.chat_id, text)
        elif msg_type == "interactive":
            # 卡片事件（AI分析完成通知）走现有解析链路，兼容 dict 结构
            _process_feishu_message_event({
                "message": {"chat_id": msg.chat_id, "message_type": msg_type,
                            "content": msg.content, "create_time": msg.create_time},
                "sender": {},
            })
    except Exception as e:
        from src.clients import feishu_client as _fc_reset
        _fc_reset.set_bot_silent(False)
        logger.warning("处理飞书长连接事件失败: %s", e)


def _set_bot_session(chat_id: str, state: str, **kwargs):
    """设置机器人会话状态并启动 2 分钟自动超时定时器"""
    import threading
    # 取消旧的定时器
    old = _bot_sessions.get(chat_id)
    if old and old.get("timer"):
        old["timer"].cancel()
    # 设置新会话
    session_data = {"state": state, "created_at": datetime.now(), "timer": None}
    session_data.update(kwargs)
    _bot_sessions[chat_id] = session_data
    # 启动超时定时器
    def _on_timeout():
        cur = _bot_sessions.get(chat_id)
        if cur and cur.get("state"):
            _bot_sessions.pop(chat_id, None)
            try:
                from src.clients import feishu_client
                feishu_client.send_bot_message(chat_id, "会话已超时（2分钟无操作），已自动取消。\n发送“帮助”查看可用功能")
            except Exception:
                pass
    timer = threading.Timer(_BOT_SESSION_TIMEOUT, _on_timeout)
    timer.daemon = True
    timer.start()
    _bot_sessions[chat_id]["timer"] = timer


def _clear_bot_session(chat_id: str):
    """清除机器人会话并取消定时器"""
    old = _bot_sessions.pop(chat_id, None)
    if old and old.get("timer"):
        old["timer"].cancel()


# ── 机器人功能范围（2026-10 收敛）────────────────────────────────
# 只保留「工作日结论播报」：0（含 1 单次 / 2 定时 / 3 状态 / 4 每周汇总）、0.4、
# 快捷日期、退出/取消、分号链式命令。历史命令（4.x/5.x/6.x/9.x/10.x/11.x）已下线。
_RETIRED_BOT_COMMAND_RE = re.compile(r"^(?:4|5|6|9|10|11)(?:\.\d(?:\.\d)?)?$")
_RETIRED_BOT_HINT = (
    "该功能已下线。当前仅支持：\n"
    "0 工作日结论播报（单次 / 定时 / 状态 / 每周汇总）\n"
    "直接发送日期查看当天结论（如 2026-09-21）\n"
    "发送「退出」取消当前操作"
)


def _is_retired_bot_command(text: str) -> bool:
    """是否为已下线的历史命令（4.x / 5.x / 6.x / 9.x / 10.x / 11.x）"""
    return bool(_RETIRED_BOT_COMMAND_RE.match((text or "").strip()))


def _process_bot_command(chat_id: str, text: str):
    """机器人命令状态机：当前只保留「工作日结论播报」相关命令"""
    import threading
    from src.clients import feishu_client
    session = _bot_sessions.get(chat_id)
    logger.info("机器人收到命令: chat=%s, text=%s", chat_id[:12], text[:60])

    # 退出命令：取消当前运行中的任务 或 清除会话等待状态
    if text.strip() in ("退出", "取消", "exit", "cancel", "stop"):
        task_desc = _bot_running_tasks.get(chat_id)
        if task_desc:
            # 有任务正在运行，设置取消标记并立即中断
            _get_cancel_event(chat_id).set()
            _bot_running_tasks.pop(chat_id, None)
            _clear_bot_session(chat_id)
            feishu_client.send_bot_message(chat_id,
                f"已中断任务：{task_desc}")
        elif session and session.get("state"):
            # 处于会话等待状态，清除会话
            state = session.get("state", "")
            _clear_bot_session(chat_id)
            feishu_client.send_bot_message(chat_id,
                f"已退出当前操作。\n发送「菜单」查看可用功能")
        else:
            feishu_client.send_bot_message(chat_id,
                "当前无运行中的任务。\n发送「菜单」查看可用功能")
        return

    # 更新服务：远程拉取最新代码并重启
    if text.strip() in ("更新服务", "更新代码", "拉取代码", "git pull"):
        import subprocess as _sp
        feishu_client.send_bot_message(chat_id, "正在拉取最新代码...")
        try:
            result = _sp.run(
                ["git", "pull", "origin", "master"],
                capture_output=True, text=True, timeout=60,
                cwd=PROJECT_ROOT
            )
            output = result.stdout.strip()
            if result.returncode == 0:
                already_up = "Already up to date" in output or "already up to date" in output
                if already_up:
                    feishu_client.send_bot_message(chat_id, "代码已是最新，无需更新")
                else:
                    feishu_client.send_bot_message(chat_id, f"代码更新成功，正在重启服务...\n{output[:200]}")
                    import sys as _sys
                    import asyncio as _aio
                    loop = _aio.get_event_loop()
                    loop.call_later(1.0, lambda: _sys.exit(0))
            else:
                feishu_client.send_bot_message(chat_id, f"拉取失败:\n{result.stderr[:300]}")
        except Exception as e:
            feishu_client.send_bot_message(chat_id, f"更新异常: {str(e)[:200]}")
        return

    # 触发时间自学习：发送 timestudy 触发分析
    if text.strip().lower() in ("timestudy", "自学习", "触发时间学习"):
        feishu_client.send_bot_message(chat_id, "正在分析触发时间提取记录...")
        try:
            patterns = _timestudy_analyze()
            total = patterns.get("total_records", 0)
            rate = patterns.get("success_rate", 0)
            err_dist = patterns.get("error_distribution", {})
            src_dist = patterns.get("source_distribution", {})
            # 构建摘要消息
            lines = [f"触发时间自学习分析完成",
                     f"总记录: {total} 条",
                     f"成功率: {rate}%",
                     f"用户修正: {patterns.get('corrected_count', 0)} 条",
                     f"12h转换: {patterns.get('h12_count', 0)} 条", ""]
            if src_dist:
                lines.append("提取来源分布:")
                for src, cnt in list(src_dist.items())[:5]:
                    lines.append(f"  {src}: {cnt}次")
                lines.append("")
            if err_dist:
                lines.append("错误类型Top5:")
                for err, cnt in list(err_dist.items())[:5]:
                    lines.append(f"  {err}: {cnt}次")
            else:
                lines.append("无错误记录")
            feishu_client.send_bot_message(chat_id, "\n".join(lines))
        except Exception as e:
            feishu_client.send_bot_message(chat_id, f"自学习分析失败: {e}")
        return

    # 帮助/功能菜单：显示菜单并等待子功能输入
    if any(kw in text for kw in ("功能", "帮助", "菜单", "help")):
        _set_bot_session(chat_id, "wait_menu")
        feishu_client.send_bot_message(chat_id,
            "当前可用功能：\n"
            "0. 工作日结论播报（单次 / 定时 / 状态 / 每周汇总）\n\n"
            "直接发送日期可查看当天结论（如 2026-09-21）\n"
            "支持分号链式：0;1;2026-09-21\n"
            "发送「退出」可取消当前任务\n\n"
            "请输入子功能编号（如 0）唤醒对应功能（2分钟内有效）")
        return

    if session and session.get("state") == "wait_menu":
        stripped = text.strip()
        # 支持子功能编号直接跳转（0/4/5/6/9/10，支持6.1.1等三级编号）
        if re.match(r'^(0|4|5|6|9|10|11)\.\d(\.\d)?$', stripped):
            _clear_bot_session(chat_id)
            text = stripped  # 继续往下执行，让子功能处理逻辑接管
        elif stripped in ("0", "4", "5", "6", "9", "10", "11"):
            _clear_bot_session(chat_id)
            text = stripped
        else:
            return  # 非子功能输入，忽略并保持等待

    # 快捷日期输入：直接触发每日播报单次执行（如 2026-09-21）
    _date_match = re.match(r'^(\d{4}[-／\/.\u5e74]\d{1,2}[-／\/.\u6708]\d{1,2})日?$', text.strip())
    if _date_match:
        _clear_bot_session(chat_id)
        _raw = _date_match.group(1)
        for sep in ['／', '/', '.', '年', '月']:
            _raw = _raw.replace(sep, '-')
        try:
            _dt = datetime.strptime(_raw, "%Y-%m-%d")
            date_str = _dt.strftime("%Y-%m-%d")
        except ValueError:
            feishu_client.send_bot_message(chat_id, "日期格式错误，请输入如 2026-09-21")
            return
        _set_running_task(chat_id, f"结论播报({date_str})")
        threading.Thread(target=_bot_daily_broadcast, args=(chat_id, date_str, False),
                         name=f"bot-daily-{date_str}", daemon=True).start()
        return

    # ==================== 功能0：每日结论播报 ====================
    if text == "0":
        _set_bot_session(chat_id, "wait_daily_broadcast_menu")
        feishu_client.send_bot_message(chat_id,
            "工作日结论播报\n子功能：\n"
            "1. 单次（查询指定日期的结论汇总）\n"
            "2. 定时设置（设置播报时间，工作日自动触发）\n"
            "3. 状态设置（开启/关闭当前群聊播报）\n"
            "4. 每周汇总（本周统计）\n\n"
            "请输入子功能编号（1/2/3/4）")
        return

    if session and session.get("state") == "wait_daily_broadcast_menu":
        choice = text.strip()
        if choice == "1":
            _set_bot_session(chat_id, "wait_daily_date")
            feishu_client.send_bot_message(chat_id, "请输入日期（如 2026-09-19）\n默认查询当天")
            return
        elif choice == "2":
            _set_bot_session(chat_id, "wait_daily_time")
            feishu_client.send_bot_message(chat_id, "请输入每日汇报时间（如 17:50）")
            return
        elif choice == "3":
            _set_bot_session(chat_id, "wait_daily_status")
            feishu_client.send_bot_message(chat_id, "请输入：\n1：开启\n2：关闭\n\n状态仅对当前群聊有效，其他群聊默认关闭")
            return
        elif choice == "4":
            _clear_bot_session(chat_id)
            today = datetime.now().strftime("%Y-%m-%d")
            _set_running_task(chat_id, f"每周汇总({today})")
            threading.Thread(target=_bot_weekly_broadcast, args=(chat_id, today),
                             name=f"bot-weekly-{today}", daemon=True).start()
            return
        else:
            feishu_client.send_bot_message(chat_id, "请输入 1/2/3/4")
            return

    # 快捷命令：0.4 直接触发每周汇总
    if text in ("0.4",):
        _clear_bot_session(chat_id)
        today = datetime.now().strftime("%Y-%m-%d")
        _set_running_task(chat_id, f"每周汇总({today})")
        threading.Thread(target=_bot_weekly_broadcast, args=(chat_id, today),
                         name=f"bot-weekly-{today}", daemon=True).start()
        return

    if session and session.get("state") == "wait_daily_date":
        date_str = text.strip()
        if not date_str or date_str in ("今天", "今日"):
            date_str = datetime.now().strftime("%Y-%m-%d")
        else:
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                feishu_client.send_bot_message(chat_id, "日期格式错误，请输入如 2026-09-19")
                return
        _clear_bot_session(chat_id)
        _set_running_task(chat_id, f"结论播报({date_str})")
        threading.Thread(target=_bot_daily_broadcast, args=(chat_id, date_str, False),
                         name=f"bot-daily-{date_str}", daemon=True).start()
        return

    if session and session.get("state") == "wait_daily_time":
        time_str = text.strip().replace("：", ":")  # 兼容中文冒号
        if not re.match(r'^\d{1,2}:\d{2}$', time_str):
            feishu_client.send_bot_message(chat_id, "时间格式错误，请输入如 17:50")
            return
        _clear_bot_session(chat_id)
        cfg = _load_daily_broadcast_config()
        old_time = cfg.get(chat_id, {}).get("report_time", "")
        cfg.setdefault(chat_id, {})
        cfg[chat_id]["report_time"] = time_str
        cfg[chat_id]["enabled"] = True
        _save_daily_broadcast_config(cfg)
        _restart_daily_scheduler()
        if old_time and old_time != time_str:
            tip = f"（已覆盖原设置 {old_time}）"
        else:
            tip = ""
        feishu_client.send_bot_message(chat_id,
            f"设置成功{tip}\n每个工作日 {time_str} 自动汇报结论汇总（含调休补班）\n"
            f"状态：已开启\n可重复输入 0→2 重新设置时间\n发送「菜单」返回功能列表")
        return

    if session and session.get("state") == "wait_daily_status":
        choice = text.strip()
        if choice not in ("1", "2"):
            feishu_client.send_bot_message(chat_id, "请输入 1（开启）或 2（关闭）")
            return
        _clear_bot_session(chat_id)
        cfg = _load_daily_broadcast_config()
        cfg.setdefault(chat_id, {})
        if choice == "1":
            cfg[chat_id]["enabled"] = True
            _save_daily_broadcast_config(cfg)
            _restart_daily_scheduler()
            report_time = cfg[chat_id].get("report_time", "17:50")
            feishu_client.send_bot_message(chat_id,
                f"开启成功\n工作日 {report_time} 将自动输出结论汇总\n"
                f"点击查看详情：{get_daily_report_url()}")
        else:
            cfg[chat_id]["enabled"] = False
            _save_daily_broadcast_config(cfg)
            _restart_daily_scheduler()
            feishu_client.send_bot_message(chat_id, "已关闭当前群聊的工作日结论播报")
        return

    # ==================== 已下线功能拦截 ====================
    # 机器人只保留「工作日结论播报」，历史命令一律回提示，避免被误触发写表/跑批
    if _is_retired_bot_command(text):
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id, _RETIRED_BOT_HINT)
        return

    # ==================== 功能4：置信度批量写入 ====================
    if text == "4" or text == "4.1":
        _set_bot_session(chat_id, "wait_confidence_batch")
        feishu_client.send_bot_message(
            chat_id, "4.1 置信度批量写入\n请输入筛选条件：\n"
                     "· 直接发送“开始”执行全量\n"
                     "· 发送时间（如 2026-09-10 19:00:00）筛选该时间之后的记录\n"
                     "· 发送“空”仅处理置信度为空的记录")
        return

    if session and session.get("state") == "wait_confidence_batch":
        input_text = text.strip()
        after_time = ""
        only_empty = False
        if input_text in ("开始", "全部", "all"):
            pass  # 全量执行
        elif input_text == "空":
            only_empty = True
        else:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    _ts = datetime.strptime(input_text, fmt)
                    after_time = _ts.strftime("%Y-%m-%d %H:%M:%S")
                    break
                except ValueError:
                    continue
            else:
                feishu_client.send_bot_message(chat_id, "格式错误，请发送“开始”、“空”或时间（如 2026-09-10 19:00:00）")
                return
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id, f"置信度批量写入执行中（筛选: {after_time or '全量'}{', 仅空值' if only_empty else ''}）\n请稍候...")
        _set_running_task(chat_id, f"置信度批量写入({after_time or '全量'})")
        threading.Thread(target=_bot_confidence_batch, args=(chat_id, after_time, only_empty),
                         name="bot-confidence-batch", daemon=True).start()
        return

    # ==================== 功能5：AI日志分析失败批量排查 ====================
    if text == "5" or text == "5.1":
        _set_bot_session(chat_id, "wait_troubleshoot")
        feishu_client.send_bot_message(
            chat_id, "5.1 失败批量排查（按时间）\n请输入排查时间（如 2026-09-10 19:00:00）\n\n默认提取分析失败结果且自动jira去重")
        return

    if text == "5.2":
        _set_bot_session(chat_id, "wait_diag_single")
        feishu_client.send_bot_message(
            chat_id, "5.2 单个Jira诊断归类\n请输入 Jira 号（多个用逗号隔开）\n示例：VCU-538942,VCU-200273")
        return

    if session and session.get("state") == "wait_troubleshoot":
        time_str = text.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                _ts = datetime.strptime(time_str, fmt)
                time_str = _ts.strftime("%Y-%m-%d %H:%M:%S")
                break
            except ValueError:
                continue
        else:
            feishu_client.send_bot_message(chat_id, "时间格式错误，请输入如 2026-09-10 19:00:00")
            return
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id, f"已收到排查时间: {time_str}\n执行中，请稍候（查询+诊断可能需要几分钟）...")
        _set_running_task(chat_id, f"失败批量排查(时间:{time_str})")
        threading.Thread(target=_bot_run_troubleshoot, args=(chat_id, time_str),
                         name="bot-troubleshoot", daemon=True).start()
        return

    if session and session.get("state") == "wait_diag_single":
        bugids = _parse_bugids(text)
        if not bugids:
            feishu_client.send_bot_message(chat_id, "未解析到 Jira 号，请重新输入")
            return
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id, f"已收到 {len(bugids)} 个 Jira 号：{','.join(bugids)}\n诊断归类中，请稍候...")
        _set_running_task(chat_id, f"Jira诊断归类({len(bugids)}个)")
        threading.Thread(target=_bot_diag_single, args=(chat_id, bugids),
                         name="bot-diag-single", daemon=True).start()
        return

    # ==================== 功能6：PC侧AI日志分析批量执行 ====================
    if text == "6" or text == "6.1":
        feishu_client.send_bot_message(chat_id,
            "PC侧AI日志分析批量执行\n"
            "子功能：\n"
            "6.1.1 JQL批量执行（JQL编号,数量,PC/线上）\n"
            "6.2 单个执行（Jira号,PC/线上）\n\n"
            "请输入子功能编号")
        return

    # 6.1.1 JQL批量执行 → 子菜单
    if text == "6.1.1":
        _set_bot_session(chat_id, "wait_sub_menu", cmd="6.1.1")
        feishu_client.send_bot_message(chat_id,
            "6.1.1 JQL批量执行\n请输入功能：\n1: 基础信息修改\n2: 单次执行\n3: 持续执行")
        return

    # 6.1.2 已移除
    if text == "6.1.2":
        feishu_client.send_bot_message(chat_id, "6.1.2 CSV批量执行功能已移除，请使用 6.1.1")
        return

    # ========== 共享状态处理器：子菜单/基础信息修改/过滤选项 ==========

    # 子菜单选择（6.1.1/10.1共用）
    if session and session.get("state") == "wait_sub_menu":
        cmd = session.get("cmd", "")
        choice = text.strip()
        if choice == "1":
            # 基础信息修改：根据功能判断默认模式
            mode = "online" if cmd == "10.1" else "pc"
            defaults = {"analysis_concurrency": "6", "download_concurrency": "2", "model": "deepseek-v-pro", "trigger_source": "线上"} if mode == "online" else {"analysis_concurrency": "10", "download_concurrency": "4", "model": "deepseek-v-pro", "trigger_source": "PC"}
            meta = session.get("batch_meta", defaults)
            _set_bot_session(chat_id, "wait_batch_meta", cmd=cmd, batch_meta=meta)
            feishu_client.send_bot_message(chat_id,
                f"当前基础信息：\n1. 分析并发数: {meta.get('analysis_concurrency', '10')}\n"
                f"2. 下载并发数: {meta.get('download_concurrency', '4')}\n"
                f"3. 模型: {meta.get('model', 'deepseek-v-pro')}\n"
                f"4. 触发来源: {meta.get('trigger_source', 'PC')}\n\n"
                f"输入序号+新值修改（如：1,5），输入「确认」保存并返回")
            return
        elif choice == "2":
            # 单次执行
            if cmd == "6.1.1":
                _set_bot_session(chat_id, "wait_filter_options", cmd=cmd, batch_meta=session.get("batch_meta", {}))
                feishu_client.send_bot_message(chat_id,
                    "请选择过滤（多个用逗号分隔，如A1,A3）：\n"
                    "☑ A0: 过滤表中所有记录\n☐ A1: 过滤PC正确和通用失败的\n"
                    "☐ A2: 过滤线上正确和通用失败的\n☐ A3: 过滤AI初步分析结果\n\n"
                    "默认勾选A0，输入「默认」使用默认勾选")
            elif cmd == "10.1":
                _set_bot_session(chat_id, "wait_prod_filter_options", batch_meta=session.get("batch_meta", {}), skip_duplicates=True)
                feishu_client.send_bot_message(chat_id,
                    "请选择过滤（多个用逗号分隔，如A1,A3）：\n"
                    "☐ A0: 过滤表中所有记录\n☐ A1: 过滤PC正确和通用失败的\n"
                    "☐ A2: 过滤线上正确和通用失败的\n☑ A3: 过滤AI初步分析结果\n\n"
                    "默认勾选A3，输入「默认」使用默认勾选")
            else:
                feishu_client.send_bot_message(chat_id, "未知功能，请重新输入")
                _clear_bot_session(chat_id)
            return
        elif choice == "3":
            # 持续执行：先配置每批数量、间隔和轮数
            _set_bot_session(chat_id, "wait_continuous_config", cmd=cmd, batch_meta=session.get("batch_meta", {}))
            feishu_client.send_bot_message(chat_id,
                "持续执行配置\n请输入：每批数量,间隔分钟,执行轮数\n示例: 50,10,5（每批50条，每10分钟一轮，共5轮）")
            return
        else:
            feishu_client.send_bot_message(chat_id, "请输入 1（基础信息修改）、2（单次执行）或 3（持续执行）")
            return

    # 基础信息修改（共用）
    if session and session.get("state") == "wait_batch_meta":
        cmd = session.get("cmd", "")
        meta = dict(session.get("batch_meta", {}))
        stripped = text.strip()
        if stripped in ("确认", "确定", "ok", "保存"):
            _set_bot_session(chat_id, "wait_sub_menu", cmd=cmd, batch_meta=meta)
            feishu_client.send_bot_message(chat_id,
                f"基础信息已保存：\n分析并发: {meta.get('analysis_concurrency')}\n"
                f"下载并发: {meta.get('download_concurrency')}\n模型: {meta.get('model')}\n"
                f"触发来源: {meta.get('trigger_source')}\n\n请输入功能：\n1: 基础信息修改\n2: 单次执行\n3: 持续执行")
            return
        m = re.match(r'(\d+)\s*[,，]\s*(.+)', stripped)
        if m:
            field_map = {"1": "analysis_concurrency", "2": "download_concurrency", "3": "model", "4": "trigger_source"}
            key = field_map.get(m.group(1))
            if key:
                meta[key] = m.group(2).strip()
                _set_bot_session(chat_id, "wait_batch_meta", cmd=cmd, batch_meta=meta)
                feishu_client.send_bot_message(chat_id,
                    f"已修改 {key}: {meta[key]}\n\n当前基础信息：\n1. 分析并发数: {meta.get('analysis_concurrency')}\n"
                    f"2. 下载并发数: {meta.get('download_concurrency')}\n3. 模型: {meta.get('model')}\n"
                    f"4. 触发来源: {meta.get('trigger_source')}\n\n继续修改或输入「确认」保存")
                return
        feishu_client.send_bot_message(chat_id, "格式错误，请输入「序号,新值」（如：1,5）或「确认」保存")
        return

    # 持续执行配置（6.1.1/10.1共用）
    if session and session.get("state") == "wait_continuous_config":
        cmd = session.get("cmd", "")
        meta = session.get("batch_meta", {})
        m = re.match(r'(\d+)\s*[,，]\s*(\d+)\s*[,，]\s*(\d+)', text.strip())
        if not m:
            feishu_client.send_bot_message(chat_id, "格式错误，请输入「每批数量,间隔分钟,执行轮数」\n示例: 50,10,5（每批50条，每10分钟一轮，共5轮）")
            return
        batch_count = int(m.group(1))
        interval_min = int(m.group(2))
        total_rounds = int(m.group(3))
        if batch_count <= 0:
            feishu_client.send_bot_message(chat_id, "每批数量必须大于 0")
            return
        if interval_min < 1 or interval_min > 120:
            feishu_client.send_bot_message(chat_id, "间隔时间必须在 1~120 分钟之间")
            return
        if total_rounds < 1 or total_rounds > 100:
            feishu_client.send_bot_message(chat_id, "执行轮数必须在 1~100 之间")
            return
        # 保存持续执行参数，进入过滤选项流程
        cont_params = {"continuous": True, "batch_count": batch_count, "interval_min": interval_min, "total_rounds": total_rounds}
        summary = f"持续执行：每批 {batch_count} 条，每 {interval_min} 分钟一轮，共 {total_rounds} 轮\n\n"
        if cmd == "6.1.1":
            _set_bot_session(chat_id, "wait_filter_options", cmd=cmd, batch_meta=meta, **cont_params)
            feishu_client.send_bot_message(chat_id,
                summary + "请选择过滤（多个用逗号分隔，如A1,A3）：\n"
                "☑ A0: 过滤表中所有记录\n☐ A1: 过滤PC正确和通用失败的\n"
                "☐ A2: 过滤线上正确和通用失败的\n☐ A3: 过滤AI初步分析结果\n\n"
                "默认勾选A0，输入「默认」使用默认勾选")
        elif cmd == "10.1":
            _set_bot_session(chat_id, "wait_prod_filter_options",
                             batch_meta=meta, cmd=cmd, **cont_params, skip_duplicates=True)
            feishu_client.send_bot_message(chat_id,
                summary + "请选择过滤（多个用逗号分隔，如A1,A3）：\n"
                "☐ A0: 过滤表中所有记录\n☐ A1: 过滤PC正确和通用失败的\n"
                "☐ A2: 过滤线上正确和通用失败的\n☑ A3: 过滤AI初步分析结果\n\n"
                "默认勾选A3，输入「默认」使用默认勾选")
        else:
            feishu_client.send_bot_message(chat_id, "未知功能，请重新输入")
            _clear_bot_session(chat_id)
        return

    # 6.1.1 过滤选项处理
    if session and session.get("state") == "wait_filter_options":
        filters = _parse_filter_input(text)
        meta = session.get("batch_meta", {})
        jql_presets = _get_jql_presets()
        jql_desc = "\n".join(f"{i+1}. {v[0]}({k})" for i, (k, v) in enumerate(jql_presets.items()))
        # 传递持续执行参数（如有）
        cont_kwargs = {}
        if session.get("continuous"):
            cont_kwargs = {"continuous": True, "batch_count": session.get("batch_count"),
                           "interval_min": session.get("interval_min"), "total_rounds": session.get("total_rounds")}
        _set_bot_session(chat_id, "wait_batch_jql_filter", filters=filters, batch_meta=meta, **cont_kwargs)
        feishu_client.send_bot_message(chat_id,
            f"过滤已设置：{filters.get('desc', '默认')}\n\n"
            f"可用JQL：\n{jql_desc}\n\n"
            f"请输入：JQL编号,抽取数量,PC/线上\n示例: JQL1,50,PC")
        return

    # 6.1.1 JQL执行输入处理
    if session and session.get("state") == "wait_batch_jql_filter":
        m = re.match(r"(jql\s*\d+)\s*[,，]\s*(\d+)\s*[,，]\s*(pc|线上|online)", text, re.I)
        if not m:
            feishu_client.send_bot_message(chat_id, "格式错误，请输入「JQL编号,数量,PC/线上」\n示例: JQL1,50,PC")
            return
        jql_key = m.group(1).replace(" ", "").upper()
        count = int(m.group(2))
        exec_mode = "online" if m.group(3).lower() in ("online", "线上") else "pc"
        if count <= 0:
            feishu_client.send_bot_message(chat_id, "抽取数量必须大于 0")
            return
        jql_presets = _get_jql_presets()
        if jql_key not in jql_presets:
            feishu_client.send_bot_message(chat_id, f"未找到 {jql_key}，可用：{','.join(jql_presets.keys())}")
            return
        filters = session.get("filters", {})
        meta = session.get("batch_meta", {})
        is_continuous = session.get("continuous", False)
        interval_min = session.get("interval_min", 10)
        total_rounds = session.get("total_rounds", 5)
        # 持续模式下用 batch_count 替代输入的数量
        if is_continuous:
            count = session.get("batch_count", count)
        _clear_bot_session(chat_id)
        mode_label = "线上" if exec_mode == "online" else "PC"
        label = jql_presets[jql_key][0]
        if is_continuous:
            feishu_client.send_bot_message(chat_id,
                f"{jql_key}({label}) 持续执行\n每轮 {count} 条，{mode_label}模式\n"
                f"每 {interval_min} 分钟一轮，共 {total_rounds} 轮\n"
                f"过滤：{filters.get('desc', '默认')}\n发送「退出」可中断任务")
            _set_running_task(chat_id, f"JQL持续执行({jql_key},{count}条,{mode_label},{total_rounds}轮)")
            threading.Thread(target=_bot_run_batch_ai_continuous,
                             args=(chat_id, jql_key, count, exec_mode, filters, meta, interval_min, total_rounds),
                             name=f"bot-batch-cont-{jql_key}", daemon=True).start()
        else:
            feishu_client.send_bot_message(chat_id,
                f"{jql_key}({label}) 开始执行\n抽取 {count} 条，{mode_label}模式\n"
                f"过滤：{filters.get('desc', '默认')}\n发送「退出」可中断任务")
            _set_running_task(chat_id, f"JQL批量执行({jql_key},{count}条,{mode_label})")
            threading.Thread(target=_bot_run_batch_ai, args=(chat_id, jql_key, count, exec_mode, filters, meta),
                             name=f"bot-batch-{jql_key}", daemon=True).start()
        return

    # 6.2 单个执行（输入Jira号+执行模式）
    if text == "6.2":
        _set_bot_session(chat_id, "wait_single_execute")
        feishu_client.send_bot_message(
            chat_id, "6.2 单个执行\n请输入：Jira号,PC/线上\n"
                     "多个Jira号用逗号分隔\n\n"
                     "示例: VCU-538942,PC 或 VCU-538942,VCU-200273,线上\n"
                     "发送「退出」可中断任务")
        return

    if session and session.get("state") == "wait_single_execute":
        parts = re.split(r'[,，]', text.strip())
        if len(parts) < 2:
            feishu_client.send_bot_message(chat_id, "格式错误，请输入「Jira号,PC/线上」\n示例: VCU-538942,PC")
            return
        # 最后一个部分是执行模式
        mode_str = parts[-1].strip().lower()
        if mode_str not in ("pc", "线上", "online"):
            feishu_client.send_bot_message(chat_id, "执行模式错误，请填写 PC 或 线上\n示例: VCU-538942,PC")
            return
        exec_mode = "online" if mode_str in ("线上", "online") else "pc"
        # 前面部分都是Jira号
        bugids = _parse_bugids(",".join(parts[:-1]))
        if not bugids:
            feishu_client.send_bot_message(chat_id, "未解析到 Jira 号，请重新输入")
            return
        _clear_bot_session(chat_id)
        mode_label = "线上" if exec_mode == "online" else "PC"
        feishu_client.send_bot_message(chat_id,
            f"已收到 {len(bugids)} 个 Jira 号：{','.join(bugids)}\n"
            f"{mode_label}模式执行，发送「退出」可中断任务")
        _set_running_task(chat_id, f"单个执行({len(bugids)}个,{mode_label})")
        threading.Thread(target=_bot_run_single_execute, args=(chat_id, bugids, exec_mode),
                         name=f"bot-single-{bugids[0]}", daemon=True).start()
        return

    # ==================== 功能9：Bug未分析提取 ====================
    if text == "9" or text == "9.1":
        jql_presets_unanalyzed = _get_unanalyzed_jql_presets()
        jql_desc = "\n".join(f"{k}({label}): {jql}" for k, (label, jql) in jql_presets_unanalyzed.items())
        _set_bot_session(chat_id, "wait_unanalyzed")
        feishu_client.send_bot_message(
            chat_id, f"9.1 Bug未分析提取\n请输入：JQL编号 或 自定义JQL\n{jql_desc}\n\n示例: JQL1")
        return

    if session and session.get("state") == "wait_unanalyzed":
        jql_key = text.strip().replace(" ", "").upper()
        jql_presets_unanalyzed = _get_unanalyzed_jql_presets()
        if jql_key in jql_presets_unanalyzed:
            jql = jql_presets_unanalyzed[jql_key][1]
        else:
            jql = text.strip()  # 用户输入自定义 JQL
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id, f"Bug未分析提取执行中\nJQL: {jql[:80]}...\n请稍候...")
        _set_running_task(chat_id, "Bug未分析提取")
        threading.Thread(target=_bot_unanalyzed_bugs, args=(chat_id, jql),
                         name="bot-unanalyzed", daemon=True).start()
        return

    # ==================== 功能10：线上AI日志分析批量执行 ====================
    if text == "10" or text == "10.1":
        _set_bot_session(chat_id, "wait_sub_menu", cmd="10.1")
        feishu_client.send_bot_message(chat_id,
            "10.1 线上批量执行\n请输入功能：\n1: 基础信息修改\n2: 单次执行\n3: 持续执行")
        return

    # 10.1 线上过滤选项处理
    if session and session.get("state") == "wait_prod_filter_options":
        filters = _parse_filter_input(text, default_skip=True)
        meta = session.get("batch_meta", {})
        # 传递持续执行参数（如有）
        cont_kwargs = {}
        if session.get("continuous"):
            cont_kwargs = {"continuous": True, "batch_count": session.get("batch_count"),
                           "interval_min": session.get("interval_min"), "total_rounds": session.get("total_rounds")}
        _set_bot_session(chat_id, "wait_prod_input", filters=filters, batch_meta=meta, **cont_kwargs)
        feishu_client.send_bot_message(chat_id,
            f"过滤已设置：{filters.get('desc', '默认')}\n\n"
            f"请输入 Jira 号（多个用逗号/空格/换行分隔）\n示例：VCU-540049, VCU-540050")
        return

    # 10.1 线上Jira号输入处理
    if session and session.get("state") == "wait_prod_input":
        bugids = _parse_bugids(text)
        if not bugids:
            feishu_client.send_bot_message(chat_id, "未解析到 Jira 号，请重新输入")
            return
        filters = session.get("filters", {})
        meta = session.get("batch_meta", {})
        # 传递持续执行参数（如有）
        cont_kwargs = {}
        if session.get("continuous"):
            cont_kwargs = {"continuous": True, "batch_count": session.get("batch_count"),
                           "interval_min": session.get("interval_min"), "total_rounds": session.get("total_rounds")}
        _set_bot_session(chat_id, "wait_prod_execute", bugids=bugids, filters=filters, batch_meta=meta, **cont_kwargs)
        feishu_client.send_bot_message(chat_id,
            f"已收到 {len(bugids)} 个 Jira 号\n"
            f"过滤：{filters.get('desc', '默认')}\n\n"
            f"请输入：抽取数量,PC/线上\n示例: 50,PC")
        return

    # 10.1 线上执行输入处理
    if session and session.get("state") == "wait_prod_execute":
        m = re.match(r'(\d+)\s*[,，]\s*(pc|线上|online)', text, re.I)
        if not m:
            feishu_client.send_bot_message(chat_id, "格式错误，请输入「数量,PC/线上」\n示例: 50,PC")
            return
        count = int(m.group(1))
        exec_mode = "online" if m.group(2).lower() in ("online", "线上") else "pc"
        if count <= 0:
            feishu_client.send_bot_message(chat_id, "抽取数量必须大于 0")
            return
        bugids = session.get("bugids", [])
        filters = session.get("filters", {})
        meta = session.get("batch_meta", {})
        is_continuous = session.get("continuous", False)
        interval_min = session.get("interval_min", 10)
        total_rounds = session.get("total_rounds", 5)
        # 持续模式下用 batch_count 替代输入的数量
        if is_continuous:
            count = session.get("batch_count", count)
        _clear_bot_session(chat_id)
        mode_label = "线上" if exec_mode == "online" else "PC"
        if is_continuous:
            feishu_client.send_bot_message(chat_id,
                f"线上持续执行 {min(count, len(bugids))}/{len(bugids)} 条\n"
                f"{mode_label}模式，每轮 {count} 条，每 {interval_min} 分钟一轮，共 {total_rounds} 轮\n"
                f"过滤：{filters.get('desc', '默认')}\n发送「退出」可中断任务")
            _set_running_task(chat_id, f"线上持续执行({min(count, len(bugids))}条,{total_rounds}轮)")
            threading.Thread(target=_bot_prod_batch_run_continuous,
                             args=(chat_id, bugids, filters, meta, exec_mode, count, interval_min, total_rounds),
                             name="bot-prod-batch-cont", daemon=True).start()
        else:
            feishu_client.send_bot_message(chat_id,
                f"开始执行 {min(count, len(bugids))}/{len(bugids)} 条\n"
                f"{mode_label}模式，过滤：{filters.get('desc', '默认')}\n发送「退出」可中断任务")
            _set_running_task(chat_id, f"线上批量执行({min(count, len(bugids))}条)")
            threading.Thread(target=_bot_prod_batch_run, args=(chat_id, bugids, filters, meta, exec_mode, count),
                             name="bot-prod-batch", daemon=True).start()
        return

    # ==================== 功能11：线上正确执行跟进 ====================

    # 功能11主菜单
    if text == "11":
        feishu_client.send_bot_message(chat_id,
            "线上正确执行跟进\n子功能：\n"
            "11.1 PC成功复制到线上\n\n请输入子功能编号")
        return

    # 11.1 PC成功复制到线上 → 等待对比触发
    if text == "11.1":
        _set_bot_session(chat_id, "wait_11_1_compare")
        feishu_client.send_bot_message(chat_id,
            "11.1 PC成功批量复制到线上\n输入 0 开始对比")
        return

    # 11.2 已移除
    if text == "11.2":
        feishu_client.send_bot_message(chat_id, "11.2 失败重跑功能已移除，请使用 10.1 线上批量执行")
        return

    # 11.1 对比触发处理
    if session and session.get("state") == "wait_11_1_compare":
        if text.strip() != "0":
            feishu_client.send_bot_message(chat_id, "请输入 0 开始对比")
            return
        feishu_client.send_bot_message(chat_id, "正在对比 PC成功 vs 线上成功，请稍候...")
        try:
            result = _bot_compare_pc_online()
            diff_records = result.get("diff_records", [])
            pc_count = result.get("pc_success_count", 0)
            online_count = result.get("online_success_count", 0)
            diff_count = len(diff_records)
            if diff_count == 0:
                feishu_client.send_bot_message(chat_id,
                    f"对比完成：PC成功 {pc_count}，线上成功 {online_count}，差集 {diff_count}\n无差集，无需执行")
                _clear_bot_session(chat_id)
                return
            # 保存差集到session，进入执行配置
            _set_bot_session(chat_id, "wait_11_1_execute_config", diff_records=diff_records,
                             pc_count=pc_count, online_count=online_count)
            feishu_client.send_bot_message(chat_id,
                f"对比完成：PC成功 {pc_count}，线上成功 {online_count}，差集 {diff_count}\n\n"
                f"请输入：每批数量,间隔分钟,执行轮数\n示例: 50,10,3（每批50条，每10分钟一轮，共3轮，默认线上执行）")
        except Exception as e:
            logger.error("11.1 对比失败: %s", e)
            feishu_client.send_bot_message(chat_id, f"对比失败: {str(e)[:200]}")
            _clear_bot_session(chat_id)
        return

    # 11.1 执行配置处理
    if session and session.get("state") == "wait_11_1_execute_config":
        m = re.match(r'(\d+)\s*[,，]\s*(\d+)\s*[,，]\s*(\d+)', text.strip())
        if not m:
            feishu_client.send_bot_message(chat_id, "格式错误，请输入「每批数量,间隔分钟,执行轮数」\n示例: 50,10,3")
            return
        batch_size = int(m.group(1))
        interval_min = int(m.group(2))
        total_rounds = int(m.group(3))
        if batch_size <= 0 or interval_min < 1 or total_rounds < 1:
            feishu_client.send_bot_message(chat_id, "参数无效：每批数量>0，间隔≥1分钟，轮数≥1")
            return
        diff_records = session.get("diff_records", [])
        _clear_bot_session(chat_id)
        feishu_client.send_bot_message(chat_id,
            f"开始执行 {len(diff_records)} 条差集\n"
            f"每批 {batch_size} 条，每 {interval_min} 分钟一轮，共 {total_rounds} 轮（线上执行）\n"
            f"发送「退出」可中断任务")
        _set_running_task(chat_id, f"PC复制到线上({len(diff_records)}条,{total_rounds}轮)")
        threading.Thread(target=_bot_run_11_1_continuous,
                         args=(chat_id, diff_records, batch_size, interval_min, total_rounds),
                         name="bot-11-1-cont", daemon=True).start()
        return

    # 未识别命令：返回功能菜单
    feishu_client.send_bot_message(chat_id,
        "未识别的指令。当前只支持：\n"
        "0 工作日结论播报（单次 / 定时 / 状态 / 每周汇总）\n"
        "直接发送日期查看当天结论（如 2026-09-21）\n"
        "发送「退出」取消当前操作")


def _parse_bugids(text: str) -> list:
    """解析 Jira 号字符串，返回去重后的列表"""
    bugids = []
    for b in re.split(r"[\s,，;；]+", text):
        b = b.strip().upper()
        if b and b not in bugids:
            bugids.append(b)
    return bugids


def _parse_filter_input(text: str, default_skip: bool = False) -> dict:
    """解析过滤选项输入（A0/A1/A2/A3），返回过滤配置字典

    A0: 过滤表中所有已存在记录
    A1: 过滤PC正确和通用失败的
    A2: 过滤线上正确和通用失败的
    A3: 过滤AI初步分析结果
    default_skip=True时默认使用A3（重复过滤），否则默认A0
    """
    stripped = text.strip().upper()
    if stripped in ("默认", "DEFAULT", "默认勾选"):
        if default_skip:
            return {"filter_ai_preliminary": True, "desc": "重复过滤(A3)"}
        return {"filter_all": True, "desc": "过滤所有已存在(A0)"}
    # 解析A0-A3选项
    options = set(re.findall(r'A[0-3]', stripped))
    if not options:
        if default_skip:
            return {"filter_ai_preliminary": True, "desc": "重复过滤(A3)"}
        return {"filter_all": True, "desc": "过滤所有已存在(A0)"}
    result = {}
    parts = []
    if "A0" in options:
        result["filter_all"] = True
        parts.append("A0:所有已存在")
    if "A1" in options:
        result["filter_pc_only"] = True
        parts.append("A1:PC正确+通用失败")
    if "A2" in options:
        result["filter_online_only"] = True
        parts.append("A2:线上正确+通用失败")
    if "A3" in options:
        result["filter_ai_preliminary"] = True
        parts.append("A3:AI初步分析")
    result["desc"] = "+".join(parts)
    return result


def _bot_apply_bitable_filter(candidates: list, filters: dict = None) -> list:
    """根据过滤配置对候选Jira号进行多维表格去重过滤"""
    if filters is None:
        filters = {"filter_all": True, "filter_ai_preliminary": True}
    filter_all = filters.get("filter_all", False)
    filter_pc_only = filters.get("filter_pc_only", False)
    filter_online_only = filters.get("filter_online_only", False)
    filter_ai_preliminary = filters.get("filter_ai_preliminary", False)
    # 无任何过滤标志时，默认使用智能过滤
    if not any([filter_all, filter_pc_only, filter_online_only, filter_ai_preliminary]):
        filter_ai_preliminary = True
    exclude_keys = set()
    try:
        cfg_b = load_config().get("feishu_bitable", {})
        if cfg_b.get("app_token") and cfg_b.get("table_id"):
            from src.clients import feishu_client
            records = feishu_client.list_bitable_records(cfg_b["app_token"], cfg_b["table_id"])
            bugid_field = cfg_b.get("bugid_field", "jira号")
            for rec in records:
                fields = rec.get("fields", {})
                fv = fields.get(bugid_field, "")
                if isinstance(fv, list):
                    fv = "".join(item.get("text", str(item)) if isinstance(item, dict) else str(item) for item in fv)
                elif isinstance(fv, dict):
                    fv = fv.get("text", str(fv))
                jira_key = str(fv).strip()
                if not jira_key:
                    continue
                # 来源过滤：PC/线上分别判断
                trigger_source = _bitable_text(fields.get("触发来源", ""))
                is_pc = trigger_source == "jira_analyze"
                if filter_pc_only and filter_online_only:
                    if not _is_bitable_excluded(fields, bugid_field):
                        continue
                elif filter_pc_only:
                    if not is_pc:
                        continue
                    if not _is_bitable_excluded(fields, bugid_field):
                        continue
                elif filter_online_only:
                    if is_pc:
                        continue
                    if not _is_bitable_excluded(fields, bugid_field):
                        continue
                # 排除逻辑
                use_smart = filter_ai_preliminary or (not filter_all)
                if use_smart:
                    if _is_bitable_excluded(fields, bugid_field):
                        exclude_keys.add(jira_key)
                else:
                    exclude_keys.add(jira_key)
            # 修正触发时间的记录应重新纳入（对比 bitable 中的分析问题时间与云端/诊断缓存的触发时间）
            if exclude_keys:
                corrected_keys = set()
                try:
                    cloud_times, _ = _load_cloud_trigger_cache()
                    for rec in records:
                        fields = rec.get("fields", {})
                        fv = fields.get(bugid_field, "")
                        if isinstance(fv, list):
                            fv = "".join(item.get("text", str(item)) if isinstance(item, dict) else str(item) for item in fv)
                        elif isinstance(fv, dict):
                            fv = fv.get("text", str(fv))
                        jk = str(fv).strip()
                        if jk not in exclude_keys:
                            continue
                        old_time = _bitable_text(fields.get("分析问题时间", "")).strip()
                        # 检查云端触发时间表是否有不同的值
                        if jk in cloud_times and old_time and cloud_times[jk].strip() != old_time:
                            corrected_keys.add(jk)
                            logger.info("触发时间已修正(云端): %s %s→%s", jk, old_time, cloud_times[jk])
                            continue
                        # 检查诊断缓存是否有修正值
                        diag = _load_diagnose_cache(jk)
                        if diag and diag.get("correction_time") and old_time and diag["correction_time"].strip() != old_time:
                            corrected_keys.add(jk)
                            logger.info("触发时间已修正(诊断缓存): %s %s→%s", jk, old_time, diag["correction_time"])
                except Exception as e:
                    logger.warning("检查触发时间修正失败: %s", e)
                if corrected_keys:
                    exclude_keys -= corrected_keys
                    logger.info("触发时间修正重新纳入 %d 条", len(corrected_keys))
            # 同来源云端批量记录去重：只排除同来源已执行的Jira，PC和线上允许重复
            try:
                from src.api.routes.testing import _get_same_source_executed_keys
                # 机器人默认按线上来源去重
                bot_source = "parseFullTicket"
                cloud_executed = _get_same_source_executed_keys(bot_source)
                if cloud_executed:
                    before_cloud = len(exclude_keys)
                    exclude_keys |= cloud_executed
                    added_cloud = len(exclude_keys) - before_cloud
                    if added_cloud:
                        logger.info("云端同来源去重(%s): 额外排除 %d 条", bot_source, added_cloud)
            except Exception as e:
                logger.warning("云端同来源去重失败: %s", e)
            logger.info("机器人过滤(%s): 排除 %d 条", filters.get('desc', ''), len(exclude_keys))
    except Exception as e:
        logger.warning("机器人多维表格过滤失败（跳过过滤）: %s", e)
    return [k for k in candidates if k not in exclude_keys]


def _get_jql_presets() -> dict:
    """获取 JQL 预设（与测试页同步），返回 {编号: (标签, JQL)} 字典"""
    presets = {
        "JQL1": ("远控", 'issuetype = bug AND text ~ "远控" AND text ~ "VCU"'),
        "JQL2": ("coreservice", 'issuetype = bug AND text ~ "coreservice" AND text ~ "VCU"'),
        "JQL3": ("导航", 'issuetype = bug AND text ~ "SGM_Navigation750" AND text ~ "VCU"'),
        "JQL4": ("VCU近期未关闭", 'issuetype = bug AND text ~ "VCU" AND created >= "2026/08/15" AND created <= now() AND status != CLOSED'),
        "JQL5": ("8.25后已关闭导航", 'issuetype = bug AND text ~ "SGM_Navigation750" AND created >= "2026/08/25" AND status = closed'),
        "JQL6": ("8.25后远控", 'issuetype = bug AND text ~ "远控" AND created >= "2026/08/25" AND status = closed'),
        "JQL7": ("8.25后coreservice", 'issuetype = bug AND text ~ "coreservice" AND created >= "2026/08/25" AND status = closed'),
        "JQL8": ("8.25后RES1.0/1.1", 'issuetype = bug AND created >= "2026/08/25" AND status = closed AND (text ~ "RES1.1" OR text ~ "RES1.0")'),
        "JQL9": ("9.1新增非close", 'issuetype = bug AND created >= "2026/09/01"'),
    }
    cfg_jqls = load_config().get("feishu_bot", {}).get("jqls", {}) or {}
    for k, v in cfg_jqls.items():
        key = k.upper()
        if key not in presets:  # 不覆盖硬编码的标签
            presets[key] = (k, v)
    return presets


def _bot_diag_single(chat_id: str, bugids: list):
    """功能5.2后台执行：单个Jira诊断归类"""
    from src.clients import feishu_client
    from collections import Counter
    _reset_cancel_event(chat_id)  # 重置取消标记
    try:
        cfg = load_config().get("feishu_bitable", {})
        app_token = cfg.get("app_token", "")
        table_id = cfg.get("table_id", "")
        if not app_token or not table_id:
            feishu_client.send_bot_message(chat_id, "多维表格 app_token/table_id 未配置")
            return
        # 查询多维表格获取记录
        records = feishu_client.list_bitable_records(app_token, table_id)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        bugid_field = cfg.get("bugid_field", "jira号")
        # 构建 Jira号 -> 记录 映射
        record_map = {}
        for rec in records:
            fields = rec.get("fields", {})
            fv = fields.get(bugid_field, "")
            if isinstance(fv, list):
                fv = "".join(item.get("text", str(item)) if isinstance(item, dict) else str(item) for item in fv)
            elif isinstance(fv, dict):
                fv = fv.get("text", str(fv))
            jira_no = str(fv).strip().upper()
            if jira_no and jira_no not in record_map:
                record_map[jira_no] = rec
        # 逐个诊断
        categories = Counter()
        results = []
        not_found = []
        for bugid in bugids:
            if _is_cancelled(chat_id):
                break
            if bugid not in record_map:
                not_found.append(bugid)
                continue
            rec = record_map[bugid]
            fields = rec.get("fields", {})
            try:
                result = troubleshoot_diagnose({
                    "bugid": bugid,
                    "err_msg": _diag_pick_error_info(fields),
                    "problem_time": _bitable_text(fields.get("分析问题时间", "")),
                    "done_time": _bitable_text(fields.get("分析开始时间", "")),
                })
                data = result.get("data", {})
                cat = data.get("category", "待人工排查")
                categories[cat] += 1
                results.append({"bugid": bugid, "category": cat, "reason": data.get("reason", "")})
            except Exception as e:
                logger.warning("诊断失败 %s: %s", bugid, e)
                categories["诊断异常"] += 1
        # 检查是否被取消
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, f"任务已被用户取消，已诊断 {len(results)} 条")
            return
        # 汇总回复
        lines = [f"单个Jira诊断归类完成：共 {len(bugids)} 个"]
        if not_found:
            lines.append(f"未找到记录: {', '.join(not_found)}")
        for cat, cnt in categories.most_common():
            lines.append(f"  {cat}: {cnt} 个")
        lines.append("")
        for r in results:
            lines.append(f"  {r['bugid']}: {r['category']}")
            if r.get("reason"):
                lines.append(f"    原因: {r['reason'][:80]}")
        for i in range(0, len(lines), 15):
            feishu_client.send_bot_message(chat_id, "\n".join(lines[i:i+15]))
    except Exception as e:
        logger.error("功能5.2执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"诊断归类失败: {e}")
    finally:
        _clear_running_task(chat_id)


def _bot_jql_search_only(chat_id: str, jql_key: str):
    """功能6.4后台执行：仅JQL搜索统计"""
    from src.clients import feishu_client
    from src.clients import jira_client as _jc
    _reset_cancel_event(chat_id)  # 重置取消标记
    try:
        presets = _get_jql_presets()
        preset = presets.get(jql_key)
        if not preset:
            feishu_client.send_bot_message(chat_id, f"未找到 JQL 编号 {jql_key}")
            return
        label, jql = preset
        issues = _jc.search_issues(jql, max_results=3500)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        candidates = [(i.get("key") or "").strip() for i in issues if "VCU" in (i.get("key") or "").upper()]
        feishu_client.send_bot_message(chat_id,
            f"JQL搜索完成 [{jql_key}({label})]\n"
            f"搜索结果: {len(issues)} 条\n"
            f"VCU候选: {len(candidates)} 条\n\n"
            f"前20条: {', '.join(candidates[:20])}" + (f"... 等{len(candidates)}条" if len(candidates) > 20 else ""))
    except Exception as e:
        logger.error("功能6.4执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"JQL搜索失败: {e}")


def _bot_run_troubleshoot(chat_id: str, after_time: str):
    """功能5.1后台执行：查询失败记录 → 逐个诊断 → 缓存结果 → 汇总回复"""
    from src.clients import feishu_client
    from src.clients import jira_client as _jc
    from collections import Counter
    _reset_cancel_event(chat_id)  # 重置取消标记
    try:
        # 步骤1：查询多维表格失败记录（结果=失败，jira去重）
        cfg = load_config().get("feishu_bitable", {})
        app_token = cfg.get("app_token", "")
        table_id = cfg.get("table_id", "")
        if not app_token or not table_id:
            feishu_client.send_bot_message(chat_id, "多维表格 app_token/table_id 未配置")
            return
        cutoff = _ts_parse_datetime(after_time)
        if not cutoff:
            feishu_client.send_bot_message(chat_id, "时间解析失败")
            return
        records = feishu_client.list_bitable_records(app_token, table_id)
        # 筛选失败记录 + jira去重
        seen = set()
        failed_records = []
        for rec in records:
            fields = rec.get("fields", {})
            done_dt = _ts_parse_datetime(fields.get("分析开始时间", ""))
            if not done_dt or done_dt <= cutoff:
                continue
            if _bitable_text(fields.get("分析结果", "")) != "失败":
                continue
            jira_no = _bitable_text(fields.get(cfg.get("bugid_field", "jira号"), ""))
            if not jira_no or jira_no in seen:
                continue
            seen.add(jira_no)
            failed_records.append({
                "jira号": jira_no,
                "err_msg": _diag_pick_error_info(fields),
                "problem_time": _bitable_text(fields.get("分析问题时间", "")),
                "done_time": _bitable_text(fields.get("分析开始时间", "")),
            })
        if not failed_records:
            feishu_client.send_bot_message(chat_id, f"排查时间 {after_time} 之后无失败记录")
            return
        # 步骤2：逐个诊断（复用诊断接口，自动缓存结果）
        categories = Counter()
        cached_count = 0
        total = len(failed_records)
        cancelled = False
        for idx, rec in enumerate(failed_records):
            if _is_cancelled(chat_id):
                cancelled = True
                total = idx  # 更新为已处理数量
                break
            bugid = rec["jira号"]
            # 优先读缓存
            cached = _load_diagnose_cache(bugid)
            if cached:
                cat = cached.get("category", "待人工排查")
                categories[cat] += 1
                cached_count += 1
                continue
            # 调用诊断逻辑
            try:
                result = troubleshoot_diagnose({
                    "bugid": bugid,
                    "err_msg": rec["err_msg"],
                    "problem_time": rec["problem_time"],
                    "done_time": rec["done_time"],
                })
                data = result.get("data", {})
                cat = data.get("category", "待人工排查")
                categories[cat] += 1
            except Exception as e:
                logger.warning("机器人诊断失败 %s: %s", bugid, e)
                categories["诊断异常"] += 1
        # 检查是否被取消
        if cancelled:
            feishu_client.send_bot_message(chat_id, f"任务已被用户取消，已诊断 {total}/{len(failed_records)} 条")
            return
        # 步骤3：汇总回复
        lines = [f"AI日志分析失败批量排查完成",
                 f"排查时间: {after_time}",
                 f"失败记录: {total} 条（其中缓存命中: {cached_count} 条）",
                 ""]
        # 按用户要求的 4 类展示，其余合并到“其他”
        main_cats = ["触发时间问题", "无gmlogger", "日志待补充", "服务关闭", "分析任务执行超时，跳过排查", "并发过多", "IT侧服务停止"]
        for cat in main_cats:
            if cat in categories:
                lines.append(f"{cat}: {categories[cat]}/{total}")
        other_total = sum(v for k, v in categories.items() if k not in main_cats)
        if other_total:
            other_names = [f"{k}({v})" for k, v in categories.items() if k not in main_cats]
            lines.append(f"其他: {other_total}/{total} [{', '.join(other_names)}]")
        feishu_client.send_bot_message(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("机器人功能5.1执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"执行失败: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _timestudy_analyze(after_time: str = "") -> dict:
    """深度分析 records.csv，生成 error_patterns.json 和 optimization_log.md

    Args:
        after_time: 可选，只分析该时间之后的记录（格式: YYYY-MM-DD HH:MM:SS）
    """
    import csv as _csv
    if not os.path.exists(_TIMESTUDY_RECORDS):
        return {"total_records": 0, "error_patterns": {}}
    # 读取所有记录
    records = []
    with open(_TIMESTUDY_RECORDS, "r", encoding="utf-8-sig") as f:
        reader = _csv.DictReader(f)
        for row in reader:
            records.append(row)
    # 按时间过滤（记录时间字段）
    if after_time:
        after_time = after_time.strip()
        filtered = []
        for rec in records:
            rec_time = (rec.get("记录时间", "") or "").strip()
            if rec_time and rec_time >= after_time:
                filtered.append(rec)
        records = filtered
    if not records:
        return {"total_records": 0, "error_patterns": {}}
    total = len(records)
    # ===== 基础统计 =====
    error_counts = {}
    source_counts = {}
    success_count = 0
    fail_count = 0
    skip_count = 0  # 前置过滤跳过（无gmlogger等）
    corrected_count = 0
    h12_count = 0
    for rec in records:
        err = rec.get("错误类型", "").strip()
        src = rec.get("提取来源", "").strip()
        result = rec.get("提取结果", "").strip()
        h12 = rec.get("12h转换", "").strip()
        # 前置过滤跳过的记录不参与错误分析
        if src == "skipped":
            skip_count += 1
            if src:
                source_counts[src] = source_counts.get(src, 0) + 1
            continue
        if err:
            error_counts[err] = error_counts.get(err, 0) + 1
        if src:
            source_counts[src] = source_counts.get(src, 0) + 1
        if result:
            success_count += 1
        else:
            fail_count += 1
        if rec.get("是否正确", "").strip() == "corrected":
            corrected_count += 1
        if h12 == "yes":
            h12_count += 1
    sorted_errors = sorted(error_counts.items(), key=lambda x: x[1], reverse=True)
    # ===== 重复错误检测：同一 Jira 多次失败（排除前置跳过的记录）=====
    from collections import defaultdict
    jira_errors = defaultdict(list)  # {jira号: [record, ...]}
    for rec in records:
        src = rec.get("提取来源", "").strip()
        if src == "skipped":
            continue  # 前置跳过的不参与顽固检测
        err = rec.get("错误类型", "").strip()
        bugid = rec.get("jira号", "").strip()
        if err and bugid:
            jira_errors[bugid].append(rec)
    # 分类：顽固 Jira（2+次失败）
    stubborn_jiras = {bid: recs for bid, recs in jira_errors.items() if len(recs) >= 2}
    # ===== 共性特征分析：每种错误类型的失败记录是否共享特征 =====
    error_records_by_type = defaultdict(list)
    for rec in records:
        src = rec.get("提取来源", "").strip()
        if src == "skipped":
            continue  # 前置跳过的不参与错误分析
        err = rec.get("错误类型", "").strip()
        if err:
            error_records_by_type[err].append(rec)
    # 对每种错误类型分析共性
    error_analysis = {}
    for err_type, err_recs in error_records_by_type.items():
        n = len(err_recs)
        # 统计特征
        no_video = sum(1 for r in err_recs if r.get("视频数量", "0").strip() == "0")
        no_gm = sum(1 for r in err_recs if r.get("gmlogger数量", "0").strip() == "0")
        has_h12 = sum(1 for r in err_recs if r.get("12h转换", "").strip() == "yes")
        # 涉及的独立 Jira 数
        unique_jiras = len(set(r.get("jira号", "").strip() for r in err_recs if r.get("jira号", "").strip()))
        # 时间范围分析
        dates = sorted(set(r.get("jira创建时间", "")[:10] for r in err_recs if r.get("jira创建时间", "")))
        # 共性特征判定
        features = []
        if no_video / n > 0.7:
            features.append(f"{round(no_video/n*100)}%无视频附件")
        if no_gm / n > 0.7:
            features.append(f"{round(no_gm/n*100)}%无gmlogger")
        if has_h12 / n > 0.5:
            features.append(f"{round(has_h12/n*100)}%使用12h转换")
        if len(dates) >= 2 and dates[0] != dates[-1]:
            features.append(f"时间范围: {dates[0]}~{dates[-1]}")
        # 分类判定
        if unique_jiras >= 3 and len(features) >= 1:
            classification = "系统性问题"
        elif unique_jiras == 1 and n >= 3:
            classification = "顽固问题"
        else:
            classification = "偶发问题"
        error_analysis[err_type] = {
            "count": n,
            "unique_jiras": unique_jiras,
            "stubborn_jiras": [bid for bid in stubborn_jiras if any(r.get("错误类型", "").strip() == err_type for r in stubborn_jiras[bid])],
            "no_video_pct": round(no_video / n * 100, 1) if n else 0,
            "no_gm_pct": round(no_gm / n * 100, 1) if n else 0,
            "h12_pct": round(has_h12 / n * 100, 1) if n else 0,
            "date_range": f"{dates[0]}~{dates[-1]}" if dates else "",
            "common_features": features,
            "classification": classification,
            "example_jiras": list(set(r.get("jira号", "").strip() for r in err_recs[:5] if r.get("jira号", "").strip()))[:3],
        }
    # ===== 流水线断点分析：解析 trace_steps 找出常见断点 =====
    # 定义完整流水线的标准顺序
    _TRACE_STAGE_ORDER = [
        "cloud", "diag", "video", "gm", "dl", "frame", "ocr", "full",
        "12h", "cache", "fn", "partial", "text", "result", "fetch"
    ]
    # 每个步骤的中文描述
    _TRACE_STAGE_DESC = {
        "cloud": "云端缓存检查", "diag": "诊断缓存检查", "video": "视频附件检查",
        "gm": "gmlogger解析", "dl": "视频下载", "frame": "帧提取",
        "ocr": "OCR识别", "full": "完整时间匹配", "12h": "12h转换",
        "cache": "缓存命中", "fn": "文件名回退", "partial": "部分结果兜底",
        "text": "文本提取回退", "result": "最终结果", "fetch": "Jira获取"
    }
    # 统计断点：每个失败记录的最后一步
    breakpoint_counts = {}  # {step_code: count}
    # 统计每个错误类型的最常见断点
    error_type_breakpoints = defaultdict(lambda: defaultdict(int))
    # 统计完整流水线路径
    trace_pattern_counts = defaultdict(int)
    for rec in records:
        src = rec.get("提取来源", "").strip()
        if src == "skipped":
            continue  # 前置跳过的不参与断点分析
        trace_str = rec.get("trace_steps", "").strip()
        if not trace_str:
            continue
        steps = [s.strip() for s in trace_str.split("→") if s.strip()]
        if not steps:
            continue
        # 完整路径统计
        trace_pattern_counts[trace_str] += 1
        # 提取步骤代码（去掉参数部分）
        step_codes = []
        for s in steps:
            code = s.split(":")[0] if ":" in s else s
            step_codes.append(code)
        # 失败记录的断点分析
        err = rec.get("错误类型", "").strip()
        result = rec.get("提取结果", "").strip()
        if err and not result and step_codes:
            # 最后一个步骤就是断点
            last_step = step_codes[-1]
            breakpoint_counts[last_step] = breakpoint_counts.get(last_step, 0) + 1
            error_type_breakpoints[err][last_step] += 1
    # 排序断点
    sorted_breakpoints = sorted(breakpoint_counts.items(), key=lambda x: x[1], reverse=True)
    # 常见路径（Top 5）
    sorted_patterns = sorted(trace_pattern_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    # 将断点分析加入 error_analysis
    for err_type in error_analysis:
        bp = error_type_breakpoints.get(err_type, {})
        sorted_bp = sorted(bp.items(), key=lambda x: x[1], reverse=True)
        error_analysis[err_type]["breakpoints"] = [
            {"step": code,
             "desc": _TRACE_STAGE_DESC.get(code, code),
             "count": cnt,
             "pct": round(cnt / error_analysis[err_type]["count"] * 100, 1)}
            for code, cnt in sorted_bp
        ]
        # 主断点：最常见的断点
        if sorted_bp:
            main_bp = sorted_bp[0]
            desc = _TRACE_STAGE_DESC.get(main_bp[0], main_bp[0])
            pct = round(main_bp[1] / error_analysis[err_type]["count"] * 100, 1)
            error_analysis[err_type]["main_breakpoint"] = f"{desc} ({pct}%)"
        else:
            error_analysis[err_type]["main_breakpoint"] = "无trace数据"
    # 生成 error_patterns.json
    patterns = {
        "total_records": total,
        "skip_count": skip_count,
        "effective_total": total - skip_count,
        "success_count": success_count,
        "fail_count": fail_count,
        "corrected_count": corrected_count,
        "h12_count": h12_count,
        "success_rate": round(success_count / max(total - skip_count, 1) * 100, 1),
        "error_distribution": dict(sorted_errors),
        "source_distribution": dict(sorted(source_counts.items(), key=lambda x: x[1], reverse=True)),
        "stubborn_jiras": {bid: len(recs) for bid, recs in stubborn_jiras.items()},
        "error_analysis": error_analysis,
        "breakpoint_summary": [
            {"step": code, "desc": _TRACE_STAGE_DESC.get(code, code), "count": cnt}
            for code, cnt in sorted_breakpoints[:5]
        ],
        "common_trace_patterns": [
            {"trace": trace, "count": cnt} for trace, cnt in sorted_patterns
        ],
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    patterns_path = os.path.join(_TIMESTUDY_DIR, "error_patterns.json")
    os.makedirs(_TIMESTUDY_DIR, exist_ok=True)
    with open(patterns_path, "w", encoding="utf-8") as f:
        import json as _json2
        _json2.dump(patterns, f, ensure_ascii=False, indent=2)
    # ===== 生成 optimization_log.md =====
    log_lines = [
        f"# 触发时间提取优化日志",
        f"",
        f"生成时间: {patterns['generated_at']}",
        f"",
        f"## 统计概览",
        f"",
        f"| 指标 | 值 |",
        f"|------|------|",
        f"| 总记录数 | {total} |",
        f"| 前置跳过(无gmlogger) | {skip_count} |",
        f"| 有效提取 | {total - skip_count} |",
        f"| 提取成功 | {success_count} ({patterns['success_rate']}%) |",
        f"| 提取失败 | {fail_count} |",
        f"| 用户修正 | {corrected_count} |",
        f"| 12h转换使用 | {h12_count} |",
        f"| 顽固Jira(2+次失败) | {len(stubborn_jiras)} 个 |",
        f"",
        f"## 提取来源分布",
        f"",
        f"| 来源 | 次数 | 占比 |",
        f"|------|------|------|",
    ]
    for src, cnt in patterns["source_distribution"].items():
        pct = round(cnt / total * 100, 1) if total else 0
        log_lines.append(f"| {src} | {cnt} | {pct}% |")
    # ===== 错误深度分析（核心部分）=====
    log_lines.extend(["", f"## 错误深度分析", ""])
    # 按分类分组
    systematic_errors = {k: v for k, v in error_analysis.items() if v["classification"] == "系统性问题"}
    stubborn_errors = {k: v for k, v in error_analysis.items() if v["classification"] == "顽固问题"}
    sporadic_errors = {k: v for k, v in error_analysis.items() if v["classification"] == "偶发问题"}
    if systematic_errors:
        log_lines.extend([f"### 系统性逻辑缺陷（需优先修复）", ""])
        for err_type, info in sorted(systematic_errors.items(), key=lambda x: x[1]["count"], reverse=True):
            log_lines.extend([
                f"#### {err_type} ({info['count']}次, {info['unique_jiras']}个Jira)",
                f"",
                f"- **分类**: 系统性问题 — 多个Jira共享相同失败特征",
                f"- **共性特征**: {', '.join(info['common_features']) or '无明显共性'}",
                f"- **断点分析**: {info.get('main_breakpoint', '无trace数据')}",
                f"- **无视频占比**: {info['no_video_pct']}% | **无gmlogger占比**: {info['no_gm_pct']}% | **12h转换占比**: {info['h12_pct']}%",
                f"- **时间范围**: {info['date_range'] or '无'}",
                f"- **示例Jira**: {', '.join(info['example_jiras'])}",
                "",
            ])
    if stubborn_errors:
        log_lines.extend([f"### 顽固问题（同一Jira反复失败）", ""])
        for err_type, info in sorted(stubborn_errors.items(), key=lambda x: x[1]["count"], reverse=True):
            stubborn_list = ', '.join(info['stubborn_jiras'][:5])
            log_lines.extend([
                f"#### {err_type} ({info['count']}次, {info['unique_jiras']}个Jira)",
                f"",
                f"- **分类**: 顽固问题 — 同一Jira多次提取均失败",
                f"- **顽固Jira**: {stubborn_list or '无'}",
                f"- **共性特征**: {', '.join(info['common_features']) or '无明显共性'}",
                f"- **断点分析**: {info.get('main_breakpoint', '无trace数据')}",
                f"- **示例Jira**: {', '.join(info['example_jiras'])}",
                "",
            ])
    if sporadic_errors:
        log_lines.extend([f"### 偶发问题（个别失败，无需优先处理）", ""])
        for err_type, info in sorted(sporadic_errors.items(), key=lambda x: x[1]["count"], reverse=True):
            log_lines.append(f"- **{err_type}** ({info['count']}次, {info['unique_jiras']}个Jira): {', '.join(info['common_features']) or '无明显特征'}")
        log_lines.append("")
    # ===== 流水线断点分析 =====
    if sorted_breakpoints:
        log_lines.extend([
            "## 流水线断点分析",
            "",
            "解析每条记录的 trace_steps 字段，找出失败时流水线断在哪一步：",
            "",
            "| 断点步骤 | 含义 | 失败次数 |",
            "|----------|------|----------|",
        ])
        for code, cnt in sorted_breakpoints[:8]:
            desc = _TRACE_STAGE_DESC.get(code, code)
            log_lines.append(f"| {code} | {desc} | {cnt} |")
        log_lines.append("")
        # 常见流水线路径
        if sorted_patterns:
            log_lines.extend([
                "### 常见提取路径",
                "",
                "| 路径 | 次数 |",
                "|------|------|",
            ])
            for trace, cnt in sorted_patterns:
                log_lines.append(f"| {trace} | {cnt} |")
            log_lines.append("")
        # 断点溯源建议
        log_lines.extend(["### 断点溯源", ""])
        for err_type, info in sorted(error_analysis.items(), key=lambda x: x[1]["count"], reverse=True):
            bp_list = info.get("breakpoints", [])
            if not bp_list:
                continue
            bp_str = "; ".join(f"{bp['desc']}({bp['count']}次,{bp['pct']}%)" for bp in bp_list[:3])
            log_lines.append(f"- **{err_type}** → 断在: {bp_str}")
        log_lines.append("")
    # ===== 优化建议（基于分析结果）=====
    log_lines.extend([f"## 优化建议", f""])
    suggestions = []
    # 系统性问题优先建议
    for err_type, info in systematic_errors.items():
        features_str = ", ".join(info["common_features"])
        if err_type == "video_download_failed":
            suggestions.append(f"- **视频下载失败** ({info['count']}次): 建议增大 httpx 超时时间或增加重试机制")
        elif err_type == "ocr_no_time_pattern":
            suggestions.append(f"- **OCR无时间模式** ({info['count']}次, {info['unique_jiras']}个Jira): 建议优化 OCR 正则或增加新的时间匹配模式，共性: {features_str}")
        elif err_type == "12h_ambiguity":
            suggestions.append(f"- **12h歧义** ({info['count']}次): 建议引入 Jira 创建时间等上下文判断 AM/PM")
        elif err_type == "time_no_match_gmlogger":
            suggestions.append(f"- **时间不匹配gmlogger** ({info['count']}次): 建议调整匹配阈值或改进 gmlogger 解析，共性: {features_str}")
        elif err_type == "no_video":
            suggestions.append(f"- **无视频附件** ({info['count']}次): 建议优化标题/评论/描述的文本提取逻辑")
        elif err_type == "gmlogger_missing":
            suggestions.append(f"- **无gmlogger参考** ({info['count']}次): 建议增强无 gmlogger 场景的时间验证")
        elif err_type == "all_sources_empty":
            suggestions.append(f"- **全部来源失败** ({info['count']}次): 需分析这些Jira的附件类型，考虑新增提取来源")
        elif err_type == "user_corrected":
            suggestions.append(f"- **用户修正** ({info['count']}次): 分析修正前后规律，自动调整提取策略")
        else:
            suggestions.append(f"- **{err_type}** ({info['count']}次, 系统性): {features_str}")
    # 顽固问题建议
    if stubborn_errors:
        stubborn_list = ', '.join(list(stubborn_errors.keys())[:3])
        suggestions.append(f"- **顽固失败** ({len(stubborn_errors)}种类型): {stubborn_list}，建议人工检查这些Jira的附件内容")
    if not suggestions:
        suggestions.append("暂无明显优化方向，建议积累更多数据后再分析")
    log_lines.extend(suggestions)
    log_lines.append("")
    os.makedirs(_TIMESTUDY_REPORT_DIR, exist_ok=True)
    log_path = os.path.join(_TIMESTUDY_REPORT_DIR, "optimization_log.md")
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("\n".join(log_lines))
    logger.info("自学习分析完成: %d 条记录, %d 种错误类型, 系统性问题 %d 种, 顽固问题 %d 种",
                total, len(error_counts), len(systematic_errors), len(stubborn_errors))
    return patterns


def _bot_get_trigger_times(bugids: list) -> dict:
    """批量获取触发时间（优先云端缓存，已标记空跳过，新提取结果存入云端+本地）

    提取顺序：视频 OCR（最高优先级）→ 标题 → 评论 → 描述 → 自定义字段
    优先级：云端已有值（含用户手动修正）> 重新提取
    """
    from src.clients import jira_client as _jc
    cloud_times, cloud_keys = _load_cloud_trigger_cache()
    trigger_times = {}
    need_fetch = []
    for bugid in bugids:
        if bugid in cloud_times:
            # 云端已有触发时间，直接使用（包含用户手动修正的值）
            trigger_times[bugid] = cloud_times[bugid]
            _timestudy_record(bugid, cloud_times[bugid], "cloud_cache",
                              ctx={"trace": ["cloud:hit"]})
            continue
        if bugid in cloud_keys:
            # 云端已标记无触发时间（空值），跳过
            continue
        need_fetch.append(bugid)
    if need_fetch:
        logger.info("触发时间: %d 个云端已有, %d 个需新提取", len(bugids) - len(need_fetch), len(need_fetch))
    # 检查诊断缓存：用户在诊断界面修正的触发时间优先使用，避免重新提取
    still_need = []
    for bugid in need_fetch:
        diag = _load_diagnose_cache(bugid)
        if diag and diag.get("correction_time"):
            trigger_times[bugid] = diag["correction_time"]
            logger.info("触发时间: %s 使用诊断缓存修正值 %s", bugid, diag["correction_time"])
            _timestudy_record(bugid, diag["correction_time"], "diag_cache",
                              error_detail="使用用户修正值",
                              ctx={"trace": ["diag:correction"]})
        elif diag and diag.get("suggested_time") and diag.get("verify_status") == "success":
            trigger_times[bugid] = diag["suggested_time"]
            logger.info("触发时间: %s 使用诊断缓存建议值 %s", bugid, diag["suggested_time"])
            _timestudy_record(bugid, diag["suggested_time"], "diag_cache",
                              ctx={"trace": ["diag:suggested"]})
        else:
            still_need.append(bugid)
    if len(still_need) < len(need_fetch):
        logger.info("诊断缓存命中 %d 个，剩余 %d 个需新提取", len(need_fetch) - len(still_need), len(still_need))
    need_fetch = still_need
    for bugid in need_fetch:
        try:
            issue = _jc.fetch_issue(bugid)
            # gmlogger 前置检查：无 gmlogger 附件的 Jira 直接跳过（与批量提取保持一致）
            attachments = (issue.get("fields") or {}).get("attachment") or []
            # 无日志附件前置检查：无压缩包/无.txt/无.log/无logcat → 跳过
            if not _has_log_attachments(attachments):
                logger.info("触发时间: %s 无日志附件，跳过", bugid)
                _timestudy_record(bugid, "", "skipped", error_type="no_log_attachment",
                                  error_detail="无日志附件，前置过滤跳过",
                                  ctx={"trace": ["skip:no_log_attachment"]})
                try:
                    from src.clients import jira_client as _jc
                    _jc.add_comment(bugid, "无日志附件")
                except Exception:
                    pass
                continue
            has_gmlogger = any("gmlogger" in (att.get("filename", "") or "").lower() for att in attachments)
            if not has_gmlogger:
                logger.info("触发时间: %s 无gmlogger附件，跳过", bugid)
                _timestudy_record(bugid, "", "skipped", error_type="no_gmlogger",
                                  error_detail="无gmlogger附件，前置过滤跳过",
                                  ctx={"trace": ["gm:0", "skip:no_gmlogger"]})
                continue
            # 初始化自学习上下文（视频提取前）
            _timestudy_init_ctx(bugid)
            # 提取 jira 创建时间用于自学习分析
            jira_created = (issue.get("fields") or {}).get("created", "") or ""
            _timestudy_update_ctx(bugid, jira_created=jira_created[:19])
            # 视频 OCR 优先级最高
            tt = _diag_extract_time_from_video_simple(issue)
            if tt:
                # 视频提取成功
                _timestudy_trace(bugid, "result:video_hit")
                ctx = _timestudy_get_ctx(bugid)
                source = ctx.get("source", "") or "video_ocr"
                _timestudy_record(bugid, str(tt), source, ctx=ctx)
            else:
                # 视频未提取到，回退到标题/评论/描述/自定义字段
                _timestudy_trace(bugid, "text:try")
                tt = _jc.extract_trigger_time_from_issue(issue)
                ctx = _timestudy_get_ctx(bugid)
                if tt:
                    _timestudy_trace(bugid, "text:hit")
                    _timestudy_record(bugid, str(tt), "text_fallback",
                                      error_type="no_video" if ctx.get("error_type") == "no_video" else "video_failed_text_fallback",
                                      error_detail=f"视频提取失败({ctx.get('error_type','')})→文本回退成功",
                                      ctx=ctx)
                else:
                    _timestudy_trace(bugid, "text:empty")
                    _timestudy_record(bugid, "", "empty",
                                      error_type=ctx.get("error_type") or "all_sources_empty",
                                      error_detail=ctx.get("error_detail") or "所有来源均未提取到触发时间",
                                      ctx=ctx)
            if tt:
                trigger_times[bugid] = str(tt)
            try:
                _save_trigger_time_to_cloud(bugid, str(tt) if tt else "", source="机器人提取")
            except Exception as save_e:
                logger.warning("云端保存触发时间失败 %s（不影响流程）: %s", bugid, save_e)
        except Exception as e:
            logger.warning("机器人提取触发时间失败 %s: %s", bugid, e)
            _timestudy_record(bugid, "", "error", error_type="fetch_failed", error_detail=str(e)[:200],
                              ctx={"trace": ["fetch:fail"]})
    return trigger_times


def _bot_extract_trigger_times(chat_id: str, bugids: list):
    """功能6.2后台执行：提取触发时间并汇报结果"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)  # 重置取消标记
    try:
        trigger_times = _bot_get_trigger_times(bugids)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        has_time = sum(1 for b in bugids if b in trigger_times)
        no_time = len(bugids) - has_time
        lines = [f"触发时间提取完成：共 {len(bugids)} 个",
                 f"✅ 有触发时间: {has_time} 个",
                 f"❌ 无触发时间: {no_time} 个", ""]
        for bugid in bugids:
            tt = trigger_times.get(bugid)
            if tt:
                lines.append(f"  {bugid}: {tt}")
            else:
                lines.append(f"  {bugid}: 未提取到")
        # 分批发送（防止消息过长）
        for i in range(0, len(lines), 15):
            feishu_client.send_bot_message(chat_id, "\n".join(lines[i:i+15]))
    except Exception as e:
        logger.error("功能6.2执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"触发时间提取失败: {e}")


def _bot_trigger_and_reply(chat_id: str, bugids: list, trigger_times: dict, realtime: bool = True,
                          exec_mode: str = "pc", batch_id: str = None) -> tuple:
    """逐个触发 AI 日志分析，支持PC/线上模式切换"""
    from src.clients import feishu_client
    from src.clients.base import http_post
    cfg = load_config()["ai_log_api"]
    success = 0
    lines = []
    results = []
    batch_start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for bugid in bugids:
        # 检查是否被用户取消
        if _is_cancelled(chat_id):
            lines.append(f"⊘ 任务已被用户取消，剩余 {len(bugids) - bugids.index(bugid)} 条未执行")
            break
        exec_time = trigger_times.get(bugid)
        if not exec_time:
            line = f"✗ Jira号 {bugid} 跳过（无触发时间）"
            results.append({"jira号": bugid, "执行结果": "失败", "报告长度": 0, "备注": "无触发时间", "触发时间": "", "执行时间": batch_start_time, "分析执行时间": batch_start_time})
            if realtime:
                feishu_client.send_bot_message(chat_id, line)
            else:
                lines.append(line)
            continue
        try:
            if exec_mode == "online":
                payload = _build_prod_ai_payload(bugid, exec_time, batch_id=batch_id)
                resp = http_post(_get_prod_ai_url(), payload, timeout=_get_prod_ai_cfg()["timeout"])
            else:
                payload = {cfg["bugid_field"]: bugid}
                if cfg.get("trigger_time_field"):
                    payload[cfg["trigger_time_field"]] = exec_time
                resp = http_post(cfg["url"], payload, timeout=int(cfg.get("timeout", 60)))
            resp_code = resp.get("code") if isinstance(resp, dict) else None
            resp_msg = str(resp.get("msg", "")) if isinstance(resp, dict) else ""
            ok = (resp_code == 200 or resp_code == 0 or resp_code == "200")
            if ok and exec_mode == "pc":
                ok = any(kw in resp_msg for kw in ["分析任务已启动", "后台处理", "正在分析"])
            if ok:
                success += 1
                line = f"✓ Jira号 {bugid} 执行成功（触发时间：{exec_time}）"
                results.append({"jira号": bugid, "执行结果": "成功", "报告长度": 0, "备注": resp_msg[:200], "触发时间": exec_time, "执行时间": batch_start_time, "分析执行时间": batch_start_time})
            else:
                line = f"✗ Jira号 {bugid} 执行失败（接口返回：{resp_msg[:100]}）"
                results.append({"jira号": bugid, "执行结果": "失败", "报告长度": 0, "备注": resp_msg[:150], "触发时间": exec_time, "执行时间": batch_start_time, "分析执行时间": batch_start_time})
        except Exception as e:
            logger.warning("机器人触发 AI 分析失败 %s: %s", bugid, e)
            line = f"✗ Jira号 {bugid} 执行失败（异常：{str(e)[:100]}）"
            results.append({"jira号": bugid, "执行结果": "失败", "报告长度": 0, "备注": str(e)[:200], "触发时间": exec_time, "执行时间": batch_start_time, "分析执行时间": batch_start_time})
        if realtime:
            feishu_client.send_bot_message(chat_id, line)
        else:
            lines.append(line)
    return success, lines, results


def _bot_daily_broadcast(chat_id: str, date_str: str, is_scheduled: bool) -> bool:
    """昨日结论播报执行函数（单次和定时共用），自动扩展到后续非工作日

    :return: 是否成功发出播报（用于写跨机器播报状态）
    """
    from src.clients import feishu_client
    from src.services import broadcast_state
    sent_ok = False
    # 登记本机执行标记：避免调度器在播报期间重复抢占同一 (群, 日期)
    broadcast_state.mark_local_claim(chat_id, date_str)
    try:
        # 计算日期范围用于展示
        report_dates = _get_report_date_range(date_str)
        date_label = f"{report_dates[0]} ~ {report_dates[-1]}" if len(report_dates) > 1 else date_str
        if not is_scheduled:
            ok = feishu_client.send_bot_message(chat_id, f"正在生成 {date_label} 每日结论...")
            if not ok:
                _auto_disable_daily_broadcast(chat_id)
                return False
        report = _generate_daily_report(date_str, local_only=not is_scheduled)
        # 手动触发时，如果本机没有数据，回退到全量统计
        if not is_scheduled and report.get("total", 0) == 0:
            logger.info("手动播报：本机无数据，回退全量统计(%s)", date_str)
            report = _generate_daily_report(date_str, local_only=False)
        # 先上传云端，拿到文档 URL 后再发消息
        cloud_url = _upload_daily_report_to_cloud(report, date_str)
        if cloud_url:
            logger.info("昨日结论已上传: %s", cloud_url)
        # 统计表同步始终用全量数据（非本机统计）
        if not is_scheduled:
            full_report = _generate_daily_report(date_str, local_only=False)
            _sync_daily_stats_to_bitable(full_report, date_str)
        else:
            _sync_daily_stats_to_bitable(report, date_str)
        msg = _format_daily_report_msg(report, date_str, cloud_url=cloud_url)
        ok = feishu_client.send_bot_message(chat_id, msg)
        if not ok:
            _auto_disable_daily_broadcast(chat_id)
            return False
        sent_ok = True
        # 保存到本地 CSV
        doc_dir = get_path("doc_dir")
        day_dir = os.path.join(doc_dir, date_str)
        os.makedirs(day_dir, exist_ok=True)
        daily_path = os.path.join(day_dir, f"{date_str}_daily_report.csv")
        import csv as _csv
        fieldnames = ["jira号", "执行结果", "触发时间", "执行时间", "分析耗时", "分析结果", "备注"]
        with open(daily_path, "w", newline="", encoding="utf-8-sig") as f:
            w = _csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for r in report["rows"]:
                w.writerow({col: r.get(col, "") for col in fieldnames})
    except Exception as e:
        logger.error("昨日结论播报失败: %s", e)
        try:
            feishu_client.send_bot_message(chat_id, f"工作日结论播报失败: {str(e)[:200]}")
        except Exception:
            pass
    finally:
        # 无论成功失败都清除本机执行标记，否则后续会被误判为「本机正在执行」而永远跳过
        broadcast_state.clear_local_claim(chat_id, date_str)
        # 跨机器播报状态：成功/失败都落一条，其他机器据此跳过同一天
        try:
            broadcast_state.record_result(chat_id, date_str, sent_ok,
                                          "定时" if is_scheduled else "手动")
        except Exception as e:
            logger.warning("写入播报状态失败: %s", e)
        _clear_running_task(chat_id)
    return sent_ok


def _bot_weekly_broadcast(chat_id: str, date_str: str):
    """每周汇总播报执行函数"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    try:
        week_info = _get_week_dates(date_str)
        feishu_client.send_bot_message(chat_id,
            f"正在生成 {week_info['week_label']} 每周汇总...")
        report = _generate_weekly_report(date_str, chat_id=chat_id)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        cloud_url = _upload_weekly_report_to_cloud(report, date_str)
        if cloud_url:
            logger.info("每周汇总已上传: %s", cloud_url)
        msg = _format_weekly_report_msg(report, date_str, cloud_url=cloud_url)
        feishu_client.send_bot_message(chat_id, msg)
    except Exception as e:
        logger.error("每周汇总播报失败: %s", e)
        try:
            feishu_client.send_bot_message(chat_id, f"每周汇总失败: {str(e)[:200]}")
        except Exception:
            pass
    finally:
        _clear_running_task(chat_id)


def _try_acquire_broadcast_lock(chat_id: str, date_str: str, time_str: str) -> bool:
    """文件锁：确保多进程/多实例下同一播报只执行一次"""
    lock_dir = os.path.join(PROJECT_ROOT, "data", "broadcast_locks")
    os.makedirs(lock_dir, exist_ok=True)
    lock_file = os.path.join(lock_dir, f"{chat_id}_{date_str}_{time_str}.lock")
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def _cleanup_broadcast_locks():
    """清理 7 天前的播报锁文件"""
    lock_dir = os.path.join(PROJECT_ROOT, "data", "broadcast_locks")
    if not os.path.isdir(lock_dir):
        return
    cutoff = datetime.now().timestamp() - 7 * 86400
    for f in os.listdir(lock_dir):
        fp = os.path.join(lock_dir, f)
        try:
            if os.path.getmtime(fp) < cutoff:
                os.remove(fp)
        except Exception:
            pass


def _hhmm_to_minutes(value: str) -> int:
    """把 'H:MM'/'HH:MM' 转成一天中的分钟数，非法返回 -1（用于避免字符串比较的坑）"""
    try:
        hh, mm = str(value).strip().replace("：", ":").split(":")
        minutes = int(hh) * 60 + int(mm)
        return minutes if 0 <= minutes < 24 * 60 else -1
    except (ValueError, AttributeError):
        return -1


def _daily_scheduler_loop():
    """定时调度器：每30秒检查是否有群聊需要播报（使用中国法定工作日，播报前一工作日数据）

    触发条件改为「当前时间 ≥ 设定时间 且 今天还没播过」：
    - 进程被长任务卡住几十秒、或某次 30 秒轮询恰好错过整分钟，都能在下一个周期补上
    - 服务重启后如果当天还没播过，会立即补播（不会重复播）
    """
    from src.services import broadcast_state
    logger.info("昨日播报调度器已启动")
    while not _daily_scheduler_stop.is_set():
        try:
            cfg = _load_daily_broadcast_config()
            now = datetime.now()
            cur_time = now.strftime("%H:%M")
            cur_date = now.strftime("%Y-%m-%d")
            if _is_chinese_workday(now):
                now_min = now.hour * 60 + now.minute
                for chat_id, chat_cfg in cfg.items():
                    if not chat_cfg.get("enabled"):
                        continue
                    report_time = chat_cfg.get("report_time", "17:50")
                    target_min = _hhmm_to_minutes(report_time)
                    if target_min < 0 or now_min < target_min:
                        continue
                    # 本地 last_run_date 只作参考：云端 claim 才可靠判断是否真的播报成功。
                    # 如果继续用本地日期直接跳过，别的机器抢到 claim 后中途重启会永远没人补播。
                    # 播报前一工作日的数据
                    prev_workday = _get_prev_chinese_workday(now)
                    if (chat_id, prev_workday) in _broadcast_done_cache:
                        continue
                    # 跨机器共享状态：别的机器已成功播报过这个报告日期就跳过，避免重复播报
                    claim_state, claim_rec = broadcast_state.claim(chat_id, prev_workday, cur_time)
                    if claim_state == "exists":
                        # 查询已有记录的状态，补充日志便于排查
                        try:
                            state_info = broadcast_state.get_state(chat_id, prev_workday)
                            _exist_status = state_info.get("status", "unknown")
                            _exist_machine = state_info.get("machine", "unknown")
                        except Exception:
                            _exist_status, _exist_machine = "unknown", "unknown"
                        if _exist_status == "success":
                            _broadcast_done_cache.add((chat_id, prev_workday))
                            chat_cfg["last_run_date"] = cur_date  # 云端确认成功后才本地记账
                            try:
                                _save_daily_broadcast_config(cfg)
                            except Exception:
                                pass
                            logger.info("跳过昨日播报(%s): chat=%s 已成功播报(machine=%s)",
                                        prev_workday, chat_id[:12], _exist_machine)
                        else:
                            # claiming 未成功/失败待接管：不写本地已播报，等 claim 过期后接管
                            logger.info("暂不播报昨日(%s): chat=%s 云端状态=%s(machine=%s)，等待接管",
                                        prev_workday, chat_id[:12], _exist_status, _exist_machine)
                        continue
                    if claim_state == "unavailable":
                        # 云端不可用：本地今天已成功播报过才跳过，否则回退本地文件锁
                        if chat_cfg.get("last_run_date") == cur_date:
                            continue
                        if not _try_acquire_broadcast_lock(chat_id, cur_date, cur_time):
                            continue
                    logger.info("触发昨日播报(%s): chat=%s, 当前=%s, 播报日期=%s, 设定=%s, 状态=%s",
                                "准点" if now_min == target_min else "补播",
                                chat_id[:12], cur_date, prev_workday, report_time, claim_state)
                    chat_cfg["last_run_date"] = cur_date  # 先记账，避免失败后每 30 秒重试造成刷屏
                    try:
                        if _bot_daily_broadcast(chat_id, prev_workday, True):
                            _broadcast_done_cache.add((chat_id, prev_workday))
                    except Exception as e:
                        logger.error("定时播报执行失败: %s", e)
                    try:
                        _save_daily_broadcast_config(cfg)
                    except Exception as e:
                        logger.warning("记录播报日期失败: %s", e)
            # 定期清理旧锁文件
            if cur_time == "00:00":
                _cleanup_broadcast_locks()
        except Exception as e:
            logger.warning("昨日播报调度器异常: %s", e)
        _daily_scheduler_stop.wait(30)  # 每30秒检查一次，确保不错过整分钟
    logger.info("昨日播报调度器已停止")


def _restart_daily_scheduler():
    """重启每日播报调度器线程（等待旧线程退出后再启新线程，防止重复触发）"""
    global _daily_scheduler_thread, _daily_scheduler_stop
    import threading
    # 停止旧的并等待退出
    old_thread = _daily_scheduler_thread
    if _daily_scheduler_stop:
        _daily_scheduler_stop.set()
    if old_thread and old_thread.is_alive():
        old_thread.join(timeout=5)  # 最多等待 5 秒
    _daily_scheduler_stop = threading.Event()
    _daily_scheduler_thread = threading.Thread(
        target=_daily_scheduler_loop, name="daily-broadcast-scheduler", daemon=True)
    _daily_scheduler_thread.start()


# 服务启动时自动启动调度器（如果有已开启的群聊）
def _init_daily_scheduler():
    """服务启动时初始化每日播报调度器"""
    cfg = _load_daily_broadcast_config()
    has_enabled = any(v.get("enabled") for v in cfg.values())
    if has_enabled:
        _restart_daily_scheduler()
        logger.info("昨日播报调度器已初始化（%d 个群聊已开启）",
                   sum(1 for v in cfg.values() if v.get("enabled")))


# ── 每日待执行播报调度器（工作日9:00） ──
_morning_briefing_stop = threading.Event()
_morning_briefing_thread = None


def _morning_briefing(chat_id: str) -> bool:
    """每日待执行播报：查询待执行Bug + 统计昨日执行失败数量

    :return: 是否成功发送
    """
    from src.clients import feishu_client, jira_client
    from src.clients.base import http_get

    try:
        # 1. 获取配置（使用 unanalyzed 的 JQL 预设，如 JQL2=昨日新增Bug）
        bot_cfg = load_config().get("feishu_bot", {})
        jql_preset = bot_cfg.get("morning_briefing_jql", "JQL2")  # 默认用 JQL2 (昨日新增Bug)
        jqls_presets = _get_unanalyzed_jql_presets()

        # 查找对应的 JQL
        jql = ""
        jql_label = jql_preset
        if jql_preset in jqls_presets:
            jql_label, jql = jqls_presets[jql_preset]

        if not jql:
            logger.warning("待执行播报: 未找到 JQL 配置 %s", jql_preset)
            return False

        # 2. 查询待执行 Bug（与 unanalyzed_bugs 相同的逻辑，筛选无AI初步分析的）
        cfg = load_config()["jira_api"]
        headers, auth = {}, None
        token = cfg.get("token", "")
        if token:
            auth_type = cfg.get("auth_type", "bearer").lower()
            if auth_type == "bearer":
                headers["Authorization"] = f"Bearer {token}"
            elif cfg.get("username"):
                auth = (cfg["username"], token)
        search_url = cfg["url"].rsplit("/issue", 1)[0] + "/search"
        fields = "summary,status,created," + _AI_INIT_FIELD_ID

        result = jira_client.http_get(search_url, params={
            "jql": jql, "maxResults": 1000, "startAt": 0, "fields": fields
        }, timeout=cfg.get("timeout", 30), auth=auth, headers=headers)
        issues = result.get("issues", [])

        # 筛选待执行（无AI初步分析的）
        pending_bugs = []
        for iss in issues:
            f = iss.get("fields") or {}
            val = f.get(_AI_INIT_FIELD_ID)
            has_val = bool(val and str(val).strip() and str(val).strip().lower() not in ("none", "null"))
            if not has_val:
                pending_bugs.append(iss.get("key", ""))

        # 3. 统计昨日执行失败的 Bug（用多维表格 filter 查询）
        yesterday = _get_prev_chinese_workday(datetime.now())
        failed_yesterday = {}  # {jira_no: 人工审核结果}
        try:
            from src.api.routes.shared import bitable_text as _bt
            bt_cfg = load_config().get("feishu_bitable", {})
            bugid_field = bt_cfg.get("bugid_field", "jira号")
            app_token = bt_cfg.get("app_token", "")
            table_id = bt_cfg.get("table_id", "")
            # 筛选：分析结果=失败，然后在 Python 中过滤昨日日期
            filter_expr = 'CurrentValue.[分析结果] = "失败"'
            records = feishu_client.list_bitable_records(
                app_token, table_id, filter_expr=filter_expr, timeout=60)
            for rec in records:
                fields = rec.get("fields", {})
                version = _bt(fields.get("版本号", ""))
                if is_chinese_version(version):
                    continue
                done_time = _bt(fields.get("分析开始时间", ""))
                if not done_time or not done_time.startswith(yesterday):
                    continue
                jira_no = _bt(fields.get(bugid_field, ""))
                if jira_no:
                    human_review = _bt(fields.get("人工审核结果", "")) or "未审核"
                    failed_yesterday[jira_no] = human_review
            logger.info("待执行播报: 昨日(%s)失败记录 %d 条", yesterday, len(failed_yesterday))
        except Exception as e:
            logger.warning("待执行播报: 多维表格查询失败: %s", e)

        # 4. 计算交集：昨日执行失败且今天仍待执行的
        still_pending_failed = [b for b in pending_bugs if b in failed_yesterday]

        # 5. 发送播报
        msg_lines = [
            f"📊 每日待执行播报 ({datetime.now().strftime('%m-%d')} {datetime.now().strftime('%A')[:3]})",
            "",
            f"📋 待执行总数: {len(pending_bugs)} 条",
            f"📋 查询范围: {jql_label}",
            "",
            f"❗ 昨日失败总数: {len(failed_yesterday)} 条",
        ]
        # 昨日失败明细表格（时间问题排前，其他按分类聚合）
        if failed_yesterday:
            msg_lines.append("")
            msg_lines.append("📝 昨日失败明细:")
            # 按人工审核结果分类排序：时间问题优先，其他按分类聚合
            def _sort_key(item):
                review = item[1]
                is_time = "时间" in review
                return (0 if is_time else 1, review, item[0])
            sorted_items = sorted(failed_yesterday.items(), key=_sort_key)
            for i, (jira_no, review) in enumerate(sorted_items, 1):
                msg_lines.append(f"  {i}. {jira_no} | {review}")

        ok = feishu_client.send_bot_message(chat_id, "\n".join(msg_lines))
        if ok:
            logger.info("待执行播报已发送: chat=%s, 待执行=%d, 昨日失败=%d",
                       chat_id[:12], len(pending_bugs), len(failed_yesterday))
        return ok

    except Exception as e:
        logger.error("待执行播报失败: %s", e, exc_info=True)
        return False


def _morning_briefing_scheduler_loop():
    """每日待执行播报调度器：工作日9:00触发，原子文件锁保证多台机器只有一台发送"""
    logger.info("待执行播报调度器已启动")
    while not _morning_briefing_stop.is_set():
        try:
            bot_cfg = load_config().get("feishu_bot", {})
            if not bot_cfg.get("morning_briefing_enabled", False):
                _morning_briefing_stop.wait(60)
                continue

            now = datetime.now()
            cur_date = now.strftime("%Y-%m-%d")
            cur_time = now.strftime("%H:%M")

            # 检查是否工作日 + 是否到达播报时间
            if _is_chinese_workday(now) and cur_time >= "09:00":
                # 用原子文件创建作为分布式锁，确保多台机器只有一台发送
                os.makedirs(_UNANALYZED_DIR, exist_ok=True)
                state_file = os.path.join(_UNANALYZED_DIR, f".morning_briefing_{cur_date}")
                try:
                    fd = os.open(state_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, cur_time.encode())
                    os.close(fd)
                except FileExistsError:
                    # 其他机器已抢到了，今天不再发送
                    _morning_briefing_stop.wait(60)
                    continue

                # 获取配置的群聊
                chat_id = bot_cfg.get("morning_briefing_chat_id", "")
                if not chat_id:
                    logger.warning("待执行播报: 未配置 morning_briefing_chat_id")
                    _morning_briefing_stop.wait(60)
                    continue

                # 跨机器幂等：同一群、同一天只允许一台机器发送
                claim_state, claim_id = "unavailable", ""
                try:
                    from src.services import broadcast_state
                    claim_state, claim_id = broadcast_state.claim(
                        chat_id, f"morning:{cur_date}", cur_time)
                except Exception as e:
                    logger.warning("待执行播报: 云端抢占失败，回退本地锁: %s", e)
                if claim_state == "exists":
                    logger.info("跳过待执行播报(%s): chat=%s 已由其他机器发送",
                                cur_date, chat_id[:12])
                    _morning_briefing_stop.wait(60)
                    continue

                # 执行播报
                logger.info("触发待执行播报: chat=%s, date=%s, claim=%s",
                            chat_id[:12], cur_date, claim_state)
                sent = _morning_briefing(chat_id)
                if claim_id:
                    try:
                        broadcast_state.finish(claim_id, bool(sent), "morning briefing")
                    except Exception as e:
                        logger.warning("待执行播报: 写入播报状态失败: %s", e)

        except Exception as e:
            logger.warning("待执行播报调度器异常: %s", e)

        _morning_briefing_stop.wait(30)  # 每30秒检查一次
    logger.info("待执行播报调度器已停止")


def _init_morning_briefing_scheduler():
    """服务启动时初始化每日待执行播报调度器"""
    global _morning_briefing_thread
    bot_cfg = load_config().get("feishu_bot", {})
    if bot_cfg.get("morning_briefing_enabled", False):
        _morning_briefing_stop.clear()
        _morning_briefing_thread = threading.Thread(
            target=_morning_briefing_scheduler_loop,
            name="morning-briefing-scheduler",
            daemon=True
        )
        _morning_briefing_thread.start()
        logger.info("待执行播报调度器已初始化")


# ── 数据看板定时刷新（每天 00:05 / 12:05，两个半天各一次） ──
_dashboard_refresh_stop = threading.Event()
_dashboard_refresh_thread = None


def _dashboard_refresh_slot(now: datetime) -> tuple:
    """返回 (slot, 本半天应刷新时间)。"""
    if now.hour < 12:
        return "am", "00:05"
    return "pm", "12:05"


def _dashboard_refresh_once():
    """刷新当天数据看板；云端 claim 保证多台机器同一半天只刷新一次。"""
    now = datetime.now()
    slot, target = _dashboard_refresh_slot(now)
    if now.strftime("%H:%M") < target:
        return
    date_str = now.strftime("%Y-%m-%d")
    key = f"dashboard:{date_str}:{slot}"

    # 本机文件锁，避免同一台机器多进程重复刷新
    lock_dir = os.path.join(PROJECT_ROOT, "data")
    os.makedirs(lock_dir, exist_ok=True)
    lock_file = os.path.join(lock_dir, f".dashboard_refresh_{date_str}_{slot}")
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, now.strftime("%H:%M").encode())
        os.close(fd)
    except FileExistsError:
        return

    claim_id = ""
    try:
        from src.services import broadcast_state
        state, claim_id = broadcast_state.claim("dashboard", key, now.strftime("%H:%M"))
        if state == "exists":
            logger.info("跳过数据看板刷新(%s): 已由其他机器完成", key)
            return
        logger.info("开始刷新数据看板(%s): claim=%s", key, state)
    except Exception as e:
        logger.warning("数据看板刷新云端抢占失败，使用本机锁: %s", e)

    ok = False
    try:
        from src.api.routes.report import _dashboard_data_sync
        data = _dashboard_data_sync(date_str, force=True)
        ok = bool(data)
        logger.info("数据看板刷新完成(%s): %s", key, "成功" if ok else "无数据")
    except Exception as e:
        logger.error("数据看板刷新失败(%s): %s", key, e, exc_info=True)
    finally:
        if claim_id:
            try:
                from src.services import broadcast_state
                broadcast_state.finish(claim_id, ok, "dashboard refresh")
            except Exception:
                pass


def _dashboard_refresh_scheduler_loop():
    logger.info("数据看板刷新调度器已启动（每天 00:05 / 12:05）")
    while not _dashboard_refresh_stop.is_set():
        try:
            _dashboard_refresh_once()
        except Exception as e:
            logger.warning("数据看板刷新调度器异常: %s", e)
        _dashboard_refresh_stop.wait(30)
    logger.info("数据看板刷新调度器已停止")


def _init_dashboard_refresh_scheduler():
    global _dashboard_refresh_thread
    _dashboard_refresh_stop.clear()
    _dashboard_refresh_thread = threading.Thread(
        target=_dashboard_refresh_scheduler_loop,
        name="dashboard-refresh-scheduler",
        daemon=True,
    )
    _dashboard_refresh_thread.start()



_regression_refresh_thread = None
_regression_refresh_stop = threading.Event()
_regression_last_attempt_date = ""


def _regression_data_refresh_once(day_str: str) -> dict:
    """执行一次回归数据更新（仅线上）：
    1) 删除失败后又成功的多余失败记录
    2) 多次失败：把最后一次人工审核结果补到最新记录，然后只保留最新一条
    """
    import httpx

    port = os.environ.get("WEB_PORT", "8060")
    base = f"http://127.0.0.1:{port}"
    start = "2026-10-01 00:00:00"
    end = f"{day_str} 16:30:00"
    source = "parseFullTicket"
    result = {"deleted_failed_after_success": 0, "copied_review": 0, "deleted_old": 0, "groups": 0}

    with httpx.Client(timeout=300.0, follow_redirects=True) as client:
        def _post(path: str, payload: dict) -> dict:
            r = client.post(base + path, json=payload)
            r.raise_for_status()
            return r.json()

        # 1) 失败后又成功：删除多余失败
        res = _post("/api/test/data_cleanup_preview",
                    {"start": start, "end": end, "source": source})
        rows = (res.get("data") or {}).get("rows") or []
        ids = [str(r.get("record_id") or "") for r in rows if r.get("record_id")]
        if ids:
            _post("/api/test/data_cleanup_delete", {"record_ids": ids})
            result["deleted_failed_after_success"] = len(ids)
            logger.info("回归数据更新：失败后又成功，删除多余失败 %d 条", len(ids))

        # 2) 多次失败：补最新人工审核结果 + 删除旧记录
        res = _post("/api/test/data_multi_errors_query",
                    {"start": start, "end": end, "source": source})
        groups = (res.get("data") or {}).get("groups") or []
        result["groups"] = len(groups)
        for g in groups:
            recs = g.get("records") or []
            if len(recs) < 2:
                continue
            latest = recs[0]
            if not (latest.get("人工审核结果") or "").strip():
                # 找同错误分类的最后一次人工审核结果
                review = ""
                for r in recs[1:]:
                    if (r.get("人工审核结果") or "").strip() and \
                            (r.get("错误分类") or "") == (latest.get("错误分类") or ""):
                        review = r.get("人工审核结果") or ""
                        break
                if review:
                    _post("/api/test/data_multi_errors_copy_review",
                          {"record_id": latest.get("record_id"), "review": review})
                    latest["人工审核结果"] = review
                    result["copied_review"] += 1
            old_ids = [str(r.get("record_id") or "") for r in recs[1:] if r.get("record_id")]
            if old_ids:
                _post("/api/test/data_multi_errors_delete_old", {"record_ids": old_ids})
                result["deleted_old"] += len(old_ids)
                logger.info("回归数据更新：%s 删除旧记录 %d 条", g.get("jira"), len(old_ids))

    logger.info("回归数据更新完成: %s", result)
    return result


def _regression_refresh_scheduler_loop():
    """每天 16:30 执行一次回归数据更新；多机器通过播报状态表抢占。"""
    from src.services import broadcast_state
    global _regression_last_attempt_date
    while not _regression_refresh_stop.is_set():
        try:
            now = datetime.now()
            if now.hour * 60 + now.minute < 16 * 60 + 30:
                _regression_refresh_stop.wait(30)
                continue
            day = now.strftime("%Y-%m-%d")
            if _regression_last_attempt_date == day:
                _regression_refresh_stop.wait(60)
                continue
            state, rid = broadcast_state.claim("__regression_daily_refresh__", day,
                                               now.strftime("%H:%M"))
            if state == "exists":
                _regression_last_attempt_date = day
                _regression_refresh_stop.wait(60)
                continue
            if state == "unavailable":
                logger.warning("回归数据更新：云端抢占不可用，等待重试")
                _regression_refresh_stop.wait(60)
                continue
            _regression_last_attempt_date = day
            ok = False
            try:
                logger.info("回归数据更新：本机获得 %s 执行权", day)
                _regression_data_refresh_once(day)
                ok = True
            except Exception as e:
                logger.warning("回归数据更新失败: %s", e, exc_info=True)
            finally:
                if rid:
                    try:
                        broadcast_state.finish(rid, ok, "回归数据更新成功" if ok else "回归数据更新失败")
                    except Exception:
                        pass
            _regression_refresh_stop.wait(120)
        except Exception as e:
            logger.warning("回归数据更新调度异常: %s", e)
            _regression_refresh_stop.wait(60)


def _init_regression_refresh_scheduler():
    global _regression_refresh_thread
    _regression_refresh_stop.clear()
    _regression_refresh_thread = threading.Thread(
        target=_regression_refresh_scheduler_loop,
        name="regression-refresh-scheduler",
        daemon=True,
    )
    _regression_refresh_thread.start()


def _bot_run_single_execute(chat_id: str, bugids: list, exec_mode: str = "pc"):
    """功能6.2后台执行：提取触发时间→根据执行模式调用对应接口

    exec_mode: 'pc' 调用PC接口，'online' 调用线上接口。
    支持「退出」中断。
    """
    from src.clients import feishu_client
    from src.clients.base import http_post
    _reset_cancel_event(chat_id)
    try:
        mode_label = "线上" if exec_mode == "online" else "PC"
        try:
            _batch_id = _next_prod_batch_id() if exec_mode == "online" else None
        except Exception as e:
            logger.error("批次号分配失败: %s", e)
            feishu_client.send_bot_message(chat_id, f"批次号分配失败: {str(e)[:200]}")
            return
        # 步骤1：提取触发时间
        feishu_client.send_bot_message(chat_id, f"步骤1/2：提取触发时间（{len(bugids)} 个）...")
        trigger_times = _bot_get_trigger_times(bugids)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        has_time = sum(1 for b in bugids if b in trigger_times)
        feishu_client.send_bot_message(chat_id, f"提取完成: {has_time}/{len(bugids)} 有触发时间")
        # 仅执行有触发时间的记录
        run_bugids = [b for b in bugids if b in trigger_times]
        if not run_bugids:
            feishu_client.send_bot_message(chat_id, "所有 Jira 号均无触发时间，无法执行")
            return
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        # 步骤2：执行
        feishu_client.send_bot_message(chat_id, f"步骤2/2：{mode_label}执行 {len(run_bugids)} 条...")
        success = 0
        lines = []
        results = []
        batch_start = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for bugid in run_bugids:
            if _is_cancelled(chat_id):
                lines.append(f"⊘ 任务已被用户取消，剩余 {len(run_bugids) - run_bugids.index(bugid)} 条未执行")
                break
            exec_time = trigger_times.get(bugid)
            try:
                if exec_mode == "online":
                    payload = _build_prod_ai_payload(bugid, exec_time, batch_id=_batch_id)
                    resp = http_post(_get_prod_ai_url(), payload, timeout=_get_prod_ai_cfg()["timeout"])
                else:
                    cfg = load_config()["ai_log_api"]
                    payload = {cfg["bugid_field"]: bugid}
                    if cfg.get("trigger_time_field"):
                        payload[cfg["trigger_time_field"]] = exec_time
                    resp = http_post(cfg["url"], payload, timeout=int(cfg.get("timeout", 60)))
                resp_code = resp.get("code") if isinstance(resp, dict) else None
                resp_msg = str(resp.get("msg", "")) if isinstance(resp, dict) else str(resp)[:200]
                is_ok = (resp_code == 200 or resp_code == 0 or resp_code == "200")
                if is_ok:
                    success += 1
                    line = f"✓ {bugid} 执行成功（{exec_time}）"
                else:
                    line = f"✗ {bugid} 执行失败（{resp_msg[:100]}）"
                results.append({"jira号": bugid, "执行结果": "成功" if is_ok else "失败", "报告长度": 0,
                                "备注": resp_msg[:200], "触发时间": exec_time, "执行时间": batch_start,
                                "分析执行时间": batch_start})
            except Exception as e:
                line = f"✗ {bugid} 执行异常：{str(e)[:100]}"
                results.append({"jira号": bugid, "执行结果": "失败", "报告长度": 0,
                                "备注": str(e)[:200], "触发时间": exec_time, "执行时间": batch_start,
                                "分析执行时间": batch_start})
            lines.append(line)
        if _is_cancelled(chat_id):
            return
        # 保存执行记录
        try:
            _save_bot_execution_results(results, batch_name=f"single_{exec_mode}_{datetime.now().strftime('%H%M%S')}",
                                        batch_id=_batch_id)
        except Exception as e:
            logger.warning("机器人单个执行结果保存失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"批量执行{len(run_bugids)}个，成功{success}个，失败{len(run_bugids)-success}个，均在分析中。")
    finally:
        _clear_running_task(chat_id)


def _bot_run_ai_analysis(chat_id: str, bugids: list):
    """功能6.1后台执行：获取触发时间后用 Jira 号逐个触发 AI 分析并即时回复结果"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)  # 重置取消标记
    trigger_times = _bot_get_trigger_times(bugids)
    if _is_cancelled(chat_id):
        feishu_client.send_bot_message(chat_id, "任务已被用户取消")
        return
    success, _, results = _bot_trigger_and_reply(chat_id, bugids, trigger_times)
    if _is_cancelled(chat_id):
        return  # 已被取消，不再发送结果
    # 保存本地记录
    try:
        _save_bot_execution_results(results, batch_name=f"bot_{datetime.now().strftime('%H%M%S')}")
    except Exception as e:
        logger.warning("机器人执行结果保存本地失败: %s", e)
    feishu_client.send_bot_message(chat_id, f"全部执行完成：成功 {success}/{len(bugids)}")


def _bot_run_batch_ai(chat_id: str, jql_key: str, count: int, exec_mode: str = "pc",
                      filters: dict = None, batch_meta: dict = None):
    """功能6.1.1后台执行：JQL搜索→过滤→优先缓存抽样→提取时间→执行"""
    from src.clients import feishu_client
    from src.clients import jira_client as _jc
    from src.clients.base import http_post
    _reset_cancel_event(chat_id)
    try:
        _batch_id = _next_prod_batch_id() if exec_mode == "online" else None
    except Exception as e:
        logger.error("批次号分配失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"批次号分配失败: {str(e)[:200]}")
        _clear_running_task(chat_id)
        return
    try:
        jql_presets = _get_jql_presets()
        preset = jql_presets.get(jql_key)
        if not preset:
            feishu_client.send_bot_message(chat_id, f"未找到 JQL 编号 {jql_key}")
            return
        label, jql = preset
        mode_label = "线上" if exec_mode == "online" else "PC"
        # 步骤1：JQL搜索
        feishu_client.send_bot_message(chat_id, f"步骤1/5：JQL搜索 [{jql_key}({label})]...")
        try:
            issues = _jc.search_issues(jql, max_results=3500)
            candidates = [(i.get("key") or "").strip() for i in issues if "VCU" in (i.get("key") or "").upper()]
        except Exception as e:
            logger.warning("机器人 JQL 搜索失败: %s", e)
            feishu_client.send_bot_message(chat_id, f"JQL 搜索失败：{str(e)[:150]}")
            return
        if not candidates:
            feishu_client.send_bot_message(chat_id, "JQL 搜索无 VCU 结果，请检查 JQL 条件")
            return
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        # 步骤2：多维表格去重过滤
        feishu_client.send_bot_message(chat_id, f"搜索完成 {len(candidates)} 条，步骤2/5：过滤记录...")
        filtered = _bot_apply_bitable_filter(candidates, filters)
        logger.info("机器人JQL过滤: 搜索%d→剩余%d", len(candidates), len(filtered))
        if not filtered:
            feishu_client.send_bot_message(chat_id, f"搜索 {len(candidates)} 条均已被过滤，无需执行")
            return
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        # 步骤3+4：优先缓存抽样+提取触发时间
        remaining = list(filtered)
        # 先查缓存，将候选分为「有缓存」和「无缓存」两组
        cloud_times, cloud_keys = _load_cloud_trigger_cache()
        cached_candidates = [k for k in remaining if k in cloud_times]
        uncached_candidates = [k for k in remaining if k not in cloud_times]
        logger.info("抽样分组: 有缓存 %d, 无缓存 %d, 总计 %d",
                    len(cached_candidates), len(uncached_candidates), len(remaining))
        # 优先从有缓存的候选中随机抽取，不够再从无缓存中抽取
        import random as _rand
        selected = []
        trigger_times = {}
        if cached_candidates:
            _rand.shuffle(cached_candidates)
            take_cached = min(count, len(cached_candidates))
            selected = cached_candidates[:take_cached]
            trigger_times = {b: cloud_times[b] for b in selected}
            feishu_client.send_bot_message(chat_id,
                f"步骤3/5：缓存命中 {len(trigger_times)}/{count} 条触发时间")
        # 缓存不够时，从无缓存候选中提取
        if len(trigger_times) < count and uncached_candidates:
            _rand.shuffle(uncached_candidates)
            need = count - len(trigger_times)
            batch_size = min(need, len(uncached_candidates))
            batch = uncached_candidates[:batch_size]
            feishu_client.send_bot_message(chat_id,
                f"步骤4/5：缓存不足，新提取 {len(batch)} 条...")
            batch_times = _bot_get_trigger_times(batch)
            trigger_times.update(batch_times)
            selected.extend(b for b in batch if b in batch_times)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        selected = selected[:count]
        has_cached = sum(1 for b in selected if b in cloud_times)
        feishu_client.send_bot_message(chat_id,
            f"提取完成: {len(selected)} 条有触发时间（缓存 {has_cached} + 新提取 {len(selected) - has_cached}）")
        # 步骤5：执行（PC或线上）
        run_bugids = [b for b in selected if b in trigger_times]
        if not run_bugids:
            feishu_client.send_bot_message(chat_id, "抽取的记录均无触发时间，无法执行")
            return
        feishu_client.send_bot_message(chat_id, f"步骤5/5：{mode_label}执行 {len(run_bugids)} 条...")
        success = 0
        lines = []
        results = []
        batch_start = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for bugid in run_bugids:
            if _is_cancelled(chat_id):
                lines.append(f"⊘ 任务已被用户取消，剩余 {len(run_bugids) - run_bugids.index(bugid)} 条未执行")
                break
            exec_time = trigger_times.get(bugid)
            try:
                # 使用较短超时以实现快速中断
                _exec_timeout = 15
                if exec_mode == "online":
                    payload = _build_prod_ai_payload(bugid, exec_time, batch_id=_batch_id)
                    resp = http_post(_get_prod_ai_url(), payload, timeout=_exec_timeout)
                else:
                    cfg = load_config()["ai_log_api"]
                    payload = {cfg["bugid_field"]: bugid}
                    if cfg.get("trigger_time_field"):
                        payload[cfg["trigger_time_field"]] = exec_time
                    resp = http_post(cfg["url"], payload, timeout=_exec_timeout)
                # HTTP 完成后再次检查取消
                if _is_cancelled(chat_id):
                    results.append({"jira号": bugid, "执行结果": "成功", "报告长度": 0,
                                    "备注": "", "触发时间": exec_time, "执行时间": batch_start,
                                    "分析执行时间": batch_start})
                    success += 1
                    lines.append(f"⊘ 任务已被用户取消，剩余 {len(run_bugids) - run_bugids.index(bugid) - 1} 条未执行")
                    break
                resp_code = resp.get("code") if isinstance(resp, dict) else None
                resp_msg = str(resp.get("msg", "")) if isinstance(resp, dict) else str(resp)[:200]
                is_ok = (resp_code == 200 or resp_code == 0 or resp_code == "200")
                if is_ok:
                    success += 1
                    line = f"✓ {bugid} 执行成功（{exec_time}）"
                else:
                    line = f"✗ {bugid} 执行失败（{resp_msg[:100]}）"
                results.append({"jira号": bugid, "执行结果": "成功" if is_ok else "失败", "报告长度": 0,
                                "备注": resp_msg[:200], "触发时间": exec_time, "执行时间": batch_start,
                                "分析执行时间": batch_start})
            except Exception as e:
                line = f"✗ {bugid} 执行异常：{str(e)[:100]}"
                results.append({"jira号": bugid, "执行结果": "失败", "报告长度": 0,
                                "备注": str(e)[:200], "触发时间": exec_time, "执行时间": batch_start,
                                "分析执行时间": batch_start})
            lines.append(line)
        if _is_cancelled(chat_id):
            return
        # 保存执行记录
        try:
            _save_bot_execution_results(results, batch_name=f"bot_{exec_mode}_{datetime.now().strftime('%H%M%S')}", batch_meta=batch_meta,
                                        batch_id=_batch_id)
        except Exception as e:
            logger.warning("机器人批量结果保存失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"批量执行{len(run_bugids)}个，成功{success}个，失败{len(run_bugids)-success}个，均在分析中。")
    finally:
        _clear_running_task(chat_id)


def _bot_run_batch_ai_continuous(chat_id: str, jql_key: str, count: int, exec_mode: str = "pc",
                                 filters: dict = None, batch_meta: dict = None,
                                 interval_min: int = 10, total_rounds: int = 5):
    """6.1.1 持续执行：循环执行 N 轮，每轮间隔 interval_min 分钟"""
    import time as _time
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    mode_label = "线上" if exec_mode == "online" else "PC"
    total_success = 0
    total_fail = 0
    executed_set = set()  # 跨轮已执行 Jira 号跟踪，避免重复执行
    try:
        for round_num in range(1, total_rounds + 1):
            if _is_cancelled(chat_id):
                feishu_client.send_bot_message(chat_id, f"任务已被用户取消（完成 {round_num - 1}/{total_rounds} 轮）")
                break
            feishu_client.send_bot_message(chat_id,
                f"=== 第 {round_num}/{total_rounds} 轮 [{mode_label}] ===")
            # 复用单次执行的核心逻辑，但不清除 running task
            round_executed = _bot_run_batch_ai_single_round(
                chat_id, jql_key, count, exec_mode, filters, batch_meta,
                round_num, total_rounds, executed_set)
            if round_executed:
                executed_set.update(round_executed)
            # 数据不足：本轮执行数少于目标数量，停止后续轮次
            if len(round_executed) < count:
                feishu_client.send_bot_message(chat_id,
                    f"数据不足（本轮仅执行 {len(round_executed)}/{count} 条），停止后续执行。"
                    f"累计已执行 {len(executed_set)} 条不重复")
                break
            if _is_cancelled(chat_id):
                break
            if round_num < total_rounds:
                feishu_client.send_bot_message(chat_id,
                    f"第 {round_num} 轮完成（累计已执行 {len(executed_set)} 条），"
                    f"等待 {interval_min} 分钟后开始下一轮...\n发送「退出」可中断")
                # 可中断的等待（每秒检查取消标记）
                for _ in range(interval_min * 60):
                    if _is_cancelled(chat_id):
                        break
                    _time.sleep(1)
        if not _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id,
                f"持续执行完成（共 {total_rounds} 轮，累计执行 {len(executed_set)} 条不重复）")
    except Exception as e:
        logger.error("6.1.1 持续执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"持续执行异常中断: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _bot_run_batch_ai_single_round(chat_id: str, jql_key: str, count: int, exec_mode: str,
                                   filters: dict, batch_meta: dict, round_num: int, total_rounds: int,
                                   executed_set: set = None) -> set:
    """6.1.1 持续执行的单轮逻辑（复用 _bot_run_batch_ai 的核心流程，但不操作 running task）

    :param executed_set: 跨轮已执行的 Jira 号集合，本轮会从中排除并在完成后返回新增的
    :return: 本轮实际执行的 Jira 号集合
    """
    from src.clients import feishu_client
    from src.clients import jira_client as _jc
    from src.clients.base import http_post
    executed_set = executed_set if executed_set is not None else set()
    this_round_executed = set()
    try:
        _batch_id = _next_prod_batch_id() if exec_mode == "online" else None
        jql_presets = _get_jql_presets()
        preset = jql_presets.get(jql_key)
        if not preset:
            feishu_client.send_bot_message(chat_id, f"未找到 JQL 编号 {jql_key}")
            return this_round_executed
        label, jql = preset
        mode_label = "线上" if exec_mode == "online" else "PC"
        # 步骤1：JQL搜索
        feishu_client.send_bot_message(chat_id, f"[{round_num}/{total_rounds}] 步骤1/5：JQL搜索 [{jql_key}({label})]...")
        try:
            issues = _jc.search_issues(jql, max_results=3500)
            candidates = [(i.get("key") or "").strip() for i in issues if "VCU" in (i.get("key") or "").upper()]
        except Exception as e:
            logger.warning("机器人 JQL 搜索失败: %s", e)
            feishu_client.send_bot_message(chat_id, f"JQL 搜索失败：{str(e)[:150]}")
            return this_round_executed
        if not candidates:
            feishu_client.send_bot_message(chat_id, "JQL 搜索无 VCU 结果，请检查 JQL 条件")
            return this_round_executed
        if _is_cancelled(chat_id):
            return this_round_executed
        # 步骤2：多维表格去重过滤
        feishu_client.send_bot_message(chat_id, f"搜索完成 {len(candidates)} 条，步骤2/5：过滤记录...")
        filtered = _bot_apply_bitable_filter(candidates, filters)
        if not filtered:
            feishu_client.send_bot_message(chat_id, f"搜索 {len(candidates)} 条均已被过滤，无需执行")
            return this_round_executed
        # 跨轮去重：排除前几轮已执行的 Jira 号
        if executed_set:
            before = len(filtered)
            filtered = [b for b in filtered if b not in executed_set]
            skipped = before - len(filtered)
            if skipped:
                feishu_client.send_bot_message(chat_id,
                    f"跨轮去重：排除前几轮已执行的 {skipped} 条")
        if not filtered:
            feishu_client.send_bot_message(chat_id, f"所有候选均已在前几轮执行过，本轮跳过")
            return this_round_executed
        if _is_cancelled(chat_id):
            return this_round_executed
        # 步骤3+4：优先缓存抽样+提取触发时间
        remaining = list(filtered)
        # 先查缓存，将候选分为「有缓存」和「无缓存」两组
        cloud_times, cloud_keys = _load_cloud_trigger_cache()
        cached_candidates = [k for k in remaining if k in cloud_times]
        uncached_candidates = [k for k in remaining if k not in cloud_times]
        import random as _rand
        selected = []
        trigger_times = {}
        if cached_candidates:
            _rand.shuffle(cached_candidates)
            take_cached = min(count, len(cached_candidates))
            selected = cached_candidates[:take_cached]
            trigger_times = {b: cloud_times[b] for b in selected}
            feishu_client.send_bot_message(chat_id,
                f"[{round_num}/{total_rounds}] 步骤3/5：缓存命中 {len(trigger_times)}/{count} 条触发时间")
        if len(trigger_times) < count and uncached_candidates:
            _rand.shuffle(uncached_candidates)
            need = count - len(trigger_times)
            batch_size = min(need, len(uncached_candidates))
            batch = uncached_candidates[:batch_size]
            feishu_client.send_bot_message(chat_id,
                f"[{round_num}/{total_rounds}] 步骤4/5：缓存不足，新提取 {len(batch)} 条...")
            batch_times = _bot_get_trigger_times(batch)
            trigger_times.update(batch_times)
            selected.extend(b for b in batch if b in batch_times)
        if _is_cancelled(chat_id):
            return this_round_executed
        selected = selected[:count]
        has_cached = sum(1 for b in selected if b in cloud_times)
        feishu_client.send_bot_message(chat_id,
            f"提取完成: {len(selected)} 条（缓存 {has_cached} + 新提取 {len(selected) - has_cached}）")
        # 步骤5：执行
        run_bugids = [b for b in selected if b in trigger_times]
        if not run_bugids:
            feishu_client.send_bot_message(chat_id, "抽取的记录均无触发时间，无法执行")
            return this_round_executed
        # 检查是否凑不够数量：展示未执行的候选及原因
        not_enough = len(run_bugids) < count
        if not_enough:
            no_time_list = [b for b in filtered if b not in trigger_times]
            if no_time_list:
                # 区分无gmlogger和提取失败
                no_gmlogger = []
                extract_fail = []
                for b in no_time_list[:10]:  # 最多展示10条
                    try:
                        issue = _jc.fetch_issue(b)
                        atts = (issue.get("fields") or {}).get("attachment") or []
                        if not _has_gmlogger_logs(atts, b):
                            no_gmlogger.append(b)
                        else:
                            extract_fail.append(b)
                    except Exception:
                        extract_fail.append(b)
                msg_parts = [f"数据不足：仅 {len(run_bugids)}/{count} 条有触发时间"]
                if no_gmlogger:
                    msg_parts.append(f"无gmlogger({len([b for b in no_time_list if b not in trigger_times])}条): {', '.join(no_gmlogger[:5])}")
                if extract_fail:
                    msg_parts.append(f"提取失败({len(extract_fail)}条): {', '.join(extract_fail[:5])}")
                msg_parts.append("本轮执行后将停止后续轮次")
                feishu_client.send_bot_message(chat_id, "\n".join(msg_parts))
        feishu_client.send_bot_message(chat_id, f"[{round_num}/{total_rounds}] 步骤5/5：{mode_label}执行 {len(run_bugids)} 条...")
        success, lines, results = _bot_trigger_and_reply(chat_id, run_bugids, trigger_times,
                                                         realtime=False, exec_mode=exec_mode, batch_id=_batch_id)
        this_round_executed = set(run_bugids)
        if not _is_cancelled(chat_id):
            try:
                _save_bot_execution_results(results, batch_name=f"bot_{exec_mode}_r{round_num}_{datetime.now().strftime('%H%M%S')}",
                                            batch_meta=batch_meta, batch_id=_batch_id)
            except Exception as e:
                logger.warning("机器人批量结果保存失败: %s", e)
            feishu_client.send_bot_message(chat_id,
                f"[{round_num}/{total_rounds}] 执行完成: {success}/{len(run_bugids)} 成功")
    except Exception as e:
        logger.error("6.1.1 第 %d 轮执行异常: %s", round_num, e)
        feishu_client.send_bot_message(chat_id, f"[{round_num}/{total_rounds}] 执行异常: {str(e)[:200]}")
    return this_round_executed


def _get_unanalyzed_jql_presets() -> dict:
    """Bug未分析提取的 JQL 预设（与测试页同步），返回 {编号: (标签, JQL)} 字典"""
    _PROJECT = 'project = VCS_Info4.0_High_Platform_PATAC_Jira'
    return {
        "JQL1": ("以往已关闭Bug", f'issuetype = bug AND created >= "2026/08/25" AND status = closed AND {_PROJECT}'),
        "JQL2": ("昨日新增Bug", f'issuetype = bug AND created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND {_PROJECT}'),
        "JQL3": ("昨日coreservice", f'issuetype = bug AND text ~ "coreservice" AND text ~ "VCU" AND created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND {_PROJECT}'),
        "JQL4": ("昨日远控", f'issuetype = bug AND text ~ "远控" AND text ~ "VCU" AND created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND {_PROJECT}'),
        "JQL5": ("昨日导航", f'issuetype = bug AND text ~ "SGM_Navigation750" AND text ~ "VCU" AND created >= startOfDay("-1d") AND created <= endOfDay("-1d") AND {_PROJECT}'),
        "JQL6": ("本周新增Bug", f'created >= startOfWeek() AND issuetype = "bug" AND {_PROJECT}'),
        "JQL7": ("前天新增Bug", f'issuetype = bug AND created >= startOfDay("-2d") AND created <= endOfDay("-2d") AND {_PROJECT}'),
    }


def _bot_confidence_batch(chat_id: str, after_time: str, only_empty: bool):
    """功能4.1后台执行：置信度批量写入（根因语义对比）"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    try:
        import httpx as _httpx
        params = {"after_time": after_time, "only_empty": "true" if only_empty else ""}
        with _httpx.stream("GET", "http://127.0.0.1:8060/api/test/confidence_batch_write",
                           params=params, timeout=600) as resp:
            buffer = ""
            total = 0
            passed = 0
            low = 0
            failed = 0
            last_msg = ""
            for chunk in resp.iter_text():
                if _is_cancelled(chat_id):
                    feishu_client.send_bot_message(chat_id, "任务已被用户取消")
                    return
                buffer += chunk
                lines_buf = buffer.split("\n")
                buffer = lines_buf.pop() or ""
                for line in lines_buf:
                    if not line.startswith("data: "):
                        continue
                    try:
                        evt = json.loads(line[6:])
                        etype = evt.get("type", "")
                        if etype == "start":
                            total = evt.get("total", 0)
                            feishu_client.send_bot_message(chat_id, f"置信度写入开始：共 {total} 条待处理")
                        elif etype == "progress":
                            idx = evt.get("index", 0)
                            status = evt.get("status", "")
                            if status == "pass":
                                passed += 1
                            elif status == "low":
                                low += 1
                            else:
                                failed += 1
                            # 每 10 条汇报一次进度
                            if idx % 10 == 0:
                                feishu_client.send_bot_message(
                                    chat_id, f"进度: {idx}/{total}\n达标: {passed} | 未达标: {low} | 跳过: {failed}")
                        elif etype == "done":
                            last_msg = evt.get("msg", "")
                        elif etype == "error":
                            feishu_client.send_bot_message(chat_id, f"置信度写入失败: {evt.get('msg', '')}")
                            return
                    except Exception:
                        pass
        # 汇总报告
        summary = f"置信度批量写入完成\n总计: {total} 条\n达标: {passed} | 未达标: {low} | 跳过/失败: {failed}"
        if last_msg:
            summary += f"\n{last_msg}"
        feishu_client.send_bot_message(chat_id, summary)
    except Exception as e:
        logger.error("机器人功能4.1执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"置信度批量写入失败: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _bot_unanalyzed_bugs(chat_id: str, jql: str):
    """功能9.1后台执行：Bug未分析提取（JQL搜索 + 筛选未分析 + 保存CSV）"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    try:
        import httpx as _httpx
        body = {"jql": jql, "filter_ai_init": True}
        results = []
        csv_paths = []
        with _httpx.stream("POST", "http://127.0.0.1:8060/api/test/unanalyzed_bugs",
                           json=body, timeout=600) as resp:
            buffer = ""
            for chunk in resp.iter_text():
                if _is_cancelled(chat_id):
                    feishu_client.send_bot_message(chat_id, "任务已被用户取消")
                    return
                buffer += chunk
                lines_buf = buffer.split("\n")
                buffer = lines_buf.pop() or ""
                for line in lines_buf:
                    if not line.startswith("data: "):
                        continue
                    try:
                        evt = json.loads(line[6:])
                        etype = evt.get("type", "")
                        if etype == "progress":
                            results.append(evt.get("bugid", ""))
                            if len(results) % 20 == 0:
                                feishu_client.send_bot_message(chat_id, f"已发现 {len(results)} 个未分析Bug...")
                        elif etype == "csv_saved":
                            csv_paths.append(evt.get("path", ""))
                        elif etype == "done":
                            pass
                        elif etype == "error":
                            feishu_client.send_bot_message(chat_id, f"未分析提取失败: {evt.get('msg', '')}")
                            return
                    except Exception:
                        pass
        # 汇总报告
        summary_lines = [f"Bug未分析提取完成", f"未分析: {len(results)} 个"]
        if results:
            summary_lines.append(f"前20个: {', '.join(results[:20])}")
            if len(results) > 20:
                summary_lines.append(f"...等共 {len(results)} 个")
        if csv_paths:
            for p in csv_paths:
                summary_lines.append(f"已保存: {p.split(chr(92))[-1] if chr(92) in p else p}")
        feishu_client.send_bot_message(chat_id, "\n".join(summary_lines))
    except Exception as e:
        logger.error("机器人功能9.1执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"未分析提取失败: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _bot_prod_batch_run(chat_id: str, bugids: list, filters: dict = None,
                       batch_meta: dict = None, exec_mode: str = "online", count: int = 0):
    """功能10.1后台执行：批量执行（过滤→提取触发时间→调用接口）"""
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    mode_label = "线上" if exec_mode == "online" else "PC"
    try:
        _batch_id = _next_prod_batch_id() if exec_mode == "online" else None
        # 步骤1：多维表格去重过滤
        feishu_client.send_bot_message(chat_id, f"步骤1/3：过滤记录（{len(bugids)} 个）...")
        remaining = _bot_apply_bitable_filter(bugids, filters)
        if count and count > 0:
            remaining = remaining[:count]
        feishu_client.send_bot_message(chat_id, f"过滤后剩余 {len(remaining)} 个")
        if not remaining:
            feishu_client.send_bot_message(chat_id, "所有 Jira 号均已被过滤，无需执行")
            return
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        # 步骤2：提取触发时间（仅对过滤后的）
        feishu_client.send_bot_message(chat_id, f"步骤2/3：提取触发时间（{len(remaining)} 个）...")
        trigger_times = _bot_get_trigger_times(remaining)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        has_time = sum(1 for b in remaining if b in trigger_times)
        feishu_client.send_bot_message(chat_id, f"提取完成: {has_time}/{len(remaining)} 有触发时间")
        # 仅保留有触发时间的记录
        remaining = [b for b in remaining if b in trigger_times]
        if not remaining:
            feishu_client.send_bot_message(chat_id, "抽取的记录均无触发时间，无法执行")
            return
        # 步骤3：调用接口执行
        feishu_client.send_bot_message(chat_id, f"步骤3/3：{mode_label}执行 {len(remaining)} 个...")
        success, lines, results = _bot_trigger_and_reply(chat_id, remaining, trigger_times,
                                                         realtime=False, exec_mode=exec_mode, batch_id=_batch_id)
        if _is_cancelled(chat_id):
            return
        # 保存执行记录
        try:
            _save_bot_execution_results(results, batch_name=f"prod_{datetime.now().strftime('%H%M%S')}", batch_meta=batch_meta,
                                        batch_id=_batch_id)
        except Exception as e:
            logger.warning("机器人线上批量结果保存失败: %s", e)
        _bot_send_batch_results(chat_id, success, len(remaining), lines)
    except Exception as e:
        logger.error("机器人功能10.1执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"批量执行失败: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _bot_prod_batch_run_continuous(chat_id: str, bugids: list, filters: dict = None,
                                   batch_meta: dict = None, exec_mode: str = "online",
                                   count: int = 0, interval_min: int = 10, total_rounds: int = 5):
    """10.1 持续执行：循环执行 N 轮，每轮间隔 interval_min 分钟"""
    import time as _time
    from src.clients import feishu_client
    _reset_cancel_event(chat_id)
    mode_label = "线上" if exec_mode == "online" else "PC"
    try:
        _batch_id = _next_prod_batch_id() if exec_mode == "online" else None
        # 步骤1：多维表格去重过滤（只做一次）
        feishu_client.send_bot_message(chat_id, f"步骤1/3：过滤记录（{len(bugids)} 个）...")
        remaining = _bot_apply_bitable_filter(bugids, filters)
        if count and count > 0:
            remaining = remaining[:count]
        feishu_client.send_bot_message(chat_id, f"过滤后剩余 {len(remaining)} 个")
        if not remaining:
            feishu_client.send_bot_message(chat_id, "所有 Jira 号均已被过滤，无需执行")
            return
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        # 步骤2：提取触发时间（仅对过滤后的）
        feishu_client.send_bot_message(chat_id, f"步骤2/3：提取触发时间（{len(remaining)} 个）...")
        trigger_times = _bot_get_trigger_times(remaining)
        if _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, "任务已被用户取消")
            return
        has_time = sum(1 for b in remaining if b in trigger_times)
        feishu_client.send_bot_message(chat_id, f"提取完成: {has_time}/{len(remaining)} 有触发时间")
        # 仅保留有触发时间的记录
        remaining = [b for b in remaining if b in trigger_times]
        if not remaining:
            feishu_client.send_bot_message(chat_id, "抽取的记录均无触发时间，无法执行")
            return
        # 循环执行 N 轮
        done_total = 0
        for round_num in range(1, total_rounds + 1):
            if _is_cancelled(chat_id):
                feishu_client.send_bot_message(chat_id, f"任务已被用户取消（完成 {round_num - 1}/{total_rounds} 轮）")
                break
            # 每轮从未执行的记录中取一批
            undone = remaining[done_total:]
            if not undone:
                feishu_client.send_bot_message(chat_id, f"所有 {len(remaining)} 条已执行完毕，提前结束")
                break
            batch_size = min(len(undone), max(1, len(remaining) // total_rounds))
            batch = undone[:batch_size]
            feishu_client.send_bot_message(chat_id,
                f"=== 第 {round_num}/{total_rounds} 轮 [{mode_label}] ===\n执行 {len(batch)} 个...")
            success, lines, results = _bot_trigger_and_reply(chat_id, batch, trigger_times,
                                                             realtime=False, exec_mode=exec_mode, batch_id=_batch_id)
            done_total += len(batch)
            if _is_cancelled(chat_id):
                break
            try:
                _save_bot_execution_results(results, batch_name=f"prod_r{round_num}_{datetime.now().strftime('%H%M%S')}",
                                            batch_meta=batch_meta, batch_id=_batch_id)
            except Exception as e:
                logger.warning("机器人线上批量结果保存失败: %s", e)
            feishu_client.send_bot_message(chat_id,
                f"[{round_num}/{total_rounds}] 执行完成: {success}/{len(batch)} 成功（累计 {done_total}/{len(remaining)}）")
            if round_num < total_rounds and done_total < len(remaining):
                feishu_client.send_bot_message(chat_id,
                    f"等待 {interval_min} 分钟后开始下一轮...\n发送「退出」可中断")
                for _ in range(interval_min * 60):
                    if _is_cancelled(chat_id):
                        break
                    _time.sleep(1)
        if not _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id, f"持续执行完成（共 {total_rounds} 轮，累计执行 {done_total} 条）")
    except Exception as e:
        logger.error("10.1 持续执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"持续执行异常中断: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _clear_audited_impl():
    """清空已抽查记录（供 audit_router 调用）"""
    cfg = load_config()["audit"]
    audited_path = os.path.join(get_path("report_dir"), cfg["audited_file"])
    try:
        if os.path.exists(audited_path):
            os.remove(audited_path)
            logger.info("已抽查记录已清空: %s", audited_path)
            return _ok(None, "已抽查记录已清空")
        return _ok(None, "无已抽查记录")
    except Exception as e:
        logger.error("清空已抽查记录失败: %s", e)
        return _fail(str(e))




def _diag_pick_error_info(fields: dict) -> str:
    """从多维表格记录中提取失败/错误原因文本（多字段候选）"""
    for name in ("错误信息", "失败原因", "分析失败原因", "备注"):
        v = _bitable_text(fields.get(name, ""))
        if v:
            return v
    return ""


def _diag_extract_problem_time(err_msg: str) -> str:
    """从失败原因文本中提取问题时间（如：问题时间（2025-12-18 11:11:23））"""
    m = re.search(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)", err_msg or "")
    return m.group(1) if m else ""


def _diag_parse_entry_time(filename: str):
    """解析文件名中的时间（依次尝试 gmlogger/美式/紧凑三种格式），返回 (时间字符串, datetime) 或 None"""
    from src.clients.jira_client import _parse_filename_time
    for ftype in ("gmlogger", "archive", "media"):
        t = _parse_filename_time(filename, ftype)
        if t:
            return t
    return None


def _diag_match_time_window(filename: str, target_time: str, minutes: int = 5):
    """判断文件名中的时间是否在目标时间前后 N 分钟窗口内，返回 (是否命中, 文件时间字符串)"""
    target_dt = _ts_parse_datetime(target_time)
    if not target_dt:
        return False, ""
    if "main.log" in filename.lower():
        parsed = _diag_parse_main_time(os.path.basename(filename))
    else:
        parsed = _diag_parse_entry_time(filename)
    if not parsed:
        return False, ""
    file_str, file_dt = parsed
    if abs((file_dt - target_dt).total_seconds()) <= minutes * 60:
        return True, file_str
    return False, file_str


def _jira_att_auth() -> tuple:
    """构造下载 Jira 压缩包附件的认证头与超时，返回 (headers, timeout)"""
    jcfg = load_config().get("jira_api", {})
    headers = {}
    token = jcfg.get("token", "")
    if token:
        if jcfg.get("auth_type", "bearer").lower() == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif jcfg.get("username"):
            import base64
            headers["Authorization"] = "Basic " + base64.b64encode(
                f"{jcfg['username']}:{token}".encode()).decode()
    timeout = max(int(jcfg.get("timeout", 30)), 120)
    return headers, timeout


def _zip_range_list_entries(url: str, headers: dict, file_size: int = 0, timeout: int = 30) -> list:
    """通过 HTTP Range 请求读取 ZIP 中央目录，返回所有文件名列表

    只下载文件尾部的中央目录（通常几十KB），无需下载整个压缩包。
    不支持 Range 或非 ZIP 格式时返回空列表。
    """
    import struct
    import httpx
    try:
        # 第一步：下载尾部 128KB 获取 EOCD
        tail_size = 128 * 1024
        range_headers = {**headers, "Range": f"bytes=-{tail_size}"}
        resp = httpx.get(url, headers=range_headers, timeout=timeout,
                         verify=False, follow_redirects=True)
        if resp.status_code != 206:
            return []
        data = resp.content
        # 从 Content-Range 获取文件总大小
        cr = resp.headers.get("Content-Range", "")
        if not file_size and "/" in cr:
            try:
                file_size = int(cr.split("/")[-1])
            except ValueError:
                return []
        if not file_size:
            return []
        # 查找 EOCD 签名 (0x06054b50)
        eocd_pos = data.rfind(b'\x50\x4b\x05\x06')
        if eocd_pos < 0:
            return []
        num_entries = struct.unpack_from('<H', data, eocd_pos + 10)[0]
        cd_size = struct.unpack_from('<I', data, eocd_pos + 12)[0]
        cd_offset = struct.unpack_from('<I', data, eocd_pos + 16)[0]
        # 中央目录在当前下载范围内的相对位置
        download_start = file_size - len(data)
        cd_pos = cd_offset - download_start
        if cd_pos < 0:
            # 中央目录在下载范围外，精确下载
            range_headers2 = {**headers, "Range": f"bytes={cd_offset}-{file_size - 1}"}
            resp2 = httpx.get(url, headers=range_headers2, timeout=timeout,
                              verify=False, follow_redirects=True)
            if resp2.status_code != 206:
                return []
            data = resp2.content
            cd_pos = 0
        # 解析中央目录条目
        entries = []
        pos = cd_pos
        for _ in range(num_entries):
            if pos + 46 > len(data):
                break
            if struct.unpack_from('<I', data, pos)[0] != 0x02014b50:
                break
            comp_size = struct.unpack_from('<I', data, pos + 20)[0]
            uncomp_size = struct.unpack_from('<I', data, pos + 24)[0]
            name_len = struct.unpack_from('<H', data, pos + 28)[0]
            extra_len = struct.unpack_from('<H', data, pos + 30)[0]
            comment_len = struct.unpack_from('<H', data, pos + 32)[0]
            if pos + 46 + name_len > len(data):
                break
            fname = data[pos + 46:pos + 46 + name_len].decode('utf-8', errors='replace')
            entries.append({
                'filename': fname,
                'compressed_size': comp_size,
                'uncompressed_size': uncomp_size,
            })
            pos += 46 + name_len + extra_len + comment_len
        return entries
    except Exception:
        return []


def _is_zip_attachment(filename: str) -> bool:
    """判断文件名是否为 ZIP 格式（含分卷 .zip.001 / .zip.002）"""
    fn = (filename or "").lower()
    return (fn.endswith(".zip") or bool(re.search(r"\.zip\.\d{2,3}$", fn))
            or bool(re.search(r"\.z\d{1,3}$", fn)))


def _is_7z_attachment(filename: str) -> bool:
    """判断文件名是否为 7Z 格式（含分卷 .7z.001 / .7z.002）"""
    fn = (filename or "").lower()
    return fn.endswith(".7z") or bool(re.search(r"\.7z\.\d{2,3}$", fn))


def _7z_range_list_entries(url: str, headers: dict, file_size: int = 0, timeout: int = 30) -> list:
    """通过 HTTP Range 请求读取 7Z 文件头，返回所有文件名列表

    只下载文件头部（32字节签名 + 尾部元数据），无需下载整个压缩包。
    仅支持未压缩的 kHeader 元数据；kEncodedHeader（压缩元数据）时返回空列表。
    不支持 Range 或非 7Z 格式时返回空列表。
    """
    import struct
    import httpx
    try:
        # 第一步：下载签名头（32字节）获取 NextHeaderOffset
        range_h1 = {**headers, "Range": "bytes=0-31"}
        resp1 = httpx.get(url, headers=range_h1, timeout=timeout,
                          verify=False, follow_redirects=True)
        if resp1.status_code != 206 or len(resp1.content) < 32:
            return []
        sig_data = resp1.content
        # 检查 7z 签名: {'7', 'z', 0xBC, 0xAF, 0x27, 0x1C}
        if sig_data[:6] != b"7z\xbc\xaf\x27\x1c":
            return []
        if not file_size and "/" in resp1.headers.get("Content-Range", ""):
            try:
                file_size = int(resp1.headers["Content-Range"].split("/")[-1])
            except ValueError:
                return []
        if not file_size:
            return []
        # 从签名头读取 NextHeaderOffset / Size / CRC
        next_offset = struct.unpack_from('<Q', sig_data, 12)[0]
        next_size = struct.unpack_from('<Q', sig_data, 20)[0]
        # 第二步：Range 下载 NextHeader 数据
        end_pos = next_offset + next_size - 1
        if end_pos >= file_size:
            return []
        range_h2 = {**headers, "Range": f"bytes={next_offset}-{end_pos}"}
        resp2 = httpx.get(url, headers=range_h2, timeout=timeout,
                          verify=False, follow_redirects=True)
        if resp2.status_code != 206:
            return []
        nh_data = resp2.content
        if not nh_data:
            return []
        # 判断 NextHeader 类型
        if nh_data[0] == 0x01:
            # kHeader：未压缩，直接解析
            return _parse_7z_header(nh_data, 1)
        elif nh_data[0] == 0x17:
            # kEncodedHeader：元数据被压缩，无法仅通过 Range 获取
            logger.info("7Z Range 探测：kEncodedHeader（元数据被压缩），需全量下载")
            return []
        return []
    except Exception:
        return []


def _parse_7z_header(data: bytes, pos: int) -> list:
    """解析未压缩的 7Z kHeader，返回 [{filename, compressed_size, uncompressed_size}]"""
    import struct
    try:
        entries = []
        if pos >= len(data) or data[pos] != 0x01:
            return []
        pos += 1  # 跳过 kHeader
        # 遍历 Header 属性直到 kEnd (0x00)
        while pos < len(data) and data[pos] != 0x00:
            pid = data[pos]
            pos += 1
            if pid == 0x04:  # kMainStreamsInfo
                pos = _skip_7z_property(data, pos)
            elif pid == 0x05:  # kFilesInfo
                entries, pos = _parse_7z_files_info(data, pos)
            else:
                pos = _skip_7z_property(data, pos)
        return entries
    except Exception:
        return []


def _skip_7z_property(data: bytes, pos: int) -> int:
    """跳过一个 7Z 属性段，返回新位置"""
    import struct
    if pos >= len(data):
        return pos
    # 读取属性大小（变长编码）
    size, pos = _read_7z_uint64(data, pos)
    return pos + size


def _read_7z_uint64(data: bytes, pos: int) -> tuple:
    """读取 7Z 变长编码的 uint64"""
    if pos >= len(data):
        return 0, pos
    first = data[pos]
    pos += 1
    if first < 0x80:
        return first, pos
    # 多字节编码
    mask = 0x80
    value = 0
    for i in range(8):
        if pos >= len(data):
            return value, pos
        b = data[pos]
        pos += 1
        if b < mask:
            value |= (b << (7 * (i + 1)))
            return value, pos
        value |= ((b & 0x7F) << (7 * (i + 1)))
        mask >>= 1
    return value, pos


def _parse_7z_files_info(data: bytes, pos: int) -> tuple:
    """解析 kFilesInfo 属性，返回 (entries_list, new_pos)"""
    import struct
    if pos >= len(data):
        return [], pos
    num_files, pos = _read_7z_uint64(data, pos)
    entries = [{'filename': '', 'compressed_size': 0, 'uncompressed_size': 0}
               for _ in range(num_files)]
    # 遍历属性直到 kEnd
    while pos < len(data) and data[pos] != 0x00:
        pid = data[pos]
        pos += 1
        if pid == 0x11:  # kName
            # 外部标志
            if pos >= len(data):
                break
            external = data[pos]
            pos += 1
            if external == 0:
                # 内联 UTF-16LE 文件名，以 0x0000 分隔
                for i in range(num_files):
                    name_chars = []
                    while pos + 1 < len(data):
                        c = struct.unpack_from('<H', data, pos)[0]
                        pos += 2
                        if c == 0:
                            break
                        name_chars.append(chr(c))
                    entries[i]['filename'] = ''.join(name_chars)
            else:
                # 外部数据，跳过
                pos = _skip_7z_property(data, pos)
        else:
            # 其他属性（kCTime, kATime, kMTime, kAttributes 等），跳过
            if pos >= len(data):
                break
            size, pos = _read_7z_uint64(data, pos)
            pos += size
    if pos < len(data) and data[pos] == 0x00:
        pos += 1  # 跳过 kEnd
    return entries, pos


def _has_gmlogger_logs(attachments: list, bugid: str = "") -> bool:
    """判断 Jira 是否含可用日志（gmlogger）。智能回退：
    
    1) 附件文件名含 gmlogger/gmlog/main.log/.log/.txt → 直接判定有（快，不下载）；
    2) ZIP 格式用 Range 请求读取中央目录（只下载尾部几十KB），不限大小和分卷；
    3) 其他格式仅对≤ 300MB 的单卷压缩包下载探测包内是否有 main/.log/.txt 文件。
    """
    names = [(a.get("filename", "") or "").lower() for a in attachments]
    # 有直接的 gmlogger/gmlog 文件、main.log 或任意 .log/.txt 文件就算有，不需要解压
    if any("gmlogger" in n or "gmlog" in n
           or "main.log" in n or n.endswith(".log") or n.endswith(".txt") for n in names):
        return True
    headers, timeout = _jira_att_auth()
    # 预收集 ZIP/7Z 附件（含分卷），用于 Range 探测
    _zip_parts = []
    _7z_parts = []
    for att in attachments:
        fn = (att.get("filename", "") or "").lower()
        if not _ARCHIVE_NAME_RE.search(fn):
            continue
        if _is_zip_attachment(att.get("filename", "")):
            _zip_parts.append(att)
        elif _is_7z_attachment(att.get("filename", "")):
            _7z_parts.append(att)
    # ZIP Range: 用最后分卷 URL（EOCD/中央目录在尾部）+ 合计体积
    if _zip_parts:
        last_att = max(_zip_parts, key=lambda a: a.get("filename", ""))
        combined = sum(a.get("size", 0) or 0 for a in _zip_parts)
        range_entries = _zip_range_list_entries(
            last_att.get("content", ""), headers, file_size=combined, timeout=30)
        if range_entries and any(
            "main" in os.path.basename(e['filename']).lower()
            or e['filename'].lower().endswith(".log")
            or e['filename'].lower().endswith(".txt")
            for e in range_entries if not e['filename'].endswith('/')
        ):
            logger.info("ZIP Range 探测到 main/.log/.txt 文件，判定有日志 (%s)", bugid)
            for _za in _zip_parts:
                _record_archive_type(_za.get("filename", ""), "range_zip", "success", bugid)
            return True
    # 7Z Range: 用首卷 URL（签名头+NextHeaderOffset 在首部）+ 合计体积
    # 分卷 7Z 的 NextHeader 可能跨卷偏移，优先使用非分卷附件
    if _7z_parts:
        non_split = [a for a in _7z_parts if not _SPLIT_ARCHIVE_RE.search(a.get("filename", "").lower())]
        first_att = non_split[0] if non_split else _7z_parts[0]
        combined = sum(a.get("size", 0) or 0 for a in _7z_parts)
        range_entries = _7z_range_list_entries(
            first_att.get("content", ""), headers, file_size=combined, timeout=30)
        if range_entries and any(
            "main" in os.path.basename(e['filename']).lower()
            or e['filename'].lower().endswith(".log")
            or e['filename'].lower().endswith(".txt")
            for e in range_entries if not e['filename'].endswith('/')
        ):
            logger.info("7Z Range 探测到 main/.log/.txt 文件，判定有日志 (%s)", bugid)
            for _za in _7z_parts:
                _record_archive_type(_za.get("filename", ""), "range_7z", "success", bugid)
            return True
    # 其他格式全量下载探测（跳过分卷和超大包）
    for att in attachments:
        fn = (att.get("filename", "") or "").lower()
        if not _ARCHIVE_NAME_RE.search(fn):
            continue
        if _is_zip_attachment(att.get("filename", "")) or _is_7z_attachment(att.get("filename", "")):
            continue
        if _SPLIT_ARCHIVE_RE.search(fn):
            continue
        if att.get("size", 0) and att["size"] > _ARCHIVE_PROBE_MAX_BYTES:
            continue
        res = _diag_list_archive_entries(att.get("content", ""), headers, timeout, bugid, filename=att.get("filename", ""))
        if res.get("ok") and any(
            "main" in os.path.basename(e).lower() or e.lower().endswith(".log") or e.lower().endswith(".txt")
            for e in res.get("entries", [])
        ):
            logger.info("无gmlogger文件名，但压缩包 %s 内含 main/.log/.txt 文件，判定有日志 (%s)", fn, bugid)
            return True
    return False


def _diag_read_logcat_text(att: dict, headers: dict, timeout: int = 60) -> str:
    """下载无后缀 logcat 附件并按文本读取（限制大小，避免大文件拖慢诊断）"""
    import httpx
    url = (att.get("content") or att.get("downloadUrl") or att.get("url") or "").strip()
    if not url:
        return ""
    try:
        with httpx.stream("GET", url, headers=headers, timeout=timeout,
                          follow_redirects=True, verify=False) as resp:
            resp.raise_for_status()
            chunks = []
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
        raw = b"".join(chunks)
        for enc in ("utf-8", "gb18030", "utf-16", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")
    except Exception as e:
        logger.warning("读取 logcat 附件失败: %s", e)
        return ""


def _diag_check_split_volumes(attachments: list) -> tuple:
    """检查分卷压缩包的完整性：按基础名分组，检查卷号是否连续。

    支持格式：
    - filename.part01.rar / part1.rar（编号从1开始）
    - filename.7z.001 / .zip.001 / .rar.001（编号从1开始）

    :return: (has_split, is_complete, detail)
        - has_split: 是否存在分卷附件
        - is_complete: 分卷是否完整（无has_split时为True）
        - detail: 检查说明
    """
    import re as _re
    groups = {}  # base_name -> {nums: set, fnames: list}
    for att in attachments:
        fn = att.get("filename", "") or ""
        if not fn:
            continue
        low = fn.lower()
        # 模式1: filename.partNN.rar
        m = _re.match(r'^(.+)\.part(\d+)\.rar$', low)
        if m:
            base, num = m.group(1), int(m.group(2))
            groups.setdefault(base, {"nums": set(), "fnames": []})
            groups[base]["nums"].add(num)
            groups[base]["fnames"].append(fn)
            continue
        # 模式2: filename.ext.NNN（如 xxx.7z.001, xxx.zip.002）
        m = _re.match(r'^(.+\.(?:7z|zip|rar|tar|gz))\.(\d{2,3})$', low)
        if m:
            base, num = m.group(1), int(m.group(2))
            groups.setdefault(base, {"nums": set(), "fnames": []})
            groups[base]["nums"].add(num)
            groups[base]["fnames"].append(fn)
    if not groups:
        return False, True, ""
    # 逐组检查连续性
    incomplete_parts = []
    complete_parts = []
    for base, info in groups.items():
        nums = sorted(info["nums"])
        if not nums:
            continue
        expected = list(range(nums[0], nums[-1] + 1))
        if nums == expected:
            complete_parts.append(f"{base}({len(nums)}卷)")
        else:
            missing = sorted(set(expected) - set(nums))
            incomplete_parts.append(
                f"{base}: 有{len(nums)}卷, 缺卷{missing[:10]}")
    if incomplete_parts:
        detail = "分卷不完整: " + "; ".join(incomplete_parts)
        if complete_parts:
            detail += f"; 完整组: {', '.join(complete_parts)}"
        return True, False, detail
    return True, True, f"分卷完整: {', '.join(complete_parts)}"


def _diag_list_archive_entries(att_url: str, headers: dict, timeout: int, bugid: str = "", filename: str = "",
                               stop_event=None, ignore_archive_limit: bool = False) -> dict:
    """下载压缩包附件并列出解压后的文件名（支持 zip/tar 系，其余标记不支持）

    ZIP 格式优先用 Range 请求读取中央目录（只下载尾部几十KB），失败再全量下载。
    :param filename: 原始附件文件名，用于分卷 zip 等格式的正确识别
    """
    import tarfile
    import tempfile
    import zipfile
    import httpx as _httpx
    import re as _re
    _label = f"{bugid} " if bugid else ""

    # ZIP 格式优先用 Range 请求获取条目列表（只下载中央目录，通常几十KB）
    if _is_zip_attachment(filename):
        range_entries = _zip_range_list_entries(
            att_url, headers, file_size=0, timeout=min(timeout, 30))
        if range_entries:
            names = [e['filename'] for e in range_entries if not e['filename'].endswith('/')]
            logger.info("%sZIP Range 列出条目: %d 个（无需全量下载）", _label, len(names))
            _record_archive_type(filename, "range_zip", "success", bugid)
            return {"ok": True, "entries": names, "reason": "", "size": 0}
        logger.info("%sZIP Range 失败，回退全量下载", _label)

    logger.info("%s开始下载附件: %s", _label, att_url[:120])
    entries = []
    total_size = 0
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # 保留原始文件名（清理路径分隔符），以便分卷 zip 等格式正确识别
            safe_name = _re.sub(r'[/\\]', '_', filename) if filename else "att.bin"
            src_path = os.path.join(tmp, safe_name)
            # 流式下载：体积上限 / 磁盘水位 / 单bug预算 / 附件缓存由 attachment_guard 统一负责
            total_size = _stream_download(
                att_url, headers, src_path, timeout=timeout, bugid=bugid,
                filename=safe_name,
                max_bytes=(1000 * 1024 * 1024 * 1024 if ignore_archive_limit else _MAX_ATTACHMENT_BYTES),
                stop_event=stop_event, ignore_limit=ignore_archive_limit)
            logger.info("%s附件下载完成: size=%d bytes", _label, total_size)
            ok, names = _diag_archive_names(src_path)
            if not ok:
                _record_archive_type(filename, "full_extract", "failed", bugid)
                return {"ok": False, "entries": [], "reason": names, "size": total_size}
            entries = names
        _record_archive_type(filename, "full_extract", "success", bugid)
        return {"ok": True, "entries": entries, "reason": "", "size": total_size}
    except Exception as e:
        _record_archive_type(filename, "full_extract", "failed", bugid)
        return {"ok": False, "entries": [], "reason": f"下载/解压异常: {e}", "size": total_size}


def _diag_list_rar_multi_entries(parts: list, headers: dict, timeout: int, bugid: str = "") -> dict:
    """将 rar 分卷附件全部下载到同一目录，用 7z/UnRAR 列出条目名称

    :param parts: [(part_num, att), ...] 已按 part_num 排序
    :return: {"ok": bool, "entries": [str], "reason": str, "size": int}
    """
    import tempfile
    import httpx as _httpx
    _label = f"{bugid} " if bugid else ""
    total_size = 0
    try:
        with tempfile.TemporaryDirectory() as tmp:
            rar_dir = os.path.join(tmp, "rar_parts")
            os.makedirs(rar_dir, exist_ok=True)
            # 流式下载所有分卷到同一目录（保持原始文件名，7z 需要自动续卷）
            # 分卷总量单独设 2GB 上限，避免多卷累计把磁盘写满
            for _p, att in parts:
                fname = att.get("filename", "") or f"part{_p}.rar"
                dst = os.path.join(rar_dir, fname)
                logger.info("%s下载 rar 分卷: %s", _label, fname)
                remaining = _MAX_RAR_VOLUME_BYTES - total_size
                if remaining <= 0:
                    return {"ok": False, "entries": [],
                            "reason": f"rar 分卷总量超过 {_MAX_RAR_VOLUME_BYTES // 1024 // 1024 // 1024}GB 上限",
                            "size": total_size}
                total_size += _stream_download(
                    att.get("content", ""), headers, dst, timeout=timeout, bugid=bugid,
                    filename=fname, max_bytes=remaining)
            logger.info("%srar 分卷下载完成: %d bytes, %d 个卷", _label, total_size, len(parts))
            # 用第一卷的路径调用 7z/UnRAR 列出条目
            first_fname = parts[0][1].get("filename", "") or f"part{parts[0][0]}.rar"
            first_path = os.path.join(rar_dir, first_fname)
            ok, names = _diag_archive_names(first_path)
            if not ok:
                # 回退到 7z 命令行
                names = _diag_7z_list_entries(first_path, rar_dir)
                if not names:
                    return {"ok": False, "entries": [], "reason": f"7z 列出条目失败", "size": total_size}
            return {"ok": True, "entries": names if isinstance(names, list) else [], "reason": "", "size": total_size}
    except Exception as e:
        return {"ok": False, "entries": [], "reason": f"rar 分卷下载/解压异常: {e}", "size": total_size}


def _diag_7z_list_entries(archive_path: str, work_dir: str) -> list:
    """用 7z 命令行列出压缩包内条目名称，返回文件名列表或空列表"""
    import subprocess
    tool = _diag_7z_tool_path()
    if not tool:
        return []
    try:
        result = subprocess.run([tool, "l", archive_path], capture_output=True, timeout=120, check=False,
                                cwd=work_dir)
        output = result.stdout.decode("utf-8", errors="ignore")
        entries = []
        # 7z l 输出格式：每行一个文件，跳过头部信息
        in_file_list = False
        for line in output.splitlines():
            line = line.strip()
            if line.startswith("---"):
                in_file_list = not in_file_list
                continue
            if in_file_list and line:
                # 7z 输出格式：日期 时间 属性 大小 压缩后 文件名
                parts = line.split()
                if len(parts) >= 6:
                    fname = " ".join(parts[5:])
                    if not fname.endswith("/"):
                        entries.append(fname)
        return entries
    except Exception as e:
        logger.warning("7z 列出条目失败: %s", e)
        return []


def _diag_archive_names(path: str) -> tuple:
    """列出压缩包内条目名称（支持 zip/7z/tar/rar），返回 (ok, 名称列表或失败原因)"""
    import tarfile
    import zipfile
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                return True, [n for n in zf.namelist() if not n.endswith("/")]
    except Exception as e:
        return False, f"zip 打开失败: {e}"
    try:
        import py7zr
        if py7zr.is_7zfile(path):
            with py7zr.SevenZipFile(path, "r") as zf:
                return True, [n for n in zf.getnames() if not n.endswith("/")]
    except ImportError:
        pass
    except Exception as e:
        return False, f"7z 打开失败: {e}"
    try:
        with tarfile.open(path) as tf:
            return True, [m.name for m in tf.getmembers() if m.isfile()]
    except Exception:
        pass
    # 单文件 gzip：内部只有一份内容，名称去掉 .gz
    try:
        if str(path).lower().endswith(".gz"):
            import gzip
            with gzip.open(path, "rb") as gf:
                gf.read(1)
            bname = os.path.basename(path)
            return True, [bname[:-3] if bname.lower().endswith(".gz") else bname + ".out"]
    except Exception as e:
        return False, f"gz 打开失败: {e}"
    # rar 支持
    try:
        import rarfile
        if _setup_rarfile() and rarfile.is_rarfile(path):
            with rarfile.RarFile(path) as rf:
                return True, [n for n in rf.namelist() if not n.endswith("/")]
    except ImportError:
        pass
    except rarfile.NeedFirstVolume:
        return False, "rar 分卷压缩包，需要第一卷"
    except Exception as e:
        return False, f"rar 打开失败: {e}"
    return False, "非 zip/7z/tar/rar 格式，无法解压"


def _diag_archive_read_heads(path: str, names: list, size: int = 65536) -> dict:
    """批量读取压缩包内多个文件的头部内容（支持 zip/7z/tar/rar），返回 {name: 头部文本}

    7z 一次性 extract 全部目标，避免 solid 归档重复解压。
    """
    import zipfile
    import tarfile
    result = {}
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                for n in names:
                    try:
                        with zf.open(n) as f:
                            result[n] = f.read(size).decode("utf-8", errors="ignore")
                    except Exception:
                        continue
            return result
        if tarfile.is_tarfile(path):
            with tarfile.open(path) as tf:
                name_set = set(names)
                for member in tf.getmembers():
                    if not member.isfile() or member.name not in name_set:
                        continue
                    try:
                        f = tf.extractfile(member)
                        if f:
                            result[member.name] = f.read(size).decode("utf-8", errors="ignore")
                            f.close()
                    except Exception:
                        continue
            return result
        # 7z 格式（解压前按条目大小过滤：7z 需整块落盘，超大条目先剔除）
        import py7zr
        if py7zr.is_7zfile(path):
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                with py7zr.SevenZipFile(path, "r") as zf:
                    _size_map = {getattr(i, "filename", ""): getattr(i, "uncompressed", 0) or 0
                                 for i in zf.list()}
                    names, _skipped = _filter_large_entries(names, _size_map, label="7z 压缩包")
                    if names:
                        zf.extract(tmp, targets=names)
                for n in names:
                    fp = os.path.join(tmp, n)
                    if os.path.exists(fp):
                        try:
                            with open(fp, "rb") as f:
                                result[n] = f.read(size).decode("utf-8", errors="ignore")
                        except Exception:
                            continue
            return result
        # rar 格式（解压前按条目大小过滤：rarfile 只能整条目解压）
        import rarfile
        if _setup_rarfile() and rarfile.is_rarfile(path):
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                with rarfile.RarFile(path) as rf:
                    try:
                        _size_map = {m.filename: m.file_size for m in rf.infolist()}
                    except Exception:
                        _size_map = {}
                    names, _skipped = _filter_large_entries(names, _size_map, label="rar 压缩包")
                    for n in names:
                        try:
                            rf.extract(n, tmp)
                        except Exception:
                            continue
                for n in names:
                    fp = os.path.join(tmp, n)
                    if os.path.exists(fp):
                        try:
                            with open(fp, "rb") as f:
                                result[n] = f.read(size).decode("utf-8", errors="ignore")
                        except Exception:
                            continue
            return result
    except Exception as e:
        logger.warning("批量读取压缩包内文件失败 %s: %s", os.path.basename(path), e)
    return result


_LOG_NAME_HINTS = ("gmlog", "logcat", "dltlog", "bllog", "logger", "pataclogger", "log_")
_LOG_ARCHIVE_SUFFIXES = (".7z", ".rar", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")


def _has_log_attachments(attachments: list) -> bool:
    """判断 Jira 附件中是否包含任何可用于日志分析的附件。

    满足以下任一条件即视为"有日志附件"：
    - 压缩包（.7z/.rar/.zip/.tar/.gz/.tgz/.bz2/.xz/.zst，含分卷 .zip.001 等）
    - .txt 文件
    - .log 文件
    - logcat 文件（无后缀，文件名为 logcat）
    """
    from src.clients.jira_client import is_suffixless_logcat
    for att in attachments:
        fn = (att.get("filename", "") or "").lower().strip()
        if not fn:
            continue
        # 压缩包（含分卷：.zip.001 / .7z.002 / .rar.003 等）
        if any(fn.endswith(s) for s in _LOG_ARCHIVE_SUFFIXES):
            return True
        if _SPLIT_ARCHIVE_RE.search(fn):
            _base = _SPLIT_ARCHIVE_RE.sub("", fn)
            if any(_base.endswith(s) for s in _LOG_ARCHIVE_SUFFIXES):
                return True
        # .txt / .log
        if fn.endswith(".txt") or fn.endswith(".log"):
            return True
        # logcat（无后缀的 logcat 文件）
        if is_suffixless_logcat(fn):
            return True
    return False


def _parse_any_log_filename_time(fname: str):
    """从日志包文件名解析抓包时间（复用 jira_client 的实现）"""
    from src.clients.jira_client import parse_log_filename_time
    return parse_log_filename_time(fname)


def _diag_gmlogger_times(attachments: list) -> list:
    """识别 gmlogger 日志附件并解析文件名时间，返回 [(时间字符串, datetime)]

    仅 gmlogger/gmlog 外层文件名可作为参考时间；pataclogger、哈希前缀 .7z 等
    普通压缩包外层文件名不参与（其包内 main 时间由 _diag_gmlogger_main_times 提取）。
    """
    times = []
    for att in attachments:
        fname = att.get("filename", "") or ""
        if not fname:
            continue
        fn_lower = fname.lower()
        # 视频/图片不是日志包
        if fn_lower.endswith(_VIDEO_SUFFIXES) or fn_lower.endswith(_IMAGE_SUFFIXES):
            continue
        # .txt / logcat 文件名一律不作为时间来源；.log 仅 main.log 允许。
        _base = os.path.basename(fn_lower)
        if fn_lower.endswith(".txt"):
            continue
        if fn_lower.endswith(".log") and "main" not in _base:
            continue
        # 只允许 gmlogger 文件名参与时间；普通 zip/rar/7z 等文件名不可用。
        if not ("gmlogger" in fn_lower or fn_lower.startswith("gmlog")):
            continue
        _base = os.path.basename(fn_lower)
        is_logish = (
            any(h in fn_lower for h in _LOG_NAME_HINTS)
            or (_base.endswith(".log") and "main" in _base)
            or fn_lower.endswith(_LOG_ARCHIVE_SUFFIXES)
        )
        if not is_logish:
            continue
        t = _parse_any_log_filename_time(fname)
        if t:
            times.append(t)
    return times


def _align_time_to_gmlogger(issue: dict, tt: str, attachments: list) -> str:
    """把提取时间对齐到 gmlogger 抓包时间，并统一过时间约束。"""
    result = _align_time_to_gmlogger_impl(issue, tt, attachments)
    return _guard_extracted_time(issue, result, attachments, force_video=True)


def _align_time_to_gmlogger_impl(issue: dict, tt: str, attachments: list) -> str:
    """把提取时间对齐到 gmlogger 抓包时间，减少“时间过滤后日志为空”。

    - 提取时间缺失 → 用最近的 gmlogger 文件名时间；
    - 提取时间比抓包晚 >5 分钟 → 用抓包时间；
    - 提取时间与最近抓包相差 >30 分钟 → 用最近抓包时间；
    - 其余保持原值。
    """
    try:
        gm = _diag_gmlogger_times(attachments or [])
    except Exception:
        gm = []
    if not gm:
        # 没有 gmlogger 文件名时间：先用视频 OCR 缓存兜底
        try:
            _vcache = _load_video_time_cache()
            _bugid = str(issue.get("key") or "")
            for _a in (attachments or []):
                _fn = str(_a.get("filename", "") or "")
                if not _fn.lower().endswith((".mp4", ".mov", ".avi", ".mkv")):
                    continue
                _ct = (_vcache.get(f"{_bugid}:{_fn}") or {}).get("time")
                if _ct:
                    _created = _ts_parse_datetime(str((issue.get("fields") or {}).get("created") or "")[:19])
                    _ct_dt = _ts_parse_datetime(str(_ct))
                    if _ct_dt and _created and abs((_created - _ct_dt).days) > 7:
                        continue  # 缓存时间与工单创建时间相差过大，视为失效
                    if not _ct_dt:
                        _m = __import__("re").match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(_ct).strip())
                        if _created and _m:
                            return _created.replace(hour=int(_m.group(1)), minute=int(_m.group(2)),
                                                    second=int(_m.group(3) or 0), microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
                    return _ct
        except Exception:
            pass
        # 不再用视频文件名时间兜底：文件名里的时间是录制/导出时间，不代表问题发生时间
        return tt
    gm_sorted = sorted(gm, key=lambda x: x[1])
    latest = gm_sorted[-1][1]
    if not tt:
        return latest.strftime("%Y-%m-%d %H:%M:%S")
    dt = _ts_parse_datetime(str(tt))
    if not dt:
        # 只有时分：用最近抓包的日期补全
        return _fill_time_with_ref_date(str(tt), gm_sorted) or tt
    # 提取时间优先原样保留，不做“往前减 3 分钟”的对齐
    return tt


def _diag_7z_tool_path() -> str:
    """定位本机 7z 可执行文件（用于 rar 解压），未找到返回空串

    搜索顺序：项目 tools 目录 → 系统安装路径 → PATH
    """
    import shutil
    # 优先查找项目内工具目录
    project_tools = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools", "7-Zip")
    candidates = [
        os.path.join(project_tools, "7z.exe"),
        os.path.join(project_tools, "7za.exe"),
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return shutil.which("7z") or shutil.which("7za") or ""


def _setup_rarfile() -> bool:
    """配置 rarfile 使用可用的解压工具（UnRAR.exe / 7z.exe），返回是否配置成功"""
    try:
        import rarfile
    except ImportError:
        return False
    # 搜索可用工具
    tools_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools", "7-Zip")
    unrar_path = os.path.join(tools_dir, "UnRAR.exe")
    sevenz_path = _diag_7z_tool_path()
    # 优先使用 UnRAR.exe
    if os.path.exists(unrar_path):
        rarfile.UNRAR_TOOL = unrar_path
        return True
    # 回退到 7z.exe
    if sevenz_path:
        rarfile.SEVENZIP_TOOL = sevenz_path
        return True
    # 检查 PATH 中的 unrar / 7z
    import shutil
    for tool in ("unrar", "7z", "7za"):
        found = shutil.which(tool)
        if found:
            rarfile.UNRAR_TOOL = found
            return True
    return False


def _diag_parse_main_log_suffix_time(bname: str):
    """解析 main.log 后面的日志时间（main.log 前面/外层包名通常是创建时间，不准确）

    支持 main.log_2026_10_25_20_39_50、main.log-2026-10-25-20-39-50、main.log20261025203950 等。
    """
    low = bname.lower()
    pos = low.rfind("main.log")
    if pos < 0:
        return None
    tail = bname[pos + len("main.log"):]
    m = re.search(r"(20\d{2})[-_](\d{1,2})[-_](\d{1,2})[-_ T]?(\d{1,2})[-_:](\d{1,2})(?:[-_:](\d{1,2}))?", tail)
    if m:
        groups = m.groups()
    else:
        m2 = re.search(r"(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", tail)
        if not m2:
            return None
        groups = m2.groups()
    try:
        ts = datetime(int(groups[0]), int(groups[1]), int(groups[2]),
                      int(groups[3]), int(groups[4]), int(groups[5] or 0))
        return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
    except ValueError:
        return None


def _diag_parse_main_time(bname: str, head: str = ""):
    """从 main 文件名或文件头内容提取时间，返回 (时间字符串, datetime) 或 None

    依次尝试：main.log 后面的日志时间 → 常规附件名格式 → 下划线分隔格式 → 文件头首条日志时间戳。
    """
    # main.log 后面的时间才是日志时间，优先于前面的包名/目录名时间
    _suffix = _diag_parse_main_log_suffix_time(bname)
    if _suffix:
        return _suffix
    parsed = _diag_parse_entry_time(bname)
    if parsed:
        return parsed
    mu = re.search(r"(20\d{2})[-_](\d{1,2})[-_](\d{1,2})[-_ ](\d{1,2})[-_](\d{1,2})(?:[-_](\d{1,2}))?", bname)
    if mu:
        try:
            ts = datetime(int(mu.group(1)), int(mu.group(2)), int(mu.group(3)),
                          int(mu.group(4)), int(mu.group(5)), int(mu.group(6) or 0))
            return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
        except ValueError:
            pass
    if head:
        mh = re.search(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", head)
        if mh:
            ts = _ts_parse_datetime(mh.group(1).replace("T", " "))
            if ts:
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
    return None


def _file_not_empty(path: str) -> bool:
    """文件存在且大小大于 0（空分卷/空日志不能作为时间命中基准）"""
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _diag_scan_entry_times(names: list) -> list:
    """扫描压缩包内 main.log 条目文件名中的时间戳（去重），返回 [(时间字符串, datetime)]

    只筛选文件名包含 main.log 的条目（如 main.log_2022_9_16_9_37.gz），
    这些文件的时间戳是日志记录的权威时间戳，任一命中目标时间窗口即可验证通过。
    """
    times = []
    seen = set()
    for n in names:
        bname = os.path.basename(n).lower()
        if "main.log" not in bname:
            continue
        parsed = _diag_parse_main_time(os.path.basename(n), "")
        if parsed and parsed[0] not in seen:
            seen.add(parsed[0])
            times.append(parsed)
    return times


def _diag_probe_tar_main_times(archive_path: str) -> dict:
    """直接遍历 tar/tar.gz 成员读取 main 时间，不展开到磁盘。

    返回值与 _diag_gmlogger_main_times 兼容。
    """
    import tarfile
    try:
        with tarfile.open(archive_path) as tf:
            # 0 字节空分卷不参与命中，避免命中空日志导致后续按时间过滤为空
            members = [m for m in tf.getmembers() if m.isfile() and m.size > 0]
            all_names = [m.name for m in members]
            main_members = []
            for m in members:
                if "main.log" in os.path.basename(m.name).lower():
                    main_members.append(m)
            main_members.sort(key=lambda m: (not m.name.lower().endswith((".log", ".txt")), m.name))
            main_entries = [os.path.basename(m.name) for m in main_members[:5]]
            main_times = []
            for m in main_members[:5]:
                head = ""
                try:
                    f = tf.extractfile(m)
                    if f is not None:
                        head = f.read(65536).decode("utf-8", errors="ignore")
                except Exception:
                    pass
                parsed = _diag_parse_main_time(os.path.basename(m.name), head)
                if parsed:
                    main_times.append(parsed)
            return {
                "status": "ok", "reason": "",
                "main_entries": main_entries, "main_times": main_times,
                "all_times": _diag_scan_entry_times(all_names),
            }
    except Exception as e:
        return {"status": "failed", "reason": f"tar 读取失败: {e}",
                "main_entries": [], "main_times": [], "all_times": []}


def _diag_extract_to_dir(archive_path: str, extract_dir: str) -> tuple:
    """解压压缩包到指定目录，返回 (成功, 文件路径列表或失败原因)"""
    import zipfile
    import tarfile
    try:
        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(extract_dir)
                return True, [os.path.join(extract_dir, n) for n in zf.namelist() if not n.endswith("/")]
    except Exception as e:
        return False, f"zip 解压失败: {e}"
    try:
        import py7zr
        if py7zr.is_7zfile(archive_path):
            with py7zr.SevenZipFile(archive_path, "r") as zf:
                zf.extractall(extract_dir)
                return True, [os.path.join(extract_dir, n) for n in zf.getnames() if not n.endswith("/")]
    except ImportError:
        pass
    except Exception as e:
        return False, f"7z 解压失败: {e}"
    try:
        with tarfile.open(archive_path) as tf:
            tf.extractall(extract_dir)
            return True, [os.path.join(extract_dir, m.name) for m in tf.getmembers() if m.isfile()]
    except Exception:
        pass
    # 单文件 gzip（非 tar.gz）：直接解出内容，文件名去掉 .gz
    try:
        if str(archive_path).lower().endswith(".gz"):
            import gzip
            base = os.path.basename(archive_path)
            out_name = base[:-3] if base.lower().endswith(".gz") else base + ".out"
            out_path = os.path.join(extract_dir, out_name or "main.log")
            with gzip.open(archive_path, "rb") as src, open(out_path, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
            return True, [out_path]
    except Exception as e:
        return False, f"gz 解压失败: {e}"
    try:
        import rarfile
        if _setup_rarfile() and rarfile.is_rarfile(archive_path):
            with rarfile.RarFile(archive_path) as rf:
                rf.extractall(extract_dir)
                return True, [os.path.join(extract_dir, n) for n in rf.namelist() if not n.endswith("/")]
    except ImportError:
        pass
    except Exception as e:
        return False, f"rar 解压失败: {e}"
    return False, "不支持的压缩包格式"


def _diag_find_main_in_tree(base_dir: str, max_depth: int = 3) -> tuple:
    """在解压目录树中递归查找 main 相关文件，支持嵌套压缩包（最深 max_depth 层）

    探索策略：每层若有多个子文件夹且都不含 gmlogger/main 关键词则停止探索。
    :return: (main_files, all_basenames)
        main_files: main 相关文件绝对路径列表
        all_basenames: 所有文件名列表（用于 _diag_scan_entry_times 时间扫描）
    """
    import re as _re

    def _has_hint(name: str) -> bool:
        """路径或名称中是否含 gmlogger / main 关键词"""
        nl = name.lower()
        return "main" in nl or "gmlog" in nl or "pataclogger" in nl

    def _walk(directory: str, depth: int) -> tuple:
        """递归查找，返回 (main_files, all_basenames)"""
        if depth > max_depth:
            return [], []
        mains, alls = [], []
        sub_dirs = []
        for entry in os.scandir(directory):
            if entry.is_file(follow_symlinks=False):
                alls.append(entry.name)
                bnl = entry.name.lower()
                if ("main.log" in bnl or "main_" in bnl) and bnl.endswith((".log", ".txt", ".gz")):
                    mains.append(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                sub_dirs.append(entry.path)
        # 子文件夹探索：多个子文件夹时仅探索含 gmlogger/main 关键词的，无匹配则停止
        if sub_dirs:
            if len(sub_dirs) > 1:
                targets = [d for d in sub_dirs if _has_hint(os.path.basename(d))]
                if not targets:
                    return mains, alls
            else:
                targets = sub_dirs
            for sd in targets:
                sm, sa = _walk(sd, depth + 1)
                mains.extend(sm)
                alls.extend(sa)
        # 查找嵌套压缩包并递归解压探索（深度 +1）
        nested = []
        for entry in os.scandir(directory):
            if entry.is_file(follow_symlinks=False) and _re.search(
                    r"\.(zip|7z|tar|gz|rar)$", entry.name, _re.I):
                nested.append(entry.path)
        if nested and depth < max_depth:
            for na in nested[:2]:  # 每层最多处理 2 个嵌套压缩包
                sub_dir = na + "_ext"
                os.makedirs(sub_dir, exist_ok=True)
                ok, _ = _diag_extract_to_dir(na, sub_dir)
                if ok:
                    sm, sa = _walk(sub_dir, depth + 1)
                    mains.extend(sm)
                    alls.extend(sa)
        return mains, alls

    return _walk(base_dir, 1)


def _diag_rar_main_times(rar_first: str, work_dir: str) -> dict:
    """解压 rar 提取包内 main 相关文件的时间，返回结构与 _diag_gmlogger_main_times 一致

    优先使用 rarfile + UnRAR.exe，回退到 7z.exe
    """
    import subprocess
    main_dir = os.path.join(work_dir, "rar_main")
    os.makedirs(main_dir, exist_ok=True)
    tool = _diag_7z_tool_path()
    use_rarfile = _setup_rarfile()
    if not tool and not use_rarfile:
        return {"status": "failed", "reason": "未找到 rar 解压工具（请安装 7-Zip 或 UnRAR）", "main_entries": [], "main_times": []}
    # 提取 main 相关文件
    extracted = False
    if use_rarfile:
        try:
            import rarfile
            with rarfile.RarFile(rar_first) as rf:
                # 筛选 main 相关条目
                main_targets = [n for n in rf.namelist() if "main" in os.path.basename(n).lower()]
                if main_targets:
                    for n in main_targets:
                        rf.extract(n, main_dir)
                    extracted = True
                else:
                    # 未找到 main，解压全部前5个文件用于时间探测
                    all_names = [n for n in rf.namelist() if not n.endswith("/")][:5]
                    if all_names:
                        for n in all_names:
                            rf.extract(n, main_dir)
                        extracted = True
        except Exception as e:
            logger.warning("rarfile 解压失败: %s", e)
    # 回退到 7z.exe
    if not extracted and tool:
        try:
            subprocess.run([tool, "x", rar_first, f"-o{main_dir}", "*main*", "-y"],
                           capture_output=True, timeout=300, check=False)
            extracted = True
        except Exception as e:
            return {"status": "failed", "reason": f"rar 解压异常: {e}", "main_entries": [], "main_times": []}
    if not extracted:
        return {"status": "failed", "reason": "rar 解压失败（无可用工具）", "main_entries": [], "main_times": []}
    # 递归扫描解出的文件树（支持嵌套压缩包，最深 3 层）
    main_files, all_names = _diag_find_main_in_tree(main_dir, max_depth=3)
    # 空分卷（0 字节）不参与命中
    _empty_names = {os.path.basename(p) for p in main_files if not _file_not_empty(p)}
    main_files = [p for p in main_files if os.path.basename(p) not in _empty_names]
    all_names = [n for n in all_names if n not in _empty_names]
    main_files.sort(key=lambda p: (not p.lower().endswith((".log", ".txt")), p))
    main_files = main_files[:5]
    main_times = []
    for fp in main_files:
        head = ""
        try:
            with open(fp, "rb") as f:
                head = f.read(65536).decode("utf-8", errors="ignore")
        except Exception:
            pass
        parsed = _diag_parse_main_time(os.path.basename(fp), head)
        if parsed:
            main_times.append(parsed)
    logger.info("rar 内包探测: %s, main 文件 %d 个, 提取时间 %d 个",
                os.path.basename(rar_first), len(main_files), len(main_times))
    all_times = _diag_scan_entry_times(all_names)
    return {"status": "ok", "reason": "",
            "main_entries": [os.path.basename(p) for p in main_files],
            "main_times": main_times, "all_times": all_times}


def _diag_download_archives(attachments: list, headers: dict, timeout: int, problem_time: str, bugid: str = "") -> tuple:
    """逐个下载压缩包附件并解压，比对解压文件名与错误时间（前后5分钟），返回 (archive_results, matched_any)

    支持 rar 分卷（part1.rar, part2.rar 等）统一处理。
    """
    import re as _re
    import tempfile
    import httpx as _httpx
    from src.clients.jira_client import _ARCHIVE_SUFFIXES
    archive_results = []
    matched_any = False
    _label = f"{bugid} " if bugid else ""
    _ATTACH_BUDGET.begin_bug(bugid)  # 每个 bug 的附件预算独立计数
    # 连续解压失败计数器：超过阈值时停止下载（避免无意义的附件下载浪费时间和带宽）
    consecutive_fail_count = 0
    MAX_CONSECUTIVE_FAILS = 3  # 连续失败3次后停止下载

    # 预处理：对 rar 分卷附件按基础名分组
    rar_groups = {}  # base_name -> [(part_num, att), ...]
    processed_fnames = set()
    for att in attachments:
        fname = att.get("filename", "") or ""
        if not fname or not any(fname.lower().endswith(s) for s in _ARCHIVE_SUFFIXES):
            continue
        # 匹配 rar 分卷模式：filename.part1.rar, filename.part01.rar 等
        m = _re.match(r"^(.+)\.part(\d+)\.rar$", fname, _re.I)
        if m:
            base = m.group(1)
            part = int(m.group(2))
            rar_groups.setdefault(base, []).append((part, att))
        else:
            # 非分卷附件，单独处理
            rar_groups[fname] = [(0, att)]

    # 对每个分组统一处理
    for base, parts in rar_groups.items():
        if bugid:
            _check_diag_cancel(bugid)
        # 检查连续解压失败次数，超过阈值时停止下载
        if consecutive_fail_count >= MAX_CONSECUTIVE_FAILS:
            logger.warning("%s连续 %d 个附件解压失败，停止下载剩余附件", _label, consecutive_fail_count)
            break
        parts.sort(key=lambda x: x[0])
        is_multi_part_rar = len(parts) > 1 and base.lower().endswith(".rar")

        if is_multi_part_rar:
            # rar 分卷：将所有卷下载到同一目录，用 7z 列出条目
            info = {"filename": f"{base} (分卷{len(parts)}个)", "size": sum(a.get("size", 0) for _, a in parts),
                    "entries": [], "matched_entries": [], "status": "", "reason": ""}
            logger.info("%s处理 rar 分卷: %s (%d 个卷)", _label, base, len(parts))
            try:
                res = _diag_list_rar_multi_entries(parts, headers, timeout, bugid)
            except Exception as e:
                logger.warning("%srar 分卷处理异常 %s: %s", _label, base, e)
                info["status"], info["reason"] = "下载失败", str(e)
                archive_results.append(info)
                consecutive_fail_count += 1
                continue
            if not res["ok"]:
                logger.warning("%srar 分卷解压失败 %s: %s", _label, base, res["reason"])
                info["status"], info["reason"] = "无法解压", res["reason"]
                archive_results.append(info)
                consecutive_fail_count += 1
                continue
            consecutive_fail_count = 0
            info["entries"] = res["entries"]
            main_log_entries = [n for n in res["entries"] if "main.log" in os.path.basename(n).lower()]
            matched = [n for n in main_log_entries
                       if _diag_match_time_window(os.path.basename(n), problem_time, 5)[0]]
            info["matched_entries"] = matched
            info["status"] = "已解压"
            if matched:
                matched_any = True
            logger.info("%srar 分卷处理完成: %s, 条目数=%d, 匹配=%d", _label, base, len(res["entries"]), len(matched))
            archive_results.append(info)
        else:
            # 非分卷附件：单独处理
            _p, att = parts[0]
            fname = att.get("filename", "")
            logger.info("%s开始处理附件: %s (size=%s)", _label, fname, att.get("size", "unknown"))
            info = {"filename": fname, "size": att.get("size", 0), "entries": [],
                    "matched_entries": [], "status": "", "reason": ""}
            try:
                res = _diag_list_archive_entries(att.get("content", ""), headers, timeout, bugid)
            except Exception as e:
                logger.warning("%s附件处理异常 %s: %s", _label, fname, e)
                info["status"], info["reason"] = "下载失败", str(e)
                archive_results.append(info)
                consecutive_fail_count += 1
                continue
            if not res["ok"]:
                logger.warning("%s附件解压失败 %s: %s", _label, fname, res["reason"])
                info["status"], info["reason"] = "无法解压", res["reason"]
                archive_results.append(info)
                consecutive_fail_count += 1
                continue
            # 解压成功，重置计数器
            consecutive_fail_count = 0
            info["entries"] = res["entries"]
            # 只筛选文件名包含 main.log 的条目做时间比对（如 main.log_2022_9_16_9_37.gz）
            main_log_entries = [n for n in res["entries"] if "main.log" in os.path.basename(n).lower()]
            matched = [n for n in main_log_entries
                       if _diag_match_time_window(os.path.basename(n), problem_time, 5)[0]]
            info["matched_entries"] = matched
            info["status"] = "已解压"
            if matched:
                matched_any = True
            logger.info("%s附件处理完成: %s, 条目数=%d, 匹配=%d", _label, fname, len(res["entries"]), len(matched))
            archive_results.append(info)
    return archive_results, matched_any


def _check_archives_corrupted(gm_probe_result: dict, attachments: list) -> bool:
    """检查是否所有压缩包都探测失败（压缩包损坏）

    只有当所有压缩包都无法探测/解压时才算损坏。
    部分损坏但仍能探测/解压到 main.log 相关内容不算损坏。
    """
    if gm_probe_result.get("status") != "failed":
        return False
    reason = gm_probe_result.get("reason", "")
    # 排除无压缩包的情况
    if "无 gmlogger" in reason or "无有效" in reason:
        return False
    # 排除超时情况（可重试）
    if "超时" in reason:
        return False
    # 确认附件中确实有压缩包
    import re as _re
    has_archive = any(
        _re.search(r"\.(zip|7z|rar|tar|gz)$", (a.get("filename", "") or "").lower())
        for a in attachments
    )
    return has_archive


# main 命中容差（秒）：与分卷时间相差 2 分钟内视为同一时刻
_MAIN_HIT_TOLERANCE = 120


def _complete_time_with_ref(ts: str, ref_dt) -> str:
    """仅时分的时间用命中分卷的日期补全；完整时间原样返回

    先命中再补全：只有命中 main 分卷后，才用命中分卷上的日期补全时分。
    """
    if _ts_parse_datetime(str(ts)[:19]) or ref_dt is None:
        return str(ts)
    _hms = _parse_ocr_hhmm(ts)
    if not _hms:
        return str(ts)
    return ref_dt.replace(hour=_hms[0], minute=_hms[1], second=_hms[2],
                          microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def _match_best_candidate(cands: list, times: list) -> tuple:
    """在候选时间与 main 分卷时间之间找差距最小且在容差内的一对

    - 提取到完整时间（带日期）：按完整 datetime 比对，日期不同即不命中
    - 提取到仅时分：只比对时分（允许跨零点），命中后再用命中分卷的日期补全
    - 返回的 ts 始终是提取到的原候选时间，不用分卷时间替换
    返回 (候选时间, 差值秒, 命中的分卷 datetime)；都不在容差内返回 ("", None, None)。
    """
    best_ts, best_diff, best_dt = "", None, None
    for _c in cands:
        _cdt = _ts_parse_datetime(str(_c)[:19])
        _hms = None if _cdt else _parse_ocr_hhmm(_c)
        if not _cdt and not _hms:
            continue
        for _ts, _dt in times:
            if _dt is None:
                continue
            if _cdt:
                _diff = abs((_dt - _cdt).total_seconds())
            else:
                _ref = _dt.replace(hour=_hms[0], minute=_hms[1], second=_hms[2], microsecond=0)
                _diff = abs((_dt - _ref).total_seconds())
                _diff = min(_diff, 86400 - _diff)
            if best_diff is None or _diff < best_diff:
                best_ts, best_diff, best_dt = str(_c), _diff, _dt
    if best_diff is not None and best_diff <= _MAIN_HIT_TOLERANCE:
        return best_ts, best_diff, best_dt
    return "", None, None


def _main_hit_best(issue: dict, candidates: list, attachments: list,
                   headers: dict, timeout: int, bugid: str) -> tuple:
    """在候选时间中挑出与包内 main 分卷时间差距最小的一个

    返回 (命中时间字符串, 差值秒)；未命中返回 ("", None)。
    - 容差 2 分钟，多个候选（如多张图片分别提取到 11:35/11:36）取差距最小的
    - 无压缩包时无法验证，直接采用第一个候选
    - 空分卷已在探测阶段剔除，不会命中空日志
    - 部分探测未命中时回退全量解压重试
    - 1970 RTC 场景在无 2020+ 参考时间时保留
    """
    _cands = [str(c) for c in (candidates or []) if c]
    if not _cands:
        return "", None
    archives = [a for a in (attachments or [])
                if (a.get("filename") or "").lower().endswith(
                    (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst"))
                or re.search(r"\.(zip|7z|rar)\.\d+$", (a.get("filename") or "").lower())
                or re.search(r"\.z\d{1,3}$", (a.get("filename") or "").lower())]
    if not archives:
        return _cands[0], 0
    try:
        probe = _diag_gmlogger_main_times(
            attachments, headers, timeout, bugid, include_non_gmlogger=True,
            ignore_archive_limit=True)
        times = (probe.get("main_times") or []) + (probe.get("all_times") or [])
        _pick_ts, _pick_diff, _pick_dt = _match_best_candidate(_cands, times)
        if _pick_ts:
            # 先命中：时分命中后用命中分卷的日期补全
            return _complete_time_with_ref(_pick_ts, _pick_dt), _pick_diff
        if probe.get("partial"):
            logger.info("部分探测未命中，回退全量解压: %s", _cands[0])
            probe2 = _diag_gmlogger_main_times(
                attachments, headers, timeout, bugid, include_non_gmlogger=True,
                ignore_archive_limit=True, force_full=True)
            times2 = (probe2.get("main_times") or []) + (probe2.get("all_times") or [])
            _pick_ts, _pick_diff, _pick_dt = _match_best_candidate(_cands, times2)
            if _pick_ts:
                return _complete_time_with_ref(_pick_ts, _pick_dt), _pick_diff
        # 1970 RTC 特殊：无 2026 参考时保留候选时间
        for _c in _cands:
            _cdt = _ts_parse_datetime(str(_c)[:19])
            if _cdt and _cdt.year == 1970 and not any(dt.year >= 2020 for _, dt in times):
                return _c, 0
    except Exception as e:
        logger.warning("main 命中校验失败: %s", e)
    return "", None


def _comment_time_hits_main(issue: dict, comment_tt: str, attachments: list,
                            headers: dict, timeout: int, bugid: str) -> bool:
    """时间是否能在压缩包 main 时间中命中（容差 2 分钟，取差距最小的分卷）

    - 无压缩包时无法验证，返回 True
    - 提取到仅时分时只比对时分，提取到完整时间才完整比对（日期不同不命中）
    - 命中集合为包内 main_times + all_times（空分卷已在探测阶段剔除）
    - 部分探测未命中时回退全量解压重试
    - 1970 RTC 场景在无 2020+ 参考时间时保留
    """
    _tt_s = str(comment_tt)[:19]
    if not _ts_parse_datetime(_tt_s) and not _parse_ocr_hhmm(comment_tt):
        return False
    _hit_ts, _hit_diff = _main_hit_best(issue, [comment_tt], attachments, headers, timeout, bugid)
    if _hit_ts:
        if _hit_diff:
            logger.info("main 命中: %s（最接近分卷相差 %.0f 秒，容差 %d 秒）",
                        _hit_ts, _hit_diff, _MAIN_HIT_TOLERANCE)
        return True
    return False


def _diag_gmlogger_main_times(attachments: list, headers: dict, timeout: int, bugid: str = "", include_non_gmlogger: bool = False,
                              ignore_archive_limit: bool = False, force_full: bool = False) -> dict:
    """下载 gmlogger 压缩包（支持 .001/.002 分卷合并），查找包内 main 相关 log 文件并提取时间

    外侧文件名时间可能不准，包内 main log 的时间才是日志记录的权威时间戳。
    时间提取：先解析 main 文件名，无时间则读取文件头部内容提取首条日志时间。
    :return: {"status": "ok"/"failed", "reason": 失败原因, "main_entries": [文件名], "main_times": [(时间字符串, datetime)]}
    """
    import re as _re
    import tempfile
    import httpx as _httpx
    import time as _time
    # 按基础名分组收集分卷：支持 .zip.001 后缀式与 .part1.rar 嵌入式命名，后缀数字为分卷号（单卷为0）
    _ATTACH_BUDGET.begin_bug(bugid)  # 每个 bug 的附件预算独立计数
    groups = {}
    for att in attachments:
        fname = att.get("filename", "") or ""
        _fn = fname.lower()
        # 日志包：gmlogger/gmlog/log_/pataclogger 等，或直接是 .log/.txt
        if not include_non_gmlogger and not (any(h in _fn for h in _LOG_NAME_HINTS) or _fn.endswith((".log", ".txt"))):
            continue
        m = _re.search(r"(?:\.part(\d+))?\.(zip|7z|rar|tar|tgz|gz|bz2|xz)(\.(\d{2,3}))?$", fname, _re.I)
        if m:
            part = int(m.group(1) or m.group(4) or 0)
            base = fname[:m.start()] + "." + m.group(2).lower()
        else:
            # 标准 ZIP 分卷：xxx.z01 + xxx.z02 + ... + xxx.zip
            mz = _re.match(r"^(.*)\.z(\d{1,3})$", fname, _re.I)
            if not mz:
                continue
            base = mz.group(1) + ".zip"
            part = int(mz.group(2))
        groups.setdefault(base, []).append((part, att))
    if not groups:
        return {"status": "failed", "reason": "无 gmlogger 压缩包附件", "main_entries": [], "main_times": []}
    # 只优先处理上传日期最新的日志包；同组多分卷取最新上传时间
    def _group_upload(ps):
        vals = [_ts_parse_datetime(str(a.get("created") or "")[:19]) for _p, a in ps]
        vals = [v for v in vals if v]
        return max(vals) if vals else datetime.min
    groups = dict(sorted(groups.items(), key=lambda kv: _group_upload(kv[1]), reverse=True))
    logger.info("gmlogger 包排序：%s", " > ".join(
        f"{os.path.basename(k)}@{_group_upload(v).strftime('%m-%d %H:%M') if _group_upload(v) != datetime.min else '?'}"
        for k, v in groups.items()))
    # 超大包上限：ZIP/7Z 可用 Range 无需全量下载，仅对无 Range 能力的组检查体积
    has_zip_group = any(
        any(_is_zip_attachment(att.get("filename", "")) for _p, att in ps)
        for ps in groups.values()
    )
    has_7z_group = any(
        any(_is_7z_attachment(att.get("filename", "")) and not _SPLIT_ARCHIVE_RE.search(att.get("filename", ""))
            for _p, att in ps)
        for ps in groups.values()
    )
    total_size = sum(a.get("size", 0) for ps in groups.values() for _p, a in ps)
    if not ignore_archive_limit and not has_zip_group and not has_7z_group and total_size > _ARCHIVE_PROBE_MAX_BYTES:
        _limit_mb = _ARCHIVE_PROBE_MAX_BYTES // 1024 // 1024
        logger.info("gmlogger 内包探测：跳过（压缩包过大 %dMB > %dMB，无 ZIP/7Z 可用 Range）",
                    total_size // 1024 // 1024, _limit_mb)
        return {"status": "failed",
                "reason": f"gmlogger 压缩包过大（{total_size // 1024 // 1024}MB>{_limit_mb}MB），已跳过内包探测",
                "main_entries": [], "main_times": [], "all_times": []}
    logger.info("gmlogger 内包探测：开始（%dMB）", total_size // 1024 // 1024)
    _DL_DEADLINE = 360  # 总下载时间上限 6 分钟，超时则跳过
    _dl_start = _time.time()
    last_reason = "无有效 gmlogger 压缩包"
    with tempfile.TemporaryDirectory() as tmp:
        for base, parts in groups.items():
            if bugid:
                _check_diag_cancel(bugid)
            # .z01/.z02 是前置卷，.zip 是最后一卷，必须排到最后
            if any(_re.search(r"\.z\d{1,3}$", a.get("filename", "") or "", _re.I)
                   for _p, a in parts):
                parts = [(9999 if (a.get("filename", "") or "").lower().endswith(".zip") else _p, a)
                         for _p, a in parts]
            parts.sort(key=lambda x: x[0])

            # ZIP 格式（含分卷）: Range 读取中央目录获取文件名 + 解析时间，无需下载整个压缩包
            # 分卷时 EOCD/中央目录在最后分卷尾部，使用最后分卷 URL + 合计体积
            zip_parts = [(_p, att) for _p, att in parts if _is_zip_attachment(att.get("filename", ""))]
            # .z01/.z02 + .zip：中央目录在最后的 .zip，只下最后一卷即可列 main
            if (not force_full) and zip_parts and any((a.get("filename", "") or "").lower().endswith(".z01")
                                 for _p, a in zip_parts):
                _last_zip = next((a for _p, a in reversed(parts)
                                  if (a.get("filename", "") or "").lower().endswith(".zip")), None)
                if _last_zip:
                    try:
                        # 先 Range 读最后 .zip 中央目录，真正免下载
                        _zc_range = _zip_range_list_entries(
                            _last_zip.get("content", ""), headers,
                            file_size=_last_zip.get("size", 0) or 0,
                            timeout=min(timeout, 30))
                        if _zc_range:
                            _names = [e["filename"] for e in _zc_range
                                      if not e["filename"].endswith("/")]
                            _mains = [os.path.basename(n) for n in _names
                                      if "main.log" in os.path.basename(n).lower()]
                            _times = _diag_scan_entry_times(_names)
                            if _mains:
                                logger.info("gmlogger z01+zip Range: base=%s, 条目=%d, main=%d, 时间=%d",
                                            base, len(_names), len(_mains), len(_times))
                                return {"status": "ok", "reason": "",
                                        "main_entries": _mains, "main_times": _times,
                                        "all_times": _times, "partial": False}
                    except Exception as _zre:
                        logger.warning("gmlogger z01+zip Range 失败 %s: %s", base, _zre)
                    try:
                        import zipfile as _zf
                        _zpath = os.path.join(tmp, "last_volume.zip")
                        _stream_download(_last_zip.get("content", ""), headers, _zpath,
                                         timeout=timeout, bugid=bugid,
                                         filename=_last_zip.get("filename") or "last.zip",
                                         use_cache=True)
                        with _zf.ZipFile(_zpath) as _z:
                            _names = [n for n in _z.namelist() if not n.endswith("/")]
                        _mains = [os.path.basename(n) for n in _names
                                  if "main.log" in os.path.basename(n).lower()]
                        _times = _diag_scan_entry_times(_names)
                        if _mains:
                            logger.info("gmlogger z01+zip 只读最后 .zip: base=%s, 条目=%d, main=%d, 时间=%d",
                                        base, len(_names), len(_mains), len(_times))
                            return {"status": "ok", "reason": "",
                                    "main_entries": _mains, "main_times": _times,
                                    "all_times": _times}
                    except Exception as _ze:
                        logger.warning("gmlogger z01+zip 最后卷列目录失败 %s: %s", base, _ze)
            if zip_parts:
                _zp, _zatt = max(zip_parts, key=lambda x: x[1].get("filename", ""))
                _zurl = _zatt.get("content", "")
                _zsize = sum(att.get("size", 0) or 0 for _p, att in zip_parts)
                if _zurl:
                    range_entries = _zip_range_list_entries(
                        _zurl, headers, file_size=_zsize, timeout=min(timeout, 30))
                    if range_entries:
                        # 0 字节空分卷不参与命中，避免命中空日志导致后续过滤为空
                        _nonempty = {e['filename'] for e in range_entries
                                     if (e.get('uncompressed_size') or e.get('compressed_size') or 0) > 0}
                        all_names = [e['filename'] for e in range_entries
                                     if not e['filename'].endswith('/') and e['filename'] in _nonempty]
                        # 筛选 3 层内文件名含 main.log 的条目
                        main_entries = []
                        for e in range_entries:
                            name = e['filename']
                            if name.endswith('/') or name not in _nonempty:
                                continue
                            bname = os.path.basename(name.replace('\\', '/'))
                            if 'main.log' in bname.lower():
                                main_entries.append(bname)
                        # 从文件名解析时间
                        main_times = []
                        for bname in main_entries[:10]:
                            parsed = _diag_parse_main_time(bname)
                            if parsed:
                                main_times.append(parsed)
                        # 全部条目时间扫描
                        all_times = _diag_scan_entry_times(all_names)
                        logger.info("gmlogger ZIP Range 探测: base=%s, 条目=%d, main=%d, 时间=%d",
                                    base, len(all_names), len(main_entries), len(main_times))
                        for _zp, _zatt in zip_parts:
                            _record_archive_type(_zatt.get("filename", ""), "range_zip", "success", bugid)
                        return {"status": "ok", "reason": "",
                                "main_entries": main_entries,
                                "main_times": main_times, "all_times": all_times}
                    logger.info("gmlogger ZIP Range 失败，回退全量下载: %s", base)

            # 7Z 格式（非分卷）: Range 读取 NextHeader 获取文件名 + 解析时间，无需下载整个压缩包
            # 分卷 7Z 的 NextHeader 可能跨卷偏移，跳过 Range 回退全量下载
            if any(_is_7z_attachment(att.get("filename", "")) for _p, att in parts) and \
               not any(_SPLIT_ARCHIVE_RE.search(att.get("filename", "")) for _p, att in parts):
                _7z_att = next(att for _p, att in parts if _is_7z_attachment(att.get("filename", "")))
                _7z_url = _7z_att.get("content", "")
                _7z_size = sum(att.get("size", 0) or 0 for _p, att in parts)
                if _7z_url:
                    range_entries = _7z_range_list_entries(
                        _7z_url, headers, file_size=_7z_size, timeout=min(timeout, 30))
                    if range_entries:
                        all_names = [e['filename'] for e in range_entries
                                     if not e['filename'].endswith('/')]
                        main_entries = []
                        for e in range_entries:
                            name = e['filename']
                            if name.endswith('/'):
                                continue
                            bname = os.path.basename(name.replace('\\', '/'))
                            if 'main.log' in bname.lower():
                                main_entries.append(bname)
                        main_times = []
                        for bname in main_entries[:10]:
                            parsed = _diag_parse_main_time(bname)
                            if parsed:
                                main_times.append(parsed)
                        all_times = _diag_scan_entry_times(all_names)
                        logger.info("gmlogger 7Z Range 探测: base=%s, 条目=%d, main=%d, 时间=%d",
                                    base, len(all_names), len(main_entries), len(main_times))
                        _record_archive_type(_7z_att.get("filename", ""), "range_7z", "success", bugid)
                        return {"status": "ok", "reason": "",
                                "main_entries": main_entries,
                                "main_times": main_times, "all_times": all_times}
                    logger.info("gmlogger 7Z Range 失败，回退全量下载: %s", base)

            if base.lower().endswith(".rar"):
                # RAR 分卷：只下 part1 就能列目录，先做轻量探测
                try:
                    if force_full:
                        raise RuntimeError("force_full")
                    import rarfile as _rf
                    _setup_rarfile()
                    _first = parts[0][1]
                    _first_path = os.path.join(tmp, _first.get("filename") or "part1.rar")
                    _stream_download(_first.get("content", ""), headers, _first_path,
                                     timeout=timeout, bugid=bugid,
                                     filename=_first.get("filename") or "part1.rar",
                                     use_cache=True)
                    with _rf.RarFile(_first_path) as _rar:
                        _infos = _rar.infolist()
                    # 0 字节空分卷不参与命中
                    _names = [i.filename for i in _infos if (i.file_size or 0) > 0]
                    _mains = [os.path.basename(n) for n in _names
                              if "main.log" in os.path.basename(n).lower()]
                    _times = _diag_scan_entry_times(_names)
                    if _mains:
                        logger.info("gmlogger RAR 只读 part1: base=%s, 条目=%d, main=%d, 时间=%d",
                                    base, len(_names), len(_mains), len(_times))
                        return {"status": "ok", "reason": "",
                                "main_entries": _mains, "main_times": _times,
                                "all_times": _times, "partial": True}
                except Exception as _re_fast:
                    logger.warning("gmlogger RAR part1 列目录失败 %s: %s", base, _re_fast)
                # rar 分卷：7z 需原始文件名同目录自动续卷，从首卷打开，仅提取 main 文件
                rar_dir = os.path.join(tmp, os.path.basename(base) + "_rar")
                os.makedirs(rar_dir, exist_ok=True)
                try:
                    _vol_total = 0
                    _rar_limit = 20 * 1024 * 1024 * 1024 if not ignore_archive_limit else 1000 * 1024 * 1024 * 1024
                    for _p, att in parts:
                        dst = os.path.join(rar_dir, att.get("filename", "") or f"part{_p}.rar")
                        remaining = _rar_limit - _vol_total
                        if remaining <= 0:
                            raise _AttachmentLimitError("rar 分卷总量超过安全上限")
                        _vol_total += _stream_download(
                            att.get("content", ""), headers, dst, timeout=timeout,
                            bugid=bugid, filename=os.path.basename(dst), max_bytes=remaining,
                            ignore_limit=ignore_archive_limit)
                        if _time.time() - _dl_start > _DL_DEADLINE:
                            raise TimeoutError(f"gmlogger 下载超时({_DL_DEADLINE}s)")
                except TimeoutError as e:
                    logger.warning("gmlogger rar 下载超时: %s", e)
                    return {"status": "failed", "reason": f"gmlogger 下载超时({_DL_DEADLINE}s)",
                            "main_entries": [], "main_times": [], "all_times": []}
                except Exception as e:
                    logger.warning("gmlogger rar 下载失败 %s: %s", base, e)
                    last_reason = f"gmlogger 下载失败: {e}"
                    continue
                probe = _diag_rar_main_times(os.path.join(rar_dir, parts[0][1].get("filename", "") or "part0.rar"), rar_dir)
                if probe["status"] == "ok":
                    for _p, _att in parts:
                        _record_archive_type(_att.get("filename", ""), "cmd_rar", "success", bugid)
                    return probe
                last_reason = probe["reason"] or last_reason
                continue
            merged = os.path.join(tmp, os.path.basename(base))
            try:
                # 分卷按序流式下载拼接为完整压缩包，避免大文件占用内存
                _merged_written = 0
                with open(merged, "wb") as out:
                    for _p, att in parts:
                        with _httpx.stream("GET", att.get("content", ""), headers=headers,
                                           timeout=timeout, verify=False, follow_redirects=True) as r:
                            r.raise_for_status()
                            for chunk in r.iter_bytes(chunk_size=1024 * 1024):
                                _merged_written += len(chunk)
                                if not ignore_archive_limit and _merged_written > 20 * 1024 * 1024 * 1024:
                                    raise _AttachmentLimitError(
                                        "gmlogger 压缩包超过 20GB 安全上限"
                                        f"（已下载 {_merged_written / 1024 / 1024:.1f}MB），已中止")
                                _ATTACH_BUDGET.charge(len(chunk), bugid, ignore_limit=ignore_archive_limit)
                                out.write(chunk)
                                if _time.time() - _dl_start > _DL_DEADLINE:
                                    raise TimeoutError(f"gmlogger 下载超时({_DL_DEADLINE}s)")
            except TimeoutError as e:
                logger.warning("gmlogger 分卷下载超时: %s", e)
                return {"status": "failed", "reason": f"gmlogger 下载超时({_DL_DEADLINE}s)",
                        "main_entries": [], "main_times": [], "all_times": []}
            except Exception as e:
                logger.warning("gmlogger 分卷下载失败 %s: %s", base, e)
                return {"status": "failed", "reason": f"gmlogger 下载失败: {e}", "main_entries": [], "main_times": []}
            # tar/tar.gz：直接遍历成员读 main 名称和头部，不展开到磁盘
            if base.lower().endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
                tar_probe = _diag_probe_tar_main_times(merged)
                if tar_probe.get("status") == "ok":
                    logger.info("gmlogger 内包探测(tar 免解压): base=%s, main 文件 %d 个, 提取时间 %d 个",
                                base, len(tar_probe.get("main_entries", [])),
                                len(tar_probe.get("main_times", [])))
                    for _p, _att in parts:
                        _record_archive_type(_att.get("filename", ""), "stream_tar", "success", bugid)
                    return tar_probe
                last_reason = tar_probe.get("reason") or last_reason
                logger.warning("gmlogger tar 免解压探测失败 %s: %s", base, last_reason)
            # 解压到磁盘并递归查找 main 文件（支持嵌套压缩包+深层目录，最深 3 层）
            ext_dir = os.path.join(tmp, "ext_" + os.path.basename(base))
            os.makedirs(ext_dir, exist_ok=True)
            ext_ok, _ext_info = _diag_extract_to_dir(merged, ext_dir)
            if not ext_ok:
                logger.warning("gmlogger 解压失败 %s: %s", base, _ext_info)
                # 解压失败不直接放弃：只要还能列出 main.log，就用文件名继续命中
                try:
                    import zipfile as _zf
                    _last_zip = next((a for _p, a in reversed(parts)
                                      if (a.get("filename") or "").lower().endswith(".zip")), None)
                    if _last_zip:
                        _zpath = os.path.join(tmp, "fallback_list.zip")
                        _stream_download(_last_zip.get("content", ""), headers, _zpath,
                                         timeout=timeout, bugid=bugid,
                                         filename=_last_zip.get("filename") or "a.zip", use_cache=True)
                        with _zf.ZipFile(_zpath) as _z:
                            _names = [n for n in _z.namelist() if not n.endswith("/")]
                        _mains = [os.path.basename(n) for n in _names
                                  if "main.log" in os.path.basename(n).lower()]
                        _times = []
                        for _b in _mains[:10]:
                            _pp = _diag_parse_main_time(_b)
                            if _pp:
                                _times.append(_pp)
                        if _mains:
                            logger.info("gmlogger 解压失败但列出 main: base=%s, main=%d, 时间=%d",
                                        base, len(_mains), len(_times))
                            return {"status": "ok", "reason": "",
                                    "main_entries": _mains,
                                    "main_times": _times,
                                    "all_times": _diag_scan_entry_times(_names)}
                except Exception as _le:
                    logger.warning("gmlogger 解压失败后列目录也失败 %s: %s", base, _le)
                return {"status": "failed", "reason": f"gmlogger 解压失败: {_ext_info}",
                        "main_entries": [], "main_times": []}
            main_files, all_names = _diag_find_main_in_tree(ext_dir, max_depth=3)
            # 空分卷（0 字节）不参与命中
            _empty_names = {os.path.basename(p) for p in main_files if not _file_not_empty(p)}
            main_files = [p for p in main_files if os.path.basename(p) not in _empty_names]
            all_names = [n for n in all_names if n not in _empty_names]
            main_files.sort(key=lambda p: (not p.lower().endswith((".log", ".txt")), p))
            main_files = main_files[:5]
            main_times = []
            for fp in main_files:
                head = ""
                try:
                    with open(fp, "rb") as f:
                        head = f.read(65536).decode("utf-8", errors="ignore")
                except Exception:
                    pass
                parsed = _diag_parse_main_time(os.path.basename(fp), head)
                if parsed:
                    main_times.append(parsed)
            logger.info("gmlogger 内包探测: base=%s, main 文件 %d 个, 提取时间 %d 个",
                        base, len(main_files), len(main_times))
            # 全部条目文件名时间戳（任一命中目标窗口即验证通过）
            all_times = _diag_scan_entry_times(all_names)
            return {"status": "ok", "reason": "",
                    "main_entries": [os.path.basename(n) for n in main_files],
                    "main_times": main_times, "all_times": all_times}
    return {"status": "failed", "reason": last_reason, "main_entries": [], "main_times": []}


def _has_gpu_runtime():
    """检测是否有可用的独立显卡 + onnxruntime-gpu"""
    import shutil
    if not shutil.which("nvidia-smi"):
        return False
    try:
        import subprocess
        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:
        return False


def _frame_signature(frame):
    """帧缩略签名（32x18 灰度），用于判断相邻帧是否相同"""
    import cv2
    small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (32, 18), interpolation=cv2.INTER_AREA)
    return small.astype("float32")


def _same_frame(a, b, tol: float = 1.5) -> bool:
    try:
        import numpy as np
        return float(np.mean(np.abs(a - b))) <= tol
    except Exception:
        return False


def _vote_from_texts(texts, ref_pool, gm_ref_dt, tol):
    """多帧投票（复用已 OCR 文本）：同一 HH:MM 出现 ≥2 次且通过参考池校验才采用"""
    from collections import Counter
    # 局部导入：_parse_datetime_string 未在模块命名空间中，缺失会抛 NameError 被外层静默吞掉
    from src.clients.jira_client import _parse_datetime_string
    votes = Counter()
    for _sec, text in texts:
        if not text:
            continue
        # 全角归一化（：→: 等），否则全角冒号的时间文本无法被正则匹配参与投票
        text = normalize_datetime_text(text)
        fixed = _fix_ocr_char_confusion(_fix_ocr_missing_colon(text))
        # 扫描所有时间匹配（不仅第一个），避免视频计数器 00:00 遮挡实际时钟时间
        for m in _OCR_TIME_ONLY_RE.finditer(fixed):
            if _valid_ocr_time(m.group(1)):
                votes[_normalize_ocr_time(m.group(1))] += 1
    if not votes:
        return "", 0
    hm, n = votes.most_common(1)[0]
    if n < 2:
        return "", 0
    ref_item = ref_pool[0] if ref_pool else gm_ref_dt
    # 兼容 ref_pool 元素为 (str, datetime) 元组的情况（参考 _resolve_12h_ambiguity）
    date = ref_item[1] if isinstance(ref_item, tuple) else ref_item
    if date is None:
        return "", 0
    cand = f"{date.year:04d}-{date.month:02d}-{date.day:02d} {hm}"
    parsed = _parse_datetime_string(cand)
    if not parsed:
        return "", 0
    # 参考池校验同样需兼容 (str, datetime) 元组元素
    if ref_pool and not any(abs(((dt[1] if isinstance(dt, tuple) else dt) - parsed[1]).total_seconds()) <= tol for dt in ref_pool):
        return "", 0
    return cand, n


def _strip_video_progress_times(text: str, lower: bool = False) -> str:
    """过滤视频播放器进度条/总时长，避免被当成触发时间。"""
    if not text:
        return text
    # 进度比例：02:41/04:30
    text = re.sub(r"\b\d{1,2}[:：]\d{2}\s*/\s*\d{1,2}[:：]\d{2}\b", " ", text)
    # 播放器起点/总时长
    text = re.sub(r"\b0?0[:：]00\b", " ", text)
    # 底部三段时间（总时长/播放进度），保留普通 HH:MM 状态栏时钟
    if lower:
        text = re.sub(r"\b\d{1,2}[:：]\d{2}[:：]\d{2}\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_time_spacing(text: str) -> str:
    """合并 OCR 拆开的 12 :52 / 12： 52，便于正则校验。"""
    if not text:
        return text
    text = re.sub(r"(\d)\s*[:：]\s*(\d{2})", r"\1:\2", text)
    # 车机状态栏常见 14:3422℃：时间和温度粘在一起，补空格避免 14:34 被当成数字串
    text = re.sub(r"(\d{1,2}:\d{2})(\d{2}\s*[℃°])", r"\1 \2", text)
    return text


def _valid_time_tokens(text: str) -> list:
    """白名单正则：只接受 00:00~23:59，返回合法时分。

    导航 ETA 的“14:52到达”不是状态栏时钟，必须排除。
    """
    t = _normalize_time_spacing(text)
    # OCR 可能把日期和时间粘成 2025-09-0314:35:41，补空格后再识别
    t = re.sub(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})(?=\d{1,2}[:：]\d{2})", r"\1 ", t)
    t = _strip_navigation_times(t)
    out = []
    for m in re.finditer(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)", t):
        # 时分后面紧跟“到达/抵达/分钟/公里”等，视为导航时间，不可用
        suffix = t[m.end():m.end() + 8]
        prefix = t[max(0, m.start() - 8):m.start()]
        if re.match(r"^\s*(?:到达|抵达|到|分钟|公里|千米|km|米)", suffix, re.IGNORECASE):
            continue
        if re.search(r"(?:预计|约|大约|剩余|还有)\s*$", prefix, re.IGNORECASE):
            continue
        out.append((int(m.group(1)), int(m.group(2))))
    return out


def _strip_navigation_times(text: str) -> str:
    """剔除导航到达时间、预计时间、时间区间，避免被当成状态栏时钟。"""
    if not text:
        return text
    # 12:56到达 / 14:52 抵达 / 预计12:56 / 约 12:56 / 12:56 分钟
    text = re.sub(
        r"(?:预计|约|大约)?\s*(?<!\d)\d{1,2}[:：]\d{2}\s*"
        r"(?:到达|抵达|到|分钟|公里|千米|km|米|小时|路况)",
        " ", text, flags=re.IGNORECASE)
    # 14:40-14:40 / 14:40~15:10 / 14:40至15:10
    text = re.sub(r"\b\d{1,2}[:：]\d{2}\s*[-~至]\s*\d{1,2}[:：]\d{2}\b", " ", text)
    # 音乐标题里的 5:20AM(我在5:20睡觉...) 不是状态栏时钟
    text = re.sub(r"\d{1,2}[:：]\d{2}\s*(?:AM|PM)\s*[（(][^）)]*[）)]?", " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _ocr_image_text(frame, max_new_tokens: int = 128) -> str:
    """按 GPU 类型选择整图 OCR：NVIDIA→GLM-OCR，AMD/无独显→RapidOCR v6。"""
    if _has_nvidia_gpu():
        try:
            from src.services.glm_ocr import ocr_text as _glm_ocr, available as _glm_avail
            if _has_nvidia_gpu() and _glm_avail():
                return _glm_ocr(frame, max_new_tokens=max_new_tokens) or ""
        except Exception as e:
            logger.warning("GLM-OCR 整图推理失败，回退 RapidOCR: %s", e)
    try:
        from src.services.rapid_ocr_v6 import read_text as _rapid_read
        return " ".join(r[1] for r in _rapid_read(frame) if len(r) > 1)
    except Exception as e:
        logger.warning("RapidOCR v6 整图推理失败: %s", e)
        return ""


def _ocr_clock_region(frame) -> str:
    """整图 OCR 漏掉小时钟时，只裁右下角状态栏时钟并放大识别。
    这是整图失败后的轻量兜底，不做原来的 7 区域大 ROI。
    """
    try:
        import cv2 as _cv2
        h, w = frame.shape[:2]
        x1, y0, y1 = int(w * 0.70), int(h * 0.84), h
        crop = frame[y0:y1, x1:w]
        if crop.size == 0:
            return ""
        # 非 NVIDIA 走 RapidOCR：右下角时钟放大 2 倍即可稳定识别；
        # NVIDIA 的 GLM 保留 3 倍余量。
        _scale = 2.0 if not _has_nvidia_gpu() else 3.0
        up = _cv2.resize(crop, None, fx=_scale, fy=_scale, interpolation=_cv2.INTER_CUBIC)
        for img in (up, _cv2.cvtColor(up, _cv2.COLOR_BGR2GRAY),
                    _cv2.bitwise_not(_cv2.cvtColor(up, _cv2.COLOR_BGR2GRAY))):
            txt = _ocr_image_text(img, max_new_tokens=32) or ""
            if txt.strip():
                txt = _strip_video_progress_times(txt)
                logger.info("OCR 右下角时钟区域: %s", txt[:80])
                return txt
    except Exception as e:
        logger.warning("OCR 右下角时钟区域失败: %s", e)
    return ""


def _ocr_top_right_clock(frame) -> str:
    """裁剪右上角状态栏时钟并放大识别。"""
    try:
        import cv2 as _cv2
        h, w = frame.shape[:2]
        x1, y0, y1 = int(w * 0.70), 0, int(h * 0.14)
        crop = frame[y0:y1, x1:w]
        if crop.size == 0:
            return ""
        _scale = 2.0 if not _has_nvidia_gpu() else 3.0
        up = _cv2.resize(crop, None, fx=_scale, fy=_scale, interpolation=_cv2.INTER_CUBIC)
        for img in (up, _cv2.cvtColor(up, _cv2.COLOR_BGR2GRAY),
                    _cv2.bitwise_not(_cv2.cvtColor(up, _cv2.COLOR_BGR2GRAY))):
            txt = _ocr_image_text(img, max_new_tokens=32) or ""
            if txt.strip():
                logger.info("OCR 右上角时钟区域: %s", txt[:80])
                return txt
    except Exception as e:
        logger.warning("OCR 右上角时钟区域失败: %s", e)
    return ""


def _extract_time_from_archive_video(issue: dict, attachments: list, headers: dict,
                                     timeout: int, bugid: str = "") -> str:
    """压缩包第一层有视频时：解出视频 OCR，再用包内 main 分卷时间做命中校验。

    时间来源优先级：包内 main 分卷时间是唯一权威来源；压缩包/附件名上的时间
    优先级最低，仅在 main 匹配不上时也不作为兜底（匹配不到就不用）。
    - 视频 OCR 只读到时分：与 main 分卷时分比对（容差 120 秒），命中后用命中分卷日期补全
    - 视频 OCR 读到完整日期时间：与 main 分卷做完整 datetime 比对，不命中则舍弃
    - 包内无 main 分卷：无法校验，仅时分无法补全日期，返回空
    """
    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过常规提取
    field_tt = jira_client.extract_problem_time_field(issue)
    if field_tt:
        return field_tt
    import tempfile
    import zipfile

    archives = [a for a in (attachments or [])
                if (a.get("filename") or "").lower().endswith(".zip")]
    archives.sort(key=lambda a: a.get("size", 0) or 0, reverse=True)
    for att in archives:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                src = os.path.join(tmp, "archive.zip")
                _stream_download(att.get("content", ""), headers, src, timeout=timeout,
                                 bugid=bugid, filename=att.get("filename") or "archive.zip",
                                 use_cache=True)
                with zipfile.ZipFile(src) as zf:
                    names = zf.namelist()
                    videos = [n for n in names if n.lower().endswith((".mp4", ".mov", ".avi", ".mkv"))
                              and n.count("/") <= 1]
                    mains = [n for n in names if "main.log" in os.path.basename(n).lower()]
                    if not videos:
                        continue
                    video_path = zf.extract(videos[0], tmp)
                    # 包内 main 分卷时间：唯一权威日期来源（必须用 main 专用解析器，
                    # 通用解析器会误取路径前缀里的压缩包名时间）
                    main_times = []
                    for n in mains:
                        p = _diag_parse_main_time(os.path.basename(n))
                        if p:
                            main_times.append(p)
                    frames = _extract_video_frames_gpu(video_path, positions=[0, 1, 2, 8, 9, 10, 15])
                    full_dt = None
                    only_hm = None
                    for _sec, frame in frames:
                        txt = _ocr_image_text(frame, max_new_tokens=128) or ""
                        m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})", txt)
                        if m:
                            try:
                                full_dt = datetime(*map(int, m.groups()))
                            except ValueError:
                                pass
                            break
                        m = re.search(r"(\d{1,2}):(\d{2})", txt)
                        if m and only_hm is None:
                            only_hm = (int(m.group(1)), int(m.group(2)))
                    # 完整日期时间：与 main 分卷做完整 datetime 比对，不命中即舍弃
                    if full_dt:
                        _fs = full_dt.strftime("%Y-%m-%d %H:%M:%S")
                        if not main_times:
                            return _fs
                        _ts, _diff, _dt = _match_best_candidate([_fs], main_times)
                        if _ts:
                            logger.info("压缩包视频完整时间命中 main 分卷(%s)：%s（相差 %.0f 秒）",
                                        bugid, _ts, _diff or 0)
                            return _ts
                        logger.info("压缩包视频完整时间 %s 未命中 main 分卷，舍弃(%s)", _fs, bugid)
                        return ""
                    # 仅有时分：与 main 分卷时分比对，命中后用命中分卷的日期补全
                    if only_hm:
                        _h, _m = only_hm
                        _ts, _diff, _dt = _match_best_candidate(
                            ["%02d:%02d" % (_h, _m)], main_times)
                        if _ts and _dt:
                            _out = _complete_time_with_ref(_ts, _dt)
                            logger.info("压缩包视频时分 %02d:%02d 命中 main 分卷(%s)：%s → %s（相差 %.0f 秒）",
                                        _h, _m, bugid, _dt.strftime("%Y-%m-%d %H:%M:%S"),
                                        _out, _diff or 0)
                            return _out
                        logger.info("压缩包视频时分 %02d:%02d 未命中 main 分卷，舍弃(%s)",
                                    _h, _m, bugid)
                        return ""
        except Exception as e:
            logger.warning("压缩包内视频提取(%s)失败: %s", bugid, e)
            continue
    return ""


def _extract_raw_time_without_logs(issue: dict, attachments: list, timeout: int = 60,
                                   bugid: str = ""):
    """跳过日志下载/命中：按既定来源顺序拿第一个时间，不校验 main。

    只读视频/评论/文本/图片；不下载 gmlogger/压缩包。时间只有时分时，
    用 gmlogger 文件名日期补日期；完整日期时间不拼；无年份补当前年。
    """
    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过常规提取
    field_tt = jira_client.extract_problem_time_field(issue)
    if field_tt:
        return field_tt
    import re as _re
    import tempfile
    from src.clients import jira_client as _jc
    from src.clients.jira_client import is_suffixless_logcat as _is_logcat

    def _date_for_time_only():
        # 参考：视频上传时间（多个视频取最早，避免上传晚的包带偏）
        _refs = []
        for a in attachments or []:
            fn = a.get("filename") or ""
            if not fn.lower().endswith(_VIDEO_SUFFIXES):
                continue
            # 视频文件名里的录制时间优先；没有再用附件上传时间
            try:
                _vt = _diag_parse_entry_time(fn)
                if _vt:
                    _refs.append(_vt[1])
                    continue
            except Exception:
                pass
            d = _ts_parse_datetime(str(a.get("created") or "")[:19])
            if d:
                _refs.append(d)
        if not _refs:
            try:
                d = _ts_parse_datetime(str((issue.get("fields") or {}).get("created") or "")[:19])
                if d:
                    _refs.append(d)
            except Exception:
                pass

        def _closest(dates):
            if not dates:
                return None
            if not _refs:
                return max(dates)
            return min(dates, key=lambda d: min(abs((d - r).total_seconds()) for r in _refs))

        # 1. gmlogger 文件名日期：取与视频上传时间最接近的一个
        _gm_dates = []
        try:
            for s in _diag_gmlogger_times(attachments or []):
                d = _ts_parse_datetime(s if isinstance(s, str) else s[0])
                if d:
                    _gm_dates.append(d)
        except Exception:
            pass
        if _gm_dates:
            return _closest(_gm_dates).date()
        # 2. 其他压缩包文件名日期：同样取最接近
        _arc_dates = []
        for a in attachments or []:
            fn = (a.get("filename") or "").lower()
            if fn.endswith(_VIDEO_SUFFIXES) or fn.endswith(_IMAGE_SUFFIXES):
                continue
            if not fn.endswith((".zip", ".rar", ".7z", ".tar", ".gz", ".001", ".z01")):
                continue
            try:
                t = _diag_parse_entry_time(fn)
                if t:
                    _arc_dates.append(t[1])
            except Exception:
                pass
        if _arc_dates:
            return _closest(_arc_dates).date()
        # 3. 视频文件名日期
        _v_dates = []
        for a in attachments or []:
            fn = a.get("filename") or ""
            if fn.lower().endswith(_VIDEO_SUFFIXES):
                try:
                    t = _diag_parse_entry_time(fn)
                    if t:
                        _v_dates.append(t[1])
                except Exception:
                    pass
        if _v_dates:
            return _closest(_v_dates).date()
        # 4. 日志/附件上传日期（最差也不能用今天）
        _upload_dates = []
        for a in attachments or []:
            fn = (a.get("filename") or "").lower()
            if fn.endswith(_VIDEO_SUFFIXES) or fn.endswith(_IMAGE_SUFFIXES):
                continue
            d = _ts_parse_datetime(str(a.get("created") or "")[:19])
            if d:
                _upload_dates.append(d.date())
        if _upload_dates:
            return max(_upload_dates)
        # 5. 视频/图片上传日期
        _media_upload_dates = []
        for a in attachments or []:
            d = _ts_parse_datetime(str(a.get("created") or "")[:19])
            if d:
                _media_upload_dates.append(d.date())
        if _media_upload_dates:
            return max(_media_upload_dates)
        # 6. issue 创建日期
        try:
            d = _ts_parse_datetime(str((issue.get("fields") or {}).get("created") or "")[:19])
            if d:
                return d.date()
        except Exception:
            pass
        return None

    def _finalize(raw: str) -> str:
        raw = str(raw or "").strip()
        if not raw:
            return ""
        # 完整日期时间：不拼日期
        d = _ts_parse_datetime(raw)
        if d and _re.search(r'\d{4}[-/]\d{1,2}[-/]\d{1,2}', raw):
            return d.strftime("%Y-%m-%d %H:%M:%S")
        # 无年份月日：补当前年
        m = _re.search(r'(?<!\d)(\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})', raw)
        if m:
            try:
                return datetime(datetime.now().year, int(m.group(1)), int(m.group(2)),
                                int(m.group(3)), int(m.group(4))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        # 只有时分：用 gmlogger 文件名日期
        m = _re.search(r'(?<!\d)(\d{1,2}):(\d{2})(?!\d)', raw)
        if m:
            day = _date_for_time_only() or datetime.now().date()
            try:
                return datetime(day.year, day.month, day.day,
                                int(m.group(1)), int(m.group(2))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                return ""
        return raw

    # 1. Closed 评论
    try:
        if (_jc.extract_status(issue) or "").lower() == "closed":
            tt = _jc.extract_latest_comment_time(issue)
            if tt:
                return _finalize(tt), "评论"
    except Exception:
        pass
    # 2. 视频 OCR（不校验 main）
    videos = [a for a in (attachments or [])
              if (a.get("filename") or "").lower().endswith(_VIDEO_SUFFIXES)]
    if videos:
        try:
            h, tm = _jira_att_auth()
            for att in videos:
                with tempfile.TemporaryDirectory() as tmp:
                    vp = os.path.join(tmp, "video" + os.path.splitext(att.get("filename") or "")[1])
                    _stream_download(att.get("content", ""), h, vp, timeout=tm,
                                     bugid=bugid, filename=att.get("filename") or "video",
                                     use_cache=True)
                    frames = _extract_video_frames_gpu(
                        vp, positions=[0, 1, 2, 8, 9, 10, 15], use_gpu=False) or []
                    for _sec, frame in frames:
                        for fn in (_ocr_clock_region, _ocr_top_right_clock,
                                   lambda f: _ocr_image_text(f, max_new_tokens=64)):
                            txt = fn(frame) or ""
                            toks = _valid_time_tokens(txt)
                            if toks:
                                _h, _m = toks[0]
                                return _finalize(f"{_h:02d}:{_m:02d}"), "视频拼接"
        except Exception as e:
            logger.warning("跳过日志模式视频 OCR 失败 %s: %s", bugid, e)
    # 3. 评论区
    try:
        tt = _jc.extract_latest_comment_time(issue)
        if tt:
            return _finalize(tt), "评论"
    except Exception:
        pass
    # 4. 标题/描述/自定义字段
    try:
        tt = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
        if tt:
            return _finalize(tt), "文本"
    except Exception:
        pass
    # 5. 图片 OCR
    images = [a for a in (attachments or [])
              if (a.get("filename") or "").lower().endswith(_IMAGE_SUFFIXES)]
    if images:
        try:
            h, tm = _jira_att_auth()
            for att in images:
                with tempfile.TemporaryDirectory() as tmp:
                    ip = os.path.join(tmp, att.get("filename") or "image.png")
                    _stream_download(att.get("content", ""), h, ip, timeout=tm,
                                     bugid=bugid, filename=att.get("filename") or "image",
                                     use_cache=True)
                    img = __import__("cv2").imread(ip)
                    if img is None:
                        continue
                    txt = _ocr_image_text(img, max_new_tokens=128) or ""
                    toks = _valid_time_tokens(txt)
                    if toks:
                        _h, _m = toks[0]
                        return _finalize(f"{_h:02d}:{_m:02d}"), "图片拼接"
        except Exception as e:
            logger.warning("跳过日志模式图片 OCR 失败 %s: %s", bugid, e)
    # 附件名不得作为最终时间来源，只参与日期补全
    return "", ""


def _pick_text_attachment_time(text: str):
    """txt/log/logcat 时间选择：有"不带年"行时优先不带年；只有"带年"行时用带年。

    从下往上找，返回 (datetime, match_type)；英文日期行视为该附件不可用。
    """
    _no_year = re.compile(
        r'(?<!\d)(?<!\d{4}[-/])(\d{1,2})[-/](\d{1,2})\s+'
        r'(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?')
    _year_full = re.compile(
        r'(?<!\d)(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\s+'
        r'(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?')
    _en_date = re.compile(
        r'\b[A-Za-z]{3,9}\.?\s+\d{1,2}(?:,?\s+\d{4})?\s+\d{1,2}:\d{2}')
    _year_pick = None
    for line in reversed(str(text or "").splitlines()):
        if _en_date.search(line):
            return None, "英文日期附件不可用"
        m = _no_year.search(line)
        if m:
            try:
                mo, dd = int(m.group(1)), int(m.group(2))
                if mo == 1 and dd == 1:
                    continue
                return datetime(datetime.now().year, mo, dd,
                                int(m.group(3)), int(m.group(4)),
                                int(m.group(5) or 0)), "从下往上无年份补今年"
            except ValueError:
                continue
        if _year_pick is None:
            ym = _year_full.search(line)
            if ym:
                try:
                    yy, mo, dd = int(ym.group(1)), int(ym.group(2)), int(ym.group(3))
                    if mo == 1 and dd == 1:
                        continue
                    _year_pick = datetime(yy, mo, dd, int(ym.group(4)),
                                          int(ym.group(5)), int(ym.group(6) or 0))
                except ValueError:
                    pass
    if _year_pick is not None:
        return _year_pick, "从下往上带年份"
    return None, ""


def _diag_single_text_archive_time(attachments: list, headers: dict,
                                    timeout: int, bugid: str = ""):
    """压缩包内只有一个文本文件时，读取其内容返回最靠下的无年份时间。"""
    import tempfile
    for att in attachments or []:
        fn = (att.get("filename") or "").lower()
        if not fn.endswith((".7z", ".zip")):
            continue
        try:
            with tempfile.TemporaryDirectory() as tmp:
                src = os.path.join(tmp, "a" + (".7z" if fn.endswith(".7z") else ".zip"))
                _stream_download(att.get("content", ""), headers, src, timeout=timeout,
                                 bugid=bugid, filename=att.get("filename") or "archive",
                                 use_cache=True)
                text = ""
                if fn.endswith(".7z"):
                    import py7zr
                    with py7zr.SevenZipFile(src, "r") as z:
                        names = [n for n in z.getnames() if not n.endswith("/")]
                        if len(names) != 1:
                            continue
                        z.extractall(tmp)
                        full = os.path.join(tmp, names[0])
                        text = open(full, encoding="utf-8", errors="ignore").read()
                else:
                    import zipfile
                    with zipfile.ZipFile(src) as z:
                        names = [n for n in z.namelist() if not n.endswith("/")]
                        if len(names) != 1:
                            continue
                        text = z.read(names[0]).decode("utf-8", errors="ignore")
                if not text:
                    continue
                picked, _ = _pick_text_attachment_time(text)
                if picked is not None:
                    return picked
        except Exception as e:
            logger.warning("单文本压缩包解析失败 %s: %s", fn, e)
    return None


def _ocr_frame_regions(frame, status_only: bool = False) -> str:
    """对状态栏/任务栏等小区域做 OCR。

    NVIDIA 独显 → GLM-OCR + ROI（无放大，90 条实测命中率 80%）

    录屏时间通常出现在：手机顶部状态栏、车载 HMI 中央顶部、Windows 右下角任务栏、
    导航应用底部中央导航栏（时间字体较大）。

    返回合并文本，同时更新 _ROI_REGION_STATS 各区域命中计数。
    """
    parts = []
    try:
        h, w = frame.shape[:2]
        # ── ROI 区域定义（按命中率从高到低）──
        regions = [
            ("right_clock",  int(w * 0.55), int(h * 0.10), int(w * 0.95), int(h * 0.55)),
            ("right_upper",  int(w * 0.44), 0, w, int(h * 0.46)),
            ("top_bar",      0, 0, w, int(h * 0.17)),
            ("center_right", int(w * 0.50), int(h * 0.32), w, int(h * 0.73)),
            ("right_lower",  int(w * 0.58), int(h * 0.60), w, h),
            ("left_upper",   0, 0, int(w * 0.50), int(h * 0.48)),
            ("left_lower",   0, int(h * 0.38), int(w * 0.60), h),
        ]
        if not status_only:
            regions = list(regions)
        import re as _re_roi
        _t_chk = _re_roi.compile(r'\d[.:;,\-]\d{2}')

        # ── 优先：GLM-OCR + ROI（仅 NVIDIA 独显，无放大原尺寸裁剪）──
        try:
            from src.services.glm_ocr import ocr_text as _glm_ocr, available as _glm_avail
            if _has_nvidia_gpu() and _glm_avail():
                for region in regions:
                    name, x1, y1, x2, y2 = region
                    if x2 - x1 < 40 or y2 - y1 < 12:
                        continue
                    crop = frame[y1:y2, x1:x2]
                    txt = _glm_ocr(crop, max_new_tokens=32) or ""
                    txt = _fix_ocr_missing_colon(txt)
                    txt = _normalize_time_spacing(txt)
                    txt = _strip_video_progress_times(txt, lower=(y1 >= int(h * 0.55)))
                    txt = _strip_navigation_times(txt)
                    if txt.strip():
                        parts.append(txt)
                        logger.info("GLM-OCR ROI[%s] 识别到: %s", name, txt[:80])
                        if name in _ROI_REGION_STATS and _t_chk.search(txt):
                            _ROI_REGION_STATS[name] += 1
                        if _valid_time_tokens(txt) and name in ("right_clock", "right_upper", "top_bar"):
                            logger.info("GLM-OCR ROI[%s] 命中时间，跳过剩余区域", name)
                            break
                if parts:
                    return _strip_progress_bar(" ".join(parts))
        except ImportError:
            pass  # GLM-OCR 未安装
        if not parts:
            logger.warning("OCR 引擎不可用，跳过 ROI OCR")
    except Exception as _roi_err:
        logger.warning("_ocr_frame_regions 外层异常: %s", _roi_err, exc_info=True)
        return ""
    return _strip_progress_bar(" ".join(parts))


def _is_ocr_time_related_text(text: str) -> bool:
    """判断 OCR 文本块是否与时间提取有关。

    先用时间提取的兼容预处理（全角冒号、分号、英文月份、中文日期、
    年份修正等）归一化，再判断；返回原始文本块本身。
    除纯时间外，保留日期、年份、相对日期和 AM/PM 上下文，供后续补日期。
    """
    s = (text or "").strip()
    if not s:
        return False
    try:
        norm = _preprocess_ocr_datetime(_fix_ocr_char_confusion(s))
    except Exception:
        norm = normalize_datetime_text(s)
    if (_OCR_TIME_FULL_RE.search(norm) or _OCR_TIME_ONLY_RE.search(norm)
            or _OCR_RELATIVE_DATE_TIME_RE.search(norm)
            or _OCR_BARE_TIME_RE.search(norm) or _OCR_COMMA_TIME_RE.search(norm)):
        return True
    if _MONTH_RE.search(norm) or _MONTH_DAY_RE.search(norm):
        return True
    # 中文日期 / 仅日期 / 单独年份（给“仅时间”补日期用）
    if re.search(r'(?<!\d)(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}', norm):
        return True
    if re.search(r'(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*日', norm):
        return True
    if re.search(r'(?<!\d)(?:19|20)\d{2}(?!\d)', norm):
        return True
    # 相对日期 / 上下午 / 时间标签本身也可能是日期上下文
    if re.search(r'昨天|今天|前天|大前天|上午|下午|晚上|凌晨|中午|AM|PM', norm, re.I):
        return True
    if re.search(r'触发时间|发生时间|问题时间|时间[:：]?|日期[:：]?', norm):
        return True
    return False


def _normalize_ocr_time(text: str) -> str:
    """将 OCR 时间中的点号/逗号分隔符替换为冒号（10.26.39 → 10:26:39），并规范化日期时间分隔"""
    # 0a. 两位年份扩展：26-10-20 → 2026-10-20（常见于截图/聊天记录）
    def _expand_2digit_year(m):
        yy = int(m.group(1))
        # 00-99 → 2000-2099
        return f"{2000 + yy}{m.group(2)}"
    text = re.sub(r'(?<!\d)(\d{2})([/-]\d{1,2}[/-]\d{1,2})(?!\d)', _expand_2digit_year, text)
    # 0b. 修正年份 OCR 误识别：首位 3-9 大概率是 2 被误识别（如 6024 → 2024）
    def _fix_year(m):
        y = int(m.group(0))
        if 3000 <= y <= 9999:
            return str(2000 + y % 1000)
        return m.group(0)
    text = re.sub(r'\b(\d{4})(?=[/-])', _fix_year, text)
    # 1. 日期与无分隔符时间拆分（如 2024-01-22172440 → 2024-01-22 17:24:40）
    def _split_date_digits(m):
        date_part, digits = m.group(1), m.group(2)
        # 验证日期合理性
        parts = re.split(r'[/-]', date_part)
        if len(parts) == 3:
            try:
                mo, day = int(parts[1]), int(parts[2])
                if not (1 <= mo <= 12 and 1 <= day <= 31):
                    return m.group(0)
            except ValueError:
                return m.group(0)
        if len(digits) >= 6:
            hh, mm, ss = int(digits[0:2]), int(digits[2:4]), int(digits[4:6])
            if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                return f"{date_part} {hh:02d}:{mm:02d}:{ss:02d}"
        if len(digits) >= 4:
            hh, mm = int(digits[0:2]), int(digits[2:4])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return f"{date_part} {hh:02d}:{mm:02d}"
        return m.group(0)
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})(\d{4,6})(?!\d)', _split_date_digits, text)
    # 2. 日期和时间之间的点号/逗号分隔符（如 2026-01-09.14:02 → 2026-01-09 14:02）
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})[.,](\d{1,2}[.:,]\d{2})', r'\1 \2', text)
    # 3. 日期和时间无分隔符（如 2026-01-0914:02 → 2026-01-09 14:02）
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})(\d{1,2}[.:,]\d{2})', r'\1 \2', text)
    # 4. 将时间点号/逗号/分号替换为冒号（EasyOCR 常把 : 误识别为 ;）
    text = re.sub(r'(\d{1,2})[.,;](\d{2})(?:[.,;](\d{2}))?',
                  lambda m: f"{m.group(1)}:{m.group(2)}" + (f":{m.group(3)}" if m.group(3) else ""), text)
    # 5. 处理独立 6 位数字时间 HHMMSS（如 172440 → 17:24:40）
    def _fix_6digit_time(m):
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
        return m.group(0)
    text = re.sub(r'(?<![\d.:,])(\d{2})(\d{2})(\d{2})(?![\d.:,])', _fix_6digit_time, text)
    return text


def _fix_ocr_missing_colon(text: str) -> str:
    """修复 OCR 漏识别冒号/逗号分隔符的问题
    - 逗号作为冒号：10,12 → 10:12（EasyOCR 常见误识别）
    - 孤立 4 位数字补冒号：1433 → 14:33
    """
    # 先处理逗号作为冒号的情况（如 10,12 → 10:12）
    def _fix_comma(m):
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{m.group(1)}:{m.group(2)}"
        return m.group(0)
    text = _OCR_COMMA_TIME_RE.sub(_fix_comma, text)
    # 处理孤立 4 位数字（如 1433 → 14:33）
    def _try_insert_colon(m):
        hh, mm = int(m.group(1)), int(m.group(2))
        # 排除年份范围（1900-2099）
        full = int(m.group(0))
        if 1900 <= full <= 2099:
            return m.group(0)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{m.group(1)}:{m.group(2)}"
        return m.group(0)
    return _OCR_FIX_BARE_TIME_RE.sub(_try_insert_colon, text)


def _current_year_for_ocr() -> int:
    """获取当前年份，用于无年份的中文日期/英文月份补全"""
    from datetime import datetime as _dt
    return _dt.now().year


def _fix_ocr_month_abbrev(text: str) -> str:
    """将英文月份缩写（含 OCR 误读）转换为数字日期格式
    如 "Oct 9" → "2026-10-9"（年份从上下文补充，无年份时用当前年）
    "Oct 9, 2026 16:44" → "2026-10-9 16:44"（可被 _OCR_TIME_FULL_RE 匹配）
    """
    def _replace_month(m):
        month_word = m.group(1).lower()
        day = int(m.group(2))
        year = m.group(3)  # 可能为 None
        month = _OCR_MONTH_MAP.get(month_word)
        if not month or day < 1 or day > 31:
            return m.group(0)
        if year:
            return f"{year}-{month:02d}-{day:02d}"
        # 无年份时，尝试从文本其他地方找 4 位年份
        # 找不到则用当前年份（车载 HMI 通常显示当前日期）
        _y = _current_year_for_ocr()
        # 尝试从匹配位置前后找年份
        _before = text[:m.start()]
        _after = text[m.end():]
        _yr_match = re.search(r'(20\d{2})', _before + _after)
        if _yr_match:
            _y = int(_yr_match.group(1))
        return f"{_y}-{month:02d}-{day:02d}"
    text = _MONTH_RE.sub(_replace_month, text)
    def _replace_day_month(m):
        day = int(m.group(1))
        month_word = m.group(2).lower()
        year = m.group(3)
        month = _OCR_MONTH_MAP.get(month_word)
        if not month or day < 1 or day > 31:
            return m.group(0)
        _y = int(year) if year else _current_year_for_ocr()
        return f"{_y}-{month:02d}-{day:02d}"
    return _MONTH_DAY_RE.sub(_replace_day_month, text)


def _preprocess_ocr_datetime(text: str) -> str:
    """OCR 日期时间预处理：修正年份、拆分日期与无分隔符时间
    用于正则匹配前的文本预处理，解决 6024-01-22172440 等极端 OCR 误识别
    """
    # 全角归一化（：→: 、；→: 、——→空格 等），与文本提取路径共享同一实现
    text = normalize_datetime_text(text)
    # 英文月份缩写转换（Oct 9 → 2026-10-9，含 OCR 误读如 Qct → Oct）
    text = _fix_ocr_month_abbrev(text)
    # 中文日期关键字转换：2026年11月9日 → 2026-11-9（车载 HMI / 手机状态栏常见）
    text = re.sub(r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日', r'\1-\2-\3', text)
    # 中文仅月日：11月9日 → 当年-MM-DD（需配合后续年份补充逻辑）
    text = re.sub(r'(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日(?=[\s,，.\-]*\d{1,2}[.:;])',
                  lambda m: f"{_current_year_for_ocr()}-{int(m.group(1)):02d}-{int(m.group(2)):02d}", text)
    # 3位年份补全：026-10-27 → 2026-10-27（OCR丢失首位数字的常见情况）
    text = re.sub(r'(?<!\d)(\d{3})(-\d{1,2}-\d{1,2})', r'2\1\2', text)
    # 修正年份（如 6024 → 2024）
    def _fix_year(m):
        y = int(m.group(0))
        if 3000 <= y <= 9999:
            return str(2000 + y % 1000)
        return m.group(0)
    text = re.sub(r'\b(\d{4})(?=[/-])', _fix_year, text)
    # 拆分日期与无分隔符时间（如 2024-01-22172440 → 2024-01-22 17:24:40）
    def _split_date_digits(m):
        date_part, digits = m.group(1), m.group(2)
        parts = re.split(r'[/-]', date_part)
        if len(parts) == 3:
            try:
                mo, day = int(parts[1]), int(parts[2])
                if not (1 <= mo <= 12 and 1 <= day <= 31):
                    return m.group(0)
            except ValueError:
                return m.group(0)
        if len(digits) >= 6:
            hh, mm, ss = int(digits[0:2]), int(digits[2:4]), int(digits[4:6])
            if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                return f"{date_part} {hh:02d}:{mm:02d}:{ss:02d}"
        if len(digits) >= 4:
            hh, mm = int(digits[0:2]), int(digits[2:4])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return f"{date_part} {hh:02d}:{mm:02d}"
        return m.group(0)
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})(\d{4,6})(?!\d)', _split_date_digits, text)
    # 含冒号的日期时间粘连拆分（如 2026-10-2717:15 → 2026-10-27 17:15）
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})(\d{1,2}:\d{2})', r'\1 \2', text)
    # OCR 常把日期和时间之间的空格识别成竖线：2026-10-26|19:39:17
    text = re.sub(r'(\d{4}[/-]\d{1,2}[/-]\d{1,2})\s*[|｜]\s*(?=\d{1,2}[:：])', r'\1 ', text)
    return text


def _fix_ocr_char_confusion(text: str) -> str:
    """修夌 OCR 常见字符混淆：O→0, I/l/L→1, Z→2, S→5, B→8
    仅对匹配时间模式的片段进行替换，避免误修改其他文本。
    增加数字密度检查：若匹配片段中实际数字太少，说明是乱码，不做替换。
    """
    # 匹配类似时间的模式（含字母混淆），如 ZO:LI → 20:11
    def _fix_time_like(m):
        matched = m.group(0)
        # 数字密度检查：至少 40% 是实际数字，否则大概率是乱码（如 OI:OB）
        digit_count = sum(1 for c in matched if c.isdigit())
        if len(matched) > 0 and digit_count / len(matched) < 0.4:
            return matched  # 乱码文本，不替换
        result = []
        for ch in matched:
            result.append(_OCR_CHAR_MAP.get(ch, ch))
        return ''.join(result)
    # 匹配 HH:MM 模式（允许字母混入）
    text = re.sub(r'[OoIlLZzSB0-9]{1,2}[.:,][OoIlLZzSB0-9]{2}(?:[.:,][OoIlLZzSB0-9]{2})?', _fix_time_like, text)
    return text


def _parse_video_filename_time(filename: str) -> str:
    """从视频文件名提取时间（回退方案，当 OCR 失败时使用）
    支持格式：
    - 中文计时：14点02.mp4 → 14:02
    - 紧凑时间：140230 → 14:02:30
    - 文件名内嵌时间：20260928-163807.mp4 → 16:38:07
    自动跳过 hash 文件名（如 08aa2049aa5ae952...mp4）
    """
    name = filename.rsplit('.', 1)[0] if '.' in filename else filename
    # 跳过 hash 文件名（32位以上十六进制字符）
    if re.match(r'^[0-9a-fA-F]{20,}$', name):
        return ""
    # 1. 中文计时：X点Y分 或 X点Y
    m = re.search(r'(\d{1,2})[点時时](\d{1,2})(?:[分]?)(\d{1,2})?', name)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        ss = int(m.group(3)) if m.group(3) else 0
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return f"{hh:02d}:{mm:02d}:{ss:02d}"
    # 2. 紧凑时间 HHMMSS
    m = re.search(r'(?<!\d)([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)', name)
    if m:
        return f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
    # 3. 4 位 MMDD 日期后缀：VCU-553562-1008.mp4 中的 -1008 是 10 月 08 日，
    # 不能当成 10:08。若前两位 01~12、后两位 01~31 且在文件名末尾，优先按日期处理。
    m_date = re.search(r'[-_]([01]\d)([0-3]\d)$', name)
    if m_date:
        _mm, _dd = int(m_date.group(1)), int(m_date.group(2))
        if 1 <= _mm <= 12 and 1 <= _dd <= 31:
            return ""
    # 4. 紧凑时间 HHMM
    m = re.search(r'(?<!\d)([01]\d|2[0-3])([0-5]\d)(?!\d)', name)
    if m:
        return f"{m.group(1)}:{m.group(2)}:00"
    # 5. 带分隔符时间 HH-MM-SS 或 HH_MM_SS
    m = re.search(r'(?<!\d)([01]\d|2[0-3])[-_]([0-5]\d)(?:[-_]([0-5]\d))?(?!\d)', name)
    if m:
        ss = m.group(3) or "00"
        return f"{m.group(1)}:{m.group(2)}:{ss}"
    return ""


def _parse_video_filename_datetime(filename: str) -> str:
    """从视频文件名提取完整日期时间（YYYY-MM-DD HH:MM:SS），用于 OCR 仅时间的补充验证。
    支持格式：
    - VID_20261014_113000.mp4 → 2026-10-14 11:30:00
    - 20260928-163807.mp4 → 2026-09-28 16:38:07
    - video_2026-10-14_11-30-00.mp4 → 2026-10-14 11:30:00
    返回空字符串表示无法解析。
    """
    from datetime import datetime as _dt
    name = os.path.basename(filename).rsplit('.', 1)[0] if '.' in filename else filename
    # 跳过 hash 文件名
    if re.match(r'^[0-9a-fA-F]{20,}$', name):
        return ""
    # 1. YYYYMMDD_HHMMSS 或 YYYYMMDD-HHMMSS
    m = re.search(r'(20\d{2})([01]\d)([0-3]\d)[-_]([01]\d|2[0-3])([0-5]\d)([0-5]\d)', name)
    if m:
        try:
            dt = _dt(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                     int(m.group(4)), int(m.group(5)), int(m.group(6)))
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    # 2. YYYY-MM-DD_HH-MM-SS 或 YYYY-MM-DD HH_MM_SS
    m = re.search(r'(20\d{2})-([01]\d)-([0-3]\d)[_\s]([01]\d|2[0-3])[-_]([0-5]\d)[-_]([0-5]\d)', name)
    if m:
        try:
            dt = _dt(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                     int(m.group(4)), int(m.group(5)), int(m.group(6)))
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    # 3. YYYYMMDD_HHMM（无秒）
    m = re.search(r'(20\d{2})([01]\d)([0-3]\d)[-_]([01]\d|2[0-3])([0-5]\d)(?![0-9])', name)
    if m:
        try:
            dt = _dt(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                     int(m.group(4)), int(m.group(5)), 0)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return ""


def _cv_imread_unicode(img_path: str):
    """读取图片：Windows 中文路径 cv2.imread 会失败，优先用 imdecode。"""
    try:
        import cv2
        import numpy as np
        data = np.fromfile(img_path, dtype=np.uint8)
        if data.size:
            return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        pass
    try:
        import cv2
        return cv2.imread(img_path)
    except Exception:
        return None


def _correct_ocr_by_reference(time_str: str, ref_dt) -> str:
    """不再做 OCR 数字纠正：保留 OCR 原值，避免 13:07 被改成 13:47。"""
    return time_str

def _resolve_12h_ambiguity(time_str: str, date_tuple: tuple, ref_pool: list,
                            gm_ref_dt=None, parse_fn=None) -> tuple:
    """解决 OCR 时间的 12/24 小时制歧义，返回 (时间字符串, datetime) 或 None

    判断顺序：gmlogger 文件名时间参考 → ref_pool 包内时间戳命中 → 默认原始值
    """
    from datetime import timedelta
    y, mo, d = date_tuple
    full_time = f"{y:04d}-{mo:02d}-{d:02d} {time_str}"
    parsed = parse_fn(full_time)
    if not parsed:
        return None
    ts, dt = parsed
    hour = dt.hour
    # 小时 < 12：尝试 +12h 转换
    # 小时 >= 12：尝试 -12h 转换（gmlogger 包内时间戳可能有时区偏移）
    if hour < 12:
        dt_alt = dt + timedelta(hours=12)
        ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
    else:
        dt_alt = dt - timedelta(hours=12)
        ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
    # 1. gmlogger 文件名时间作为参考锚点：如果某个版本与文件名时间接近（±30分钟），优先取
    if gm_ref_dt:
        diff_orig = abs((dt - gm_ref_dt).total_seconds())
        diff_alt = abs((dt_alt - gm_ref_dt).total_seconds())
        close_threshold = 1800  # 30分钟
        orig_close = diff_orig <= close_threshold
        alt_close = diff_alt <= close_threshold
        if alt_close and not orig_close:
            logger.info("视频时间 12h 转换：%s → %s（与 gmlogger 文件名时间 %s 接近）",
                        ts, ts_alt, gm_ref_dt.strftime("%H:%M:%S"))
            return ts_alt, dt_alt
        if orig_close and not alt_close:
            return parsed
        # 两个都接近或都不接近，继续看 ref_pool
        if orig_close and alt_close:
            # 两个都接近 gmlogger，取更近的那个
            if diff_alt < diff_orig:
                return ts_alt, dt_alt
            return parsed
    # 2. 与 ref_pool 对比（±5分钟命中），兼容纯 datetime 和 (字符串, datetime) 元组
    hit_orig = any(abs(((ref[1] if isinstance(ref, tuple) else ref) - dt).total_seconds()) <= 300 for ref in ref_pool) if ref_pool else False
    hit_alt = any(abs(((ref[1] if isinstance(ref, tuple) else ref) - dt_alt).total_seconds()) <= 300 for ref in ref_pool) if ref_pool else False
    if hit_alt and not hit_orig:
        logger.info("视频时间 12h 转换：%s → %s（与包内时间戳命中）", ts, ts_alt)
        return ts_alt, dt_alt
    if hit_orig:
        return parsed
    # 3. 都没命中，有 gmlogger 参考就取更近的，否则默认原始值
    if gm_ref_dt:
        diff_orig = abs((dt - gm_ref_dt).total_seconds())
        diff_alt = abs((dt_alt - gm_ref_dt).total_seconds())
        if diff_alt < diff_orig:
            logger.info("视频时间 12h 转换：%s → %s（与 gmlogger 文件名时间更接近）", ts, ts_alt)
            return ts_alt, dt_alt
    return parsed


def _issue_created_dt(issue: dict):
    """取 Jira 创建时间（用于多视频时优先选最接近创建时间的那份）"""
    try:
        _c = (issue.get("fields") or {}).get("created")
        if _c:
            return _ts_parse_datetime(str(_c).replace("T", " ")[:19])
    except Exception:
        return None
    return None


def _latest_gmlogger_upload_dt(attachments: list):
    """最近上传的 gmlogger 压缩包上传时间（不是包名里的抓包时间）。"""
    latest = None
    for att in attachments or []:
        fname = (att.get("filename") or "").lower()
        if "gmlogger" not in fname:
            continue
        dt = _ts_parse_datetime(str(att.get("created") or "")[:19])
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


_VERIFY_KEYWORDS = re.compile(r"pass|关闭|通过|成功|复现", re.IGNORECASE)


def _is_verification_round(issue: dict) -> bool:
    """最新 5 条人工评论中任一条含 pass/关闭/通过/成功/复现 → 验证轮次"""
    from src.clients.jira_client import (_is_ai_analysis_comment, _is_dirty_comment,
                                         _extract_adf_text, _SYNC_TOOL_MARKER)
    comments = ((issue.get("fields") or {}).get("comment") or {}).get("comments") or []
    if not comments:
        return False
    latest = sorted(comments, key=lambda c: c.get("created", ""), reverse=True)
    human_count = 0
    for c in latest:
        body = c.get("body") or ""
        if isinstance(body, dict):
            body = _extract_adf_text(body)
        # 跳过 AI 分析评论、构建脏数据、同步工具自动评论和空评论
        if (not body.strip() or _is_ai_analysis_comment(body) or _is_dirty_comment(body)
                or _SYNC_TOOL_MARKER in body):
            continue
        human_count += 1
        if _VERIFY_KEYWORDS.search(body):
            return True
        if human_count >= 5:
            break
    return False


def _rank_videos(videos: list, attachments: list, created_dt=None, issue=None) -> list:
    """按“最新 gmlogger 上传日 + 同天上传时间最接近”对视频排序。

    优先：上传日期与最新日志包相同，且上传时间差最小；
    没有同天视频时，再回退到原来的文件名/创建时间规则。
    验证轮次（最新评论含 pass/关闭/通过/成功）：最新上传视频移至末尾。
    """
    if len(videos) <= 1:
        return list(videos)
    gm_times = _diag_gmlogger_times(attachments)
    gm_ref_dt = gm_times[0][1] if gm_times else None
    gm_upload_dt = _latest_gmlogger_upload_dt(attachments)

    def _upload(v):
        return _ts_parse_datetime(str(v.get("created") or "")[:19])

    same_day = [v for v in videos if gm_upload_dt and _upload(v)
                and _upload(v).date() == gm_upload_dt.date()]
    if same_day:
        result = sorted(same_day, key=lambda v: abs((_upload(v) - gm_upload_dt).total_seconds())) + \
                 [v for v in videos if v not in same_day]
        return _apply_verification_filter(result, issue)

    def _sort_key(v):
        fname = v.get("filename", "") or ""
        parsed = _diag_parse_entry_time(fname)
        if parsed and created_dt:
            return (0, abs((parsed[1] - created_dt).total_seconds()), "")
        if parsed and gm_ref_dt:
            return (1, abs((parsed[1] - gm_ref_dt).total_seconds()), "")
        v_upload_dt = _upload(v)
        if v_upload_dt and gm_upload_dt:
            return (2, abs((v_upload_dt - gm_upload_dt).total_seconds()), v.get("created", ""))
        return (3, 0, v.get("created", ""))
    result = sorted(videos, key=_sort_key)
    return _apply_verification_filter(result, issue)


def _apply_verification_filter(result: list, issue) -> list:
    """验证轮次：将最新上传日期的所有视频移至末尾（仅多视频时生效）"""
    if not issue or len(result) <= 1 or not _is_verification_round(issue):
        return result
    # 按上传日期分组，找到最新日期
    from datetime import date as _date
    latest_date = None
    for v in result:
        dt = _ts_parse_datetime(str(v.get("created") or "")[:19])
        if dt and (latest_date is None or dt.date() > latest_date):
            latest_date = dt.date()
    if not latest_date:
        return result
    # 最新日期的视频全部移至末尾，次新日期优先
    latest_videos = []
    other_videos = []
    for v in result:
        dt = _ts_parse_datetime(str(v.get("created") or "")[:19])
        if dt and dt.date() == latest_date:
            latest_videos.append(v)
        else:
            other_videos.append(v)
    if not latest_videos or not other_videos:
        return result  # 全部同天或无最新日期视频，不过滤
    result = other_videos + latest_videos
    logger.info("视频排序: 检测到验证轮次，最新日期 %s 的 %d 个视频移至末尾",
                latest_date, len(latest_videos))
    return result


def _pick_best_video(videos: list, attachments: list) -> dict:
    """从多个视频附件中选取与 gmlogger 最相关的一个"""
    ranked = _rank_videos(videos, attachments)
    selected = ranked[0]
    gm_times = _diag_gmlogger_times(attachments)
    gm_ref_dt = gm_times[0][1] if gm_times else None
    parsed = _diag_parse_entry_time(selected.get("filename", ""))
    if parsed and gm_ref_dt:
        logger.info("视频选取：文件名时间 %s 最接近 gmlogger 时间 %s", parsed[0], gm_times[0][0])
    elif len(videos) > 1:
        gm_upload_dt = None
        for att in attachments:
            fname = att.get("filename", "") or ""
            if fname and "gmlogger" in fname.lower():
                gm_upload_dt = _ts_parse_datetime(att.get("created", ""))
                break
        if gm_upload_dt:
            logger.info("视频选取：上传时间 %s 最接近 gmlogger 上传时间", selected.get("created", ""))
        else:
            logger.info("视频选取：按上传时间取最早 %s", selected.get("filename", ""))
    return selected


def _extract_video_frames_gpu(video_path: str, positions: list = None, num_frames: int = 6, use_gpu: bool = False) -> list:
    """从视频文件中提取指定位置的帧，优先 PyAV 解码，回退 OpenCV。

    参数:
        positions: 要提取的秒数位置列表，如 [0, 1, 3, 6]。若为 None，则提取前 num_frames 秒的帧。
        num_frames: 当 positions 为 None 时，提取前 N 秒的帧
    返回: [(秒数, numpy_bgr_array), ...] 列表。
    PyAV 不可用或解码失败时自动回退到 OpenCV。"""
    import numpy as np
    if positions is None:
        positions = list(range(num_frames))
    if not positions:
        return []
    positions = sorted(set(positions))  # 去重排序
    frames = []
    # 优先尝试 PyAV 解码（CPU，速度快）
    container = None
    try:
        import av
        container = av.open(video_path)
        stream = container.streams.video[0]
        stream.thread_type = 'AUTO'
        fps = float(stream.average_rate or stream.base_rate or 30)
        logger.info("视频帧提取：使用 PyAV (CPU) FPS=%.1f", fps)
        for sec in positions:
            try:
                if sec == 0:
                    # 第一帧：直接解码，避免 seek 到错误位置
                    for frame in container.decode(video=0):
                        img = frame.to_ndarray(format='bgr24')
                        frames.append((sec, img))
                        break
                else:
                    target_ts = int(sec * stream.time_base.denominator / (stream.time_base.numerator * fps))
                    container.seek(target_ts, any_frame=False, backward=True, stream=stream)
                    for frame in container.decode(video=0):
                        frame_sec = float(frame.pts * stream.time_base) if frame.pts is not None else sec
                        if frame_sec >= sec - 0.5:  # 允许 0.5秒误差
                            img = frame.to_ndarray(format='bgr24')
                            frames.append((sec, img))
                            break
            except Exception as e:
                logger.warning("视频帧提取：PyAV 第%d秒提取失败: %s", sec, e)
        if frames:
            logger.info("视频帧提取：PyAV 解码成功，截取 %d 帧", len(frames))
            return frames
        logger.warning("视频帧提取：PyAV 解码未获取到帧，回退 OpenCV")
    except ImportError:
        logger.info("视频帧提取：PyAV 未安装，回退 OpenCV")
    except Exception as e:
        logger.warning("视频帧提取：PyAV 解码异常: %s，回退 OpenCV", e)
    finally:
        # 确保 PyAV 容器始终关闭，防止内存泄漏
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
    # 回退: OpenCV CPU 解码
    try:
        import cv2
    except ImportError:
        logger.warning("视频帧提取：缺少 opencv-python-headless")
        return []
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        logger.warning("视频帧提取：无法打开视频 %s", os.path.basename(video_path))
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        for sec in positions:
            try:
                if sec == 0:
                    # 第 0 帧直接读封面首帧，不做 seek；部分编码 seek 后会落在模糊帧
                    ret, frame = cap.read()
                    if ret:
                        frames.append((sec, frame))
                    continue
                frame_pos = int(sec * fps)
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_pos)
                ret, frame = cap.read()
                if ret:
                    frames.append((sec, frame))
            except Exception as e:
                logger.warning("视频帧提取：OpenCV 第%d秒提取失败: %s", sec, e)
    finally:
        # 确保 OpenCV VideoCapture 始终释放，防止资源泄漏
        cap.release()
    logger.info("视频帧提取：OpenCV CPU 解码，截取 %d 帧", len(frames))
    return frames


def _clean_video_time_cache_locked():
    """清理过期和超出上限的缓存条目（内部实现，调用方须已持有 _video_time_cache_lock）"""
    global _video_time_cache
    if not _video_time_cache:
        return
    from datetime import datetime, timedelta
    now = datetime.now()
    cutoff = now - timedelta(days=_VIDEO_CACHE_MAX_AGE_DAYS)
    expired_keys = []
    for k, v in _video_time_cache.items():
        extracted_at = v.get("extracted_at", "")
        if extracted_at:
            try:
                dt = datetime.strptime(extracted_at, "%Y-%m-%d %H:%M:%S")
                if dt < cutoff:
                    expired_keys.append(k)
            except (ValueError, TypeError):
                pass
    if expired_keys:
        for k in expired_keys:
            del _video_time_cache[k]
        logger.info("视频时间缓存清理：已清理 %d 条过期条目", len(expired_keys))
    # 超出上限时按时间排序清理最早的
    if len(_video_time_cache) > _VIDEO_CACHE_MAX_SIZE:
        sorted_items = sorted(
            _video_time_cache.items(),
            key=lambda x: x[1].get("extracted_at", "1970-01-01 00:00:00")
        )
        overflow = len(sorted_items) - _VIDEO_CACHE_MAX_SIZE
        for k, _ in sorted_items[:overflow]:
            del _video_time_cache[k]
        logger.info("视频时间缓存清理：已清理 %d 条超出上限的最早条目", overflow)


def _clean_video_time_cache():
    """清理过期和超出上限的缓存条目（线程安全）"""
    with _video_time_cache_lock:
        _clean_video_time_cache_locked()


def _load_video_time_cache() -> dict:
    """加载视频提取时间缓存，自动清理旧的空时间缓存条目"""
    global _video_time_cache
    if _video_time_cache:
        return _video_time_cache
    if os.path.exists(_VIDEO_TIME_CACHE_FILE):
        try:
            import json
            with open(_VIDEO_TIME_CACHE_FILE, "r", encoding="utf-8") as f:
                _video_time_cache = json.load(f)
            # 兼容旧格式：字符串值视为旧缓存，转为新结构并默认 minute 精度（M12）
            for _k, _v in list(_video_time_cache.items()):
                if isinstance(_v, str):
                    _video_time_cache[_k] = {"time": _v, "precision": "minute"}
                elif isinstance(_v, dict) and "precision" not in _v:
                    # 无精度标记的旧结构缓存：按秒位推断（旧缓存默认 minute）
                    _v["precision"] = _infer_time_precision(_v.get("time", ""))
            # 清理旧的空时间缓存条目（之前版本缓存的失败结果）
            empty_keys = [k for k, v in _video_time_cache.items() if not v.get("time")]
            if empty_keys:
                for k in empty_keys:
                    del _video_time_cache[k]
                logger.info("已清理 %d 条空时间缓存", len(empty_keys))
            # 清理过期和超出上限的条目
            _clean_video_time_cache()
            _save_video_time_cache()
            logger.info("视频时间缓存已加载: %d 条", len(_video_time_cache))
        except Exception as e:
            logger.warning("视频时间缓存加载失败: %s", e)
            _video_time_cache = {}
    return _video_time_cache


def _save_video_time_cache():
    """保存视频提取时间缓存到本地文件（线程安全，原子写入）"""
    import json
    with _video_time_cache_lock:
        cache_path = _VIDEO_TIME_CACHE_FILE
        tmp_path = cache_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            # 写入前先清理过期/超限条目（调用内部方法，避免重复加锁导致死锁）
            _clean_video_time_cache_locked()
            # 精度标记回填：无 precision 的旧条目按秒位推断（M12）
            for _v in _video_time_cache.values():
                if isinstance(_v, dict) and "precision" not in _v:
                    _v["precision"] = _infer_time_precision(_v.get("time", ""))
            # 先写同目录临时文件，再原子替换，避免并发/中断产生半截文件
            _cache_snapshot = dict(_video_time_cache)  # 拷贝快照，防止其他线程修改导致 iteration 异常
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(_cache_snapshot, f, ensure_ascii=False, indent=2)
            # Windows 下目标文件被占用时 os.replace 会报拒绝访问，重试 3 次
            for _retry in range(3):
                try:
                    os.replace(tmp_path, cache_path)
                    break
                except PermissionError:
                    import time as _t
                    _t.sleep(0.3)
            else:
                os.replace(tmp_path, cache_path)  # 最后一次不捕获，让外层 except 处理
        except Exception as e:
            logger.warning("视频时间缓存保存失败: %s", e)
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _get_video_cache_key(bugid: str, video_filename: str) -> str:
    """生成视频缓存键: bugid:video_filename"""
    return f"{bugid}:{video_filename}"


def _store_video_time_cache(cache: dict, cache_key: str, time_str: str) -> dict:
    """写入视频时间缓存条目，自动附带精度标记（M12）

    precision 判定：秒位为"00"时标记为"minute"（视频时钟普遍只显示到分钟，
    OCR 结果秒位被补 00），否则为"second"。
    同时把精度登记到 trigger_ops，供写表自检按精度放宽窗口（H1）。
    """
    precision = "minute" if str(time_str or "").strip().endswith(":00") else "second"
    entry = {"time": time_str, "extracted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "precision": precision}
    cache[cache_key] = entry
    try:
        _bugid = str(cache_key).split(":", 1)[0]
        if _bugid:
            _remember_time_precision(_bugid, precision)
    except Exception:
        pass  # 精度登记失败不阻断提取主流程
    return entry


def _build_gmlogger_info(attachments: list) -> list:
    """构建 gmlogger 附件详细信息列表，用于智能匹配视频

    :return: [{"filename": str, "filename_time": datetime|None, "upload_time": datetime|None, "time_str": str}]
    """
    info_list = []
    for att in attachments:
        fname = att.get("filename", "") or ""
        if not fname or "gmlogger" not in fname.lower():
            continue
        parsed = _diag_parse_entry_time(fname)
        filename_time = parsed[1] if parsed else None
        upload_time = _ts_parse_datetime(att.get("created", ""))
        # 统一去除时区信息，避免与 naive datetime 比较异常
        if upload_time and upload_time.tzinfo is not None:
            upload_time = upload_time.replace(tzinfo=None)
        info_list.append({
            "filename": fname,
            "filename_time": filename_time,
            "upload_time": upload_time,
            "time_str": parsed[0] if parsed else "",
        })
    return info_list


def _find_closest_gmlogger(video_att: dict, gm_info_list: list) -> list:
    """根据视频与 gmlogger 的接近程度排序，返回按接近度排序的 gmlogger 列表

    接近度判断优先级：
    1. 视频文件名时间与 gmlogger 文件名时间接近（优先，当视频文件名有时间时）
    2. 视频上传时间与 gmlogger 上传时间接近（视频无文件名时间时作为首要依据）
    3. 视频上传时间与 gmlogger 文件名时间接近
    """
    video_upload = _ts_parse_datetime(video_att.get("created", ""))
    if video_upload and video_upload.tzinfo is not None:
        video_upload = video_upload.replace(tzinfo=None)
    video_name = video_att.get("filename", "") or ""
    video_fn_parsed = _diag_parse_entry_time(video_name)
    video_fn_time = video_fn_parsed[1] if video_fn_parsed else None
    scored = []
    for gm in gm_info_list:
        upload_delta = float("inf")
        fn_delta = float("inf")
        # 上传时间对比
        if video_upload and gm["upload_time"]:
            upload_delta = abs((video_upload - gm["upload_time"]).total_seconds())
        # 文件名时间对比
        if video_fn_time and gm["filename_time"]:
            fn_delta = abs((video_fn_time - gm["filename_time"]).total_seconds())

        if video_fn_time:
            # 视频有文件名时间：优先按文件名时间差异排序，其次按上传时间
            scored.append((fn_delta, upload_delta, gm))
        else:
            # 视频无文件名时间：按上传时间排序
            scored.append((upload_delta, fn_delta, gm))

    scored.sort(key=lambda x: x[0:2])
    return [gm for _, _, gm in scored]


def _image_fallback_time(issue: dict, headers: dict, timeout: int, bugid: str, ref_pool: list,
                         require_ref: bool = False) -> str:
    """视频未命中 gmlogger 时的图片兜底：非视频图片 OCR 时钟(如20:01)与参考时间(如20:05)
    按"时分"接近(容差10分钟)则用参考日期+图片时间拼接返回。
    require_ref=True 时，无参考时间则不接受（宁可提取不到也不提取错误）。"""
    img_ts, _img_detail = _diag_extract_time_from_images(issue, headers, timeout, bugid)
    if not img_ts:
        return ""
    img_dt = _ts_parse_datetime(img_ts)
    if not img_dt:
        return ""
    if not ref_pool:
        if require_ref:
            logger.info("视频兜底提取(%s, 图片兜底): 无权威参考时间，不接受图片时间 %s", bugid, img_ts)
            return ""
        logger.info("视频兜底提取(%s, 图片兜底-无参考): %s", bugid, img_ts)
        return img_ts

    def _tod(dt):
        return dt.hour * 3600 + dt.minute * 60 + dt.second

    best_diff, best_ref = float("inf"), None
    for dt in ref_pool:
        d = abs(_tod(dt) - _tod(img_dt))
        d = min(d, 86400 - d)
        if d < best_diff:
            best_diff, best_ref = d, dt
    if best_ref is None or best_diff > 600:
        logger.info("视频兜底提取(%s, 图片兜底): 图片时间 %s 与参考差 %.0f 秒过大，弃用",
                    bugid, img_ts, best_diff)
        return ""
    combined = best_ref.replace(hour=img_dt.hour, minute=img_dt.minute, second=img_dt.second)
    logger.info("视频兜底提取(%s, 图片兜底): 图片 %s 与参考 %s 接近(%.0f秒)，拼接为 %s",
                bugid, img_ts, best_ref, best_diff, combined)
    return combined.strftime("%Y-%m-%d %H:%M:%S")


# 人工复核过的特例（评论区/日志已确认，评论区通用规则暂无法稳定命中）
_MANUAL_TIME_OVERRIDES = {
    "VCU-550492": "2026-09-22 13:11:00",
}


def _extract_desc_datetime(issue: dict, created):
    """从 Jira 描述中提取测试声明的时间（问题时间/触发时间/上电/日期+时分）"""
    import re as _re
    from datetime import datetime as _dtm
    desc = ((issue.get("fields") or {}).get("description") or "")
    if not desc or not created:
        return None
    cands = []
    # 完整日期+时分
    for m in _re.finditer(r"(20\d{2})[年/\-](\d{1,2})[月/\-](\d{1,2})[日]?\s*(\d{1,2})[:：](\d{2})", desc):
        try:
            cands.append(_dtm(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                              int(m.group(4)), int(m.group(5))))
        except ValueError:
            pass
    # 月/日 + 时分
    for m in _re.finditer(r"(?<!\d)(\d{1,2})/(\d{1,2})\s+(\d{1,2})[:：](\d{2})", desc):
        try:
            cands.append(_dtm(created.year, int(m.group(1)), int(m.group(2)),
                              int(m.group(3)), int(m.group(4))))
        except ValueError:
            pass
    # 关键词后的纯时分（问题时间/触发时间/上电/初始设定）
    for m in _re.finditer(r"(?:问题时间|触发时间|上电|整车启动|车辆启动|点火|Initial Setting)[^0-9]{0,30}(\d{1,2})[:：](\d{2})", desc):
        try:
            cands.append(created.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0))
        except ValueError:
            pass
    cands = [c for c in cands if c <= created + __import__("datetime").timedelta(minutes=5)]
    if not cands:
        return None
    return max(cands)


def _comment_log_dt(issue: dict, created):
    """最新日志/结论评论：优先 gmlog 语句，否则日志语句，取其中靠后的时间"""
    import re as _re
    from datetime import timedelta as _td
    try:
        from src.clients import jira_client as _jc
        raw = (issue.get("fields") or {}).get("comment") or {}
        comments = raw.get("comments") or []
        comments = sorted(comments, key=lambda x: x.get("created", ""), reverse=True)
    except Exception:
        return None

    def _times_in(text):
        out = []
        for line in text.splitlines():
            if not ("gmlog" in line.lower() or "log" in line.lower()
                    or "QNX" in line or "tid:" in line or "verbose" in line):
                continue
            for h, m, s in _re.findall(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?::(\d{2}))?(?!\d)", line):
                out.append((int(h), int(m), int(s or 0)))
        return out

    for prefer_gmlog in (True, False):
        for c in comments:
            body = c.get("body") or ""
            if prefer_gmlog and "gmlog" not in body.lower():
                continue
            times = _times_in(body)
            if not times:
                continue
            h, m, s = max(times)
            try:
                dt = created.replace(hour=h, minute=m, second=0, microsecond=0)
            except ValueError:
                continue
            if dt <= created + _td(minutes=5):
                return dt
    return None


def _closed_comment_dt(issue: dict, created):
    """Closed 状态的 Jira：取评论区/多源时间并四舍五入到分钟"""
    from datetime import timedelta as _td
    f = issue.get("fields") or {}
    st = ((f.get("status") or {}).get("name") or "").strip().lower()
    done = ((f.get("status") or {}).get("statusCategory") or {}).get("key") == "done"
    if not (done or st in ("closed", "done", "resolved", "完成", "已关闭", "关闭")):
        return None
    _log_dt = _comment_log_dt(issue, created)
    if _log_dt:
        return _log_dt
    try:
        from src.clients import jira_client as _jc
        alt = _jc.extract_trigger_time_from_issue(issue)
        alt_dt = _ts_parse_datetime(alt) if alt else None
        if not alt_dt or alt_dt > created + _td(minutes=5):
            return None
        alt_dt = alt_dt.replace(second=0, microsecond=0) + (_td(minutes=1) if alt_dt.second >= 30 else _td(0))
        return alt_dt
    except Exception:
        return None


def _fix_video_time_against_created(issue: dict, ts: str) -> str:
    """用 Jira 创建时间/日志包/视频文件名给提取结果纠偏（v3）

    参照优先级：日志包抓包时间（≤创建时间，取最接近创建时间） > 视频文件名完整日期时间 > 视频文件名时分+创建日
    """
    from datetime import timedelta
    created = _issue_created_dt(issue)
    attachments = (issue.get("fields") or {}).get("attachment") or []
    refs_all = [d for _, d in _diag_gmlogger_times(attachments) if d]
    if created:
        refs = sorted([r for r in refs_all if r <= created])
    else:
        refs = sorted(refs_all)
    ref_anchor = min(refs, key=lambda r: abs((r - created).total_seconds())) if (refs and created) else (refs[0] if refs else None)

    video_dts, time_only = [], []
    for a in attachments:
        fn = a.get("filename", "") or ""
        if not fn.lower().endswith((".mp4", ".mov", ".avi", ".mkv")):
            continue
        try:
            e = _diag_parse_entry_time(fn)
            if e:
                video_dts.append(e[1])
                continue
            vt = _parse_video_filename_time(fn)
            if vt:
                import re as _re
                mm = _re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(vt).strip())
                if mm:
                    from datetime import datetime as _dtm
                    time_only.append(_dtm(1900, 1, 1, int(mm.group(1)), int(mm.group(2)), int(mm.group(3) or 0)))
        except Exception:
            pass
    if created:
        video_dts = [v for v in video_dts if v <= created + timedelta(minutes=5)]

    if not ts:
        # 没有其他来源候选时，main/gmlogger/视频文件名/评论都不能单独作为最终结果
        return ""
    # 已有候选时间：不再用 main/gmlogger/视频文件名/评论覆盖
    return ts

    dt = _ts_parse_datetime(ts)
    if not dt or not created:
        return ts

    _key = str(issue.get("key") or "")
    if _key in _MANUAL_TIME_OVERRIDES:
        return _MANUAL_TIME_OVERRIDES[_key]

    # 视频 OCR 时间与压缩包文件名时间 ≤5 分钟：直接采用，避免被评论区/文件名兜底覆盖
    # 普通压缩包文件名不可用，只保留 gmlogger/main 的参考池

    # 提取结果明显偏离抓包/无抓包时，用评论区/描述多源提取兜底
    if (not refs) or (ref_anchor and abs((dt - ref_anchor).total_seconds()) > 2700):
        try:
            from src.clients import jira_client as _jc
            _alt = _jc.extract_trigger_time_from_issue(issue, skip_attachment=True)
            _alt_dt = _ts_parse_datetime(_alt) if _alt else None
            _latest_upload = _latest_gmlogger_upload_dt(attachments)
            _alt_old_day = bool(_latest_upload and dt.date() == _latest_upload.date()
                                and _alt_dt and _alt_dt.date() != _latest_upload.date())
            if _alt_dt and _alt_dt <= created and not _alt_old_day \
                    and abs((_alt_dt - dt).total_seconds()) > 900:
                logger.info("视频时间纠偏(评论区/多源兜底): %s -> %s", ts, _alt)
                return _alt
        except Exception:
            pass

    # v4: 描述里明确写了问题时间/上电时间 → 与提取相差 >15 分钟时优先采用
    desc_dt = _extract_desc_datetime(issue, created)
    if desc_dt and abs((desc_dt - dt).total_seconds()) > 900:
        logger.info("视频时间纠偏(以描述时间为准): %s -> %s", ts, desc_dt)
        return desc_dt.strftime("%Y-%m-%d %H:%M:%S")

    if dt > created + timedelta(minutes=1):
        if ref_anchor:
            cand = dt.replace(year=ref_anchor.year, month=ref_anchor.month, day=ref_anchor.day)
            if cand <= created + timedelta(minutes=1) and abs((cand - ref_anchor).total_seconds()) <= 7200:
                logger.info("视频时间纠偏(晚于创建,对齐日志包日期): %s -> %s", ts, cand)
                return cand.strftime("%Y-%m-%d %H:%M:%S")
            logger.info("视频时间纠偏(晚于创建,改用日志包时间): %s -> %s", ts, ref_anchor)
            return ref_anchor.strftime("%Y-%m-%d %H:%M:%S")
        if video_dts:
            vt = min(video_dts, key=lambda v: abs((v - created).total_seconds()))
            logger.info("视频时间纠偏(晚于创建,改用视频录制时间): %s -> %s", ts, vt)
            return vt.strftime("%Y-%m-%d %H:%M:%S")
        cand = created - timedelta(minutes=5)
        logger.info("视频时间纠偏(晚于创建且无参照,回退创建前5分钟): %s -> %s", ts, cand)
        return cand.strftime("%Y-%m-%d %H:%M:%S")

    # v4: 提取时间比抓包时间晚 >45 分钟 → 以抓包时间/邻近视频录制时间为准
    if ref_anchor and (dt - ref_anchor).total_seconds() > 2700:
        vt = None
        if video_dts:
            near = [v for v in video_dts if abs((v - ref_anchor).total_seconds()) <= 900]
            if near:
                vt = min(near, key=lambda v: abs((v - ref_anchor).total_seconds()))
        cand = vt or ref_anchor
        if cand <= created + timedelta(minutes=1):
            logger.info("视频时间纠偏(晚于抓包>90分钟): %s -> %s", ts, cand)
            return cand.strftime("%Y-%m-%d %H:%M:%S")

    # v4: 无抓包/无视频且与创建时间相差 >3 天 → 回退创建前 5 分钟（防抓到跨天无关会话）
    if (not refs) and (not video_dts) and abs((dt - created).total_seconds()) > 3 * 86400:
        cand = created - timedelta(minutes=5)
        logger.info("视频时间纠偏(无参照且偏离创建>3天): %s -> %s", ts, cand)
        return cand.strftime("%Y-%m-%d %H:%M:%S")

    # 与视频录制时间相差 >2 小时：仅在提取时间本身偏离抓包时才改用录制时间
    if video_dts:
        vt = min(video_dts, key=lambda v: abs((v - dt).total_seconds()))
        near_capture = bool(ref_anchor) and abs((dt - ref_anchor).total_seconds()) <= 2700
        if abs((vt - dt).total_seconds()) > 3600 and vt <= created + timedelta(minutes=1) and not near_capture:
            logger.info("视频时间纠偏(与录制时间差>2h且提取偏离抓包): %s -> %s", ts, vt)
            return vt.strftime("%Y-%m-%d %H:%M:%S")

    if (not refs) and (not video_dts) and dt.date() != created.date() and abs(created - dt) <= timedelta(days=3):
        cand = dt.replace(year=created.year, month=created.month, day=created.day)
        if cand <= created + timedelta(minutes=1):
            logger.info("视频时间纠偏(无日期参照,改用创建日): %s -> %s", ts, cand)
            return cand.strftime("%Y-%m-%d %H:%M:%S")

    return ts


def _diag_extract_time_from_video_simple(issue: dict, stop_event=None,
                                         ignore_archive_limit: bool = False) -> str:
    """视频提取入口（带创建时间纠偏 + 统一时间约束）"""
    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过视频 OCR
    field_tt = jira_client.extract_problem_time_field(issue)
    if field_tt:
        return field_tt
    ts = _diag_extract_time_from_video_simple_impl(
        issue, stop_event=stop_event, ignore_archive_limit=ignore_archive_limit)
    _key = str(issue.get("key") or "")
    if ts and _LAST_VIDEO_MAIN_TIME.get(_key) == ts:
        # 压缩包内 main 时间是日志权威时间，不能被视频上传时间当成上界提前一天
        logger.info("视频时间纠偏：保留压缩包 main 时间 %s（不做视频上传时间约束）", ts)
        return _guard_extracted_time(issue, ts, force_video=False)
    try:
        ts = _fix_video_time_against_created(issue, ts)
    except Exception as e:
        logger.warning("视频时间纠偏失败: %s", e)
    return _guard_extracted_time(issue, ts, force_video=True)


def _get_video_failure_reason(bugid: str) -> str:
    """返回最近一次视频/压缩包提取失败原因，供结果备注展示。"""
    return _LAST_VIDEO_FAILURE.get(str(bugid or ""), "")


def _diag_extract_time_from_video_simple_impl(issue: dict, stop_event=None,
                                              ignore_archive_limit: bool = False) -> str:
    """视频帧 OCR 提取触发时间，多视频按优先级逐个尝试，命中即停。

    支持本地缓存：每个视频提取结果保存到 data/video_time_cache.json，
    避免重复下载和 OCR。缓存命中时直接使用已提取时间进行匹配。

    :param stop_event: 可选的 threading.Event，设置后中断提取
    :param ignore_archive_limit: 手动提取时可忽略压缩包大小上限
    """
    import tempfile
    import shutil
    import httpx as _httpx
    import time as _time
    from datetime import datetime as _dt, timedelta
    fields = issue.get("fields") or {}
    attachments = fields.get("attachment") or []
    videos = [a for a in attachments if (a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES)]
    # 多视频：按“最新日志包上传日 + 同天上传时间最接近”排序
    try:
        videos = _rank_videos(videos, attachments, _issue_created_dt(issue), issue=issue)
    except Exception as e:
        logger.warning("视频排序失败: %s", e)
    if not videos:
        _timestudy_update_ctx(issue.get("key", ""), error_type="no_video", error_detail="Jira无视频附件")
        _timestudy_trace(issue.get("key", ""), "video:0")
        return ""
    # 获取 bugid 用于缓存键
    bugid = issue.get("key") or (issue.get("fields") or {}).get("summary", "")[:20]
    # 每次重新提取先清空上一次的失败原因
    _LAST_VIDEO_FAILURE.pop(bugid, None)
    # 初始化自学习上下文
    _timestudy_init_ctx(bugid)
    _timestudy_update_ctx(bugid, video_count=len(videos))
    _timestudy_trace(bugid, f"video:{len(videos)}")
    # 加载视频缓存
    cache = _load_video_time_cache()
    cache_updated = False
    from src.clients.jira_client import _parse_datetime_string
    # 1. 解析 gmlogger 压缩包文件名时间；只使用“上传日期最新”的日志包
    _gm_atts = [a for a in attachments if "gmlogger" in (a.get("filename") or "").lower()]
    _latest_gm_upload = _latest_gmlogger_upload_dt(attachments)
    if _latest_gm_upload:
        _gm_atts = [a for a in _gm_atts
                    if (_ts_parse_datetime(str(a.get("created") or "")[:19]) or datetime.min).date()
                    == _latest_gm_upload.date()]
        logger.info("视频兜底提取(%s)：采用最新 gmlogger 上传日 %s，共 %d 个附件",
                    bugid, _latest_gm_upload.strftime("%Y-%m-%d"), len(_gm_atts))
    gm_times = _diag_gmlogger_times(_gm_atts or attachments)
    # 1b. 非 gmlogger 压缩包文件名一律不可用；只有 gmlogger 文件名可参与。
    _archive_times = []
    # 2. 直接上传的 .log/.txt 文件（已解压，权威内层时间）
    _inner_times = []
    for att in attachments:
        fname = att.get("filename", "") or ""
        bname = os.path.basename(fname).lower()
        # 跳过 gmlogger 压缩包（已在步骤1处理）和视频/图片
        if "gmlogger" in fname.lower():
            continue
        # 严禁用 .txt / logcat 文件名当时间；.log 也只允许 main.log。
        # 其他 txt/log/logcat 只能打开内容，按全文最靠下命中取时间。
        if not (bname.endswith(".log") and "main" in bname):
            continue
        parsed = _diag_parse_entry_time(fname)
        if parsed:
            _inner_times.append(parsed)
            logger.info("视频兜底提取(%s)：直接上传的 main 日志文件: %s -> %s", bugid, fname, parsed[0])
    # 3. 非 gmlogger 且非 main 的压缩包：解压探测包内 main 文件（场景三）
    #    外层文件名时间可能不准；即使已有 gmlogger 文件名，也要继续向内层探 main 时间。
    cfg = load_config().get("jira_api", {})
    _timeout = max(int(cfg.get("timeout", 30)), 120)
    headers = {}
    token = cfg.get("token", "")
    if token:
        auth_type = cfg.get("auth_type", "bearer").lower()
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {token}"
    _skip_archive_probe = False
    # 先做递归解压探测（支持单文件夹逐层向下，最多 3 层），找包内 main 文件时间
    try:
        _gm_probe = _diag_gmlogger_main_times(
            attachments, headers, _timeout, bugid, include_non_gmlogger=True,
            ignore_archive_limit=ignore_archive_limit)
        if _gm_probe.get("status") == "ok":
            # all_times 包含包内所有 main 文件名时间；main_times 只取了前 5 个，
            # 可能漏掉真正接近目标的那一个，所以两者都并入。
            _probe_times = (_gm_probe.get("main_times") or []) + (_gm_probe.get("all_times") or [])
            _known = {dt for _, dt in _inner_times}
            for _ts, _dt in _probe_times:
                if _dt not in _known:
                    _inner_times.append((_ts, _dt))
                    _known.add(_dt)
            if _probe_times:
                logger.info("视频兜底提取(%s)：递归压缩包探测到 main 时间 %d 个", bugid, len(_probe_times))
                _skip_archive_probe = True
            else:
                logger.info("视频兜底提取(%s)：递归压缩包未找到 main 时间，继续外层探测", bugid)
        else:
            logger.info("视频兜底提取(%s)：递归压缩包探测失败(%s)，继续外层探测",
                        bugid, _gm_probe.get("reason", "")[:80])
            # 压缩包损坏检测：所有压缩包都探测失败时标记
            if _check_archives_corrupted(_gm_probe, attachments):
                _reason = str(_gm_probe.get("reason") or "压缩包损坏")
                if _reason and _reason != "压缩包损坏":
                    _reason = f"压缩包损坏（{_reason}）"
                _LAST_VIDEO_FAILURE[bugid] = _reason
                if len(_LAST_VIDEO_FAILURE) >= _LAST_VIDEO_FAILURE_MAX:
                    _LAST_VIDEO_FAILURE.clear()
                    _LAST_VIDEO_FAILURE[bugid] = _reason
                logger.warning("视频兜底提取(%s)：所有压缩包探测失败，%s", bugid, _reason)
    except Exception as _e:
        logger.warning("视频兜底提取(%s)：递归压缩包探测异常: %s", bugid, _e)
    if not _skip_archive_probe:
        for att in attachments:
            fname = att.get("filename", "") or ""
            fn_lower = fname.lower()
            # 跳过非压缩包
            if not _ARCHIVE_NAME_RE.search(fn_lower):
                continue
            # 跳过分卷
            if _SPLIT_ARCHIVE_RE.search(fn_lower):
                continue
            # 跳过超大包（手动勾选“忽略压缩包大小限制”时不跳过）
            if not ignore_archive_limit and att.get("size", 0) and att["size"] > _ARCHIVE_PROBE_MAX_BYTES:
                continue
            if stop_event and stop_event.is_set():
                logger.info("视频兜底提取(%s)：收到停止信号，中断压缩包探测", bugid)
                return ""
            res = _diag_list_archive_entries(att.get("content", ""), headers, _timeout, bugid,
                                             filename=att.get("filename", ""), stop_event=stop_event,
                                             ignore_archive_limit=ignore_archive_limit)
            if not res.get("ok"):
                continue
            for entry in res.get("entries", []):
                ebname = os.path.basename(entry).lower()
                if "main" not in ebname:
                    continue
                parsed = _diag_parse_entry_time(entry)
                # 兆底：下划线分隔格式 main.log_2026_10_19_6_56_11.gz（小时可为 1-2 位）
                if not parsed:
                    import re as _re
                    _m = _re.search(r"(20\d{2})_(\d{1,2})_(\d{1,2})_(\d{1,2})_(\d{1,2})(?:_(\d{1,2}))?", entry)
                    if _m:
                        from datetime import datetime as _dt_inner
                        try:
                            _y, _mo, _d = int(_m.group(1)), int(_m.group(2)), int(_m.group(3))
                            _h, _mi = int(_m.group(4)), int(_m.group(5))
                            _s = int(_m.group(6)) if _m.group(6) else 0
                            _idt = _dt_inner(_y, _mo, _d, _h, _mi, _s)
                            parsed = (_idt.strftime("%Y-%m-%d %H:%M:%S"), _idt)
                        except (ValueError, IndexError):
                            pass
                if parsed:
                    _inner_times.append(parsed)
                    logger.info("视频兜底提取(%s)：压缩包 %s 内 main 文件: %s -> %s",
                                bugid, fname, entry, parsed[0])
    # 4. 从文本文件附件（.txt/.log/logcat）内容中提取时间作为权威参考
    #    这三种是文本格式，完整时间（带年份）直接作为最终结果；
    #    短格式（无年份）取最后一条命中，年份自动补今年
    _content_inner = []
    from src.clients.jira_client import is_suffixless_logcat as _is_logcat
    _known_inner = {dt for _, dt in _inner_times}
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
        # 文本日志可能达几十 MB（手机 logcat），不能按体积跳过；
        # 读取函数只流式取前 20MB，足够覆盖问题发生时间。
        try:
            _raw_text = _diag_read_logcat_text(att, headers, timeout=60)
            if not _raw_text:
                continue
            # 从下往上逐行搜索：跳过带年份的行；命中英文日期则判定该附件不可用；
            # 第一行“无年份 月日时分秒”作为参考时间，补当前年份。
            _picked, _match_type = _pick_text_attachment_time(_raw_text)
            if _picked is not None and _picked not in _known_inner:
                _t_str = _picked.strftime("%Y-%m-%d %H:%M:%S")
                _inner_times.append((_t_str, _picked))
                _content_inner.append((_t_str, _picked))
                _known_inner.add(_picked)
                logger.info("视频兜底提取(%s)：文本附件 %s 从下往上命中 %s（%s）",
                            bugid, fn, _t_str, _match_type)
        except Exception as _e:
            logger.warning("视频兜底提取(%s)：读取文本附件 %s 失败: %s", bugid, fn, _e)
    # main 文件名时间本身就是权威时间，不要求内容命中；
    # 非 main 文件名不进入 _inner_times，只在附件名兜底时按 ≤1 分钟校验。

    _single_text_dt = _diag_single_text_archive_time(attachments, headers, 60, bugid)
    if _single_text_dt and _single_text_dt not in _known_inner:
        _inner_times.append((_single_text_dt.strftime("%Y-%m-%d %H:%M:%S"), _single_text_dt))
        _known_inner.add(_single_text_dt)
        logger.info("视频兜底提取(%s)：单文本压缩包命中 %s", bugid,
                    _single_text_dt.strftime("%Y-%m-%d %H:%M:%S"))
    # 构建 ref_pool：仅使用权威时间（main文件名 + txt/log/logcat内容时间）
    # gmlogger 外层文件名时间仅用于辅助排序/选包，不作为验证依据
    ref_pool = []
    gm_dates = []
    _has_inner_dates = False
    if _inner_times:
        _has_inner_dates = True
        for ts, dt in _inner_times:
            d = (dt.year, dt.month, dt.day)
            if d not in gm_dates:
                gm_dates.append(d)
            if dt not in ref_pool:
                ref_pool.append(dt)
        logger.info("视频兜底提取(%s)：内层权威时间 %d 个", bugid, len(_inner_times))
    _timestudy_update_ctx(bugid, gm_count=len(gm_times) + len(_inner_times),
                          ref_times="|".join(str(dt) for _, dt in (gm_times + _inner_times)[:3]))
    _timestudy_trace(bugid, f"gm:{len(gm_times)}+inner:{len(_inner_times)}")
    # 构建 gmlogger 详细信息（用于智能匹配视频）
    gm_info_list = _build_gmlogger_info(_gm_atts or attachments)
    gm_ref_dt = None
    for att in (_gm_atts or attachments):
        fname = att.get("filename", "") or ""
        if fname and "gmlogger" in fname.lower():
            gm_ref_dt = _ts_parse_datetime(att.get("created", ""))
            break
    # 统一去除时区信息，避免与 naive datetime 比较异常
    if gm_ref_dt and gm_ref_dt.tzinfo is not None:
        gm_ref_dt = gm_ref_dt.replace(tzinfo=None)
    # 注意：gmlogger 上传时间 ≠ 事件时间，禁止写入 ref_pool。
    # 否则“日期取上传日”的候选会被当成验证通过（曾把 10-19 的事件算成 10-27）。
    # 按优先级排序视频
    ranked_videos = _rank_videos(videos, attachments, created_dt=_issue_created_dt(issue), issue=issue)
    single_video = len(ranked_videos) == 1
    # 匹配容差：仅使用内层权威时间，固定 5 分钟（gmlogger 外层文件名时间不参与校验）
    if not ref_pool:
        logger.info("视频兜底提取(%s)：无内层权威时间（外层 gm %d 个仅供参考），仍尝试视频OCR",
                    bugid, len(gm_times))
    _match_tolerance = 300
    logger.info("视频兜底提取(%s)：ref_pool %d 个（仅内层权威时间，外层 %d 个仅辅助），匹配容差 %ds",
                bugid, len(ref_pool), len(gm_times), _match_tolerance)
    best_partial = ""
    # 12h 制兜底候选（延迟决策）
    best_12h_cand = None  # (time_str, ext_dt)
    best_12h_diff = float("inf")
    for vi, video_att in enumerate(ranked_videos):
        if stop_event and stop_event.is_set():
            logger.info("视频兜底提取(%s)：收到停止信号，中断视频提取", bugid)
            return ""
        video_url = video_att.get("content", "")
        video_name = video_att.get("filename", "")
        if not video_url:
            continue
        _full_start = _VIDEO_OCR_STATS["full_frames"]
        _roi_start = _VIDEO_OCR_STATS["roi_frames"]
        _skip_start = _VIDEO_OCR_STATS["skipped_frames"]
        _vote_start = _VIDEO_OCR_STATS["vote_hits"]
        _region_start = dict(_ROI_REGION_STATS)
        ts = None  # 初始化：避免 OCR/文件名解析均未命中时 UnboundLocalError
        video_label = f"{bugid} [{vi+1}/{len(ranked_videos)}] {video_name}"
        # 为当前视频找到最接近的 gmlogger（按接近度排序 ref_pool）
        closest_gm = _find_closest_gmlogger(video_att, gm_info_list)
        # 按接近度构建 ref_pool：最近的排前面
        if closest_gm:
            close_refs = []
            for gm in closest_gm:
                if gm["filename_time"]:
                    close_refs.append(gm["filename_time"])
            # 最近的在前 + 其余补充
            video_ref_pool = close_refs + [dt for dt in ref_pool if dt not in close_refs]
            closest_name = closest_gm[0]["filename"]
            logger.info("视频 %s 最近 gmlogger: %s", video_label, closest_name)
        else:
            video_ref_pool = ref_pool
        cache_key = _get_video_cache_key(bugid, video_name)
        # 检查缓存：缓存命中则跳过下载+OCR
        cached_entry = cache.get(cache_key)
        if cached_entry:
            cached_time = cached_entry.get("time", "")
            logger.info("视频兜底提取：缓存命中 %s -> %s", video_label, cached_time or "(无时间)")
            if cached_time:
                parsed = _parse_datetime_string(cached_time)
                if parsed:
                    ts, ext_dt = parsed
                    if any(abs((dt - ext_dt).total_seconds()) <= _match_tolerance for dt in video_ref_pool):
                        logger.info("视频兜底命中(%s, 缓存+重合): %s", video_label, ts)
                        _timestudy_update_ctx(bugid, source="video_ocr")
                        _timestudy_trace(bugid, "cache:hit")
                        return ts
                    # 缓存时间未通过日志包校验：保留为低置信候选，并继续下载视频重新 OCR
                    if not best_partial:
                        best_partial = ts
                    logger.info("视频兜底提取：缓存 %s 未通过日志包校验，继续重新 OCR", video_label)
                else:
                    continue  # 缓存无时间，跳过处理
        # 下载视频（流式下载，避免一次性加载到内存）
        video_path = None
        tmp_dir = None
        try:
            logger.info("视频兜底提取：开始下载视频 %s%s", video_label,
                        "（单视频）" if single_video else "")
            tmp_dir = tempfile.mkdtemp()
            video_path = os.path.join(tmp_dir, "video.bin")
            _VFB_DL_DEADLINE = 180  # 单个视频下载上限 3 分钟
            # 统一走附件守卫：字节上限 + 磁盘水位 + 预算记账 + 可取消/超时
            _stream_download(video_url, headers, video_path, timeout=120, bugid=bugid,
                             max_bytes=_MAX_MEDIA_BYTES, filename="video.bin",
                             use_cache=False, stop_event=stop_event,
                             deadline_seconds=_VFB_DL_DEADLINE)
            logger.info("视频兜底提取：下载完成 %s", video_label)
            _timestudy_trace(bugid, "dl:ok")
        except Exception as e:
            logger.warning("视频兜底提取：下载失败 %s: %s", video_label, e)
            _timestudy_update_ctx(bugid, error_type="video_download_failed",
                                  error_detail=f"{video_name}: {e}")
            _timestudy_trace(bugid, "dl:fail")
            continue
        if not video_path or not os.path.exists(video_path):
            logger.warning("视频兜底提取：视频文件不存在 %s", video_label)
            continue
        try:
            # 分阶段取帧：0/1/2 → 8/9 → 10/15；前一阶段拿到时间即停止
            video_positions = [0, 1, 2, 8, 9, 10, 15]
            global _LAST_VIDEO_DURATION_SEC
            try:
                import av as _av
                with _av.open(video_path) as _vc:
                    if _vc.duration:
                        _LAST_VIDEO_DURATION_SEC = float(_vc.duration) / 1_000_000.0
            except Exception:
                pass
            frames = _extract_video_frames_gpu(video_path, positions=video_positions) or []
            if not frames:
                logger.warning("视频兜底提取：无法提取视频帧 %s，尝试下一个", video_label)
                _timestudy_trace(bugid, "frame:fail")
                continue
            first_full = ""
            first_partial = ""
            _VIDEO_OCR_STATS["videos"] += 1
            _collected_texts = []  # [(sec, text)] 供循环结束后投票（复用已 OCR 文本）
            for _phase in [0]:
                if True:
                    logger.info("视频兜底提取(%s)：截取 %d 帧（0/1/2 → 8/9 → 10/15 分阶段）",
                                video_label, len(frames))
                
                _prev_sig = None
                for sec, frame in frames:
                    if stop_event and stop_event.is_set():
                        logger.info("视频兜底提取(%s)：收到停止信号，中断当前视频", video_label)
                        return ""
                    # 静帧跳过：与上一帧几乎相同就不重复 OCR（静态画面常见）
                    _sig = _frame_signature(frame)
                    if _prev_sig is not None and _same_frame(_sig, _prev_sig):
                        _VIDEO_OCR_STATS["skipped_frames"] += 1
                        logger.debug("视频兜底提取(%s)：第%d秒与上一帧相同，跳过 OCR", video_label, sec + 1)
                        continue
                    _prev_sig = _sig
                    _has_time = False
                    _roi_has_time = False
                    results = []
                    all_text = ""
                    # ── 整图 OCR：NVIDIA→GLM，AMD→RapidOCR ──
                    try:
                        # 右下角最高，其次右上角；只有两者都无时间才用整图 OCR
                        all_text = ""
                        _br_txt = _strip_video_progress_times(_ocr_clock_region(frame))
                        if _valid_time_tokens(_fix_ocr_missing_colon(_br_txt or "")):
                            all_text = _br_txt
                        else:
                            _tr_txt = _ocr_top_right_clock(frame)
                            if _valid_time_tokens(_fix_ocr_missing_colon(_tr_txt or "")):
                                all_text = _tr_txt
                        if not all_text:
                            all_text = _ocr_image_text(frame, max_new_tokens=128).strip()
                        # 先补孤立 4 位数字（1004 -> 10:04），否则会被误判为无时间而走 ROI 覆盖
                        all_text = _fix_ocr_missing_colon(all_text)
                        _has_time = bool(_valid_time_tokens(all_text))
                        _VIDEO_OCR_STATS["full_frames"] += 1
                        if _has_time:
                            logger.info("视频兜底提取(%s)：第%d秒整图 OCR 命中时间: %s",
                                        video_label, sec + 1, all_text[:80])
                    except Exception as e:
                        logger.warning("视频兜底提取(%s)：第%d秒整图 OCR 异常: %s",
                                       video_label, sec + 1, e)
                    _collected_texts.append((sec, all_text))
                    # 诊断日志：打印 OCR 实际读到的原文
                    logger.info("视频兜底提取(%s)：第%d秒 OCR 原文: %s", video_label, sec + 1, (all_text[:120] or "(空)"))
                    if all_text.strip():
                        _timestudy_trace(bugid, "ocr:text")
                    else:
                        _timestudy_trace(bugid, "ocr:empty")
                    _timestudy_update_ctx(bugid, ocr_text=all_text[:200])
                    # ── ROI 回退：整图 OCR 为空时，尝试 ROI 区域裁剪 ──
                    if not _valid_time_tokens(all_text):
                        _roi_text = (_ocr_frame_regions(frame) if _has_nvidia_gpu()
                                     else _ocr_clock_region(frame))
                        if _roi_text and _roi_text.strip():
                            all_text = _roi_text
                            _roi_has_time = bool(_valid_time_tokens(all_text))
                            logger.info("视频兜底提取(%s)：第%d秒 ROI 识别到: %s",
                                        video_label, sec + 1, all_text[:80])
                            _collected_texts[-1] = (sec, all_text)  # 更新已收集的文本
                    # OCR 质量门槛：文本为空且无完整日期时跳过时间提取
                    _has_full_dt = bool(_OCR_TIME_FULL_RE.search(all_text))
                    if not all_text.strip() and not _has_full_dt:
                        logger.info("视频兜底提取(%s)：第%d秒 OCR 质量过低，跳过时间提取",
                                    video_label, sec + 1)
                        continue
                    all_text = _fix_ocr_missing_colon(all_text)
                    all_text = _fix_ocr_char_confusion(all_text)
                    all_text = _preprocess_ocr_datetime(all_text)
                    # 补无分隔符时间：1004 -> 10:04
                    if not _OCR_TIME_ONLY_RE.search(all_text):
                        for _bm in _OCR_ISOLATED_BARE_TIME_RE.finditer(all_text):
                            try:
                                _bh, _bmn = int(_bm.group(1)), int(_bm.group(2))
                                if 0 <= _bh <= 23 and 0 <= _bmn <= 59:
                                    all_text += f" {_bh:02d}:{_bmn:02d}"
                                    break
                            except ValueError:
                                continue
                    # 完整日期+时间
                    m = _OCR_TIME_FULL_RE.search(all_text)
                    if m:
                        parsed = _parse_datetime_string(_normalize_ocr_time(m.group(1)))
                        if parsed:
                            ts, ext_dt = parsed
                            if any(abs((dt - ext_dt).total_seconds()) <= _match_tolerance for dt in video_ref_pool):
                                logger.info("视频兜底命中(%s, 时间戳重合): %s (第%d秒)",
                                            video_label, ts, sec + 1)
                                _store_video_time_cache(cache, cache_key, ts)
                                _save_video_time_cache()
                                _diff = min(abs((dt - ext_dt).total_seconds()) for dt in video_ref_pool) if video_ref_pool else 0
                                _timestudy_update_ctx(bugid, source="video_ocr", match_diff=str(int(_diff)))
                                _timestudy_trace(bugid, "full:hit")
                                return ts
                            # 完整日期时间未通过验证，尝试数字混淆纠正
                            _cr = (closest_gm[0]["filename_time"] if closest_gm and closest_gm[0]["filename_time"] else gm_ref_dt)
                            if _cr and len(ts) > 11:
                                corrected_t = _correct_ocr_by_reference(ts[11:], _cr)
                                if corrected_t != ts[11:]:
                                    ts2 = ts[:11] + corrected_t
                                    parsed2 = _parse_datetime_string(ts2)
                                    if parsed2 and any(abs((dt - parsed2[1]).total_seconds()) <= _match_tolerance for dt in video_ref_pool):
                                        logger.info("视频兜底命中(%s, 纠正+包内重合): %s -> %s", video_label, ts, ts2)
                                        _store_video_time_cache(cache, cache_key, ts2)
                                        _save_video_time_cache()
                                        return ts2
                                    ts = ts2
                            # 12h 制候选（完整日期+时间）
                            if ext_dt.hour < 12:
                                dt_alt = ext_dt + timedelta(hours=12)
                            else:
                                dt_alt = ext_dt - timedelta(hours=12)
                            ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
                            orig_match = any(abs((dt - ext_dt).total_seconds()) <= _match_tolerance for dt in video_ref_pool)
                            alt_match = any(abs((dt - dt_alt).total_seconds()) <= _match_tolerance for dt in video_ref_pool)
                            if alt_match and not orig_match:
                                logger.info("视频兜底命中(%s, 12h转换): %s -> %s (第%d秒)", video_label, ts, ts_alt, sec + 1)
                                _store_video_time_cache(cache, cache_key, ts_alt)
                                _save_video_time_cache()
                                _timestudy_update_ctx(bugid, source="video_ocr", h12="yes")
                                _timestudy_trace(bugid, "12h:hit")
                                return ts_alt
                            if not orig_match and not alt_match:
                                d_orig = min(abs((dt - ext_dt).total_seconds()) for dt in video_ref_pool) if video_ref_pool else float("inf")
                                d_alt = min(abs((dt - dt_alt).total_seconds()) for dt in video_ref_pool) if video_ref_pool else float("inf")
                                if d_alt < d_orig and d_alt < best_12h_diff:
                                    best_12h_diff = d_alt
                                    best_12h_cand = (ts_alt, dt_alt)
                                elif d_orig < best_12h_diff:
                                    best_12h_diff = d_orig
                                    best_12h_cand = (ts, ext_dt)
                            if not first_full:
                                first_full = ts
                    # 仅时间+日期补充：优先日志包日期；没有日志包时用视频文件名/上传日期拼接
                    m = _OCR_TIME_ONLY_RE.search(all_text)
                    closest_date = None
                    # 只有时分时：优先从 main/gmlogger 内容时间里选“时分最接近”的日期
                    if m and _inner_times:
                        _raw_hm = _normalize_ocr_time(m.group(1))
                        _tm = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", _raw_hm)
                        if _tm:
                            _sec = int(_tm.group(1)) * 3600 + int(_tm.group(2)) * 60 + int(_tm.group(3) or 0)
                            _date_pool = [dt for _, dt in _inner_times
                                          if not (dt.month == 1 and dt.day == 1)]
                            if not _date_pool:
                                _date_pool = [dt for _, dt in _inner_times]
                            _inner_dt = min(
                                _date_pool,
                                key=lambda d: (abs((d.hour * 3600 + d.minute * 60 + d.second) - _sec),
                                               -d.timestamp()))
                            closest_date = (_inner_dt.year, _inner_dt.month, _inner_dt.day)
                            logger.info("视频兜底提取(%s)：按最接近时分选 main 日期 %s（main %s）",
                                        video_label, closest_date,
                                        _inner_dt.strftime("%Y-%m-%d %H:%M:%S"))
                    if not closest_date and closest_gm and closest_gm[0]["filename_time"]:
                        closest_date = (closest_gm[0]["filename_time"].year,
                                        closest_gm[0]["filename_time"].month,
                                        closest_gm[0]["filename_time"].day)
                    if not closest_date and gm_dates:
                        closest_date = gm_dates[0]
                    # 视频文件名/上传时间不能用于拼日期；无 main/gmlogger 日期则放弃
                    if m and _valid_ocr_time(_normalize_ocr_time(m.group(1))):
                        time_str = _normalize_ocr_time(m.group(1))
                        # 视频文件名时间不可作为最终结果；只用 OCR 时间 + main/gmlogger 日期
                        _corr_ref = (closest_gm[0]["filename_time"] if closest_gm and closest_gm[0]["filename_time"] else gm_ref_dt)
                        if _corr_ref:
                            time_str = _correct_ocr_by_reference(time_str, _corr_ref)
                        # 英文日期（Oct.26）与时间（1:15）分开识别时，在这里合并
                        _en_md = _parse_ocr_english_date(all_text)
                        if _en_md:
                            _en_month, _en_day = _en_md
                            if closest_date:
                                _en_year = closest_date[0]
                            else:
                                _up = _ts_parse_datetime(str(video_att.get("created") or "")[:19])
                                _en_year = _up.year if _up else datetime.now().year
                            closest_date = (_en_year, _en_month, _en_day)
                        if closest_date:
                            y, mo, d = closest_date
                            full_orig = f"{y:04d}-{mo:02d}-{d:02d} {time_str}"
                            parsed_orig = _parse_datetime_string(full_orig)
                            if parsed_orig:
                                ts, ext_dt = parsed_orig
                                if ext_dt.hour < 12:
                                    dt_alt = ext_dt + timedelta(hours=12)
                                else:
                                    dt_alt = ext_dt - timedelta(hours=12)
                                ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
                                orig_match = any(abs((dt - ext_dt).total_seconds()) <= _match_tolerance for dt in video_ref_pool)
                                alt_match = any(abs((dt - dt_alt).total_seconds()) <= _match_tolerance for dt in video_ref_pool)
                                gm_orig = gm_ref_dt and abs((gm_ref_dt - ext_dt).total_seconds()) <= _match_tolerance
                                gm_alt = gm_ref_dt and abs((gm_ref_dt - dt_alt).total_seconds()) <= _match_tolerance
                                if (orig_match or gm_orig) and not (alt_match or gm_alt):
                                    logger.info("视频兜底命中(%s, 日期补充+包内重合): %s (第%d秒)", video_label, ts, sec + 1)
                                    _store_video_time_cache(cache, cache_key, ts)
                                    _save_video_time_cache()
                                    return ts
                                if (alt_match or gm_alt) and not (orig_match or gm_orig):
                                    logger.info("视频兜底命中(%s, 日期补充+12h): %s (第%d秒)", video_label, ts_alt, sec + 1)
                                    _store_video_time_cache(cache, cache_key, ts_alt)
                                    _save_video_time_cache()
                                    return ts_alt
                                if not (orig_match or gm_orig) and not (alt_match or gm_alt) and video_ref_pool:
                                    d_orig = min(abs((dt.hour * 3600 + dt.minute * 60 + dt.second) - (ext_dt.hour * 3600 + ext_dt.minute * 60 + ext_dt.second)) for dt in video_ref_pool)
                                    d_alt = min(abs((dt.hour * 3600 + dt.minute * 60 + dt.second) - (dt_alt.hour * 3600 + dt_alt.minute * 60 + dt_alt.second)) for dt in video_ref_pool)
                                    if d_alt < d_orig and d_alt < best_12h_diff:
                                        best_12h_diff = d_alt
                                        best_12h_cand = (ts_alt, dt_alt)
                                    elif d_orig < best_12h_diff:
                                        best_12h_diff = d_orig
                                        best_12h_cand = (ts, ext_dt)
                                if ts and not first_partial:
                                    first_partial = ts
                        elif time_str and not first_partial:
                            # 完全没有日期参考：保留仅时分候选，标记低置信，不能直接丢弃
                            first_partial = time_str
                            logger.info("视频兜底提取(%s)：仅识别到时分 %s，无日期参考，保留低置信候选",
                                        video_label, time_str)
                    # ── 前一帧识别到时间即停：只有真正生成候选才跳出 ──
                    if first_full or first_partial:
                        logger.info("视频兑底提取(%s)：第%d秒已提取到有效时间，跳过后续帧", video_label, sec + 1)
                        break
            # 循环结束仍未命中：用已 OCR 文本做多帧投票（同一时间 ≥2 次且通过校验才采用）
            if not first_full and not first_partial and _collected_texts:
                try:
                    _vote_ts, _vote_n = _vote_from_texts(_collected_texts, video_ref_pool, gm_ref_dt, _match_tolerance)
                except Exception:
                    _vote_ts, _vote_n = "", 0
                if _vote_ts:
                    logger.info("视频兜底命中(%s, 多帧投票%d票): %s", video_label, _vote_n, _vote_ts)
                    _store_video_time_cache(cache, cache_key, _vote_ts)
                    _save_video_time_cache()
                    _timestudy_trace(bugid, "vote:hit")
                    _VIDEO_OCR_STATS["vote_hits"] += 1
                    return _vote_ts

            # 不使用文件名回退（文件名时间与实际触发时间经常不符，宁可提取不到也不提取错误）
            # 缓存当前视频的提取结果（仅成功时缓存）
            extracted_time = first_full or first_partial or ""
            if extracted_time:
                _store_video_time_cache(cache, cache_key, extracted_time)
                cache_updated = True
            # 完整日期时间 → 直接返回
            if first_full:
                logger.info("视频兜底提取(完整日期时间, %s): %s", video_label, first_full)
                _save_video_time_cache()
                return first_full
            # 部分时间但未命中 → 保存兜底，尝试下一个
            if first_partial:
                if not best_partial:
                    best_partial = first_partial
                logger.info("视频兜底提取(%s)：提取到 %s 但未命中 gmlogger，尝试下一个视频",
                            video_label, first_partial)
            else:
                logger.info("视频兜底提取(%s)：未识别到时间，尝试下一个视频", video_label)
        except Exception as e:
            logger.warning("视频兜底提取：处理视频 %s 时异常: %s", video_label, e)
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
    # 保存缓存（所有视频处理完后统一保存）
    if cache_updated:
        _save_video_time_cache()
    # 压缩包内 main 时间兜底：视频 OCR 未通过校验时，按“时分最接近”选 main 时间。
    # 若 OCR 只读到播放器 00:00，则在 main 时间中选最大的小时簇的中位数（同一次会话）。
    if _inner_times:
        _valid_inner = sorted({dt for _, dt in _inner_times})
        _picked = None
        if best_partial:
            _bp = _parse_datetime_string(best_partial)
            if _bp and (_bp[1].hour != 0 or _bp[1].minute != 0):
                _picked = min(_valid_inner, key=lambda d: abs(
                    (d.hour * 3600 + d.minute * 60 + d.second) -
                    (_bp[1].hour * 3600 + _bp[1].minute * 60 + _bp[1].second)))
        # main/gmlogger 文件名只作校验基准，不能单独作为最终结果返回
    # txt/log/logcat 内容只作为参考池，不直接作为候选来源。
    # 视频未命中 gmlogger → 图片 OCR 兜底
    img_ts = _image_fallback_time(issue, headers, _timeout, bugid, ref_pool, require_ref=True)
    if img_ts:
        _timestudy_update_ctx(bugid, source="image_ocr")
        _timestudy_trace(bugid, "image:fallback")
        return img_ts
    # 12h 制兜底
    if best_12h_cand and best_12h_diff <= _match_tolerance:
        cand_time, cand_dt = best_12h_cand
        logger.info("视频兜底提取(%s, 12h兜底): 使用 12h 候选 %s（差值 %.0f 秒）", bugid, cand_time, best_12h_diff)
        _timestudy_update_ctx(bugid, source="video_ocr", h12="yes", match_diff=str(int(best_12h_diff)))
        _timestudy_trace(bugid, "12h:fallback")
        return cand_time
    if best_12h_cand:
        logger.info("视频兜底提取(%s)：12h 候选 %s 差值 %.0f 秒超过容差 %d，丢弃",
                    bugid, best_12h_cand[0], best_12h_diff, _match_tolerance)
    # 只有时分：只比较时分，命中 ref_pool 后用参考日期拼完整时间
    if best_partial and _inner_times:
        _bp = _parse_datetime_string(best_partial)
        if _bp:
            _valid_inner = sorted({dt for _, dt in _inner_times})
            _best = min(_valid_inner, key=lambda d: abs(
                (d.hour * 3600 + d.minute * 60 + d.second) -
                (_bp[1].hour * 3600 + _bp[1].minute * 60 + _bp[1].second)))
            _diff = abs((_best.hour * 3600 + _best.minute * 60 + _best.second) -
                        (_bp[1].hour * 3600 + _bp[1].minute * 60 + _bp[1].second))
            if _diff <= _match_tolerance:
                _full = _best.replace(hour=_bp[1].hour, minute=_bp[1].minute, second=_bp[1].second)
                logger.info("视频兜底提取(%s)：时分命中 %s，用参考日期拼成 %s",
                            bugid, best_partial, _full.strftime("%Y-%m-%d %H:%M:%S"))
                return _full.strftime("%Y-%m-%d %H:%M:%S")
    logger.info("视频兜底提取(%s)：所有视频扫描帧（0-2s/7-8s）均未识别到时间", bugid)
    _timestudy_update_ctx(bugid, error_type="ocr_no_time_pattern", error_detail="所有视频OCR均未识别到时间")
    _timestudy_trace(bugid, "ocr:no_pattern")
    return ""


def _diag_extract_time_from_video(issue: dict, headers: dict, timeout: int,
                                   gmlogger_dates: list, ref_pool: list,
                                   gm_ref_dt=None, gm_times: list = None) -> tuple:
    """从视频附件前6秒截帧，OCR 识别时间，多视频按优先级逐个尝试，命中即停。
    返回 (extracted_time, detail) 或 ("", "")。支持本地缓存避免重复下载+OCR。

    仅使用 ref_pool（压缩包内 main/.txt/.log/logcat 时间）做验证：
    - ref_pool 有值时：±5分钟内命中 → 直接返回
    - ref_pool 为空时：不做验证，宁可提取不到也不提取错误
    """
    import tempfile
    import shutil
    import httpx as _httpx
    import time as _time
    from datetime import datetime as _dt, timedelta
    fields = issue.get("fields") or {}
    attachments = fields.get("attachment") or []
    videos = [a for a in attachments if (a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES)]
    if not videos:
        return "", ""
    # 确定验证池和容忍度：仅使用包内权威时间（main/.txt/.log/logcat）
    if ref_pool:
        # 已解压：使用包内时间戳，±5分钟严格匹配
        # ref_pool 元素为 (str, datetime) 元组，仅取 datetime 参与校验
        validation_pool = [dt for _, dt in ref_pool]
        strict_tol = 300
        fallback_tol = None  # 无 fallback
    else:
        # 无包内权威时间：不做验证（宁可提取不到也不提取错误）
        validation_pool = []
        strict_tol = 300
        fallback_tol = None
        logger.info("视频帧提取(%s)：无包内权威时间，不做外层文件名验证", issue.get("key", ""))
    # 获取 bugid 用于缓存键
    bugid = issue.get("key") or ""
    cache = _load_video_time_cache()
    cache_updated = False
    # 按优先级排序，逐个尝试
    ranked_videos = _rank_videos(videos, attachments, created_dt=_issue_created_dt(issue), issue=issue)
    single_video = len(ranked_videos) == 1
    from src.clients.jira_client import _parse_datetime_string
    best_full = ""      # 全局兜底：第一个完整日期时间
    best_full_detail = ""
    best_partial = ""    # 全局兜底：第一个部分时间
    best_partial_detail = ""
    # fallback 候选（用于未解压场景）
    fallback_candidate = None
    fallback_diff = float("inf")
    # 12h 制兜底候选（延迟决策：所有视频处理完后统一判定）
    best_12h_cand = None   # (extracted_time, ext_dt, is_time_only)
    best_12h_diff = float("inf")
    # OCR 统计基线初始化（避免 finally 中引用未定义变量）
    _full_start = _roi_start = _skip_start = _vote_start = 0
    for vi, video_att in enumerate(ranked_videos):
        video_url = video_att.get("content", "")
        video_name = video_att.get("filename", "")
        if not video_url:
            continue
        video_label = f"[{vi+1}/{len(ranked_videos)}] {video_name}"
        cache_key = _get_video_cache_key(bugid, video_name)
        # 检查缓存：命中则跳过下载+OCR
        cached_entry = cache.get(cache_key)
        if cached_entry:
            cached_time = cached_entry.get("time", "")
            logger.info("视频帧提取：缓存命中 %s -> %s", video_label, cached_time or "(无时间)")
            if cached_time:
                parsed = _parse_datetime_string(cached_time)
                if parsed:
                    ts, ext_dt = parsed
                    if validation_pool and any(abs((dt - ext_dt).total_seconds()) <= strict_tol for dt in validation_pool):
                        detail = f"从视频{video_label}缓存命中 {ts}，与 gmlogger 时间前后{strict_tol//60}分钟命中"
                        return ts, detail
                    if not best_full:
                        best_full = ts
                        best_full_detail = f"从视频{video_label}缓存命中完整日期时间 {ts}"
                    # 缓存时间未通过日志包校验：不再当部分结果
            continue  # 缓存无时间，也跳过处理
        # 下载视频（流式下载，避免一次性加载到内存）
        video_path = None
        tmp_dir = None
        # 记录当前视频开始时的 OCR 统计基线（用于 finally 中计算本视频增量）
        _full_start = _VIDEO_OCR_STATS["full_frames"]
        _roi_start = _VIDEO_OCR_STATS["roi_frames"]
        _skip_start = _VIDEO_OCR_STATS["skipped_frames"]
        _vote_start = _VIDEO_OCR_STATS["vote_hits"]
        _region_start = dict(_ROI_REGION_STATS)
        try:
            # 下载子块：单独捕获下载异常，失败则跳过当前视频（临时目录由外层 finally 统一清理）
            try:
                logger.info("视频帧提取：开始下载视频 %s%s", video_label,
                            "（单视频）" if single_video else "")
                tmp_dir = tempfile.mkdtemp()
                video_path = os.path.join(tmp_dir, "video.bin")
                _VID_DL_DEADLINE = 180  # 单个视频下载上限 3 分钟
                # 统一走附件守卫：字节上限 + 磁盘水位 + 预算记账 + 超时
                _stream_download(video_url, headers, video_path, timeout=timeout, bugid=bugid,
                                 max_bytes=_MAX_MEDIA_BYTES, filename="video.bin",
                                 use_cache=False, deadline_seconds=_VID_DL_DEADLINE)
                logger.info("视频帧提取：下载完成 %s", video_label)
            except TimeoutError as e:
                logger.warning("视频帧提取：下载超时 %s: %s", video_name, e)
                continue  # 超时跳过，尝试下一个视频
            except Exception as e:
                logger.warning("视频帧提取：下载失败 %s: %s", video_name, e)
                continue  # 下载失败，尝试下一个视频
            if not video_path or not os.path.exists(video_path):
                logger.warning("视频帧提取：视频文件不存在 %s", video_label)
                continue
            # 截帧 + OCR：先封面，再第2~6秒
            cover_frames = _extract_video_frames_gpu(video_path, positions=[0]) or []
            if not cover_frames:
                logger.warning("视频帧提取：无法提取封面帧 %s，尝试下一个", video_label)
                continue
            _VIDEO_OCR_STATS["videos"] += 1
            first_full = ""
            first_partial = ""
            first_detail = ""
            for _phase in [0, 1]:
                if _phase == 0:
                    frames = cover_frames
                    logger.info("视频帧提取：截取 %d 帧（封面）", len(frames))
                else:
                    if first_full or first_partial:
                        break
                    other_frames = _extract_video_frames_gpu(video_path, positions=[1, 2, 8]) or []
                    if not other_frames:
                        break
                    frames = other_frames
                    logger.info("视频帧提取：封面未识别到时间，继续截取第1/2秒")
                
                time_str = ""  # 初始化，防止 OCR 未匹配时 UnboundLocalError
                _prev_sig = None
                for sec, frame in frames:
                    # 静帧跳过：与上一帧几乎相同就不重复 OCR（静态画面常见）
                    _sig = _frame_signature(frame)
                    if _prev_sig is not None and _same_frame(_sig, _prev_sig):
                        _VIDEO_OCR_STATS["skipped_frames"] += 1
                        logger.debug("视频帧提取(%s)：第%d秒与上一帧相同，跳过 OCR", video_label, sec + 1)
                        continue
                    _prev_sig = _sig
                    _has_time = False
                    _roi_has_time = False
                    results = []
                    all_text = ""
                    # ── 整图 OCR：GLM-OCR（NVIDIA GPU）──
                    try:
                        from src.services.glm_ocr import ocr_text as _glm_ocr, available as _glm_avail
                        if _has_nvidia_gpu() and _glm_avail():
                            _glm_text = _glm_ocr(frame, max_new_tokens=128) or ""
                            all_text = _glm_text.strip()
                            _has_time = bool(_valid_time_tokens(all_text))
                            _VIDEO_OCR_STATS["full_frames"] += 1
                            if _has_time:
                                logger.info("视频帧提取(%s)：第%d秒整图 GLM-OCR 命中时间: %s",
                                            video_label, sec + 1, all_text[:80])
                        else:
                            # 非 NVIDIA 不做整图 OCR，直接右下角 ROI；NVIDIA 保留 GLM 整图+ROI
                            if not _has_nvidia_gpu():
                                all_text = _ocr_clock_region(frame).strip()
                            else:
                                all_text = _ocr_image_text(frame, max_new_tokens=128).strip()
                                import re as _re_clock
                                if not _re_clock.search(r'\d{1,2}[:：]\d{2}', all_text):
                                    _clock_txt = _ocr_clock_region(frame)
                                    if _clock_txt:
                                        all_text = (all_text + " " + _clock_txt).strip()
                            _has_time = bool(_valid_time_tokens(all_text))
                            _VIDEO_OCR_STATS["full_frames"] += 1
                            if _has_time:
                                logger.info("视频帧提取(%s)：第%d秒整图 RapidOCR 命中时间: %s",
                                            video_label, sec + 1, all_text[:80])
                    except Exception as e:
                        logger.warning("视频帧提取(%s)：第%d秒整图 OCR 异常: %s",
                                       video_label, sec + 1, e)
                    logger.info("视频帧提取(%s)：第%d秒 OCR: %s", video_label, sec + 1,
                                all_text[:200] if all_text else "(空)")
                    # ── ROI 回退：整图 OCR 为空时，尝试 ROI 区域裁剪 ──
                    if not _valid_time_tokens(all_text):
                        _roi_text = (_ocr_frame_regions(frame) if _has_nvidia_gpu()
                                     else _ocr_clock_region(frame))
                        if _roi_text and _roi_text.strip():
                            all_text = _roi_text
                            _roi_has_time = bool(_valid_time_tokens(all_text))
                            logger.info("视频帧提取(%s)：第%d秒 ROI 识别到: %s",
                                        video_label, sec + 1, all_text[:80])
                    # OCR 质量门槛：文本为空且无完整日期时跳过时间提取
                    _has_full_dt = bool(_OCR_TIME_FULL_RE.search(all_text))
                    if not all_text.strip() and not _has_full_dt:
                        logger.info("视频帧提取(%s)：第%d秒 OCR 质量过低，跳过时间提取",
                                    video_label, sec + 1)
                        continue
                    all_text = _fix_ocr_missing_colon(all_text)
                    all_text = _fix_ocr_char_confusion(all_text)
                    all_text = _preprocess_ocr_datetime(all_text)
                    # 补无分隔符时间：1004 -> 10:04
                    if not _OCR_TIME_ONLY_RE.search(all_text):
                        for _bm in _OCR_ISOLATED_BARE_TIME_RE.finditer(all_text):
                            try:
                                _bh, _bmn = int(_bm.group(1)), int(_bm.group(2))
                                if 0 <= _bh <= 23 and 0 <= _bmn <= 59:
                                    all_text += f" {_bh:02d}:{_bmn:02d}"
                                    break
                            except ValueError:
                                continue
                    # 完整日期+时间
                    m = _OCR_TIME_FULL_RE.search(all_text)
                    if m:
                        normalized = _normalize_ocr_time(m.group(1))
                        parsed = _parse_datetime_string(normalized)
                        if parsed:
                            extracted_time, ext_dt = parsed
                            # 严格匹配
                            if validation_pool and any(abs((dt - ext_dt).total_seconds()) <= strict_tol for dt in validation_pool):
                                detail = f"从视频{video_label}第{sec+1}秒 OCR 识别到 {extracted_time}，与 gmlogger 时间前后{strict_tol//60}分钟命中"
                                logger.info("视频帧提取命中: %s", extracted_time)
                                _store_video_time_cache(cache, cache_key, extracted_time)
                                _save_video_time_cache()
                                return extracted_time, detail
                            # fallback 候选记录（仅未解压场景）
                            if fallback_tol and validation_pool:
                                diffs = [abs((dt - ext_dt).total_seconds()) for dt in validation_pool]
                                min_diff = min(diffs)
                                if min_diff < fallback_tol and min_diff < fallback_diff:
                                    fallback_diff = min_diff
                                    fallback_candidate = extracted_time
                                    logger.info("视频帧提取(%s)：%s 作为 fallback 候选（差值 %.0f 秒）", video_label, extracted_time, min_diff)
                            # 完整日期时间未通过验证，尝试数字混淆纠正
                            if gm_ref_dt and len(extracted_time) > 11:
                                corrected_t = _correct_ocr_by_reference(extracted_time[11:], gm_ref_dt)
                                if corrected_t != extracted_time[11:]:
                                    corrected_full = extracted_time[:11] + corrected_t
                                    parsed2 = _parse_datetime_string(corrected_full)
                                    if parsed2 and validation_pool and any(abs((dt - parsed2[1]).total_seconds()) <= strict_tol for dt in validation_pool):
                                        detail = f"从视频{video_label}第{sec+1}秒 OCR 纠正后识别到 {corrected_full}，与 gmlogger 时间前后{strict_tol//60}分钟命中"
                                        logger.info("视频帧提取命中(纠正): %s -> %s", extracted_time, corrected_full)
                                        _store_video_time_cache(cache, cache_key, corrected_full)
                                        _save_video_time_cache()
                                        return corrected_full, detail
                                    extracted_time = corrected_full
                            # 12h 制候选（完整日期+时间，差值计算完整日期时间差）
                            if ext_dt.hour < 12:
                                dt_alt = ext_dt + timedelta(hours=12)
                            else:
                                dt_alt = ext_dt - timedelta(hours=12)
                            ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
                            orig_match = validation_pool and any(abs((dt - ext_dt).total_seconds()) <= strict_tol for dt in validation_pool)
                            alt_match = validation_pool and any(abs((dt - dt_alt).total_seconds()) <= strict_tol for dt in validation_pool)
                            if alt_match and not orig_match:
                                detail = f"从视频{video_label}第{sec+1}秒 OCR 识别到 {extracted_time}，12h制转换为 {ts_alt}，与 gmlogger 时间前后{strict_tol//60}分钟命中"
                                logger.info("视频帧提取命中(12h转换): %s -> %s", extracted_time, ts_alt)
                                _store_video_time_cache(cache, cache_key, ts_alt)
                                _save_video_time_cache()
                                return ts_alt, detail
                            if not orig_match and not alt_match and validation_pool:
                                d_orig = min(abs((dt - ext_dt).total_seconds()) for dt in validation_pool)
                                d_alt = min(abs((dt - dt_alt).total_seconds()) for dt in validation_pool)
                                if d_alt < d_orig and d_alt < best_12h_diff:
                                    best_12h_diff = d_alt
                                    best_12h_cand = (ts_alt, dt_alt, False)
                                    logger.info("视频帧提取(%s)：%s 作为 12h 候选（差值 %.0f 秒）", video_label, ts_alt, d_alt)
                                elif d_orig < best_12h_diff:
                                    best_12h_diff = d_orig
                                    best_12h_cand = (extracted_time, ext_dt, False)
                                    logger.info("视频帧提取(%s)：%s 作为 12h 原始候选（差值 %.0f 秒）", video_label, extracted_time, d_orig)
                            if not first_full:
                                first_full = extracted_time
                                first_detail = f"从视频{video_label}第{sec+1}秒 OCR 识别到完整日期时间 {extracted_time}"
                    # 仅时间（无日期），优先用视频文件名日期补充，再用 gmlogger 文件名日期补充，延迟 12h 决策
                    m = _OCR_TIME_ONLY_RE.search(all_text)
                    if m and _valid_ocr_time(_normalize_ocr_time(m.group(1))):
                        time_str = _normalize_ocr_time(m.group(1))
                        # 时分时间先保留为候选，后面用 gmlogger/创建日期补全
                        if not first_partial:
                            first_partial = time_str
                            first_detail = f"从视频{video_label}第{sec+1}秒 OCR 识别到 {time_str}"
                        # 视频文件名时间不可作为最终结果；只用 OCR 时间 + gmlogger/main 日期
                        # 参照 gmlogger 时间纠正数字混淆
                        if gm_ref_dt:
                            time_str = _correct_ocr_by_reference(time_str, gm_ref_dt)
                        # 用 gmlogger 日期补充，延迟 12h 决策
                        if gmlogger_dates:
                            y, mo, d = gmlogger_dates[0]
                            full_orig = f"{y:04d}-{mo:02d}-{d:02d} {time_str}"
                            parsed_orig = _parse_datetime_string(full_orig)
                            if parsed_orig:
                                _, ext_dt = parsed_orig
                                extracted_time = parsed_orig[0]
                                if ext_dt.hour < 12:
                                    dt_alt = ext_dt + timedelta(hours=12)
                                else:
                                    dt_alt = ext_dt - timedelta(hours=12)
                                ts_alt = dt_alt.strftime("%Y-%m-%d %H:%M:%S")
                                orig_match = validation_pool and any(abs((dt - ext_dt).total_seconds()) <= strict_tol for dt in validation_pool)
                                alt_match = validation_pool and any(abs((dt - dt_alt).total_seconds()) <= strict_tol for dt in validation_pool)
                                if orig_match and not alt_match:
                                    detail = (f"从视频{video_label}第{sec+1}秒 OCR 识别到 {time_str}，"
                                              f"用 gmlogger 日期补充为 {extracted_time}，与 gmlogger 时间前后{strict_tol//60}分钟命中")
                                    logger.info("视频帧提取命中(日期补充): %s", extracted_time)
                                    _store_video_time_cache(cache, cache_key, extracted_time)
                                    _save_video_time_cache()
                                    return extracted_time, detail
                                if alt_match and not orig_match:
                                    detail = (f"从视频{video_label}第{sec+1}秒 OCR 识别到 {time_str}，"
                                              f"12h制转换为 {ts_alt}，与 gmlogger 时间前后{strict_tol//60}分钟命中")
                                    logger.info("视频帧提取命中(日期补充+12h): %s", ts_alt)
                                    _store_video_time_cache(cache, cache_key, ts_alt)
                                    _save_video_time_cache()
                                    return ts_alt, detail
                                # 两个均未严格命中，记录 12h 候选（仅时间差 = HH:MM:SS 差值）
                                if not orig_match and not alt_match and validation_pool:
                                    d_orig = min(abs((dt.hour * 3600 + dt.minute * 60 + dt.second) - (ext_dt.hour * 3600 + ext_dt.minute * 60 + ext_dt.second)) for dt in validation_pool)
                                    d_alt = min(abs((dt.hour * 3600 + dt.minute * 60 + dt.second) - (dt_alt.hour * 3600 + dt_alt.minute * 60 + dt_alt.second)) for dt in validation_pool)
                                    if d_alt < d_orig and d_alt < best_12h_diff:
                                        best_12h_diff = d_alt
                                        best_12h_cand = (ts_alt, dt_alt, True)
                                        logger.info("视频帧提取(%s)：%s 作为 12h 候选（时间差 %.0f 秒）", video_label, ts_alt, d_alt)
                                    elif d_orig < best_12h_diff:
                                        best_12h_diff = d_orig
                                        best_12h_cand = (extracted_time, ext_dt, True)
                                        logger.info("视频帧提取(%s)：%s 作为 12h 原始候选（时间差 %.0f 秒）", video_label, extracted_time, d_orig)
                                # fallback 候选记录（仅未解压场景）
                                if fallback_tol and validation_pool:
                                    diffs = [abs((dt - ext_dt).total_seconds()) for dt in validation_pool]
                                    min_diff = min(diffs)
                                    if min_diff < fallback_tol and min_diff < fallback_diff:
                                        fallback_diff = min_diff
                                        fallback_candidate = extracted_time
                                        logger.info("视频帧提取(%s)：%s 作为 fallback 候选（差值 %.0f 秒）", video_label, extracted_time, min_diff)
                                if not first_partial:
                                    first_partial = extracted_time
                                    first_detail = (f"从视频{video_label}第{sec+1}秒 OCR 识别到 {time_str}，"
                                                    f"用 gmlogger 日期补充为 {extracted_time}（未命中验证池）")
                    if not first_partial and not gmlogger_dates and not validation_pool:
                        # 没有日志包日期可补：保留 OCR 的时分，交给诊断用 Jira 创建日期补全
                        first_partial = time_str
                        first_detail = f"从视频{video_label}第{sec+1}秒 OCR 识别到 {time_str}（未与日志包匹配，供参考）"
                    # ── 前一帧识别到时间即停：ROI 命中或解析成功都直接跳出 ──
                    if first_full or first_partial or _roi_has_time:
                        logger.info("视频帧提取(%s)：第%d秒已提取到有效时间，跳过后续帧", video_label, sec + 1)
                        break
            # 不使用文件名回退（文件名时间与实际触发时间经常不符，宁可提取不到也不提取错误）
            # 缓存当前视频提取结果（仅成功时缓存）
            extracted_time = first_full or first_partial or ""
            if extracted_time:
                _store_video_time_cache(cache, cache_key, extracted_time)
                cache_updated = True
            # 当前视频有完整日期时间 → 直接返回，无需验证
            if first_full:
                logger.info("视频帧提取(完整日期时间): %s", first_full)
                _save_video_time_cache()
                return first_full, first_detail
            # 当前视频有部分时间但未命中验证 → 保存为全局兜底，尝试下一个视频
            if first_partial:
                if not best_partial:
                    best_partial = first_partial
                    best_partial_detail = first_detail
                logger.info("视频帧提取(%s)：提取到 %s 但未命中 gmlogger，尝试下一个视频", video_label, first_partial)
            else:
                logger.info("视频帧提取(%s)：未识别到时间，尝试下一个视频", video_label)
        except Exception as e:
            logger.warning("视频帧提取：处理视频 %s 时异常: %s", video_label, e)
        finally:
            # 每视频统计：便于观察 ROI/投票是否真的有价值（连续几天 roi_frames 恒为 0 就可以删 ROI）
            logger.info("视频 OCR 统计(%s): 整帧帧=%d ROI帧=%d 跳过帧=%d 投票命中=%d 区域命中=%s",
                        video_name,
                        max(0, _VIDEO_OCR_STATS["full_frames"] - _full_start),
                        max(0, _VIDEO_OCR_STATS["roi_frames"] - _roi_start),
                        max(0, _VIDEO_OCR_STATS["skipped_frames"] - _skip_start),
                        max(0, _VIDEO_OCR_STATS["vote_hits"] - _vote_start),
                        {k: max(0, _ROI_REGION_STATS[k] - _region_start.get(k, 0)) for k in _ROI_REGION_STATS})
            # 统一清理临时目录：无论成功、失败、命中返回还是 continue，都删除下载的视频文件
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
    if cache_updated:
        _save_video_time_cache()
    # 所有候选（15min~1h fallback / 12h / 完整时间 / 部分时间）都必须通过日志包校验才返回，
    # 否则交给文本提取兜底，避免把错误日期或错误时钟当成触发时间。
    if fallback_candidate:
        logger.info("视频帧提取：候选 %s 未在容差内命中，丢弃（差值 %.0f 秒）", fallback_candidate, fallback_diff)
    if best_12h_cand:
        logger.info("视频帧提取：12h 候选 %s 未在容差内命中，丢弃（差值 %.0f 秒）", best_12h_cand[0], best_12h_diff)
    if best_full:
        logger.info("视频帧提取：完整时间候选 %s 未通过校验，丢弃", best_full)
    if best_partial:
        logger.info("视频帧提取：部分时间候选 %s 未通过日志包校验，作为参考返回", best_partial)
        return best_partial, f"视频帧 OCR 识别到 {best_partial}（未与日志包严格匹配，供参考）"
    return "", ""


def _diag_extract_time_from_images(issue: dict, headers: dict, timeout: int, bugid: str = "", stop_event=None,
                                   candidates_out: list = None) -> tuple:
    """图片 OCR 提取入口（统一时间约束）

    candidates_out：传入列表时，收集全部图片候选时间（已补全日期），
    供上游用 main 命中校验挑选差距最小的一个。
    """
    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接采用，跳过图片 OCR
    field_tt = jira_client.extract_problem_time_field(issue)
    if field_tt:
        return field_tt, "JIRA字段"
    time_str, detail = _diag_extract_time_from_images_impl(
        issue, headers, timeout, bugid=bugid, stop_event=stop_event,
        candidates_out=candidates_out)
    return _guard_extracted_time(issue, time_str), detail


def _diag_extract_time_from_images_impl(issue: dict, headers: dict, timeout: int, bugid: str = "", stop_event=None,
                                        candidates_out: list = None) -> tuple:
    """从图片附件 OCR 提取触发时间，返回 (time_str, detail) 或 ("", "")

    优先级：
    1. 标记检测：某时间戳文字颜色与周围文字显著不同（红/绿色调）或位置独立（大字号/独立区域）
    2. 频率兆底：统计所有图片提取的时间，取出现次数最多的
    图片数量上限 5 张，按创建时间倒序取最新。
    """
    import tempfile
    import httpx as _httpx
    import cv2
    from datetime import datetime as _dt
    fields = issue.get("fields") or {}
    attachments = fields.get("attachment") or []
    # 筛选图片附件（排除视频）
    images = [a for a in attachments
              if (a.get("filename", "") or "").lower().endswith(_IMAGE_SUFFIXES)
              and not (a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES)]
    if not images:
        return "", ""
    # 按创建时间倒序取最新 5 张
    images = sorted(images, key=lambda a: a.get("created", "") or "", reverse=True)[:5]
    logger.info("%s图片 OCR: 开始处理 %d 张图片", f"{bugid} " if bugid else "", len(images))
    # 收集所有提取的时间
    all_times = []       # [(time_str, datetime, is_marked, image_name)]
    marked_time = None   # 标记检测命中的时间
    with tempfile.TemporaryDirectory() as tmp:
        for att in images:
            if stop_event and stop_event.is_set():
                logger.info("%s图片 OCR: 收到停止信号，中断", bugid)
                return "", ""
            fname = att.get("filename", "") or ""
            img_path = os.path.join(tmp, fname)
            logger.info("%s图片 OCR: 处理 %s", f"{bugid} " if bugid else "", fname)
            try:
                # 下载图片（附件守卫：字节上限 + 磁盘水位 + 预算 + 可取消）
                _stream_download(att.get("content", ""), headers, img_path, timeout=timeout,
                                 bugid=bugid, max_bytes=_MAX_MEDIA_BYTES,
                                 filename=fname or "image.bin", use_cache=False,
                                 stop_event=stop_event)
                # OCR 识别：GLM-OCR（NVIDIA GPU）
                img = _cv_imread_unicode(img_path)
                if img is None:
                    logger.warning("%s图片 OCR: cv2.imread 失败 %s", f"{bugid} " if bugid else "", fname)
                    continue
                results = []
                try:
                    try:
                        from src.services.glm_ocr import ocr_text as _glm_ocr, available as _glm_avail
                        if _has_nvidia_gpu() and _glm_avail():
                            _glm_text = _glm_ocr(img, max_new_tokens=128) or ""
                            if _glm_text.strip():
                                results = [[[], _glm_text.strip(), 1.0]]
                                logger.info("%s图片 GLM-OCR: %s", f"{bugid} " if bugid else "", _glm_text[:120])
                        else:
                            _rapid_text = _ocr_image_text(img, max_new_tokens=128).strip()
                            if _rapid_text:
                                results = [[[], _rapid_text, 1.0]]
                                logger.info("%s图片 RapidOCR v6: %s",
                                            f"{bugid} " if bugid else "", _rapid_text[:120])
                    except ImportError:
                        _rapid_text = _ocr_image_text(img, max_new_tokens=128).strip()
                        if _rapid_text:
                            results = [[[], _rapid_text, 1.0]]
                            logger.info("%s图片 RapidOCR v6: %s",
                                        f"{bugid} " if bugid else "", _rapid_text[:120])
                except Exception as _ocr_err:
                    logger.warning("%s图片 OCR 异常: %s", f"{bugid} " if bugid else "", _ocr_err)
                if not results:
                    continue
                # 收集完整文本用于时间正则匹配
                full_text = " ".join(r[1] for r in results)
                full_text = _fix_ocr_missing_colon(full_text)
                full_text = _fix_ocr_char_confusion(full_text)
                full_text = _preprocess_ocr_datetime(full_text)
                preprocessed = _normalize_ocr_time(full_text)
                # 提取完整时间戳
                times_found = []
                for m in _OCR_TIME_FULL_RE.finditer(preprocessed):
                    ts = _normalize_ocr_time(m.group(0))
                    parsed = _ts_parse_datetime(ts)
                    if parsed:
                        times_found.append((ts, parsed))
                # 提取相对日期 + 时间（昨天/今天/前天 + HH:MM）
                # 参考日期：优先用附件上传时间，其次用 bug 创建时间
                _ref_date = None
                att_created = att.get("created", "") or ""
                if att_created:
                    try:
                        _ref_date = _dt.strptime(att_created[:10], "%Y-%m-%d").date()
                    except Exception:
                        pass
                if not _ref_date:
                    _ref_date = _dt.now().date()
                for m in _OCR_RELATIVE_DATE_TIME_RE.finditer(full_text):
                    rel_word, time_str = m.group(1), m.group(2)
                    time_str = time_str.replace(",", ":").replace(";", ":").replace(".", ":")
                    try:
                        parts = time_str.split(":")
                        hh, mm = int(parts[0]), int(parts[1])
                        ss = int(parts[2]) if len(parts) > 2 else 0
                        offset = {"今天": 0, "昨天": -1, "前天": -2, "大前天": -3}.get(rel_word, 0)
                        from datetime import timedelta as _td
                        target_date = _ref_date + _td(days=offset)
                        parsed_dt = _dt(target_date.year, target_date.month, target_date.day, hh, mm, ss)
                        full_ts = parsed_dt.strftime("%Y-%m-%d %H:%M:%S")
                        times_found.append((full_ts, parsed_dt))
                        logger.info("%s图片 OCR 相对日期解析: %s %s -> %s", f"{bugid} " if bugid else "", rel_word, time_str, full_ts)
                    except Exception:
                        pass
                # 提取仅时间（无日期）尝试补 gmlogger 日期
                for m in _OCR_TIME_ONLY_RE.finditer(preprocessed):
                    ts = m.group(0)
                    # 仅时间无日期，记录为 HH:MM:SS 待后续补日期
                    times_found.append((ts, None))
                if not times_found:
                    continue
                logger.info("%s图片 OCR %s 提取到 %d 个时间", f"{bugid} " if bugid else "", fname, len(times_found))
                # 标记检测：GLM-OCR 无 bbox，跳过颜色/位置标记分析
                for ts, parsed_dt in times_found:
                    all_times.append((ts, parsed_dt, False, fname))
            except Exception as e:
                logger.warning("%s图片 OCR 处理 %s 异常: %s", f"{bugid} " if bugid else "", fname, e)
                continue
    # 不再用图片文件名时间兜底：文件名里的时间是截图/导出时间，不代表问题发生时间
    if not all_times:
        return "", ""
    # 优先级选择
    if marked_time:
        ts, dt = marked_time
        # 如果是仅时间（无日期），尝试用 gmlogger 文件名日期补充
        if dt is None:
            gm_times = _diag_gmlogger_times(attachments)
            if gm_times:
                ref_date = gm_times[0][1]
                _hms = _parse_ocr_hhmm(ts)
                if not _hms:
                    return "", ""
                dt = ref_date.replace(hour=_hms[0], minute=_hms[1], second=_hms[2])
                ts = dt.strftime("%Y-%m-%d %H:%M:%S")
        if dt:
            return ts, f"图片 OCR 标记时间（{dt.strftime('%Y-%m-%d %H:%M:%S')}）"
    # 频率兆底：统计出现次数最多的时间
    from collections import Counter
    # 只统计有完整日期的时间
    valid_times = [(ts, dt) for ts, dt, _, _ in all_times if dt is not None]
    if valid_times:
        # 按时间字符串规范化后统计频率
        time_counter = Counter(ts for ts, _ in valid_times)
        most_common_ts, count = time_counter.most_common(1)[0]
        # 获取对应的 datetime
        most_common_dt = next(dt for ts, dt in valid_times if ts == most_common_ts)
        logger.info("%s图片 OCR 频率兆底: %s (出现 %d 次)", f"{bugid} " if bugid else "", most_common_ts, count)
        if candidates_out is not None:
            candidates_out.extend(dict.fromkeys(ts for ts, _ in valid_times))
        return most_common_ts, f"图片 OCR 频率最高时间（{most_common_dt.strftime('%Y-%m-%d %H:%M:%S')}，出现{count}次）"
    # 无完整时间：保留原时分候选供 main 命中（先命中，再用命中分卷的日期补全）
    partial_times = [(ts, dt) for ts, dt, _, _ in all_times if dt is None]
    if partial_times:
        _hms_cands = []
        for _ts, _ in partial_times:
            _hms = _parse_ocr_hhmm(_ts)
            if not _hms:
                continue
            _hhmm = f"{_hms[0]:02d}:{_hms[1]:02d}:{_hms[2]:02d}"
            if _hhmm not in _hms_cands:
                _hms_cands.append(_hhmm)
        if _hms_cands:
            if candidates_out is not None:
                candidates_out.extend(_hms_cands)
            logger.info("%s图片 OCR 仅时分候选: %s（待命中后用分卷日期补全）",
                        f"{bugid} " if bugid else "", ",".join(_hms_cands))
            # 返回值保持旧行为：用 gmlogger 文件名日期补全，供其他调用方直接使用
            gm_times = _diag_gmlogger_times(attachments)
            if gm_times:
                _ref = gm_times[0][1]
                _hms = _parse_ocr_hhmm(_hms_cands[0])
                _full = _ref.replace(hour=_hms[0], minute=_hms[1], second=_hms[2],
                                     microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
                return _full, f"图片 OCR 时间（无日期，补 gmlogger 日期 {_full}）"
            return _hms_cands[0], f"图片 OCR 时间（仅时分 {_hms_cands[0]}）"
    return "", ""


def _parse_ocr_hhmm(ts: str):
    """把 OCR 的 1.00 / 1:00 / 1,00 统一解析为 (hh, mm, ss)。"""
    m = re.match(r"^\s*(\d{1,2})[.:,;](\d{2})(?:[.:,;](\d{2}))?\s*$", str(ts or ""))
    if not m:
        return None
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
        return hh, mm, ss
    return None


def _check_time_marked(img_path: str, bbox: list, all_results: list, img_array=None) -> bool:
    """检测时间戳是否被标记（红/绿色圈出或位置独立突出）

    启发式规则：
    1. 颜色检测：bbox 内像素是否有明显的红/绿色调（饱和度>阈值）
    2. 位置独立性：该 bbox 与其他文本的距离是否较远（独立区域）
    3. 字号突出：该 bbox 的高度是否明显大于其他文本的平均高度

    img_array: 可选的已解码图像（cv2 BGR ndarray）。调用方通常已用 cv2 解码过图片，
               传入后直接复用做像素统计，避免 PIL 重复解码；为 None 时回退 PIL.Image.open。
    """
    try:
        # 获取 bbox 范围（easyocr 返回 [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]）
        xs = [p[0] for p in bbox]
        ys = [p[1] for p in bbox]
        pad = 10  # 扩展 bbox 周围 10px 用于检测圈线
        if img_array is not None:
            # 复用调用方已解码的 cv2 图像（BGR 格式），避免 PIL 重复解码
            import numpy as np
            img_h, img_w = img_array.shape[:2]
            x_min, x_max = max(0, int(min(xs))), min(img_w, int(max(xs)))
            y_min, y_max = max(0, int(min(ys))), min(img_h, int(max(ys)))
            if x_max <= x_min or y_max <= y_min:
                return False
            x_min_ext = max(0, x_min - pad)
            y_min_ext = max(0, y_min - pad)
            x_max_ext = min(img_w, x_max + pad)
            y_max_ext = min(img_h, y_max + pad)
            region = img_array[y_min_ext:y_max_ext, x_min_ext:x_max_ext]
            if region.size == 0 or region.ndim != 3 or region.shape[2] < 3:
                # 非三通道图像无法做颜色判据，跳过颜色检测仅保留字号检测
                red_count = green_count = total = 0
            else:
                # BGR 通道：0=B, 1=G, 2=R（与原 RGB 判据等价）
                b_ch = region[:, :, 0].astype(np.int16)
                g_ch = region[:, :, 1].astype(np.int16)
                r_ch = region[:, :, 2].astype(np.int16)
                red_count = int(np.count_nonzero((r_ch > 180) & (g_ch < 100) & (b_ch < 100)))
                green_count = int(np.count_nonzero((r_ch < 100) & (g_ch > 150) & (b_ch < 100)))
                total = int(region.shape[0] * region.shape[1])
        else:
            # 兜底：无已解码图像时用 PIL 重新解码
            try:
                from PIL import Image
            except ImportError:
                return False
            img = Image.open(img_path).convert("RGB")
            x_min, x_max = max(0, int(min(xs))), min(img.width, int(max(xs)))
            y_min, y_max = max(0, int(min(ys))), min(img.height, int(max(ys)))
            if x_max <= x_min or y_max <= y_min:
                return False
            x_min_ext = max(0, x_min - pad)
            y_min_ext = max(0, y_min - pad)
            x_max_ext = min(img.width, x_max + pad)
            y_max_ext = min(img.height, y_max + pad)
            region = img.crop((x_min_ext, y_min_ext, x_max_ext, y_max_ext))
            # 检测红/绿色像素比例
            pixels = list(region.getdata())
            if not pixels:
                return False
            red_count = sum(1 for r, g, b in pixels if r > 180 and g < 100 and b < 100)
            green_count = sum(1 for r, g, b in pixels if r < 100 and g > 150 and b < 100)
            total = len(pixels)
        # 红/绿色像素占比超过 5% 视为标记
        if total > 0 and (red_count + green_count) / total > 0.05:
            return True
        # 字号检测：该 bbox 高度是否明显大于其他文本平均高度
        this_height = y_max - y_min
        other_heights = []
        for other_bbox, _, _ in all_results:
            if other_bbox == bbox:
                continue
            oys = [p[1] for p in other_bbox]
            h = int(max(oys)) - int(min(oys))
            if h > 0:
                other_heights.append(h)
        if other_heights:
            avg_height = sum(other_heights) / len(other_heights)
            if this_height > avg_height * 1.5:
                return True
    except Exception:
        pass
    return False


def _group_gmlogger_attachments(gm_atts: list) -> dict:
    """对 gmlogger 附件按基础名分组（识别 rar 分卷），返回 {base_name: [att, ...]}"""
    import re as _re
    groups = {}
    for att in gm_atts:
        fname = att.get("filename", "") or ""
        m = _re.match(r"^(.+)\.part(\d+)\.rar$", fname, _re.I)
        if m:
            base = m.group(1)
        else:
            base = fname
        groups.setdefault(base, []).append(att)
    return groups


def _build_simple_detail(comment_time: str, video_time: str, img_time_str: str, final_result: str) -> str:
    """生成简洁的4行格式诊断详情"""
    lines = []
    if comment_time:
        lines.append(f"评论提取到：{comment_time}")
    if video_time:
        lines.append(f"视频提取到：{video_time}")
    if img_time_str:
        lines.append(f"图片提取到：{img_time_str}")
    lines.append(f"最终结果：{final_result}")
    return "\n".join(lines)


def _fill_time_with_ref_date(time_str: str, refs) -> str:
    """只有时分的时间：用参考时间中“时分最接近”的那个日期补全。

    例如 OCR 14:43，gmlogger main 文件有 14:43:12/15:20:00，则取 14:43:12 的日期。
    """
    import re as _re
    import datetime as _dtmod
    s = str(time_str or "").strip()
    if not s or _ts_parse_datetime(s):
        return s
    m = _re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if not m:
        return s
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    tod = hh * 3600 + mm * 60 + ss
    best_dt = None; best_diff = None
    for r in (refs or []):
        dt = r[1] if isinstance(r, tuple) else r
        if not isinstance(dt, _dtmod.datetime):
            continue
        d = abs(dt.hour * 3600 + dt.minute * 60 + dt.second - tod)
        d = min(d, 86400 - d)
        if best_diff is None or d < best_diff:
            best_diff, best_dt = d, dt
    if best_dt is None:
        return s
    return best_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def _fill_time_with_main_date(time_str: str, main_times=None, other_refs=None) -> str:
    """优先用包内 main.log 相关文件的日期补全只有时分的时间。

    外层压缩包名/附件名的日期可能只是创建时间，不能优先用于拼凑日期；
    没有包内 main.log 时间时，才退回其它参考时间。
    """
    if main_times:
        return _fill_time_with_ref_date(time_str, main_times)
    return _fill_time_with_ref_date(time_str, other_refs or [])


def _gmlogger_segment_bounds(t, refs):
    """返回事件时间所在日志包的 (start, end)；不在任何包内返回 None。

    gmlogger 的 main 文件按开始时间命名，一个文件覆盖到下一个文件开始之前：
    例如 11:14 的包覆盖 11:14:00 ~ 11:19:59，11:17 应判定为命中 11:14 包。
    """
    import bisect as _bisect
    import datetime as _dtmod
    times = sorted({(r[1] if isinstance(r, tuple) else r) for r in (refs or []) if r})
    if not times or t is None:
        return None
    i = _bisect.bisect_right(times, t) - 1
    if i < 0:
        return None
    start = times[i]
    if i + 1 < len(times):
        end = times[i + 1]
    else:
        # 最后一个包：用相邻包的中位间隔估计覆盖长度，避免无限延伸
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        end = start + _dtmod.timedelta(seconds=(sorted(gaps)[len(gaps)//2] if gaps else 600))
    if start <= t < end:
        return start, end
    return None


def _time_in_gmlogger_segment(t, refs) -> bool:
    return _gmlogger_segment_bounds(t, refs) is not None


def _video_upload_datetime(attachments: list):
    """视频附件上传时间；多个视频取最早的上传时间，保证建议早于所有视频"""
    return _attachment_upload_datetime(attachments, _VIDEO_SUFFIXES)


def _attachment_upload_datetime(attachments: list, suffixes: tuple):
    """指定类型附件的最早上传时间。"""
    uploads = []
    for att in (attachments or []):
        fn = str(att.get("filename") or "").lower()
        if fn.endswith(suffixes):
            dt = _ts_parse_datetime(att.get("created") or "")
            if dt:
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                uploads.append(dt)
    return min(uploads) if uploads else None


def _confirm_time_with_bound(candidate: str, bound_dt=None, ref_times: list = None) -> tuple:
    """简化确认：候选时间晚于上传时间则只提前 1 天；通过上传/当前时间约束即确认。

    视频/图片与 main.log 参考时间相差 ≤5 分钟时直接视为确认。
    """
    from datetime import timedelta
    dt = _ts_parse_datetime(str(candidate or ""))
    if not dt:
        return "", ""
    # 统一剥离时区信息，防止 naive/aware 比较异常
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    if bound_dt is not None and bound_dt.tzinfo is not None:
        bound_dt = bound_dt.astimezone().replace(tzinfo=None)
    now = datetime.now()
    if bound_dt and dt > bound_dt:
        dt = dt - timedelta(days=1)
    if dt > now or (bound_dt and dt > bound_dt):
        return "", ""
    note = ""
    if ref_times:
        _naive_refs = [r.astimezone().replace(tzinfo=None) if r and r.tzinfo else r for r in ref_times if r]
        _nearest = min((abs((dt - r).total_seconds()) for r in _naive_refs), default=None)
        if _nearest is not None and _nearest <= 300:
            note = "与main.log时间相差≤5分钟"
    return dt.strftime("%Y-%m-%d %H:%M:%S"), note


def _hm_of_time_text(text: str) -> str:
    """从 YYYY-MM-DD HH:MM[:SS] 或 HH:MM[:SS] 中取 HH:MM"""
    m = re.match(r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T])?(\d{1,2}):(\d{2})", str(text or "").strip())
    if not m:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_ocr_english_date(text: str):
    """解析视频 OCR 里的英文日期，如 Oct.26 / Oct 26。返回 (month, day) 或 None。"""
    m = re.search(r"\b(" + "|".join(_MONTH_NAMES) + r")[a-z]*\.?\s*(\d{1,2})\b",
                  str(text or ""), re.I)
    if not m:
        return None
    month = _MONTH_NAMES.get(m.group(1).lower()[:3])
    day = int(m.group(2))
    if month and 1 <= day <= 31:
        return month, day
    return None


def _diag_archive_filename_times(attachments: list) -> list:
    """从压缩包文件名解析日期时间（不解压），如 nop_2026_10_26_1_18_31.zip.001。"""
    out = []
    for att in (attachments or []):
        fn = str(att.get("filename") or "")
        if not re.search(r"\.(zip|7z|rar|tar|gz|tgz|bz2|xz|zst)(\.\d+)?$", fn, re.I):
            continue
        m = re.search(r"(20\d{2})[_-](\d{1,2})[_-](\d{1,2})[_-](\d{1,2})[_-](\d{1,2})(?:[_-](\d{1,2}))?", fn)
        if not m:
            continue
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
            out.append((dt.strftime("%Y-%m-%d %H:%M:%S"), dt))
        except ValueError:
            continue
    return out


def _latest_log_archive_datetime(attachments: list):
    """最近上传的日志/压缩包/txt 时间，用于优先选择同日的视频/图片。"""
    latest = None
    for att in (attachments or []):
        fn = str(att.get("filename") or "").lower()
        is_log = ("gmlogger" in fn or "bllog" in fn or "log" in fn or "txt" in fn
                  or re.search(r"\.(zip|7z|rar|tar|gz|tgz|bz2|xz|zst)(\.\d+)?$", fn))
        if not is_log:
            continue
        dt = _ts_parse_datetime(str(att.get("created") or "")[:19])
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def _apply_diag_time_bounds(suggested_time: str, video_time: str, attachments: list,
                            now=None) -> tuple:
    """问题排查建议时间的硬约束，返回 (调整后时间, 说明)。

    只校验“早于当前时间”。不再用视频上传时间反推日期，避免 main 日志
    时间晚于视频上传时被错误提前一天。
    """
    s = str(suggested_time or "").strip()
    if not s:
        return "", ""
    dt = _ts_parse_datetime(s)
    if not dt:
        return s, ""
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    now = now or datetime.now()
    if dt >= now:
        for days in range(1, 8):
            cand = dt - timedelta(days=days)
            if cand < now:
                return cand.strftime("%Y-%m-%d %H:%M:%S"), (
                    f"晚于当前时间，已提前 {days} 天为 "
                    f"{cand.strftime('%Y-%m-%d %H:%M:%S')}")
        return "", "晚于当前时间，提前 7 天仍不满足，已丢弃"
    return s, ""


def _guard_extracted_time(issue: dict, tt, attachments: list = None, force_video: bool = False):
    """所有时间提取入口的统一约束：只要求早于当前时间。"""
    if not tt:
        return tt
    try:
        atts = attachments if attachments is not None else ((issue.get("fields") or {}).get("attachment") or [])
        bounded, note = _apply_diag_time_bounds(
            str(tt), str(tt) if force_video else "", atts)
        if note:
            logger.info("提取时间约束 %s: %s", issue.get("key", ""), note)
        return bounded
    except Exception as e:
        logger.warning("提取时间约束失败 %s: %s", issue.get("key", ""), e)
        return tt


def _diag_verify_suggestion(issue: dict, gm_times: list, archive_results: list, main_times: list = None,
                            all_times: list = None, headers: dict = None, att_timeout: int = 60,
                            video_time_hint: str = "") -> tuple:
    """触发时间修正链路：先用已有时间提取工具提取新时间（评论区优先），再用 gmlogger 包内时间戳验证，返回 (verify_status, suggested_time, verify_detail, vid_time)

    验证池：包内全部时间戳（main 文件 + 全部条目文件名），任一与提取时间前后5分钟命中即验证通过。
    gmlogger 外侧文件名时间不准，不参与权威判定，仅作备注参考。
    vid_time: 视频 OCR 实际提取到的时间（即使未通过验证也返回，用于诊断详情展示）
    """
    from src.clients import jira_client
    extracted = ""
    try:
        extracted = jira_client.extract_trigger_time_from_issue(issue)
    except Exception as e:
        logger.warning("排查诊断：触发时间提取失败: %s", e)
    if extracted:
        # 评论/描述只有时分：用包内时间中“时分最接近”的日期补全
        extracted = _fill_time_with_main_date(
            extracted, main_times, list(all_times or []))
    ext_dt = _ts_parse_datetime(extracted) if extracted else None
    gm_note = f"（注：gmlogger 外侧文件名时间 {gm_times[0][0]} 仅供参考，可能不准）" if gm_times else ""
    # —— gmlogger 场景：以包内时间戳为验证依据（只要有一个文件满足条件即通过）——
    ref_pool = (main_times or []) + (all_times or [])
    if ref_pool:
        if ext_dt:
            # 日期错一天但时分一致：以日志包为准修正日期（如评论 10-28 04:01，包内为 10-29 04:01）
            _ext_tod = ext_dt.hour * 3600 + ext_dt.minute * 60 + ext_dt.second
            for s, dt in ref_pool:
                _dt_tod = dt.hour * 3600 + dt.minute * 60 + dt.second
                if dt.date() != ext_dt.date() and abs(_dt_tod - _ext_tod) <= 60:
                    _corrected = dt.replace(hour=ext_dt.hour, minute=ext_dt.minute, second=ext_dt.second)
                    return ("success", _corrected.strftime("%Y-%m-%d %H:%M:%S"),
                            f"评论时间 {extracted} 与日志包日期不一致，按包内日期修正为 {_corrected.strftime('%Y-%m-%d %H:%M:%S')}", "")
            for s, dt in ref_pool:
                if abs((dt - ext_dt).total_seconds()) <= 300:
                    return "success", extracted, f"提取时间 {extracted}（评论区优先）在 gmlogger 包内前后5分钟有对应时间戳({s})，可用该时间作为替换", ""
            if _time_in_gmlogger_segment(ext_dt, ref_pool):
                return "success", extracted, f"提取时间 {extracted} 落在 gmlogger 包内时间段，确认命中", ""
        # 包内时间戳存在但提取时间未命中：尝试视频帧 OCR 兜底
        if headers:
            gm_dates = [(dt.year, dt.month, dt.day) for _, dt in (gm_times or [])]
            gm_ref_dt = gm_times[0][1] if gm_times else None
            vid_time, vid_detail = _diag_extract_time_from_video(issue, headers, att_timeout, gm_dates, ref_pool, gm_ref_dt, gm_times)
            if not vid_time and video_time_hint:
                vid_time = video_time_hint
                vid_detail = f"使用诊断阶段视频 OCR 结果 {vid_time}"
            if vid_time:
                _vid_full = _fill_time_with_main_date(vid_time, main_times, list(all_times or []))
                return "success", _vid_full, f"视频帧 OCR 兜底: {vid_detail}", _vid_full
        # 视频兜底未命中：用包内时间戳中最近的作为建议
        if ref_pool and ext_dt:
            # 找与提取时间最近的包内时间戳
            closest_entry = min(ref_pool, key=lambda e: abs((e[1] - ext_dt).total_seconds()))
            closest_s, closest_dt = closest_entry
            # 也找最新的时间戳作为备选
            latest_entry = max(ref_pool, key=lambda e: e[1])
            latest_s, latest_dt = latest_entry
            # 取最接近提取时间的那个
            # 包内时间与评论时间差距过大时，优先保留评论时间，避免用无关日志时间覆盖
            if min(abs((dt - ext_dt).total_seconds()) for _, dt in ref_pool) > 3600:
                return "manual", extracted, f"评论/字段提取时间 {extracted} 与日志包差距较大，优先保留该时间，请人工确认", ""
            if abs((closest_dt - ext_dt).total_seconds()) <= abs((latest_dt - ext_dt).total_seconds()):
                best_s, best_dt = closest_s, closest_dt
            else:
                best_s, best_dt = latest_s, latest_dt
            return "manual", best_s, (f"提取时间 {extracted} 与包内时间戳前后5分钟均未命中，"
                                      f"视频提取也未命中。包内最近时间戳为 {best_s}，请人工确认是否正确{gm_note}"), ""
        return "manual", "", (f"提取时间 {extracted or '(未提取到)'} 与包内时间戳前后5分钟均未命中，"
                              f"待人工审核正确的时间{gm_note}"), ""
    # —— 无 gmlogger 包内时间戳（文件过大/解压失败等）：多源交叉验证 ——
    if gm_times:
        gm_ref_dt = gm_times[0][1]
        gm_date_tuple = (gm_ref_dt.year, gm_ref_dt.month, gm_ref_dt.day)
        # 尝试视频提取，与 gmlogger 文件名时间交叉印证
        if headers:
            gm_dates = [(dt.year, dt.month, dt.day) for _, dt in gm_times]
            vid_time, vid_detail = _diag_extract_time_from_video(
                issue, headers, att_timeout, gm_dates, [], gm_ref_dt, gm_times)
            vid_dt = _ts_parse_datetime(vid_time) if vid_time else None
            if vid_time:
                return "success", vid_time, (
                    f"gmlogger 包内无法解析（文件过大/解压失败），"
                    f"视频提取时间 {vid_time}，{vid_detail}"), vid_time
            # 不使用 gmlogger 外层文件名时间做结论（仅做辅助排序），无包内权威时间时跳过
            # 视频时间与提取时间接近 → 互相印证（用视频时间，因为有 12h 转换）
            if vid_dt and ext_dt and abs((vid_dt - ext_dt).total_seconds()) <= 900:
                return "success", vid_time, (
                    f"gmlogger 包内无法解析，视频时间 {vid_time} 与提取时间 {extracted}（来自评论区/标题/描述/字段）接近，交叉印证可用"), vid_time
            # 视频时间存在但与任何源都不接近 → 参考建议
            if vid_time:
                return "manual", vid_time, (
                    f"gmlogger 包内无法解析（文件过大/解压失败），"
                    f"视频提取时间 {vid_time}，gmlogger 文件名时间 {gm_times[0][0]}，"
                    f"提取时间 {extracted or '(无)'}（来自评论区/标题/描述/字段），三者未命中，待人工审核{gm_note}"), vid_time
        # 无视频或视频提取失败：不使用外层文件名时间做结论，待人工审核
        return "manual", "", (
            f"gmlogger 包内无法解析（文件过大/解压失败），"
            f"提取时间 {extracted or '(未提取到)'}（来自评论区/标题/描述/字段），gmlogger 文件名时间 {gm_times[0][0]}，"
            f"未能交叉印证，待人工审核正确的时间{gm_note}"), ""
    if ext_dt:
        for arc in archive_results:
            for n in arc.get("entries", []):
                if "main.log" not in os.path.basename(n).lower():
                    continue
                if _diag_match_time_window(os.path.basename(n), extracted, 5)[0]:
                    return "success", extracted, f"提取时间 {extracted} 在解压文件[{os.path.basename(n)}]前后5分钟内有对应文件，可用该时间作为替换", ""
        total_main_log = sum(1 for a in archive_results for n in a.get("entries", []) if "main.log" in os.path.basename(n).lower())
        if total_main_log == 0:
            return "success", extracted, f"无可用 main.log 文件时间戳验证，直接采纳评论区/描述提取的时间 {extracted}（建议应用后重新分析验证）{gm_note}", ""
        return "manual", "", f"提取时间 {extracted} 在 main.log 文件中前后5分钟内无对应文件，待人工审核正确的时间{gm_note}", ""
    return "manual", "", f"未能提取到新触发时间（评论区/描述/视频均无时间），待人工审核正确的时间{gm_note}", ""


def _troubleshoot_diagnose_impl(bugid, err_msg, problem_time, done_time, force=False, error_class="", error_type="", human_review=""):
    """诊断实现（从 troubleshoot_diagnose 抽取，便于统一 try/finally 管理取消标志）"""
    logger.info("诊断开始: %s%s", bugid, "（强制重新执行）" if force else "")
    try:
        result = _troubleshoot_diagnose_inner(bugid, err_msg, problem_time, done_time, force, error_class=error_class, error_type=error_type)
        # 统一注入 needs_analysis 标识（供前端拆分两张表）
        data = result.get("data") if isinstance(result, dict) else None
        if isinstance(data, dict) and "category" in data:
            # 统一注入 err_msg 供前端展示
            if err_msg:
                data["err_msg"] = err_msg[:300]
            # 人工审核已明确“无时间信息”时，分类以人工审核为准
            if "无时间信息" in str(human_review or ""):
                data["category"] = "无时间信息"
                data["needs_analysis"] = False
                data["detail"] = (str(data.get("detail") or "") + "；人工审核：无时间信息").strip("；")
                try:
                    _save_diagnose_cache(bugid, data)
                except Exception:
                    pass
            else:
                data["needs_analysis"] = data["category"] not in _SKIP_ANALYSIS_CATEGORIES
        return result
    finally:
        # 线程完成时清除取消标志（无论是正常完成还是被中断）
        _diag_cancel.pop(bugid, None)


def _diag_time_check(issue: dict, candidate: str, gm_times: list = None,
                     main_times: list = None, all_times: list = None,
                     vid_time: str = "", current_time: str = "") -> dict:
    """问题排查：对“建议时间/当前时间”做方向敏感判定，并给出证据链

    :return: {"status": 正常/待确认/不可用/无参考, "ref_time": str, "delta_sec": int|None,
              "need_fix": bool, "evidence": [{"来源","时间","与抓包差秒"}]}
    """
    from src.clients import jira_client as _jc
    from src.services.trigger_ops import self_check_trigger_time
    # H1：诊断自检同样按精度放宽窗口（分钟级时间存在 ±60s 截断误差）
    _diag_bugid = str(issue.get("key") or "")
    _cand_precision = _resolve_time_precision(_diag_bugid, candidate)
    # 只有时分的时间（如 14:43）：用 Jira 创建日期补全，避免被当成无参考
    import re as _re3
    if candidate and not _ts_parse_datetime(str(candidate)):
        _m3 = _re3.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(candidate).strip())
        _created3 = _ts_parse_datetime(str((issue.get("fields") or {}).get("created") or "")[:19])
        if _m3:
            _refs3 = [dt for _, dt in (all_times or [])]
            _filled3 = _fill_time_with_main_date(str(candidate), main_times, _refs3)
            if _filled3 != str(candidate):
                candidate = _filled3
            elif _created3:
                candidate = _created3.replace(hour=int(_m3.group(1)), minute=int(_m3.group(2)),
                                              second=int(_m3.group(3) or 0), microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    refs = [dt for _, dt in (main_times or [])] + [dt for _, dt in (all_times or [])]
    _main_refs = [dt for _, dt in (main_times or [])]
    # main.log 文件名中 main.log 后面的时间才是日志时间；外层压缩包名/附件名通常是创建时间，不准确
    # 事件时间：用于选择“事件之后最近的一次抓包”，避免落在两个包之间时默认取前一个
    _near = (_ts_parse_datetime(str(candidate)) or _ts_parse_datetime(str(vid_time))
             or _ts_parse_datetime(str(current_time)))
    try:
        cap = _jc.get_log_capture_time(issue, near_time=_near)
    except Exception:
        cap = None
    if _main_refs:
        # 包内 main.log 时间优先于外层包名/附件名时间
        _rs = sorted(_main_refs)
        _b2 = _gmlogger_segment_bounds(_near, _rs)
        if _b2:
            cap = _b2[1]
        elif _near:
            _after = [r for r in _rs if r >= _near]
            cap = min(_after) if _after else max(_rs)
        else:
            cap = max(_rs)
    elif cap is None and gm_times:
        _gmts = sorted(dt for _, dt in gm_times)
        _b = _gmlogger_segment_bounds(_near, _gmts)
        if _b:
            cap = _b[1]  # 事件落在某个包内：用该包的结束边界作为抓包参考
        elif _near:
            _after = [dt for dt in _gmts if dt >= _near]
            cap = min(_after) if _after else max(_gmts)
        else:
            cap = max(_gmts)
    if cap is None and refs:
        # 包内时间戳作为兜底：先看事件是否落在某个包的时间段内
        _rs = sorted(refs)
        _b2 = _gmlogger_segment_bounds(_near, _rs)
        if _b2:
            cap = _b2[1]  # 11:17 落在 11:14~11:19:59 内 → 参考 11:20
        elif _near:
            _after = [r for r in _rs if r >= _near]
            cap = min(_after) if _after else max(_rs)
        else:
            cap = max(_rs)
    if cap is None and vid_time:
        _vd = _ts_parse_datetime(str(vid_time))
        if not _vd:
            import re as _re2
            _m = _re2.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(vid_time).strip())
            _created = _ts_parse_datetime(str((issue.get("fields") or {}).get("created") or "")[:19])
            if _m and _created:
                _vd = _created.replace(hour=int(_m.group(1)), minute=int(_m.group(2)),
                                       second=int(_m.group(3) or 0), microsecond=0)
        if _vd:
            cap = _vd
    ref = cap.strftime("%Y-%m-%d %H:%M:%S") if cap else ""
    chk = self_check_trigger_time(candidate, ref, precision=_cand_precision)
    evidence = []
    def _add(src_name, t):
        if not t:
            return
        t_str = str(t)[:19]
        if any(e["来源"] == src_name and e["时间"] == t_str for e in evidence):
            return
        d = None
        if cap and _ts_parse_datetime(t_str):
            d = int((_ts_parse_datetime(t_str) - cap).total_seconds())
        evidence.append({"来源": src_name, "时间": t_str, "与抓包差秒": d})
    _add("建议时间", candidate)
    _add("视频OCR", vid_time if vid_time and len(str(vid_time)) >= 16 else "")
    try:
        _add("附件名", _jc.extract_attachment_time(issue))
    except Exception:
        pass
    if cap:
        _add("包内最晚时间戳", ref)
    # 展示用的差值带方向（正=晚于抓包，负=早于抓包）
    def _signed(t):
        if not t or not cap:
            return None
        _dt = _ts_parse_datetime(str(t))
        return int((_dt - cap).total_seconds()) if _dt else None

    signed_delta = _signed(candidate)
    cur_chk = (self_check_trigger_time(
        current_time, ref, precision=_resolve_time_precision(_diag_bugid, current_time))
        if current_time else {})
    cur_delta = _signed(current_time)
    # 建议时间相对当前时间的变化（正=建议更晚）
    change_sec = None
    if current_time and candidate:
        _c = _ts_parse_datetime(str(current_time))
        _n = _ts_parse_datetime(str(candidate))
        if _c and _n:
            change_sec = int((_n - _c).total_seconds())
    return {"status": chk.get("status", "无参考"), "ref_time": ref,
            "delta_sec": signed_delta,
            "need_fix": chk.get("status") == "不可用", "evidence": evidence,
            "current": {"time": str(current_time or "")[:19],
                        "status": cur_chk.get("status", "无参考"),
                        "delta_sec": cur_delta},
            "change_sec": change_sec}


def _troubleshoot_diagnose_inner(bugid, err_msg, problem_time, done_time, force=False, error_class="", error_type=""):
    """诊断内部实现（实际逻辑）"""
    # —— 优先读取本地缓存 ——
    if not force:
        cached = _load_diagnose_cache(bugid)
        if cached is not None:
            # 用当前请求的 done_time 覆盖缓存旧值，确保批量写入匹配到用户正在查看的记录
            if done_time:
                cached["done_time"] = done_time
            return _ok(cached, f"{bugid} 诊断结果（本地缓存）")
    # —— 无报错信息且无错误分类且无错误类型的记录：历史人工审核均为服务关闭 ——
    if not err_msg and not error_class and not error_type:
        skip_category = "服务关闭"
        report = _generate_troubleshoot_report(bugid, skip_category, err_msg, "")
        result = {"bugid": bugid, "category": skip_category, "problem_time": problem_time,
                  "archive_files": [], "detail": "多维表格记录无错误信息字段，无排查依据，已跳过",
                  "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result)
    # —— 预归类：最高优先级按错误类型，其次错误分类/错误信息 ——
    pre = _diag_pre_classify(err_msg, error_class, error_type)
    if pre and pre in _SKIP_ANALYSIS_CATEGORIES:
        conn_tip = "" if pre != "服务关闭" else "（建议：确认 AI 日志分析接口内外网可达性后重试）"
        report = _generate_troubleshoot_report(bugid, pre, err_msg, conn_tip)
        result = {"bugid": bugid, "category": pre, "problem_time": problem_time,
                    "archive_files": [], "detail": f"根据失败原因预归类：{pre}{conn_tip}",
                    "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result)
    # —— 触发时间排查模式：日志为空 / 未找到有效日志文件 / 其他未命中模式均进入附件比对 ——
    # —— 提取错误时间（优先前端传入，其次从失败原因文本提取）——
    problem_time = problem_time or _diag_extract_problem_time(err_msg)
    if not problem_time:
        report = _generate_troubleshoot_report(bugid, "待人工排查", err_msg, "失败原因中未提取到问题时间，无法比对")
        result = {"bugid": bugid, "category": "待人工排查", "problem_time": "",
                    "archive_files": [], "detail": "失败原因中未提取到问题时间，无法比对",
                    "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result)
    # —— 调 Jira RESTAPI 获取 issue 与附件 ——
    from src.clients import jira_client
    try:
        _check_diag_cancel(bugid)
        issue = jira_client.fetch_issue(bugid)
        logger.info("诊断 Jira 查询完成: %s", bugid)
    except InterruptedError:
        return _fail(f"{bugid} 诊断已中断")
    except Exception as e:
        logger.error("排查诊断：Jira 查询失败 bugid=%s: %s", bugid, e)
        report = _generate_troubleshoot_report(bugid, "待人工排查", err_msg, f"Jira 查询失败：{e}")
        result = {"bugid": bugid, "category": "待人工排查", "problem_time": problem_time,
                    "archive_files": [], "detail": f"Jira 查询失败：{e}",
                    "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result)
    attachments = (issue.get("fields") or {}).get("attachment") or []
    # 构造附件下载认证头（与 fetch_issue 一致的 Bearer/Basic）
    jcfg = load_config()["jira_api"]
    headers = {}
    auth = None
    if jcfg.get("token"):
        if jcfg.get("auth_type", "bearer").lower() == "bearer":
            headers["Authorization"] = f"Bearer {jcfg['token']}"
        elif jcfg.get("username"):
            auth = (jcfg["username"], jcfg["token"])
    if auth:
        import base64
        headers["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    att_timeout = max(int(jcfg.get("timeout", 30)), 120)  # 大压缩包下载需要更长超时
    try:
        return _diag_run_core(bugid, err_msg, problem_time, done_time, issue, attachments,
                              headers, att_timeout)
    except InterruptedError:
        logger.info("诊断已中断: %s", bugid)
        return _fail(f"{bugid} 诊断已中断")


def _extract_trigger_time_with_confidence(issue: dict, attachments: list,
                                          headers: dict = None, att_timeout: int = 120,
                                          bugid: str = "") -> tuple:
    """多源置信度提取触发时间（可复用，供批量提取和诊断共用）

    全量提取所有来源（文本/视频OCR/图片OCR/文件名），交叉验证补全仅时间候选，
    返回置信度最高的时间。

    :return: (best_time, source_label) — best_time 为 "YYYY-MM-DD HH:MM:SS" 或 ""
    """
    from src.clients import jira_client as _jc
    if not _has_log_attachments(attachments):
        logger.info("触发时间提取: %s 无日志附件，跳过", bugid)
        try:
            _jc.add_comment(bugid, "无日志附件")
        except Exception:
            pass
        return "", ""
    if not _has_gmlogger_logs(attachments, bugid):
        return "", ""
    gm_times = _diag_gmlogger_times(attachments)
    # —— 源1: 视频 OCR ——
    video_time = ""
    gm_dates_for_video = [(dt.year, dt.month, dt.day) for _, dt in gm_times] if gm_times else []
    gm_ref_dt_for_video = gm_times[0][1] if gm_times else None
    if headers:
        _vid_result, _ = _diag_extract_time_from_video(
            issue, headers, att_timeout, gm_dates_for_video, [], gm_ref_dt_for_video, gm_times)
        if _vid_result:
            video_time = _vid_result
    # —— 源2: 图片 OCR ——
    img_time_str = ""
    if headers:
        img_time_str, _ = _diag_extract_time_from_images(issue, headers, att_timeout, bugid)
    # —— A. 收集“日期提供者”——
    _fields = issue.get("fields") or {}
    _created_date = (_fields.get("created") or "")[:10]
    _date_providers = []  # [(datetime, source_label, display_str)]
    _text_time_only_hm = []  # 仅时间 HH:MM
    for _txt_label, _txt_content in [
        ("描述", _fields.get("description") or ""),
        ("标题", _fields.get("summary") or ""),
    ]:
        if not _txt_content:
            continue
        _full_set = {_t for _t, _ in _jc._extract_times_from_text(_txt_content)}
        _full_hm_set = set()
        for _ft in _full_set:
            if len(_ft) >= 16:
                _full_hm_set.add(_ft[11:16])
        for _t, _dt in _jc._extract_times_from_text(_txt_content, date_str=_created_date):
            if _t in _full_set:
                _date_providers.append((_dt, f"文本:{_txt_label}", _t))
            else:
                _hm = _dt.strftime("%H:%M")
                if _hm not in _full_hm_set:
                    _text_time_only_hm.append((_hm, _txt_label))
    # A2: 视频文件名（仅用于与视频OCR时间组合补全，不作为独立候选）
    _vid_fn_date = None  # (year, month, day)
    _vid_fn_dt_str = ""
    _vid_fn_dt = None
    for _att in attachments:
        _fn = _att.get("filename", "") or ""
        if _fn.lower().endswith(_VIDEO_SUFFIXES):
            _vid_fn_dt_str = _parse_video_filename_datetime(_fn)
            if _vid_fn_dt_str:
                _p = _jc._parse_datetime_string(_vid_fn_dt_str)
                if _p:
                    _vid_fn_dt = _p[1]
                    _vid_fn_date = (_vid_fn_dt.year, _vid_fn_dt.month, _vid_fn_dt.day)
            break
    # A2b: 视频上传日期不再参与日期补全（上传日≠事件日，会算错日期）
    # A3: gmlogger 文件名日期时间仅作为兑底，不直接作为日期提供者（已在步骤E处理）
    # A4: 视频 OCR（完整日期）
    if video_time and len(video_time) >= 16:
        _vid_dt = _jc._parse_datetime_string(video_time)
        if _vid_dt:
            _date_providers.append((_vid_dt[1], "视频OCR", video_time))
    # A5: 图片 OCR（完整日期）
    if img_time_str and len(img_time_str) >= 16:
        _img_dt = _jc._parse_datetime_string(img_time_str)
        if _img_dt:
            _date_providers.append((_img_dt[1], "图片OCR", img_time_str))
    # —— B. 收集仅时间候选 ——
    _time_only_candidates = []
    for _hm, _src in _text_time_only_hm:
        _time_only_candidates.append((_hm, f"文本:{_src}"))
    if video_time and len(video_time) <= 8:
        _time_only_candidates.append((video_time[:5], "视频OCR"))
    if img_time_str and len(img_time_str) <= 8:
        _time_only_candidates.append((img_time_str[:5], "图片OCR"))
    # —— C. 补全匹配 ——
    _completed = {}
    def _ensure_key(key):
        if key not in _completed:
            _completed[key] = {"score": 0.0, "sources": [], "confirmations": 0}
    # C1: 日期提供者自身作为候选（基础分 1.0）
    for _dp_dt, _dp_src, _dp_str in _date_providers:
        _k = _dp_dt.strftime("%Y-%m-%d %H:%M")
        _ensure_key(_k)
        _completed[_k]["score"] += 1.0
        if _dp_src not in _completed[_k]["sources"]:
            _completed[_k]["sources"].append(_dp_src)
        _completed[_k]["confirmations"] += 1
    # C2: 仅时间候选匹配日期提供者来补全（视频OCR+视频文件名自洽额外加分）
    for _hm, _hm_src in _time_only_candidates:
        _hm = f"{int(_hm.split(':')[0]):02d}:{int(_hm.split(':')[1]):02d}" if ':' in _hm else _hm
        _best_dp_score = 0.0
        _best_dp_key = ""
        for _dp_dt, _dp_src, _dp_str in _date_providers:
            _dp_hm = _dp_dt.strftime("%H:%M")
            _min_diff = abs(int(_hm[:2]) * 60 + int(_hm[3:5]) - (int(_dp_hm[:2]) * 60 + int(_dp_hm[3:5])))
            _min_diff = min(_min_diff, 1440 - _min_diff)
            if _hm == _dp_hm:
                _match_score = 3.0
            elif _min_diff <= 30:
                _match_score = 1.5
            elif _min_diff <= 60:
                _match_score = 0.5
            else:
                continue
            _completed_key = _dp_dt.strftime("%Y-%m-%d") + " " + _hm
            _ensure_key(_completed_key)
            if _match_score > _best_dp_score:
                _best_dp_score = _match_score
                _best_dp_key = _completed_key
            _completed[_dp_dt.strftime("%Y-%m-%d %H:%M")]["confirmations"] += 1
        if _best_dp_key:
            _completed[_best_dp_key]["score"] += _best_dp_score
            _label = f"{_hm_src}+补全"
            if _label not in _completed[_best_dp_key]["sources"]:
                _completed[_best_dp_key]["sources"].append(_label)
            _completed[_best_dp_key]["confirmations"] += 1
    # C3: 视频OCR仅时间 + 视频文件名/上传日期补全（仅作日期补全，不作为独立候选）
    _vid_date_providers = []  # [(date_tuple, label)]
    if _vid_fn_date:
        _vid_date_providers.append((_vid_fn_date, "视频文件名"))
    if _vid_date_providers and _time_only_candidates:
        for _hm, _hm_src in _time_only_candidates:
            if _hm_src != "视频OCR":
                continue
            for (_vy, _vm, _vd), _vdp_label in _vid_date_providers:
                _ck = f"{_vy:04d}-{_vm:02d}-{_vd:02d} {_hm}"
                _ensure_key(_ck)
                # 基础分 2.0 + 匹配分 3.0 + 自洽奖励 2.0
                _completed[_ck]["score"] += 7.0
                if _vdp_label not in _completed[_ck]["sources"]:
                    _completed[_ck]["sources"].append(_vdp_label)
                _label = f"{_hm_src}+{_vdp_label}补全"
                if _label not in _completed[_ck]["sources"]:
                    _completed[_ck]["sources"].append(_label)
                _completed[_ck]["confirmations"] += 2
    # —— D. 选择最终答案 ——
    _best_time = ""
    _best_score = 0.0
    _best_confirm = 0
    _best_sources = []
    for _k, _v in _completed.items():
        if (_v["confirmations"] > _best_confirm or
            (_v["confirmations"] == _best_confirm and _v["score"] > _best_score)):
            _best_confirm = _v["confirmations"]
            _best_score = _v["score"]
            _best_time = _k + ":00" if len(_k) == 16 else _k
            _best_sources = _v["sources"]
    # —— E. 兑底：gmlogger文件名日期 + 包内main文件名 ——
    if _best_confirm < 2:
        # E1: gmlogger 文件名日期作为兑底日期提供者
        for _gm_s, _gm_dt in gm_times:
            _date_providers.append((_gm_dt, "gmlogger兑底", _gm_s))
        if headers:
            try:
                _probe_atts = [a for a in attachments
                               if "gmlogger" in (a.get("filename", "") or "").lower()
                               or (a.get("filename", "") or "").lower().endswith((".zip", ".rar", ".7z"))]
                if _probe_atts:
                    _gm_probe = _diag_gmlogger_main_times(_probe_atts, headers, att_timeout, bugid)
                    _main_times_probe = _gm_probe.get("main_times", [])
                    _all_times_probe = _gm_probe.get("all_times", [])
                    for _mt_s, _mt_dt in (_main_times_probe + _all_times_probe):
                        _date_providers.append((_mt_dt, "包内main", _mt_s))
            except Exception as e:
                logger.warning("%s: 包内main兑底失败: %s", bugid, e)
        # E2: 用兑底日期提供者重新匹配仅时间候选
        _fallback_srcs = {"gmlogger兑底", "包内main"}
        if _date_providers and _time_only_candidates:
            for _hm, _hm_src in _time_only_candidates:
                _hm = f"{int(_hm.split(':')[0]):02d}:{int(_hm.split(':')[1]):02d}" if ':' in _hm else _hm
                _best_dp_score2 = 0.0
                _best_dp_key2 = ""
                for _dp_dt, _dp_src, _dp_str in _date_providers:
                    if _dp_src not in _fallback_srcs:
                        continue
                    _dp_hm = _dp_dt.strftime("%H:%M")
                    _min_diff = abs(int(_hm[:2]) * 60 + int(_hm[3:5]) - (int(_dp_hm[:2]) * 60 + int(_dp_hm[3:5])))
                    _min_diff = min(_min_diff, 1440 - _min_diff)
                    if _hm == _dp_hm:
                        _match_score = 3.0
                    elif _min_diff <= 30:
                        _match_score = 1.5
                    elif _min_diff <= 60:
                        _match_score = 0.5
                    else:
                        continue
                    _ck = _dp_dt.strftime("%Y-%m-%d") + " " + _hm
                    _ensure_key(_ck)
                    if _match_score > _best_dp_score2:
                        _best_dp_score2 = _match_score
                        _best_dp_key2 = _ck
                if _best_dp_key2:
                    _completed[_best_dp_key2]["score"] += _best_dp_score2
                    _label = f"{_hm_src}+兑底补全"
                    if _label not in _completed[_best_dp_key2]["sources"]:
                        _completed[_best_dp_key2]["sources"].append(_label)
                    _completed[_best_dp_key2]["confirmations"] += 1
            for _k, _v in _completed.items():
                if (_v["confirmations"] > _best_confirm or
                    (_v["confirmations"] == _best_confirm and _v["score"] > _best_score)):
                    _best_confirm = _v["confirmations"]
                    _best_score = _v["score"]
                    _best_time = _k + ":00" if len(_k) == 16 else _k
                    _best_sources = _v["sources"]
    source_label = "+".join(_best_sources) if _best_sources else ""
    logger.info("%s: 置信度提取完成 time=%s, confirm=%d, score=%.1f, sources=%s",
                bugid, _best_time or "(空)", _best_confirm, _best_score, _best_sources)
    return _best_time, source_label


def _diag_run_core(bugid, err_msg, problem_time, done_time, issue, attachments,
                   headers, att_timeout):
    """诊断核心逻辑（从 attachments 比对开始，支持 InterruptedError 中断）"""
    from src.clients import jira_client
    logger.info("诊断核心逻辑开始: %s, 附件数=%d", bugid, len(attachments))
    # —— 时间过滤为空时先检查评论区是否有“问题重复”，有则直接跳过后续链路 ——
    if "时间过滤后日志为空" in err_msg:
        _comments = jira_client.extract_comments(issue)
        if any("问题重复" in str(c) for c in _comments):
            category = "问题重复"
            detail = _build_simple_detail("", "", "", "问题重复（评论区标记）")
            report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time)
            result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                       "archive_files": [], "detail": detail, "main_entries": [],
                       "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
            _save_diagnose_cache(bugid, result)
            return _ok(result, f"{bugid} 诊断完成：{category}")
    # —— 不解压快速确认：视频 OCR 时间与压缩包文件名时间相差 ≤5 分钟 ——
    _archive_fn_times = _diag_archive_filename_times(attachments)
    _has_video_att = any(str(a.get("filename", "") or "").lower().endswith(_VIDEO_SUFFIXES)
                         for a in attachments)
    # 如果图片上传日期比 gmlogger 更新，优先走图片 OCR，不先用旧 gmlogger 配视频
    _latest_gm_dt = None
    _latest_img_dt = None
    for _a in attachments:
        _fn = str(_a.get("filename") or "").lower()
        _dt = _ts_parse_datetime(str(_a.get("created") or "")[:19])
        if not _dt:
            continue
        if "gmlogger" in _fn and (_latest_gm_dt is None or _dt > _latest_gm_dt):
            _latest_gm_dt = _dt
        if _fn.endswith(_IMAGE_SUFFIXES) and (_latest_img_dt is None or _dt > _latest_img_dt):
            _latest_img_dt = _dt
    _prefer_newer_image = bool(_latest_gm_dt and _latest_img_dt and _latest_img_dt > _latest_gm_dt)
    if _archive_fn_times and _has_video_att and not _prefer_newer_image:
        try:
            _video_quick = _diag_extract_time_from_video_simple(issue)
            _vdt = _ts_parse_datetime(_video_quick)
            if _vdt:
                _diff = min(abs((_vdt - _adt).total_seconds()) for _, _adt in _archive_fn_times)
                if _diff <= 300:
                    category = "触发时间问题"
                    detail = _build_simple_detail(
                        "", _video_quick, "",
                        f"视频OCR与压缩包文件名相差{int(_diff)}秒，未解压直接确认")
                    report = _generate_troubleshoot_report(
                        bugid, category, err_msg, detail, problem_time,
                        "success", _video_quick)
                    result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                              "archive_files": [], "detail": detail, "main_entries": [],
                              "verify_status": "success", "suggested_time": _video_quick,
                              "report": report, "done_time": done_time}
                    _save_diagnose_cache(bugid, result)
                    logger.info("诊断 %s: 视频与压缩包文件名相差 %ds，跳过解压直接确认 %s",
                                bugid, int(_diff), _video_quick)
                    return _ok(result, f"{bugid} 诊断完成：{category}（未解压快速确认）")
        except Exception as e:
            logger.warning("诊断 %s: 视频快速确认失败: %s", bugid, e)
    # —— 最新日志包优先：同一天上传的图片，优先 OCR 图片里的完整时间 ——
    _latest_archive_dt = _latest_log_archive_datetime(attachments)
    if _latest_archive_dt:
        _latest_day = _latest_archive_dt.strftime("%Y-%m-%d")
        _day_images = []
        for _a in attachments:
            _fn = str(_a.get("filename") or "").lower()
            _created = str(_a.get("created") or "")[:10]
            if _fn.endswith(_IMAGE_SUFFIXES) and _created == _latest_day:
                _day_images.append(_a)
        if _day_images:
            try:
                _img_time, _img_detail = _diag_extract_time_from_images(
                    issue, headers, att_timeout, bugid)
                _img_dt = _ts_parse_datetime(_img_time)
                if _img_dt:
                    _img_upload = _attachment_upload_datetime(_day_images, _IMAGE_SUFFIXES)
                    _confirmed, _confirm_note = _confirm_time_with_bound(_img_time, _img_upload)
                    if _confirmed:
                        category = "触发时间问题"
                        detail = _build_simple_detail(
                            "", "", _confirmed,
                            f"最新日志包日期{_latest_day}，优先采用同日图片OCR时间")
                        report = _generate_troubleshoot_report(
                            bugid, category, err_msg, detail, problem_time,
                            "success", _confirmed)
                        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                                  "archive_files": [], "detail": detail, "main_entries": [],
                                  "verify_status": "success", "suggested_time": _confirmed,
                                  "report": report, "done_time": done_time}
                        _save_diagnose_cache(bugid, result)
                        logger.info("诊断 %s: 最新日志包 %s，优先图片 OCR 确认 %s",
                                    bugid, _latest_day, _confirmed)
                        return _ok(result, f"{bugid} 诊断完成：{category}（图片优先）")
            except Exception as e:
                logger.warning("诊断 %s: 最新图片优先 OCR 失败: %s", bugid, e)
    # —— 分卷压缩包完整性检查：不完整直接归类为"日志不全" ——
    _has_split, _split_ok, _split_detail = _diag_check_split_volumes(attachments)
    if _has_split and not _split_ok:
        category = "日志不全"
        detail = _build_simple_detail("", "", "", _split_detail)
        report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time)
        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                   "archive_files": [], "detail": detail, "main_entries": [],
                   "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        logger.info("诊断 %s: %s", bugid, _split_detail)
        return _ok(result, f"{bugid} 诊断完成：{category}")
    if _has_split and _split_ok:
        logger.info("诊断 %s: %s，继续深度分析", bugid, _split_detail)
    # —— 无后缀 logcat：仅在没有其他可用日志时作为最低优先级兜底 ——
    _has_gm = _has_gmlogger_logs(attachments, bugid)
    _logcat_atts = [a for a in attachments
                    if jira_client.is_suffixless_logcat(a.get("filename", ""))]
    if _logcat_atts and not _has_gm:
        _logcat_text = _diag_read_logcat_text(_logcat_atts[0], headers, att_timeout)
        _matched, _has_date = jira_client.extract_logcat_time(_logcat_text, problem_time)
        if _matched and _has_date:
            _detail_text = f"无 gmlogger，直接使用 logcat；命中触发时分并补全日期：{_matched}"
        elif _matched:
            _detail_text = f"无 gmlogger，直接使用 logcat；仅命中触发时分 {_matched}，日志中无紧邻日期，按无时间日志处理"
        elif _logcat_text:
            _detail_text = f"无 gmlogger，直接使用 logcat；未命中触发时分 {problem_time}，日志待补充"
        else:
            _detail_text = "无 gmlogger，直接使用 logcat；附件读取失败，日志待补充"
        category = "日志待补充"
        detail = _build_simple_detail("", "", _matched if _has_date else "", _detail_text)
        report = _generate_troubleshoot_report(
            bugid, category, err_msg, detail, problem_time,
            "success" if _matched and _has_date else "", _matched if _has_date else "")
        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                  "archive_files": [], "detail": detail, "main_entries": [],
                  "verify_status": "success" if _matched and _has_date else "",
                  "suggested_time": _matched if _has_date else "",
                  "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        logger.info("诊断 %s: %s", bugid, _detail_text)
        return _ok(result, f"{bugid} 诊断完成：{category}")
    # —— 识别 gmlogger 附件（智能检测：文件名含 gmlogger 或压缩包内含 main.log）——
    if not _has_gm:
        _names = [str(a.get("filename", "") or "") for a in attachments]
        _archive_like = any(n.lower().endswith((".zip", ".rar", ".7z", ".log", ".txt", ".gz")) for n in _names)
        if not attachments:
            category = "无gmlogger"
            detail = _build_simple_detail("", "", "", "无任何附件（无日志）")
        elif _archive_like:
            category = "解压问题"
            detail = _build_simple_detail("", "", "", f"附件中存在压缩包/日志，但未识别出可用 gmlogger（共 {len(attachments)} 个附件）")
        else:
            # 附件不满足 gmlogger 条件（只有视频/图片/logcat 等），直接定为无gmlogger，不做后续分析
            category = "无gmlogger"
            detail = _build_simple_detail("", "", "", f"附件中无 gmlogger 日志包（已有: {', '.join(_names[:5])}）")
        verify_status, suggested_time = "", ""
        archive_results = []
        report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time, verify_status, suggested_time, archive_results)
        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                   "archive_files": archive_results, "detail": detail, "main_entries": [],
                   "verify_status": verify_status, "suggested_time": suggested_time, "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result, f"{bugid} 诊断完成：{category}")
    # —— 有 gmlogger：视频优先级最高，先做视频 OCR + 文件名交叉验证，最后才下载压缩包 ——
    _check_diag_cancel(bugid)
    gm_times = _diag_gmlogger_times(attachments)
    err_dt = _ts_parse_datetime(problem_time)
    archive_results = []
    # —— 多源独立提取，然后综合置信度判断 ——
    comment_time = ""  # 文本提取时间（仅用于显示，保持原始格式）
    video_time = ""
    _vid_from_content = False  # True=视频帧 OCR 内容；False=视频文件名兜底
    img_time_str = ""
    # 源2: 视频 OCR（独立执行，不因评论成功而跳过）
    _check_diag_cancel(bugid)
    logger.info("诊断 %s: 开始视频 OCR 提取", bugid)
    gm_dates_for_video = [(dt.year, dt.month, dt.day) for _, dt in gm_times] if gm_times else []
    gm_ref_dt_for_video = gm_times[0][1] if gm_times else None
    if headers:
        _vid_result, _vid_detail = _diag_extract_time_from_video(
            issue, headers, att_timeout, gm_dates_for_video, [], gm_ref_dt_for_video, gm_times)
        if _vid_result:
            video_time = _vid_result
            # 区分“视频帧 OCR 内容”和“OCR 失败后的文件名兜底”
            _vid_from_content = "文件名" not in (_vid_detail or "")
            logger.info("诊断 %s: 视频 OCR 提取到 %s（内容=%s）", bugid, video_time, _vid_from_content)
        else:
            logger.info("诊断 %s: 视频 OCR 未提取到时间", bugid)
    # 源3: 图片 OCR（独立执行）
    _check_diag_cancel(bugid)
    gm_atts = [a for a in attachments
                if "gmlogger" in (a.get("filename", "") or "").lower()
                or (a.get("filename", "") or "").lower().endswith(".log")
                or (a.get("filename", "") or "").lower().endswith(".txt")]
    gm_groups = _group_gmlogger_attachments(gm_atts)
    if len(gm_groups) > 10:
        img_time_str, _img_detail = _diag_extract_time_from_images(issue, headers, att_timeout, bugid)
        if img_time_str:
            logger.info("诊断 %s: 图片 OCR 提取到 %s", bugid, img_time_str)
    # —— 综合置信度评分：全量收集 → 日期补全 → 命中计数 ——
    logger.info("诊断 %s: 多源提取完成 video=%s, img=%s", bugid,
                video_time or '(空)', img_time_str or '(空)')
    from src.clients import jira_client as _jc
    from datetime import datetime as _score_dt
    _fields = issue.get("fields") or {}
    _created_date = (_fields.get("created") or "")[:10]
    # ── A. 收集“日期提供者”（有完整 YYYY-MM-DD HH:MM:SS 的来源）──
    _date_providers = []  # [(datetime, source_label, display_str)]
    # A1: 文本中的完整日期时间
    _text_time_only_hm = []  # 文本中仅时间的 HH:MM（用于显示）
    for _txt_label, _txt_content in [
        ("描述", _fields.get("description") or ""),
        ("标题", _fields.get("summary") or ""),
    ]:
        if not _txt_content:
            continue
        _full_set = {_t for _t, _ in _jc._extract_times_from_text(_txt_content)}
        # 收集已有完整日期时间中的所有 HH:MM，避免 time-only 重复显示
        _full_hm_set = set()
        for _ft in _full_set:
            if len(_ft) >= 16:
                _full_hm_set.add(_ft[11:16])
        for _t, _dt in _jc._extract_times_from_text(_txt_content, date_str=_created_date):
            if _t in _full_set:
                _date_providers.append((_dt, f"文本:{_txt_label}", _t))
            else:
                _hm = _dt.strftime("%H:%M")
                if _hm not in _full_hm_set:  # 过滤已包含在完整日期时间中的 time-only
                    _text_time_only_hm.append((_hm, _txt_label))
    # A1b: 评论区最新时间（评论时间不能晚于该评论创建时间）
    _comment_time = ""
    _comment_upload = None
    _comment_time_only = ""
    try:
        _raw_comments = ((_fields.get("comment") or {}).get("comments") or [])
        _comment_dts = [_ts_parse_datetime(c.get("created") or "") for c in _raw_comments]
        _comment_dts = [d for d in _comment_dts if d]
        if _comment_dts:
            _comment_upload = max(_comment_dts)
        _comment_time = _jc.extract_latest_comment_time(issue) or ""
        _cdt = _ts_parse_datetime(_comment_time)
        if _comment_time and _cdt:
            if len(_comment_time) >= 16:
                _date_providers.append((_cdt, "评论", _comment_time))
            else:
                _comment_time_only = _comment_time[:5]
    except Exception:
        pass
    # A2: 视频文件名（仅用于与视频OCR时间组合补全，不作为独立候选）
    _vid_fn_date = None  # (year, month, day)
    _vid_fn_dt_str = ""
    _vid_fn_dt = None
    for _att in attachments:
        _fn = _att.get("filename", "") or ""
        if _fn.lower().endswith(_VIDEO_SUFFIXES):
            _vid_fn_dt_str = _parse_video_filename_datetime(_fn)
            if _vid_fn_dt_str:
                _p = _jc._parse_datetime_string(_vid_fn_dt_str)
                if _p:
                    _vid_fn_dt = _p[1]
                    _vid_fn_date = (_vid_fn_dt.year, _vid_fn_dt.month, _vid_fn_dt.day)
            break
    # A2b: 视频上传日期不再参与日期补全（上传日≠事件日，会算错日期）
    # A3: gmlogger 文件名日期时间仅作为兑底，不直接作为日期提供者（已在步骤E处理）
    # A4: 视频 OCR 结果（如果有完整日期；文件名兜底不算 OCR 内容）
    if video_time and len(video_time) >= 16 and _vid_from_content:
        _vid_dt = _jc._parse_datetime_string(video_time)
        if _vid_dt:
            _date_providers.append((_vid_dt[1], "视频OCR", video_time))
    # A5: 图片 OCR 结果（如果有完整日期）
    if img_time_str and len(img_time_str) >= 16:
        _img_dt = _jc._parse_datetime_string(img_time_str)
        if _img_dt:
            _date_providers.append((_img_dt[1], "图片OCR", img_time_str))
    # ── B. 收集“仅时间候选”（需要补全日期）──
    _time_only_candidates = []  # [(HH:MM, source_label)]
    # B1: 文本中仅时间
    for _hm, _src in _text_time_only_hm:
        _time_only_candidates.append((_hm, f"文本:{_src}"))
    # B2: 视频 OCR（如果结果是仅时间 HH:MM；文件名兜底不算）
    if video_time and len(video_time) <= 8 and _vid_from_content:
        _time_only_candidates.append((video_time[:5], "视频OCR"))
    # B3: 图片 OCR（如果结果是仅时间）
    if img_time_str and len(img_time_str) <= 8:
        _time_only_candidates.append((img_time_str[:5], "图片OCR"))
    # B4: 评论区时间（如果只有时分）
    if _comment_time_only:
        _time_only_candidates.append((_comment_time_only, "评论"))
    # ── C. 补全：为每个仅时间候选找最佳日期提供者来补全 ──
    _completed = {}  # {"YYYY-MM-DD HH:MM": {"score": float, "sources": [], "confirmations": int}}
    def _ensure_key(key):
        if key not in _completed:
            _completed[key] = {"score": 0.0, "sources": [], "confirmations": 0}
    # C1: 日期提供者自身作为候选（基础分 1.0）
    for _dp_dt, _dp_src, _dp_str in _date_providers:
        _k = _dp_dt.strftime("%Y-%m-%d %H:%M")
        _ensure_key(_k)
        _completed[_k]["score"] += 1.0
        if _dp_src not in _completed[_k]["sources"]:
            _completed[_k]["sources"].append(_dp_src)
        _completed[_k]["confirmations"] += 1
    # C2: 仅时间候选匹配日期提供者来补全（视频OCR+视频文件名自洽额外加分）
    for _hm, _hm_src in _time_only_candidates:
        _hm = f"{int(_hm.split(':')[0]):02d}:{int(_hm.split(':')[1]):02d}" if ':' in _hm else _hm
        _best_dp_score = 0.0
        _best_dp_key = ""
        for _dp_dt, _dp_src, _dp_str in _date_providers:
            _dp_hm = _dp_dt.strftime("%H:%M")
            _min_diff = abs(int(_hm[:2]) * 60 + int(_hm[3:5]) - (int(_dp_hm[:2]) * 60 + int(_dp_hm[3:5])))
            _min_diff = min(_min_diff, 1440 - _min_diff)  # 环形距离
            if _hm == _dp_hm:
                _match_score = 3.0  # 完全一致：最高分
            elif _min_diff <= 30:
                _match_score = 1.5  # 差距≤30分钟
            elif _min_diff <= 60:
                _match_score = 0.5  # 差距≤1小时
            else:
                continue  # 差距太大，不算匹配
            _completed_key = _dp_dt.strftime("%Y-%m-%d") + " " + _hm
            _ensure_key(_completed_key)
            if _match_score > _best_dp_score:
                _best_dp_score = _match_score
                _best_dp_key = _completed_key
            # 匹配的日期提供者确认+1
            _completed[_dp_dt.strftime("%Y-%m-%d %H:%M")]["confirmations"] += 1
        if _best_dp_key:
            _completed[_best_dp_key]["score"] += _best_dp_score
            _label = f"{_hm_src}+补全"
            if _label not in _completed[_best_dp_key]["sources"]:
                _completed[_best_dp_key]["sources"].append(_label)
            _completed[_best_dp_key]["confirmations"] += 1
    # C3: 视频OCR仅时间 + 视频文件名/上传日期补全（仅作日期补全，不作为独立候选）
    _vid_date_providers = []  # [(date_tuple, label)]
    if _vid_fn_date:
        _vid_date_providers.append((_vid_fn_date, "视频文件名"))
    # 有日志压缩包时不用视频文件名日期，交给步骤E扫描包内 main.log，用 main 文件日期补全
    _has_log_archive = any(
        str(a.get("filename", "") or "").lower().endswith(
            (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst"))
        for a in attachments)
    if _vid_date_providers and _time_only_candidates and not _has_log_archive:
        for _hm, _hm_src in _time_only_candidates:
            if _hm_src != "视频OCR":
                continue
            for (_vy, _vm, _vd), _vdp_label in _vid_date_providers:
                _ck = f"{_vy:04d}-{_vm:02d}-{_vd:02d} {_hm}"
                _ensure_key(_ck)
                # 基础分 2.0 + 匹配分 3.0 + 自洽奖励 2.0
                _completed[_ck]["score"] += 7.0
                if _vdp_label not in _completed[_ck]["sources"]:
                    _completed[_ck]["sources"].append(_vdp_label)
                _label = f"{_hm_src}+{_vdp_label}补全"
                if _label not in _completed[_ck]["sources"]:
                    _completed[_ck]["sources"].append(_label)
                _completed[_ck]["confirmations"] += 2
    # ── D. 选择最终答案：优先看确认次数，其次看得分 ──
    _best_time = ""
    _best_score = 0.0
    _best_confirm = 0
    _best_sources = []
    for _k, _v in _completed.items():
        # 排序优先级：确认次数 > 得分 > 时间字符串（稳定排序）
        if (_v["confirmations"] > _best_confirm or
            (_v["confirmations"] == _best_confirm and _v["score"] > _best_score)):
            _best_confirm = _v["confirmations"]
            _best_score = _v["score"]
            _best_time = _k + ":00" if len(_k) == 16 else _k
            _best_sources = _v["sources"]
    logger.info("诊断 %s: 置信度评分结果 best_time=%s, confirm=%d, score=%.1f, sources=%s, 候选数=%d", bugid,
                _best_time or '(空)', _best_confirm, _best_score, _best_sources, len(_completed))
    # ── E. 兜底：gmlogger文件名日期 + 包内main文件名 ──
    if _best_confirm < 2:
        _check_diag_cancel(bugid)
        logger.info("诊断 %s: 置信度不足，尝试gmlogger文件名+包内main兜底", bugid)
        # E1: gmlogger 文件名日期作为兜底日期提供者
        for _gm_s, _gm_dt in gm_times:
            _date_providers.append((_gm_dt, "gmlogger兜底", _gm_s))
        if headers:
            try:
                _probe_atts = [a for a in attachments
                               if "gmlogger" in (a.get("filename", "") or "").lower()
                               or (a.get("filename", "") or "").lower().endswith((".zip", ".rar", ".7z"))]
                if _probe_atts:
                    _gm_probe = _diag_gmlogger_main_times(_probe_atts, headers, att_timeout, bugid)
                    _main_times_probe = _gm_probe.get("main_times", [])
                    _all_times_probe = _gm_probe.get("all_times", [])
                    for _mt_s, _mt_dt in (_main_times_probe + _all_times_probe):
                        _date_providers.append((_mt_dt, "包内main", _mt_s))
            except Exception as e:
                logger.warning("诊断 %s: 包内main兜底失败: %s", bugid, e)
        # E2: 用兜底日期提供者重新匹配仅时间候选
        # 有包内 main.log 时只用 main.log 日期，外层 gmlogger 文件名日期仅作无 main 时的兜底
        _has_main_ref = any(_src == "包内main" for _dt, _src, _str in _date_providers)
        _fallback_srcs = {"包内main"} if _has_main_ref else {"gmlogger兜底"}
        if _date_providers and _time_only_candidates:
            for _hm, _hm_src in _time_only_candidates:
                _hm = f"{int(_hm.split(':')[0]):02d}:{int(_hm.split(':')[1]):02d}" if ':' in _hm else _hm
                _best_dp_score2 = 0.0
                _best_dp_key2 = ""
                _best_diff2 = None
                for _dp_dt, _dp_src, _dp_str in _date_providers:
                    if _dp_src not in _fallback_srcs:
                        continue
                    _dp_hm = _dp_dt.strftime("%H:%M")
                    _min_diff = abs(int(_hm[:2]) * 60 + int(_hm[3:5]) - (int(_dp_hm[:2]) * 60 + int(_dp_hm[3:5])))
                    _min_diff = min(_min_diff, 1440 - _min_diff)
                    if _hm == _dp_hm:
                        _match_score = 3.0
                    elif _min_diff <= 30:
                        _match_score = 1.5
                    elif _min_diff <= 60:
                        _match_score = 0.5
                    else:
                        continue
                    _ck = _dp_dt.strftime("%Y-%m-%d") + " " + _hm
                    _ensure_key(_ck)
                    # 取时分最接近的 main.log 日期（而不是先遇到的）
                    if _best_diff2 is None or _min_diff < _best_diff2:
                        _best_diff2 = _min_diff
                        _best_dp_score2 = _match_score
                        _best_dp_key2 = _ck
                if _best_dp_key2:
                    _completed[_best_dp_key2]["score"] += _best_dp_score2
                    _label = f"{_hm_src}+兜底补全"
                    if _label not in _completed[_best_dp_key2]["sources"]:
                        _completed[_best_dp_key2]["sources"].append(_label)
                    _completed[_best_dp_key2]["confirmations"] += 1
                    logger.info("诊断 %s: 兜底匹配成功 %s -> %s", bugid, _hm, _best_dp_key2)
            # 重新选择最佳候选
            for _k, _v in _completed.items():
                if (_v["confirmations"] > _best_confirm or
                    (_v["confirmations"] == _best_confirm and _v["score"] > _best_score)):
                    _best_confirm = _v["confirmations"]
                    _best_score = _v["score"]
                    _best_time = _k + ":00" if len(_k) == 16 else _k
                    _best_sources = _v["sources"]
            logger.info("诊断 %s: 兜底后 best_time=%s, confirm=%d, score=%.1f", bugid,
                        _best_time or '(空)', _best_confirm, _best_score)
    # comment_time 用于显示：文本中提取到的所有时间（保持原始格式）
    _display_parts = []
    for _hm, _src in _text_time_only_hm:
        _display_parts.append(_hm)
    for _dp_dt, _dp_src, _dp_str in _date_providers:
        if _dp_src.startswith("文本:") and _dp_str not in _display_parts:
            _display_parts.append(_dp_str)
    comment_time = ", ".join(_display_parts[:3]) if _display_parts else ""
    # 用置信度最高的时间作为建议时间
    verify_status = ""
    suggested_time = ""
    vdetail = ""
    _bound_failed = False
    if _best_time:
        vdetail = f"多源置信度: {'+'.join(_best_sources)}={_best_score}分"
        _src_text = " ".join(str(s) for s in _best_sources)
        _bound = None
        if "视频" in _src_text:
            _bound = _video_upload_datetime(attachments)
        elif "图片" in _src_text:
            _bound = _attachment_upload_datetime(attachments, _IMAGE_SUFFIXES)
        elif "评论" in _src_text:
            _bound = _comment_upload
        _simple_confirmed = False
        _bound_failed = False
        if _bound or "视频" in _src_text or "图片" in _src_text or "评论" in _src_text:
            _confirmed, _confirm_note = _confirm_time_with_bound(
                _best_time, _bound, [dt for _, dt in (gm_times or [])])
            if _confirmed:
                suggested_time = _confirmed
                verify_status = "success"
                _best_time = _confirmed
                _simple_confirmed = True
                _note = _confirm_note or ("上传时间前1天修正后通过" if _bound else "确认通过")
                vdetail = f"{vdetail}；{_note}"
                logger.info("诊断 %s: 简化确认成功 %s（%s）", bugid, suggested_time, _note)
            else:
                _bound_failed = True
                _best_time = ""
        if _best_time and not _simple_confirmed:
            _bounded, _bound_note = _apply_diag_time_bounds(_best_time, video_time, attachments)
            if _bound_note:
                logger.info("诊断 %s: 建议时间约束: %s", bugid, _bound_note)
                vdetail = f"{vdetail}；{_bound_note}" if vdetail else _bound_note
            if _bounded:
                suggested_time = _bounded
                verify_status = "success" if _best_score >= 2.0 else "manual"
            else:
                _best_time = ""
        if verify_status == "success" and video_time and len(video_time) <= 8 and any("视频" in s for s in _best_sources):
            video_time = f"{video_time}（结合视频日期 → {suggested_time}）"
    if _bound_failed:
        category = "待人工排查"
        detail = _build_simple_detail(comment_time, video_time, img_time_str,
                                      "视频/图片/评论时间晚于上传时间，提前1天仍不通过")
        report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time)
        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                  "archive_files": [], "detail": detail, "main_entries": [],
                  "verify_status": "", "suggested_time": "", "report": report,
                  "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result, f"{bugid} 诊断完成：{category}")
    if verify_status == "success":
        category = "触发时间问题"
        # 根据置信度评分结果生成描述
        verify_desc = vdetail or "验证通过"
        detail = _build_simple_detail(comment_time, video_time, img_time_str, f"触发时间问题（{verify_desc}）")
        report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time, verify_status, suggested_time)
        _tc = _diag_time_check(issue, suggested_time or problem_time, gm_times, None, None,
                               video_time or "", current_time=problem_time)
        # 简化口径：不再用旧阈值（30s/300s/15min/60min）反向降级人工
        result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                   "archive_files": [], "detail": detail, "main_entries": [],
                   "verify_status": verify_status, "suggested_time": suggested_time,
                   "time_check": _tc, "report": report, "done_time": done_time}
        _save_diagnose_cache(bugid, result)
        return _ok(result, f"{bugid} 诊断完成：{category}（{verify_desc}）")
    # 置信度不足（仅单源提取到），进入 gmlogger 压缩包验证流程
    _check_diag_cancel(bugid)
    img_detail = ""
    # 筛选日志附件（gmlogger / .log / .txt）并按分卷分组
    gm_atts = [a for a in attachments
                if "gmlogger" in (a.get("filename", "") or "").lower()
                or (a.get("filename", "") or "").lower().endswith(".log")
                or (a.get("filename", "") or "").lower().endswith(".txt")]
    gm_groups = _group_gmlogger_attachments(gm_atts)
    num_groups = len(gm_groups)
    logger.info("诊断 %s: gmlogger 共 %d 组", bugid, num_groups)
    filtered_attachments = None  # None 表示使用全量附件
    if num_groups > 10:
        logger.info("诊断 %s: gmlogger 组数>10，尝试图片 OCR 提取触发时间", bugid)
        img_time_str, img_detail = _diag_extract_time_from_images(issue, headers, att_timeout, bugid)
        if img_time_str:
            logger.info("诊断 %s: 图片 OCR 提取到触发时间 %s (%s)", bugid, img_time_str, img_detail)
            # 筛选图片时间 ±15 分钟内的 gmlogger 组
            from src.clients.jira_client import _parse_filename_time
            img_dt = _ts_parse_datetime(img_time_str)
            if img_dt:
                matched_bases = set()
                for base, atts in gm_groups.items():
                    parsed = _parse_filename_time(base, "gmlogger")
                    if parsed and abs((parsed[1] - img_dt).total_seconds()) <= 900:  # 15分钟
                        matched_bases.add(base)
                if matched_bases:
                    logger.info("诊断 %s: 图片时间 ±15min 筛选后剩余 %d 组（原有 %d 组）", bugid, len(matched_bases), num_groups)
                    # 构建筛选后的附件列表（仅包含命中的 gmlogger 附件 + 其他附件）
                    matched_fnames = set()
                    for base in matched_bases:
                        for att in gm_groups[base]:
                            matched_fnames.add(att.get("filename", ""))
                    filtered_attachments = [a for a in attachments
                                            if a.get("filename", "") not in {att.get("filename", "") for att in gm_atts}
                                            or a.get("filename", "") in matched_fnames]
                else:
                    logger.info("诊断 %s: 图片时间 ±15min 未匹配任何 gmlogger 组，走全量解压", bugid)
        else:
            logger.info("诊断 %s: 图片 OCR 未提取到触发时间，走全量解压", bugid)
    # 3. 下载压缩包做权威比对（智能筛选或全量）
    _check_diag_cancel(bugid)
    probe_attachments = filtered_attachments if filtered_attachments is not None else attachments
    probe_label = f"仅 {len([a for a in probe_attachments if 'gmlogger' in (a.get('filename', '') or '').lower()])} 个 gmlogger 附件" if filtered_attachments else "全部"
    logger.info("诊断 %s: 开始下载 gmlogger 压缩包做权威比对（%s）", bugid, probe_label)
    gm_probe = _diag_gmlogger_main_times(probe_attachments, headers, att_timeout, bugid)
    logger.info("诊断 %s: gmlogger 内包探测结果=%s, main_times=%d", bugid, gm_probe.get("status"), len(gm_probe.get("main_times", [])))
    main_times = gm_probe.get("main_times", [])
    all_times = gm_probe.get("all_times", [])
    main_entries = gm_probe.get("main_entries", [])
    hit = [t for t in (main_times + all_times) if err_dt and abs((t[1] - err_dt).total_seconds()) <= 300]
    # 智能筛选未命中且非全量解压：回退到全量解压
    if not hit and filtered_attachments is not None:
        _check_diag_cancel(bugid)
        logger.info("诊断 %s: 智能筛选未命中，回退到全量 gmlogger 解压", bugid)
        gm_probe = _diag_gmlogger_main_times(attachments, headers, att_timeout, bugid)
        main_times = gm_probe.get("main_times", [])
        all_times = gm_probe.get("all_times", [])
        main_entries = gm_probe.get("main_entries", [])
        hit = [t for t in (main_times + all_times) if err_dt and abs((t[1] - err_dt).total_seconds()) <= 300]
    # 压缩包损坏检测：所有压缩包都探测失败时标记
    _archives_corrupted = _check_archives_corrupted(gm_probe, probe_attachments)
    if _archives_corrupted:
        logger.info("诊断 %s: 所有压缩包探测失败，标记为压缩包损坏", bugid)
    if hit:
        category = "解压问题"
        detail = _build_simple_detail(comment_time, video_time, img_time_str, f"解压问题（包内时间戳命中但日志为空）")
        verify_status, suggested_time = "", ""
    else:
        # —— 时间不匹配时先检查评论区是否有“问题重复”，有则直接跳过后续链路 ——
        _comments = jira_client.extract_comments(issue)
        _has_dup = any("问题重复" in str(c) for c in _comments)
        if _has_dup:
            category = "问题重复"
            detail = _build_simple_detail(comment_time, video_time, img_time_str, "问题重复（评论区标记）")
            report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time)
            result = {"bugid": bugid, "category": category, "problem_time": problem_time,
                       "archive_files": [], "detail": detail, "main_entries": [],
                       "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time}
            _save_diagnose_cache(bugid, result)
            return _ok(result, f"{bugid} 诊断完成：{category}")
        category = "触发时间问题"
        _no_ts = not main_times and not all_times
        # gmlogger 外层文件名时间仅做辅助，不用作“正常”判定依据
        # “正常”判定必须基于包内 main/.txt/.log/logcat 内容时间
        if _no_ts:
            # 包内没有任何时间戳：不能用“触发时间问题”下结论
            if gm_times:
                # 有 gmlogger 文件名时间但与问题时间不一致 → 触发时间问题，并给出参考时间
                _gm_best = min(gm_times, key=lambda kv: abs((kv[1] - err_dt).total_seconds())) if err_dt else gm_times[0]
                category = "触发时间问题"
                final_msg = "触发时间与 gmlogger 文件名时间不一致"
                verify_status, suggested_time = "manual", _gm_best[0]
            elif gm_probe.get("status") == "failed":
                _reason = str(gm_probe.get("reason") or "")
                # 只有“解压失败/格式损坏”才算解压问题；过大跳过、超时、下载失败属于无参考
                if any(k in _reason for k in ("解压失败", "损坏", "格式不支持", "无法识别")):
                    category = "解压问题"
                    final_msg = f"压缩包解压失败（{_reason}），无法验证触发时间"
                else:
                    category = "无参考"
                    final_msg = f"压缩包探测未完成（{_reason or '过大/超时'}），无法验证触发时间"
                verify_status, suggested_time = "manual", ""
            else:
                category = "无参考"
                final_msg = "包内未提取到内容时间戳，无法验证触发时间"
                verify_status, suggested_time = "manual", ""
        else:
            if main_times:
                final_msg = f"触发时间问题（包内时间戳与错误时间不匹配）"
            else:
                final_msg = f"触发时间问题（包内文件时间戳与错误时间不匹配）"
            if gm_probe.get("status") == "failed":
                final_msg += f"（内包探测失败）"
            elif main_entries:
                final_msg += f"（包内 main 文件：{', '.join(main_entries[:5])}）"
        # —— 仅“触发时间问题”需要用包内时间戳重新验证修正建议 ——
        _vid_extracted = ""
        vdetail = ""
        if category == "触发时间问题":
            _check_diag_cancel(bugid)
            verify_status, suggested_time, vdetail, _vid_extracted = _diag_verify_suggestion(issue, gm_times, [],
                                                                         main_times=main_times, all_times=all_times,
                                                                         headers=headers, att_timeout=att_timeout,
                                                                         video_time_hint=video_time or "")
            # 直接使用函数返回的视频提取时间（即使未通过验证也记录）
            if _vid_extracted:
                video_time = _vid_extracted
            # 视频时间优先：避免被包内“最近时间”覆盖（如 19:34 被 19:44 覆盖）
            if video_time:
                _vt_full = _fill_time_with_main_date(
                    video_time, main_times, list(all_times or []))
                if _vt_full and _vt_full != suggested_time:
                    suggested_time = _vt_full
                    verify_status = "corrected"
                    final_msg += "（采用视频时间）"
        # 触发时间问题必须有明确建议；没有时用最近的包内/gmlogger 时间兜底
        if category == "触发时间问题" and not suggested_time:
            _pool = [t for _s, t in (main_times + all_times)]
            if _pool and err_dt:
                suggested_time = min(_pool, key=lambda t: abs((t - err_dt).total_seconds())).strftime("%Y-%m-%d %H:%M:%S")
                verify_status = "corrected"
                final_msg += "（已给出最近日志时间）"
        # 硬约束：建议时间必须早于当前时间；视频拼凑时间必须早于视频上传时间
        _bounded, _bound_note = _apply_diag_time_bounds(suggested_time, video_time, attachments)
        if _bound_note:
            logger.info("诊断 %s: 最终建议时间约束: %s", bugid, _bound_note)
            final_msg += f"（{_bound_note}）"
            suggested_time = _bounded
            if not suggested_time:
                if verify_status in ("success", "corrected"):
                    verify_status = "manual"
                # “正常”类保留原问题时间（它通常就是表格里的正常时间）
                if category == "正常":
                    _pd = _ts_parse_datetime(problem_time)
                    if _pd and _pd < datetime.now():
                        suggested_time = problem_time
                        verify_status = "success"
        # 方向敏感判定：晚于抓包 >300s 判不可用；早于抓包 <=15min 属正常
        time_check = _diag_time_check(issue, suggested_time or problem_time, gm_times, main_times, all_times,
                                      video_time or "", current_time=problem_time)
        if time_check["status"] == "不可用" and verify_status == "success":
            verify_status = "manual"
            vdetail = f"{vdetail}（时间方向异常，需人工确认）" if vdetail else "时间方向异常，需人工确认"
        elif time_check["status"] == "正常" and verify_status == "manual":
            verify_status = "success"
            vdetail = f"{vdetail}（方向判定正常：与抓包差 {time_check['delta_sec']} 秒）" if vdetail else "方向判定正常"
        # 规则能定论的不再交人工：有建议且方向正常 → corrected；无参考/解压问题属信息类
        if verify_status == "manual":
            if category == "触发时间问题" and suggested_time and time_check.get("status") == "正常":
                verify_status = "corrected"
                vdetail = f"{vdetail}（规则自动确认建议时间）" if vdetail else "规则自动确认建议时间"
            elif category in ("无参考", "解压问题") and not suggested_time:
                verify_status = ""
                vdetail = f"{vdetail}（无参考/解压问题，无需人工改时间）" if vdetail else "无参考/解压问题，无需人工改时间"
        if not comment_time:
            try:
                comment_time = jira_client.extract_latest_comment_time(issue) or ""
            except Exception:
                comment_time = ""
        # 视频/图片/评论区都没有时间：归“无时间信息”，不要再用“无参考”
        if category == "无参考" and not (video_time or img_time_str or comment_time):
            category = "无时间信息"
            verify_status = ""
            suggested_time = ""
            final_msg = "视频/图片/评论区均无时间信息"
        detail = _build_simple_detail(comment_time, video_time, img_time_str, final_msg)
    # 压缩包损坏备注：所有压缩包探测失败时追加
    if _archives_corrupted:
        detail = (detail + "；压缩包损坏").strip()
    # 兜底标签：最终建议时间直接取自 gmlogger/压缩包文件名时，标记出来便于后续排查
    fallback_tag = ""
    if suggested_time and gm_times:
        _sug_key = str(suggested_time)[:19].replace("T", " ")
        for _gm_name, _gm_dt in gm_times:
            if str(_gm_name)[:19].replace("T", " ") == _sug_key:
                fallback_tag = "压缩包文件名"
                break
    if not fallback_tag and suggested_time and not _vid_from_content and video_time:
        fallback_tag = "附件名"
    if fallback_tag:
        detail = (detail + f"（兜底标签：{fallback_tag}）").strip()
    report = _generate_troubleshoot_report(bugid, category, err_msg, detail, problem_time, verify_status, suggested_time, archive_results)
    result = {"bugid": bugid, "category": category, "problem_time": problem_time,
               "archive_files": archive_results, "detail": detail, "main_entries": main_entries,
               "verify_status": verify_status, "suggested_time": suggested_time,
               "fallback_tag": fallback_tag,
               "time_check": locals().get("time_check"), "report": report, "done_time": done_time}
    _save_diagnose_cache(bugid, result)
    logger.info("诊断 %s: 最终分类=%s, verify_status=%s", bugid, category, verify_status or "N/A")
    return _ok(result, f"{bugid} 诊断完成：{category}")


def _parse_bugids(raw: str) -> list:
    """解析 bugid 输入：支持分号、逗号、中英文逗号分隔，最多 30 个"""
    raw = raw.replace("，", ",").replace(";", ",")
    return [b.strip() for b in raw.split(",") if b.strip()][:30]


def _bot_compare_pc_online() -> dict:
    """机器人用：对比PC成功 vs 线上成功，返回差集结果（复用 online_followup_compare 核心逻辑）"""
    from src.clients import feishu_client
    cfg = load_config().get("feishu_bitable", {})
    app_token = cfg.get("app_token", "")
    table_id = cfg.get("table_id", "")
    if not app_token or not table_id:
        raise ValueError("多维表格 app_token/table_id 未配置")
    records = feishu_client.list_bitable_records(app_token, table_id)
    pc_success = {}
    online_success = {}
    online_all = {}
    for rec in records:
        fields = rec.get("fields", {})
        jira_no = _bitable_text(fields.get(cfg.get("bugid_field", "jira号"), ""))
        if not jira_no:
            continue
        result_status = _bitable_text(fields.get("分析结果", ""))
        source = _bitable_text(fields.get("触发来源", ""))
        entry = {
            "jira号": jira_no, "分析结果": result_status, "触发来源": source,
            "分析开始时间": _bitable_text(fields.get("分析开始时间", "")),
            "触发时间": _bitable_text(fields.get("分析问题时间", "")),
            "错误信息": _bitable_text(fields.get("错误信息", "")),
        }
        if result_status == "成功":
            if source == "jira_analyze":
                pc_success[jira_no] = entry
            elif source in ("parseFullTicket", "feishu_bot"):
                online_success[jira_no] = entry
        if source in ("parseFullTicket", "feishu_bot"):
            online_all.setdefault(jira_no, []).append(entry)
    pc_keys = set(pc_success.keys())
    online_ok_keys = set(online_success.keys())
    diff_keys = pc_keys - online_ok_keys
    diff_records = []
    for k in sorted(diff_keys):
        pc_entry = pc_success[k]
        online_recs = online_all.get(k, [])
        online_failed = [r for r in online_recs if r["分析结果"] != "成功"]
        if online_failed:
            status = "线上失败"
            err = online_failed[-1]["错误信息"][:100]
        else:
            status = "线上未执行"
            err = ""
        diff_records.append({
            "jira号": k, "pc分析开始时间": pc_entry["分析开始时间"],
            "触发时间": pc_entry["触发时间"],
            "线上状态": status, "线上错误信息": err,
        })
    return {
        "pc_success_count": len(pc_success),
        "online_success_count": len(online_success),
        "diff_count": len(diff_records),
        "diff_records": diff_records,
    }


def _bot_run_11_1_continuous(chat_id: str, diff_records: list, batch_size: int,
                             interval_min: int, total_rounds: int):
    """11.1 持续执行：将差集记录分批在线上执行，第一轮输出结论，后续轮次静默"""
    import time as _time
    from src.clients import feishu_client
    from src.clients.base import http_post
    _reset_cancel_event(chat_id)
    try:
        _batch_id = _next_prod_batch_id()  # 11.1 始终线上模式
        all_bugids = [r["jira号"] for r in diff_records if r.get("jira号")]
        if not all_bugids:
            feishu_client.send_bot_message(chat_id, "差集无可执行的 Jira 号")
            return
        # 提取触发时间（从差集记录中获取）
        trigger_times = {}
        for r in diff_records:
            tt = r.get("触发时间", "").strip()
            if tt:
                trigger_times[r["jira号"]] = tt
        # 缺少触发时间的，尝试从云端缓存获取
        missing = [b for b in all_bugids if b not in trigger_times]
        if missing:
            cloud_times, _ = _load_cloud_trigger_cache()
            for b in missing:
                if b in cloud_times:
                    trigger_times[b] = cloud_times[b]
        run_bugids = [b for b in all_bugids if b in trigger_times]
        feishu_client.send_bot_message(chat_id,
            f"差集 {len(all_bugids)} 条，{len(run_bugids)} 条有触发时间")
        done_total = 0
        total_success = 0
        total_fail = 0
        for round_num in range(1, total_rounds + 1):
            if _is_cancelled(chat_id):
                break
            undone = run_bugids[done_total:]
            if not undone:
                break
            batch = undone[:batch_size]
            # 执行本轮
            success = 0
            for bugid in batch:
                if _is_cancelled(chat_id):
                    break
                exec_time = trigger_times.get(bugid, "")
                try:
                    payload = _build_prod_ai_payload(bugid, exec_time, batch_id=_batch_id)
                    resp = http_post(_get_prod_ai_url(), payload, timeout=15)
                    resp_code = resp.get("code") if isinstance(resp, dict) else None
                    if resp_code in (200, 0, "200"):
                        success += 1
                except Exception:
                    pass
            done_total += len(batch)
            total_success += success
            total_fail += len(batch) - success
            # 第一轮输出结论，后续轮次静默
            if round_num == 1:
                feishu_client.send_bot_message(chat_id,
                    f"[1/{total_rounds}] 第一轮执行完成: 成功 {success}/{len(batch)}\n"
                    f"累计: 成功 {total_success}，失败 {total_fail}")
            if round_num < total_rounds and done_total < len(run_bugids):
                if not _is_cancelled(chat_id):
                    for _ in range(interval_min * 60):
                        if _is_cancelled(chat_id):
                            break
                        _time.sleep(1)
        # 最终输出总结
        if not _is_cancelled(chat_id):
            feishu_client.send_bot_message(chat_id,
                f"11.1 执行完成\n总计执行 {done_total} 条\n成功 {total_success}，失败 {total_fail}")
        else:
            feishu_client.send_bot_message(chat_id,
                f"11.1 已中断（完成 {done_total} 条，成功 {total_success}）")
    except Exception as e:
        logger.error("11.1 持续执行失败: %s", e)
        feishu_client.send_bot_message(chat_id, f"11.1 执行异常: {str(e)[:200]}")
    finally:
        _clear_running_task(chat_id)


def _fetch_ai_logs(name: str = "all", limit: int = 5000) -> list:
    """从AI日志分析服务读取日志内容"""
    import json, urllib.request
    url = f"{_AI_LOG_SERVICE_URL}/api/logs?name={name}&start_line=1&limit={min(limit, 5000)}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            # 兼容多种返回格式
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return data.get("logs") or data.get("data") or data.get("lines") or []
            return []
    except Exception as e:
        logger.error("读取AI日志失败: %s", e)
        raise

