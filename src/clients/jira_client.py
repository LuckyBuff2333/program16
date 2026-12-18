"""Jira RESTAPI 客户端：根据 bugid 提取报错原因与评论区评论

mock 模式下直接从本地测试数据表（bug_test_data.csv）读取评论与根因，
不再使用硬编码兜底数据。
"""
import re
from datetime import datetime, timedelta

from src.clients.ai_log_client import _load_testdata_row
from src.clients.base import http_get
from src.config import load_config, setup_logger
# 归一化逻辑抽取为公共工具，供文本提取路径与 OCR 提取路径共享；
# 以原名别名导入，保持本模块内所有调用点（_normalize_datetime_text）向后兼容
from src.core.text_utils import normalize_datetime_text as _normalize_datetime_text

logger = setup_logger("jira")



def _build_mock_response(bugid: str) -> dict:
    """构造 mock Jira 响应：从测试数据表读取根因与评论

    bugid 含 FAIL 时返回与 AI 报告不一致的根因，用于验证比对失败分支。
    bugid 含 OPEN 时返回未关闭状态，用于验证状态过滤。
    """
    if "FAIL" in bugid.upper():
        # 失败分支：根因与 AI 报告不一致，评论为空
        return {
            "key": bugid,
            "fields": {
                "description": "线上服务报错，原因：数据库连接池耗尽导致服务超时",
                "status": {"name": "Closed"},
            },
            "comments": [],
        }
    # OPEN 分支：模拟未关闭状态
    status_name = "Open" if "OPEN" in bugid.upper() else "Closed"
    # 从测试数据表读取
    testdata_row = _load_testdata_row(bugid)
    if testdata_row:
        root_cause = testdata_row["根因分析"]
        comments = [c.strip() for c in testdata_row["评论"].split("|") if c.strip()]
    else:
        root_cause = ""
        comments = []
    return {
        "key": bugid,
        "fields": {
            "description": f"线上服务报错，原因：{root_cause}",
            "status": {"name": status_name},
        },
        "comments": comments,
    }


def fetch_issue(bugid: str) -> dict:
    """根据 bugid 调用 Jira RESTAPI，返回 issue 信息（只读操作，429 时自动重试）"""
    cfg = load_config()["jira_api"]
    if cfg.get("mock", False):
        logger.info("[mock] 获取 Jira 信息: bugid=%s", bugid)
        return _build_mock_response(bugid)
    # 构造认证参数：支持 Bearer Token / Basic Auth
    headers = {}
    auth = None
    token = cfg.get("token", "")
    if token:
        auth_type = cfg.get("auth_type", "bearer").lower()
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif cfg.get("username"):
            auth = (cfg["username"], token)
    url = f"{cfg['url']}/{bugid}"
    logger.info("调用 Jira RESTAPI (GET): %s", url)
    # expand=comment,names 确保返回评论区数据 + 字段显示名映射，否则 Jira API 默认不包含
    # 429 限流重试：读取 Retry-After 响应头，无则指数退避（30s → 60s → 120s）
    import httpx
    max_retries = 5
    for attempt in range(max_retries):
        try:
            return http_get(url, params={"expand": "comment,names"}, timeout=cfg.get("timeout", 30), auth=auth, headers=headers)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429 and attempt < max_retries - 1:
                resp_headers = dict(e.response.headers)
                retry_after = e.response.headers.get("retry-after", "")
                x_ratelimit = e.response.headers.get("x-ratelimit-reset", "")
                # 优先使用服务器返回的 Retry-After 秒数，否则指数退避
                if retry_after.isdigit():
                    wait = int(retry_after) + 2
                else:
                    wait = 30 * (2 ** attempt)
                logger.warning("Jira 429 限流，%ds 后重试 (%d/%d): %s | headers: retry-after=%s, x-ratelimit-reset=%s",
                               wait, attempt + 1, max_retries, bugid, retry_after or 'N/A', x_ratelimit or 'N/A')
                import time; time.sleep(wait)
            else:
                raise


def search_issues(jql: str, max_results: int = 500, fields: str = "summary,status,created") -> list:
    """通过 JQL 搜索 Jira issue，支持自动分页（突破单次 1000 条限制）

    :param jql: JQL 查询语句
    :param max_results: 最大返回数量
    :param fields: 需要返回的字段（逗号分隔）
    :return: issue 列表，每项含 key 和 fields
    """
    cfg = load_config()["jira_api"]
    if cfg.get("mock", False):
        logger.info("[mock] JQL 搜索: %s", jql)
        return []
    headers = {}
    auth = None
    token = cfg.get("token", "")
    if token:
        auth_type = cfg.get("auth_type", "bearer").lower()
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif cfg.get("username"):
            auth = (cfg["username"], token)
    search_url = cfg["url"].rsplit("/issue", 1)[0] + "/search"
    # Jira 服务器的 startOfWeek()/startOfDay() 按服务器时区/周起始日计算，
    # 在周日凌晨会得到 0 条；国内按周一为周起点显式换算，保证“本周”符合预期。
    try:
        from datetime import date as _date, timedelta as _td
        _today = _date.today()
        _monday = _today - _td(days=_today.weekday())
        if "startOfWeek()" in jql:
            jql = jql.replace("startOfWeek()", f'"{_monday.isoformat()}"')
            logger.info("JQL startOfWeek 换算为 %s", _monday.isoformat())
        if "startOfDay()" in jql:
            jql = jql.replace("startOfDay()", f'"{_today.isoformat()}"')
    except Exception:
        pass
    logger.info("JQL 搜索: %s (max=%d)", search_url, max_results)
    all_issues = []
    start_at = 0
    page_size = min(max_results, 1000)  # Jira 单次上限 1000
    while len(all_issues) < max_results:
        result = http_get(search_url, params={"jql": jql, "maxResults": page_size,
                                              "startAt": start_at, "fields": fields},
                          timeout=cfg.get("timeout", 30), auth=auth, headers=headers)
        issues = result.get("issues", [])
        if not issues:
            break
        all_issues.extend(issues)
        total = result.get("total", 0)
        logger.info("JQL 分页: 已获取 %d/%d 条", len(all_issues), total)
        if len(all_issues) >= total or len(issues) < page_size:
            break
        start_at += len(issues)
    return all_issues[:max_results]


def extract_error_cause(issue: dict) -> str:
    """从 issue 中提取报错原因（description 字段）"""
    return (issue.get("fields") or {}).get("description") or ""


def extract_status(issue: dict) -> str:
    """从 issue 中提取状态字段（fields.status.name）"""
    status = (issue.get("fields") or {}).get("status") or {}
    return (status.get("name") or "").strip()


def extract_rootcause(issue: dict) -> str:
    """从 issue 中提取 rootcause 字段

    优先取配置中指定的自定义字段，回退尝试常见字段名。
    根因字段为空时返回空字符串（不回退 description，避免误读测试时间等非根因内容）。
    """
    fields = issue.get("fields") or {}
    # 1. 优先取配置中指定的自定义字段名
    cfg = load_config().get("jira_api", {})
    custom_field = cfg.get("root_cause_field", "")
    if custom_field:
        val = fields.get(custom_field)
        if val:
            return _parse_rootcause_value(val)
    # 2. 尝试常见字段名
    for key in ("rootcause", "rootCause", "Root Cause"):
        val = fields.get(key)
        if val:
            return _parse_rootcause_value(val)
    # 3. 根因字段为空，返回空字符串（不再回退 description）
    return ""


def _parse_rootcause_value(val) -> str:
    """解析根因字段值：处理字符串和对象两种格式"""
    if isinstance(val, dict):
        val = val.get("value") or val.get("name") or str(val)
    text = str(val).strip()
    # 去除常见前缀如 "RootCause:item"
    import re
    text = re.sub(r"^RootCause\s*[:\uff1a]\s*(item)?\s*", "", text, flags=re.IGNORECASE)
    return text.strip()


def extract_comments(issue: dict) -> list:
    """从 issue 中提取评论区评论列表（按时间正序）

    兼容两种格式：
    - mock 归一化格式：顶层 comments 列表
    - 原始 Jira 响应：fields.comment.comments 嵌套结构
    """
    # 优先取归一化的顶层 comments（mock 格式，已排序）
    comments = issue.get("comments")
    if comments:
        return comments
    # 回退：从 fields.comment.comments 提取（真实 Jira 格式）
    fields = issue.get("fields") or {}
    comment_obj = fields.get("comment") or {}
    raw_comments = comment_obj.get("comments") or []
    # 按创建时间正序排序（Jira 返回顺序不一定保证）
    raw_comments.sort(key=lambda c: c.get("created", ""))
    # 提取每条评论的 body 文本
    result = []
    for c in raw_comments:
        body = c.get("body") or ""
        # Jira Cloud 可能返回 ADF 格式（dict），转换为纯文本
        if isinstance(body, dict):
            body = _extract_adf_text(body)
        if body.strip():
            result.append(body.strip())
    return result


def _extract_adf_text(adf: dict) -> str:
    """从 Jira ADF (Atlassian Document Format) 中提取纯文本"""
    texts = []
    for node in adf.get("content", []):
        for child in node.get("content", []):
            if child.get("type") == "text":
                texts.append(child.get("text", ""))
    return "\n".join(texts)


# 时间戳正则：完整格式 YYYY-MM-DD HH:MM:SS 和 无年份格式 MM-DD HH:MM:SS（可带毫秒）
_TIMESTAMP_FULL_RE = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})")
_TIMESTAMP_SHORT_RE = re.compile(r"(?<!\d)(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:\.\d+)?")
# 斜杠日期格式：YYYY/M/D HH:MM 或 YYYY/MM/DD HH:MM:SS（月/日支持单位数）
_TIMESTAMP_SLASH_RE = re.compile(r"(\d{4}/\d{1,2}/\d{1,2}\s+\d{2}[:.]\d{2}(?::\d{2})?)")
# 点分隔日期格式：YYYY.M.D HH:MM 或 YYYY.M.DD HH:MM:SS（月/日支持单位数，如 2026.8.28 14:50）
_TIMESTAMP_DOT_RE = re.compile(r"(\d{4}\.\d{1,2}\.\d{1,2}\s+\d{2}:\d{2}(?::\d{2})?)")
# 时分在前、日期在后格式：HH:MM(:SS) YYYY[-/.]M[-/.]D（如 "15:14 2026/12/17"、"15：14 2026/12/17"）
_TIMESTAMP_TIME_FIRST_RE = re.compile(
    r"(\d{1,2}:\d{2}(?::\d{2})?)"      # 组1：时分（秒可选）
    r"[\s,，、]+"                        # 分隔符：空白/逗号/顿号（至少一个）
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})"  # 组2：日期 YYYY[-/.]M[-/.]D
)
# ISO 8601 格式：YYYY-MM-DDTHH:MM:SS（可带毫秒和时区，捕获时区用于转换）
_TIMESTAMP_ISO_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?([+\-]\d{2}:\d{2})?(Z?)")
# UTC+8 时区偏移量（用于将 UTC 时间转换为本地时间）
_UTC8_OFFSET = timedelta(hours=8)

# 紧凑日期格式：前缀+YYYYMMDD_HHMM（如 HMI:20240708_1556）
_TIMESTAMP_HMI_RE = re.compile(r"[A-Za-z]+:(20\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})")
# 独立时间格式：HH:MM 或 HH:MM:SS（无日期，如 "8:44" 或 "08:44:30"，需在标题/描述末尾或紧跟中文上下文）
_TIMESTAMP_TIME_ONLY_RE = re.compile(r"(?<![\d/:\-.])"  # 前面不是数字/斜杠/冒号/横杠/点
                                      r"(\d{1,2}:\d{2}(?::\d{2})?)"  # 捕获 HH:MM 或 HH:MM:SS
                                      r"(?![\d/:\-.])")  # 后面不是数字/斜杠/冒号/横杠/点
# 附件文件名时间正则
_GMLOGGER_RE = re.compile(r"gmlogger[_\-](\d{4})[_\-](\d{1,2})[_\-](\d{1,2})[_\-](\d{1,2})[_\-](\d{1,2})(?:[_\-](\d{1,2}))?")
_US_DATE_RE = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{4})\s+(\d{1,2})-(\d{1,2})(?:-(\d{1,2}))?\s*(am|pm)?", re.IGNORECASE)
_COMPACT_RE = re.compile(r"(20\d{2})[\-_.]?(\d{2})[\-_.]?(\d{2})[\-_./T ]?(\d{2})[\-_: .]?(\d{2})(?:[\-_: .]?(\d{2}))?")  # YYYY[sep]MM[sep]DD[sep]HH[sep]MM[SS]，支持 -_./T 等分隔符


# _normalize_datetime_text 已抽取至 src.core.text_utils.normalize_datetime_text（公共工具）
# 顶部以别名导入，函数逻辑与行为保持不变，OCR 与文本两条路径共享同一实现


# 附件分类后缀
_ARCHIVE_SUFFIXES = (".7z", ".zip", ".rar", ".gz", ".tar", ".z001", ".001")
_MEDIA_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".mp4", ".avi", ".mov", ".mkv")


def _is_valid_date(year: int, month: int, day: int) -> bool:
    """校验日期是否符合公历逻辑（如 2 月 31 日、4 月 31 日等无效日期返回 False）"""
    # 允许 1970：部分控制器 RTC 未同步时日志就是 1970-01-01 08:00:xx，
    # 这类 Jira 的正确时间就是 1970，不能当无效日期丢弃。
    if not (1970 <= year <= 2030):
        return False
    if not (1 <= month <= 12):
        return False
    # 每月最大天数
    max_days = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28,
                31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return 1 <= day <= max_days[month - 1]


def _parse_datetime_string(text: str) -> tuple:
    """尝试多种格式解析日期时间字符串，返回 (标准化时间字符串, datetime) 或 None

    支持格式：YYYY-MM-DD HH:MM:SS, YYYY/MM/DD HH:MM, YYYY/MM/DD HH:MM:SS,
               YYYY-MM-DDTHH:MM:SS, YYYY-MM-DD HH:MM,
               HH:MM(:SS) YYYY[-/.]M[-/.]D（时分在前、日期在后）
    """
    text = _normalize_datetime_text(text.strip())
    # 兼容 2026/10/28 16.29 这种“点分”时分
    text = re.sub(r"(\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2})\.(\d{2})", r"\1:\2", text)
    # YYYY-MM-DD HH:MM:SS
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            ts = datetime.strptime(text[:len("2025-04-15 19:07:30")], fmt)
            if _is_valid_date(ts.year, ts.month, ts.day):
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
        except (ValueError, IndexError):
            continue
    # 正则提取 YYYY/MM/DD HH:MM 格式
    m = _TIMESTAMP_SLASH_RE.search(text)
    if m:
        raw = m.group(1)
        for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                ts = datetime.strptime(raw, fmt)
                if _is_valid_date(ts.year, ts.month, ts.day):
                    return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
            except ValueError:
                continue
    # 正则提取 YYYY.M.D HH:MM 格式
    m = _TIMESTAMP_DOT_RE.search(text)
    if m:
        raw = m.group(1)
        for fmt in ("%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M"):
            try:
                ts = datetime.strptime(raw, fmt)
                if _is_valid_date(ts.year, ts.month, ts.day):
                    return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
            except ValueError:
                continue
    # 正则提取「时分在前、日期在后」格式 HH:MM(:SS) YYYY[-/.]M[-/.]D
    m = _TIMESTAMP_TIME_FIRST_RE.search(text)
    if m:
        dm = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", m.group(2))
        tm = re.match(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", m.group(1))
        if dm and tm:
            y, mo, d = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
            h, mi = int(tm.group(1)), int(tm.group(2))
            s = int(tm.group(3) or 0)
            if h <= 23 and mi <= 59 and s <= 59 and _is_valid_date(y, mo, d):
                ts = datetime(y, mo, d, h, mi, s)
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
    return None


def _extract_from_custom_fields(issue: dict) -> str:
    """从 Jira issue 自定义字段中提取触发时间

    仅从以下指定字段提取：
    1. Operation Schedule（排期时间）
    2. Unit Test 中的 time stamp 值
    3. Initial Setting 中的 log time 值（最低优先级）
    """
    fields = issue.get("fields") or {}
    names = issue.get("names") or {}
    _SKIP_FIELDS = {"comment", "attachment", "description", "summary", "status", "issuetype",
                    "project", "assignee", "reporter", "creator", "priority", "labels",
                    "fixVersions", "versions", "components", "resolution", "watches", "votes"}
    # 构建 field_id -> display_name 映射
    id_to_name = {}
    for fid, fname in names.items():
        if fid not in _SKIP_FIELDS:
            id_to_name[fid] = str(fname)
    # 收集目标字段
    schedule_fields = []  # Operation Schedule
    unittest_fields = []  # Unit Test (提取其中的 time stamp)
    initial_fields = []  # Initial Setting (提取其中的 log time)
    operation_fields = []  # 操作顺序 / 执行结果（兆底提取）
    for fid, value in fields.items():
        if fid in _SKIP_FIELDS or value is None:
            continue
        name = id_to_name.get(fid, fid).lower()
        if "operation schedule" in name or "schedule" in name and "operation" in name:
            schedule_fields.append((fid, value, id_to_name.get(fid, fid)))
        elif "unit test" in name or "unittest" in name:
            unittest_fields.append((fid, value, id_to_name.get(fid, fid)))
        elif "initial setting" in name or "初始设定" in name:
            initial_fields.append((fid, value, id_to_name.get(fid, fid)))
        elif "操作顺序" in name or "operation sequence" in name or "执行结果" in name or "actual result" in name:
            operation_fields.append((fid, value, id_to_name.get(fid, fid)))
    # 优先 Operation Schedule
    for fid, value, name in schedule_fields:
        text = str(value).strip()
        if not text or text.lower() in ("none", "null", ""):
            continue
        parsed = _parse_datetime_string(text)
        if parsed:
            logger.info("从自定义字段[%s/%s]提取到时间: %s", fid, name, parsed[0])
            return parsed[0]
        for regex, fmt in [(_TIMESTAMP_FULL_RE, "%Y-%m-%d %H:%M:%S"),
                           (_TIMESTAMP_SLASH_RE, None)]:
            for m in regex.finditer(text):
                raw = m.group(1) if m.lastindex else m.group(0)
                p = _parse_datetime_string(raw) if fmt is None else None
                if p:
                    logger.info("从字段[%s/%s]文本提取到时间: %s", fid, name, p[0])
                    return p[0]
                if fmt:
                    try:
                        ts = datetime.strptime(raw, fmt)
                        if _is_valid_date(ts.year, ts.month, ts.day):
                            logger.info("从字段[%s/%s]文本提取到时间: %s", fid, name, ts.strftime(fmt))
                            return ts.strftime(fmt)
                    except ValueError:
                        continue
    # 其次 Unit Test 中的 time stamp
    for fid, value, name in unittest_fields:
        text = str(value).strip()
        if not text or text.lower() in ("none", "null", ""):
            continue
        # 优先查找 time stamp / timestamp 相关行
        for line in text.split("\n"):
            line_lower = line.lower()
            if "time stamp" in line_lower or "timestamp" in line_lower:
                parsed = _parse_datetime_string(line)
                if parsed:
                    logger.info("从字段[%s/%s] time stamp 提取到时间: %s", fid, name, parsed[0])
                    return parsed[0]
                for regex, fmt in [(_TIMESTAMP_FULL_RE, "%Y-%m-%d %H:%M:%S"),
                                   (_TIMESTAMP_SLASH_RE, None)]:
                    for m in regex.finditer(line):
                        raw = m.group(1) if m.lastindex else m.group(0)
                        p = _parse_datetime_string(raw) if fmt is None else None
                        if p:
                            logger.info("从字段[%s/%s] time stamp 提取到时间: %s", fid, name, p[0])
                            return p[0]
                        if fmt:
                            try:
                                ts = datetime.strptime(raw, fmt)
                                if _is_valid_date(ts.year, ts.month, ts.day):
                                    logger.info("从字段[%s/%s] time stamp 提取到时间: %s", fid, name, ts.strftime(fmt))
                                    return ts.strftime(fmt)
                            except ValueError:
                                continue
        # 没有 time stamp 行，从整个字段值中提取第一个有效时间
        parsed = _parse_datetime_string(text)
        if parsed:
            logger.info("从自定义字段[%s/%s]提取到时间: %s", fid, name, parsed[0])
            return parsed[0]
    # 最后 Initial Setting 中的 log time / Time
    for fid, value, name in initial_fields:
        text = str(value).strip()
        if not text or text.lower() in ("none", "null", ""):
            continue
        # 标准化破折号分隔符和冒号空格（如 2026/08/31——14: 57 → 2026/08/31 14:57）
        text = _normalize_datetime_text(text)
        for line in text.split("\n"):
            line_lower = line.lower().strip()
            if "log time" in line_lower or line_lower.startswith("time:") or line_lower.startswith("time "):
                parsed = _parse_datetime_string(line)
                if parsed:
                    logger.info("从字段[%s/%s] Initial Setting time 提取到时间: %s", fid, name, parsed[0])
                    return parsed[0]
                for regex, fmt in [(_TIMESTAMP_FULL_RE, "%Y-%m-%d %H:%M:%S"),
                                   (_TIMESTAMP_SLASH_RE, None)]:
                    for m in regex.finditer(line):
                        raw = m.group(1) if m.lastindex else m.group(0)
                        p = _parse_datetime_string(raw) if fmt is None else None
                        if p:
                            logger.info("从字段[%s/%s] Initial Setting time 提取到时间: %s", fid, name, p[0])
                            return p[0]
                        if fmt:
                            try:
                                ts = datetime.strptime(raw, fmt)
                                if _is_valid_date(ts.year, ts.month, ts.day):
                                    logger.info("从字段[%s/%s] Initial Setting time 提取到时间: %s", fid, name, ts.strftime(fmt))
                                    return ts.strftime(fmt)
                            except ValueError:
                                continue
        # 关键词行未找到时间，对整个 Initial Setting 字段做全量时间提取（兆底 Vehicle Calibration 等子字段中的时间）
        for regex, fmt in [(_TIMESTAMP_FULL_RE, "%Y-%m-%d %H:%M:%S"),
                           (_TIMESTAMP_SLASH_RE, None)]:
            for m in regex.finditer(text):
                raw = m.group(1) if m.lastindex else m.group(0)
                p = _parse_datetime_string(raw) if fmt is None else None
                if p:
                    logger.info("从字段[%s/%s] Initial Setting 全量提取到时间: %s", fid, name, p[0])
                    return p[0]
                if fmt:
                    try:
                        ts = datetime.strptime(raw, fmt)
                        if _is_valid_date(ts.year, ts.month, ts.day):
                            logger.info("从字段[%s/%s] Initial Setting 全量提取到时间: %s", fid, name, ts.strftime(fmt))
                            return ts.strftime(fmt)
                    except ValueError:
                        continue
        # 短格式 MM/DD HH:MM（无年份，从 issue 创建日期推断年份，支持分号分隔符）
        _SHORT_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})\s+(\d{1,2})[:;]\s*(\d{2})(?::(\d{2}))?")
        for m in _SHORT_DATE_RE.finditer(text):
            try:
                mo, d, hh, mm = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                ss = int(m.group(5)) if m.group(5) else 0
                if not (1 <= mo <= 12 and 1 <= d <= 31 and 0 <= hh <= 23 and 0 <= mm <= 59):
                    continue
                # 从 Jira issue 创建时间推断年份
                created_yr = ((issue.get("fields") or {}).get("created") or "")[:4]
                fallback_year = int(created_yr) if created_yr.isdigit() else datetime.now().year
                ts = datetime(fallback_year, mo, d, hh, mm, ss)
                result = ts.strftime("%Y-%m-%d %H:%M:%S")
                logger.info("从字段[%s/%s] Initial Setting 短格式提取到时间: %s", fid, name, result)
                return result
            except (ValueError, TypeError):
                continue
        # 仅有时间 HH:MM（无日期，从 issue 创建日期推断日期，支持分号分隔符）
        _TIME_ONLY_RE = re.compile(r"(?<!\d)(\d{1,2})[:;]\s*(\d{2})(?::(\d{2}))?(?!\d)")
        for m in _TIME_ONLY_RE.finditer(text):
            try:
                hh, mm = int(m.group(1)), int(m.group(2))
                ss = int(m.group(3)) if m.group(3) else 0
                if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
                    continue
                # 从 Jira issue 创建时间推断日期
                created_date = ((issue.get("fields") or {}).get("created") or "")[:10]
                if created_date and len(created_date) == 10:
                    yr, mo, d = int(created_date[:4]), int(created_date[5:7]), int(created_date[8:10])
                    if _is_valid_date(yr, mo, d):
                        ts = datetime(yr, mo, d, hh, mm, ss)
                        result = ts.strftime("%Y-%m-%d %H:%M:%S")
                        logger.info("从字段[%s/%s] Initial Setting 时间-only提取到时间: %s", fid, name, result)
                        return result
            except (ValueError, TypeError):
                continue
    # 兆底：操作顺序 / 执行结果字段中的时间
    # 支持短格式 M/D HH:MM（无年份，从 issue 创建日期推断年份），支持分号分隔符
    _SHORT_TIME_RE = re.compile(r"(\d{1,2})/(\d{1,2})\s+(\d{1,2})[:;]\s*(\d{2})(?::(\d{2}))?")
    created = ((issue.get("fields") or {}).get("created") or "")[:4]
    fallback_year = int(created) if created.isdigit() else datetime.now().year
    for fid, value, name in operation_fields:
        text = str(value).strip()
        if not text or text.lower() in ("none", "null", ""):
            continue
        # 先尝试完整格式
        for regex, fmt in [(_TIMESTAMP_FULL_RE, "%Y-%m-%d %H:%M:%S"),
                           (_TIMESTAMP_SLASH_RE, None)]:
            for m in regex.finditer(text):
                raw = m.group(1) if m.lastindex else m.group(0)
                p = _parse_datetime_string(raw) if fmt is None else None
                if p:
                    logger.info("从字段[%s/%s]提取到时间: %s", fid, name, p[0])
                    return p[0]
                if fmt:
                    try:
                        ts = datetime.strptime(raw, fmt)
                        if _is_valid_date(ts.year, ts.month, ts.day):
                            logger.info("从字段[%s/%s]提取到时间: %s", fid, name, ts.strftime(fmt))
                            return ts.strftime(fmt)
                    except ValueError:
                        continue
        # 短格式 M/D HH:MM 兆底
        for m in _SHORT_TIME_RE.finditer(text):
            month, day, hour, minute = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            second = int(m.group(5)) if m.group(5) else 0
            if _is_valid_date(fallback_year, month, day) and 0 <= hour < 24 and 0 <= minute < 60:
                try:
                    ts = datetime(fallback_year, month, day, hour, minute, second)
                    result = ts.strftime("%Y-%m-%d %H:%M:%S")
                    logger.info("从字段[%s/%s]短格式提取到时间: %s", fid, name, result)
                    return result
                except ValueError:
                    continue
    return ""


def _supplement_from_gmlogger(issue: dict, partial_time: str) -> str:
    """当提取的时间不完整时，从 gmlogger 文件名中补充年份和日期

    策略：找到文件名中日期与 partial_time 的月日最匹配的 gmlogger 文件，用其年份补全
    """
    if not partial_time:
        return partial_time
    attachments = (issue.get("fields") or {}).get("attachment") or []
    gmlogger_dates = []
    for att in attachments:
        filename = att.get("filename", "")
        if "gmlogger" not in filename.lower():
            continue
        m = _GMLOGGER_RE.search(filename)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _is_valid_date(y, mo, d):
                gmlogger_dates.append((y, mo, d))
    if not gmlogger_dates:
        return partial_time
    # 尝试解析 partial_time 中的月日信息
    try:
        # partial_time 可能是 "MM-DD HH:MM:SS" 或 "04-15 19:07:30" 等无年份格式
        parts = partial_time.strip().split()
        date_part = parts[0] if parts else partial_time
        if re.match(r'^\d{2}-\d{2}$', date_part):
            mo, d = int(date_part.split('-')[0]), int(date_part.split('-')[1])
            time_part = parts[1] if len(parts) > 1 else "00:00:00"
            # 找月日匹配的 gmlogger
            for y, gmo, gd in gmlogger_dates:
                if gmo == mo and gd == d:
                    result = f"{y:04d}-{mo:02d}-{d:02d} {time_part}"
                    logger.info("gmlogger 补充年份: %s -> %s", partial_time, result)
                    return result
            # 无精确匹配，用最近的 gmlogger 年份
            y = gmlogger_dates[0][0]
            result = f"{y:04d}-{mo:02d}-{d:02d} {time_part}"
            logger.info("gmlogger 补充年份（无精确匹配）: %s -> %s", partial_time, result)
            return result
    except (ValueError, IndexError):
        pass
    return partial_time


def _extract_attachment_time(issue: dict) -> str:
    """从附件文件名提取触发时间，只认 gmlogger 附件名

    只有文件名含 gmlogger 的附件才参与时间提取与后续命中对比；
    .log/.txt、压缩包、图片/视频的附件名时间均不采用。
    """
    attachments = (issue.get("fields") or {}).get("attachment") or []
    gmlogger_times = []
    for att in attachments:
        filename = att.get("filename", "")
        if not filename or "gmlogger" not in filename.lower():
            continue
        t = _parse_filename_time(filename, "gmlogger")
        if t:
            gmlogger_times.append(t)
    if gmlogger_times:
        result = gmlogger_times[0][0]
        logger.info("从附件[gmlogger]提取到时间: %s（共 %d 个候选）", result, len(gmlogger_times))
        return result
    return ""


def _time_within_2min(a_str: str, b_str: str) -> bool:
    """判断两个时间字符串是否指向同一时刻（容差 2 分钟）

    - 双方均为完整日期时间：按完整 datetime 比较，差值 ≤120 秒
    - 任一方仅有时分：仅比较时分，差值 ≤2 分钟（忽略日期差异）
    """
    a_dt = _parse_datetime_string(str(a_str)) if a_str else None
    b_dt = _parse_datetime_string(str(b_str)) if b_str else None
    if a_dt and b_dt:
        return abs((a_dt[1] - b_dt[1]).total_seconds()) <= 120
    ma = re.search(r'(\d{1,2}):(\d{2})', str(a_str or ""))
    mb = re.search(r'(\d{1,2}):(\d{2})', str(b_str or ""))
    if not (ma and mb):
        return False
    diff = abs((int(ma.group(1)) * 60 + int(ma.group(2)))
               - (int(mb.group(1)) * 60 + int(mb.group(2))))
    return diff <= 2


def _is_txt_like_attachment(filename: str) -> bool:
    """是否为 txt / *.log / logcat 等文本类附件

    logcat 类包含 logcat 及 logcat_2026-10-20-14-40-00.283 这类带时间戳的无后缀文件
    """
    base = str(filename or "").replace("\\", "/").split("/")[-1].strip().lower()
    if not base:
        return False
    if base.endswith(".txt") or base.endswith(".log"):
        return True
    if base.startswith("logcat"):
        # 带时间戳的 logcat 无后缀文件仍属文本类，排除已知文件后缀
        rest = base[len("logcat"):]
        return not rest.endswith((".zip", ".7z", ".rar", ".tar", ".gz", ".txt", ".log"))
    return False


def _attachment_name_time_verified(issue: dict, att_tt: str) -> bool:
    """附件名时间兜底准入校验

    附件名时间必须命中以下任一条件才允许作为兜底，否则不兜底：
    1) 压缩包内 main 时间（复用时间提取链路的 _comment_time_hits_main 判定）
    2) txt / *.log / logcat 等文本类附件内容中的时间
    """
    if not att_tt:
        return False
    attachments = (issue.get("fields") or {}).get("attachment") or []
    try:
        from src.services.server_legacy import (
            _comment_time_hits_main, _diag_read_logcat_text, _jira_att_auth)
        headers, timeout = _jira_att_auth()
    except Exception as e:
        logger.warning("附件名时间校验初始化失败: %s", e)
        return False
    # 条件1：压缩包内 main 时间命中
    try:
        if _comment_time_hits_main(issue, att_tt, attachments, headers, timeout,
                                   str(issue.get("key") or "")):
            logger.info("附件名时间 %s 与压缩包内 main 时间命中", att_tt)
            return True
    except Exception as e:
        logger.warning("压缩包内 main 时间校验失败: %s", e)
    # 条件2：文本类附件内容时间命中
    for att in attachments:
        if not _is_txt_like_attachment(att.get("filename") or ""):
            continue
        text = _diag_read_logcat_text(att, headers, min(timeout, 60))
        if not text:
            continue
        matched, _has_date = extract_logcat_time(text, att_tt)
        if matched and _time_within_2min(matched, att_tt):
            logger.info("附件名时间 %s 在文本附件 %s 内容中命中", att_tt, att.get("filename", ""))
            return True
    return False


def _parse_filename_time(filename: str, file_type: str) -> tuple:
    """从文件名解析时间，返回 (时间字符串, datetime) 或 None"""
    if file_type == "gmlogger":
        m = _GMLOGGER_RE.search(filename)
        if m:
            year, month, day, hour, minute = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
            second = int(m.group(6)) if m.group(6) else 0
            try:
                ts = datetime(year, month, day, hour, minute, second)
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
            except ValueError:
                return None
    else:
        # 压缩包和图片/视频：先尝试 US 日期格式 (M-D-YYYY H-M-S am/pm)
        m = _US_DATE_RE.search(filename)
        if m:
            month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hour, minute = int(m.group(4)), int(m.group(5))
            second = int(m.group(6)) if m.group(6) else 0
            if m.group(7) and m.group(7).lower() == "pm" and hour < 12:
                hour += 12
            elif m.group(7) and m.group(7).lower() == "am" and hour == 12:
                hour = 0
            try:
                ts = datetime(year, month, day, hour, minute, second)
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
            except ValueError:
                pass
        # 再尝试紧凑格式 (YYYYMMDDHHmm 或 YYYYMMDDHHmmss)
        m = _COMPACT_RE.search(filename)
        if m:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hour, minute = int(m.group(4)), int(m.group(5))
            second = int(m.group(6)) if m.group(6) else 0
            try:
                ts = datetime(year, month, day, hour, minute, second)
                return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
            except ValueError:
                pass
    return None


def _is_ai_analysis_comment(text: str) -> bool:
    """判断评论是否为 AI 分析系统自动发布的评论（应跳过，避免提取到旧分析时间）"""
    ai_markers = [
        "AI分析", "AI日志分析", "分析完成", "分析结果", "分析任务已启动",
        "正在后台处理", "jira_analyze", "触发来源",
        "根因分析", "因果链", "置信度",
        "问题重复", "正常处理机制",
    ]
    lower = text.lower()
    return any(marker.lower() in lower for marker in ai_markers)


def _is_log_related(text: str) -> bool:
    """判断文本是否为日志相关内容"""
    log_keywords = ["gmlogger", "log", "line ", "timestamp", "error", "fail", "exception", "trace"]
    lower = text.lower()
    if any(kw in lower for kw in log_keywords):
        return True
    # 检查是否为 Android logcat 格式: MM-DD HH:MM:SS 或带行号的格式
    import re
    # 匹配 "数字: MM-DD" 或 " MM-DD HH:MM" 格式
    if re.search(r'\d{1,6}:\s*\d{2}-\d{2}\s+\d{2}:\d{2}', text):
        return True
    if re.search(r'^\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}', text):
        return True
    return False


def is_suffixless_logcat(filename: str) -> bool:
    """判断附件是否是无后缀的 logcat 文本文件（附件名通常就叫 logcat）"""
    base = str(filename or "").replace("\\", "/").split("/")[-1].strip().lower()
    return base == "logcat"


def extract_logcat_time(text: str, trigger_time: str) -> tuple:
    """在无后缀 logcat 文本中按触发时间的 HH:MM 查找。

    返回 (时间字符串, 是否带日期)：
    - 命中且命中位置前面紧挨着日期：返回补全日期的时间；
    - 命中但前面没有日期：返回 HH:MM，第二项 False；
    - 未命中：返回 ("", False)。
    """
    raw = str(text or "")
    m = re.search(r'(\d{1,2}):(\d{2})', str(trigger_time or ""))
    if not m or not raw:
        return "", False
    target = f"{int(m.group(1)):02d}:{m.group(2)}"
    hit_re = re.compile(rf'(?<!\d){re.escape(target)}(?!\d)')
    _date_re = re.compile(
        r'(?:(?P<y>\d{4})[-/.])?(?P<mo>\d{1,2})[-/.](?P<d>\d{1,2})\s*$')
    fallback_year = ""
    mt = re.search(r'(\d{4})[-/.]\d{1,2}[-/.]\d{1,2}', str(trigger_time or ""))
    if mt:
        fallback_year = mt.group(1)
    first_time = ""
    for hit in hit_re.finditer(raw):
        pos = hit.start()
        prefix = raw[max(0, pos - 200):pos]
        _dms = list(_date_re.finditer(prefix))
        dm = _dms[-1] if _dms else None
        if dm:
            try:
                year = int(dm.group("y") or fallback_year or datetime.now().year)
                month, day = int(dm.group("mo")), int(dm.group("d"))
                dt = datetime(year, month, day, int(m.group(1)), int(m.group(2)))
                if _is_valid_date(dt.year, dt.month, dt.day):
                    return dt.strftime("%Y-%m-%d %H:%M:%S"), True
            except ValueError:
                pass
        if not first_time:
            first_time = f"{target}:00"
    return first_time, False


def _pick_best_time(text: str, times: list) -> tuple:
    """从多个时间中选择最佳的一个：优先选择出现次数最多的时间，或相近时间簇中的代表值

    选择策略：
    1. 完全相同的时间合并计数，取出现最多的
    2. 若多个时间都在 1 分钟内视为同一簇，取簇中最早的一个
    3. 多个簇时取最大的簇

    :param text: 原始文本
    :param times: [(time_str, datetime), ...]
    :return: 最佳时间 (time_str, datetime)，如果只有一个直接返回
    """
    if not times:
        return None
    if len(times) == 1:
        return times[0]
    # 精确去重计数
    from collections import Counter
    count_map = Counter()
    time_map = {}
    for t_str, t_dt in times:
        count_map[t_str] += 1
        time_map[t_str] = t_dt
    unique = [(t_str, time_map[t_str]) for t_str in count_map]
    if len(unique) == 1:
        return unique[0]
    # 按时间戳排序后聚类（1分钟内视为同簇）
    unique.sort(key=lambda t: t[1])
    clusters = []
    current_cluster = [unique[0]]
    for t in unique[1:]:
        diff = (t[1] - current_cluster[-1][1]).total_seconds()
        if diff <= 60:  # 1分钟内视为同簇
            current_cluster.append(t)
        else:
            clusters.append(current_cluster)
            current_cluster = [t]
    clusters.append(current_cluster)
    # 计算每个簇的总出现次数
    cluster_scores = []
    for cluster in clusters:
        total_count = sum(count_map[t[0]] for t in cluster)
        cluster_scores.append((total_count, cluster))
    cluster_scores.sort(key=lambda x: x[0], reverse=True)
    best_cluster = cluster_scores[0][1]
    # 取最大簇中出现次数最多的时间
    best = max(best_cluster, key=lambda t: count_map[t[0]])
    logger.info("从 %d 个时间中选择最佳: %s（簇大小=%d，总出现=%d次，该时间出现=%d次）",
                len(unique), best[0], len(best_cluster), cluster_scores[0][0], count_map[best[0]])
    return best


# 评论区附件名中正则：main.log_YYYY_MM_DD_H_M_S 或 main.log YYYY_MM_DD_H_M_S
_MAIN_LOG_ATT_RE = re.compile(
    r"main\.log[_\s]+(\d{4})[_\-](\d{1,2})[_\-](\d{1,2})[_\-](\d{1,2})[_\-](\d{1,2})[_\-](\d{1,2})",
    re.IGNORECASE,
)


def extract_times_from_comment_attachments(issue: dict) -> list:
    """从评论区附件文件名中提取时间，返回 [(time_str, datetime), ...]

    扫描所有评论文本，匹配 main.log_YYYY_MM_DD_H_M_S 等附件名模式，
    返回所有解析到的时间列表，用于与文本提取时间交叉验证。
    """
    fields = issue.get("fields") or {}
    comment_obj = fields.get("comment") or {}
    raw_comments = comment_obj.get("comments") or []
    if not raw_comments and issue.get("comments"):
        raw_comments = [{"body": c} for c in issue["comments"]]
    times = []
    for c in raw_comments:
        body = c.get("body") or ""
        if isinstance(body, dict):
            body = _extract_adf_text(body)
        for m in _MAIN_LOG_ATT_RE.finditer(body):
            try:
                y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
                ts = datetime(y, mo, d, h, mi, s)
                times.append((ts.strftime("%Y-%m-%d %H:%M:%S"), ts))
            except ValueError:
                continue
    return times


def extract_median_time_from_attachments(issue: dict) -> str:
    """从评论区附件名中提取时间，按分钟频率统计后取中位数，返回时间字符串或空字符串

    策略：统计所有 main 附件的分钟值出现频率，
    从出现最多的分钟值中取中位数，作为最均衡的触发时间。
    """
    att_times = extract_times_from_comment_attachments(issue)
    if len(att_times) < 2:
        return ""
    # 按分钟值分组统计
    minute_counts = {}
    minute_dts = {}  # {minute: [datetime, ...]}
    for ts_str, dt in att_times:
        minute = dt.minute
        minute_counts[minute] = minute_counts.get(minute, 0) + 1
        minute_dts.setdefault(minute, []).append(dt)
    if not minute_counts:
        return ""
    # 按出现次数降序，取出现次数最多的分钟值列表
    max_count = max(minute_counts.values())
    # 包含所有出现次数 >= max_count//2 的分钟值（保留较广的候选范围）
    threshold = max(2, max_count // 2)
    top_minutes = sorted([m for m, c in minute_counts.items() if c >= threshold])
    if not top_minutes:
        top_minutes = sorted(minute_counts.keys())
    # 从候选分钟值中取中位数
    median_minute = top_minutes[len(top_minutes) // 2]
    # 在该分钟的所有时间中，取秒数最小的（最接近分钟开始的）
    candidates = minute_dts[median_minute]
    best_dt = min(candidates, key=lambda d: d.second)
    result = best_dt.strftime("%Y-%m-%d %H:%M:%S")
    logger.info("评论区附件名时间统计: 分钟分布 %s, 选中中位数分钟 %d, 时间 %s",
                dict(sorted(minute_counts.items())), median_minute, result)
    return result


def _extract_times_from_text(text: str, year: str = "", date_str: str = "") -> list:
    """从文本中提取时间，返回 [(time_str, datetime), ...]

    支持格式：YYYY-MM-DD HH:MM:SS, MM-DD HH:MM:SS, YYYY/MM/DD HH:MM(:SS), ISO 8601,
             HH:MM(:SS) YYYY[-/.]M[-/.]D（时分在前、日期在后，如 "15:14 2026/12/17"）
    当提供 date_str (YYYY-MM-DD) 时，还支持独立时间格式 HH:MM(:SS)（如 "8:44"）
    """
    times = []
    # 标准化非标准分隔符和冒号空格，确保后续正则命中
    text = _normalize_datetime_text(text)
    # 完整格式 YYYY-MM-DD HH:MM:SS
    for match in _TIMESTAMP_FULL_RE.finditer(text):
        try:
            ts = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
            if _is_valid_date(ts.year, ts.month, ts.day):
                times.append((match.group(1), ts))
        except ValueError:
            continue
    # ISO 8601 格式 YYYY-MM-DDTHH:MM:SS（支持时区转换）
    for match in _TIMESTAMP_ISO_RE.finditer(text):
        _iso_date, _iso_time, tz_offset, z_suffix = match.group(1), match.group(2), match.group(3), match.group(4)
        try:
            ts = datetime.strptime(f"{_iso_date} {_iso_time}", "%Y-%m-%d %H:%M:%S")
            # UTC 时间（Z 后缀）转换为 UTC+8
            if z_suffix == "Z":
                ts = ts + _UTC8_OFFSET
                logger.debug("ISO时间 %sT%sZ 转换为 UTC+8: %s", _iso_date, _iso_time, ts)
            # 带偏移量的非 UTC+8 时区也进行转换
            elif tz_offset and tz_offset not in ("+08:00", "-08:00"):
                sign = 1 if tz_offset[0] == '+' else -1
                h, m = int(tz_offset[1:3]), int(tz_offset[4:6])
                offset_delta = timedelta(hours=h, minutes=m) * sign
                ts = ts - offset_delta + _UTC8_OFFSET
            if _is_valid_date(ts.year, ts.month, ts.day):
                fmt_str = ts.strftime("%Y-%m-%d %H:%M:%S")
                if fmt_str not in [t[0] for t in times]:
                    times.append((fmt_str, ts))
        except ValueError:
            continue
    # 斜杠格式 YYYY/MM/DD HH:MM(:SS)
    for match in _TIMESTAMP_SLASH_RE.finditer(text):
        p = _parse_datetime_string(match.group(1))
        if p and p[0] not in [t[0] for t in times]:
            times.append(p)
    # 点分隔格式 YYYY.M.D HH:MM(:SS)
    for match in _TIMESTAMP_DOT_RE.finditer(text):
        p = _parse_datetime_string(match.group(1))
        if p and p[0] not in [t[0] for t in times]:
            times.append(p)
    # 时分在前、日期在后格式 HH:MM(:SS) YYYY[-/.]M[-/.]D（如 "15:14 2026/12/17"）
    # 记录命中区间，避免同一处时分再被“独立时间格式”用创建日期重复解析
    time_first_spans = []
    for match in _TIMESTAMP_TIME_FIRST_RE.finditer(text):
        p = _parse_datetime_string(match.group(0))
        if p and p[0] not in [t[0] for t in times]:
            times.append(p)
            time_first_spans.append(match.span())
    # HMI 紧凑格式 HMI:YYYYMMDD_HHMM
    for match in _TIMESTAMP_HMI_RE.finditer(text):
        y, mo, d, h, mi = int(match.group(1)), int(match.group(2)), int(match.group(3)), int(match.group(4)), int(match.group(5))
        if _is_valid_date(y, mo, d) and 0 <= h <= 23 and 0 <= mi <= 59:
            fmt_str = f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:00"
            if fmt_str not in [t[0] for t in times]:
                try:
                    ts = datetime(y, mo, d, h, mi, 0)
                    times.append((fmt_str, ts))
                except ValueError:
                    continue
    # 短格式 MM-DD HH:MM:SS（需补充年份）
    if year:
        for match in _TIMESTAMP_SHORT_RE.finditer(text):
            short_str = match.group(1)
            full_str = f"{year}-{short_str}"
            try:
                ts = datetime.strptime(full_str, "%Y-%m-%d %H:%M:%S")
                if _is_valid_date(ts.year, ts.month, ts.day):
                    times.append((full_str, ts))
            except ValueError:
                continue
    # 独立时间格式 HH:MM 或 HH:MM:SS（无日期，仅当提供 date_str 时补充）
    if date_str:
        for match in _TIMESTAMP_TIME_ONLY_RE.finditer(text):
            # 已被“时分在前、日期在后”格式完整解析的时分不再重复补全
            if any(start <= match.start() < end for start, end in time_first_spans):
                continue
            time_str = match.group(1)
            try:
                if len(time_str) <= 5:  # HH:MM
                    ts = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
                else:  # HH:MM:SS
                    ts = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
                fmt_str = ts.strftime("%Y-%m-%d %H:%M:%S")
                if fmt_str not in [t[0] for t in times]:
                    times.append((fmt_str, ts))
            except ValueError:
                continue
    return times


def _extract_trigger_time_from_issue_impl(issue: dict, return_source: bool = False, skip_attachment: bool = False):
    """从 issue 中提取触发时间，按优先级逐级回退

    提取顺序：
    1. 标题(summary)——最直接反映当前触发事件
    2. 自定义字段（Operation Schedule > Unit Test > Initial Setting）
    3. 评论区（按时间正序，跳过AI分析评论，优先日志相关行）
    4. 描述(description)
    5. 附件文件名（兑底，skip_attachment=True 时跳过此步）

    :param return_source: True 时返回 (time_str, source_label)，默认仅返回 time_str
    :param skip_attachment: True 时跳过附件文件名提取（有视频时先试视频再回来兑底）
    """
    def _ret(time_str, source_label):
        if return_source:
            return (time_str, source_label)
        return time_str

    fields = issue.get("fields") or {}
    # 提取创建日期，用于补充独立时间格式（如 "8:44"）的年月日
    created_str = fields.get("created") or ""
    created_date = created_str[:10] if len(created_str) >= 10 else ""  # "YYYY-MM-DD"
    # ---- 1. 标题(summary)中提取（最高优先级）----
    summary = fields.get("summary") or ""
    if summary:
        summary_times = _extract_times_from_text(summary, date_str=created_date)
        if summary_times:
            best = _pick_best_time(summary, summary_times)
            if best:
                best_time, best_dt = best
                # 检查标题是否只有时间无日期（创建日期可能不准）
                has_date = bool(_TIMESTAMP_FULL_RE.search(summary) or _TIMESTAMP_ISO_RE.search(summary)
                                or _TIMESTAMP_SLASH_RE.search(summary) or _TIMESTAMP_DOT_RE.search(summary)
                                or _TIMESTAMP_TIME_FIRST_RE.search(summary)
                                or _TIMESTAMP_HMI_RE.search(summary) or _TIMESTAMP_SHORT_RE.search(summary))
                if not has_date:
                    # 标题仅有时间（如 "10:31"），日期由创建日期补全，可能不准
                    # 优先从评论区查找同一时间的完整日期
                    comment_obj_early = fields.get("comment") or {}
                    raw_comments_early = comment_obj_early.get("comments") or []
                    raw_comments_early.sort(key=lambda c: c.get("created", ""))
                    time_only = best_dt.strftime("%H:%M:%S")
                    for c in raw_comments_early:
                        body = c.get("body") or ""
                        if isinstance(body, dict):
                            body = _extract_adf_text(body)
                        body = _strip_invalid_comment_lines(body)
                        if not body.strip() or _is_dirty_comment(body):
                            continue
                        comment_year = c.get("created", "")[:4] if c.get("created") else ""
                        comment_times = _extract_times_from_text(body, comment_year)
                        for ct, cdt in comment_times:
                            if abs((cdt - best_dt).total_seconds()) <= 1:
                                logger.info("标题仅时间 %s，评论区找到正确日期: %s",
                                            time_only, ct)
                                return _ret(ct, "评论")
                    # 评论区未找到匹配日期，回退 gmlogger 补充
                    logger.info("从标题提取到时间(仅时间): %s", best_time)
                    return _ret(_supplement_from_gmlogger(issue, best_time), "标题")
                logger.info("从标题中提取到时间: %s", best_time)
                return _ret(_supplement_from_gmlogger(issue, best_time), "标题")
    # ---- 2. 评论区（按时间正序，跳过AI分析评论，优先原始问题描述）----
    # 评论区时间来自设备日志，比自定义字段更贴近实际触发时间
    comment_obj = fields.get("comment") or {}
    raw_comments = comment_obj.get("comments") or []
    raw_comments.sort(key=lambda c: c.get("created", ""), reverse=True)  # 倒序：最新评论时间更贴近实际触发时间
    # mock 格式：顶层 comments 列表，无创建时间信息
    if not raw_comments and issue.get("comments"):
        _ct = extract_trigger_time_from_comments(issue["comments"])
        return _ret(_ct, "评论")
    for c in raw_comments:
        body = c.get("body") or ""
        if isinstance(body, dict):
            body = _extract_adf_text(body)
        # 同步工具写入时间（Date 行）与构建信息块是无效信息，先剔除
        body = _strip_invalid_comment_lines(body)
        if not body.strip():
            continue
        # 跳过 AI 分析系统自动发布的评论（避免提取到旧分析时间戳）
        if _is_ai_analysis_comment(body) or _is_dirty_comment(body):
            continue
        created = c.get("created", "")
        comment_year = created[:4] if created and len(created) >= 4 else ""
        lines = body.split("\n")
        log_lines = [line for line in lines if _is_log_related(line) and "附件" not in line and "attachment" not in line.lower()]
        if log_lines:
            log_text = "\n".join(log_lines)
            log_times = _extract_times_from_text(log_text, comment_year)
            if log_times:
                best = _pick_best_time(log_text, log_times)
                if best:
                    logger.info("从评论区日志相关行中提取到时间: %s", best[0])
                    return _ret(best[0], "评论")
    # ---- 3. 自定义字段（Initial Setting / Operation Schedule / Unit Test）----
    custom_time = _extract_from_custom_fields(issue)
    if custom_time:
        return _ret(_supplement_from_gmlogger(issue, custom_time), "字段")
    # ---- 4. 描述(description) ----
    description = fields.get("description") or ""
    if isinstance(description, dict):
        description = _extract_adf_text(description)
    if description:
        # 描述中任意“崩溃”行如果带时间，优先取该行时间（按字面值，不做时区换算）
        for _line in description.splitlines():
            if "崩溃" not in _line:
                continue
            _crash_m = re.search(
                r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:[+-]\d{2}:\d{2})?",
                _line)
            if _crash_m:
                _crash_ts = f"{_crash_m.group(1)} {_crash_m.group(2)}"
                logger.info("从描述崩溃行提取到: %s", _crash_ts)
                return _ret(_supplement_from_gmlogger(issue, _crash_ts), "描述崩溃")
        desc_times = _extract_times_from_text(description, date_str=created_date)
        if desc_times:
            best = _pick_best_time(description, desc_times)
            if best:
                logger.info("从描述中提取到时间: %s", best[0])
                return _ret(_supplement_from_gmlogger(issue, best[0]), "描述")
    # ---- 5. 附件文件名（兑底）----
    if not skip_attachment:
        att_time = _extract_attachment_time(issue)
        if att_time:
            # 附件名时间需命中 main 文件名时间或文本类附件内容时间才允许兑底
            if _attachment_name_time_verified(issue, att_time):
                logger.info("从附件文件名中提取到时间: %s", att_time)
                return _ret(_supplement_from_gmlogger(issue, att_time), "附件名")
            logger.info("附件名时间 %s 未命中压缩包内 main 时间/文本附件内容，不做兑底", att_time)
    return _ret("", "")


LOG_NAME_HINTS = ("gmlog", "logcat", "dltlog", "bllog", "logger", "pataclogger", "log_")
LOG_ARCHIVE_SUFFIXES = (".7z", ".rar", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst")
VIDEO_SUFFIXES = (".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")


def parse_log_filename_time(filename: str):
    """从日志包文件名解析抓包时间，返回 (时间字符串, datetime) 或 None

    兼容 gmlogger_2026_10_27_17_15_0.tar.gz、GMLog_20261027_152355.7z、
    pataclogger_2026_10_27_17_15_0.part01.rar、784da062_20261027_173855.7z 等。
    """
    t = _parse_filename_time(filename, "gmlogger")
    if t:
        return t
    m = _COMPACT_RE.search(filename)
    if not m:
        return None
    try:
        from datetime import datetime as _dt
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        h, mi = int(m.group(4)), int(m.group(5))
        s = int(m.group(6)) if m.group(6) else 0
        ts = _dt(y, mo, d, h, mi, s)
        return (ts.strftime("%Y-%m-%d %H:%M:%S"), ts)
    except (ValueError, IndexError):
        return None


def get_log_capture_time(issue: dict, near_time=None):
    """从 issue 的日志附件文件名取抓包时间（datetime），没有则 None

    :param near_time: 事件时间；给出时选择“事件之后最近的一次抓包”，
                      避免事件 11:17 被错误归到 11:14 的包里（应归 11:20）。
    """
    from datetime import datetime as _dt
    if isinstance(near_time, str):
        try:
            near_time = datetime.strptime(near_time[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            near_time = None
    fields = issue.get("fields") or {}
    _times = []
    for att in fields.get("attachment") or []:
        fname = att.get("filename", "") or ""
        if not fname:
            continue
        lower = fname.lower()
        if lower.endswith(VIDEO_SUFFIXES) or lower.endswith(IMAGE_SUFFIXES):
            continue
        is_logish = (any(h in lower for h in LOG_NAME_HINTS)
                     or lower.endswith(".log") or lower.endswith(".txt")
                     or lower.endswith(LOG_ARCHIVE_SUFFIXES))
        if not is_logish:
            continue
        t = parse_log_filename_time(fname)
        if t:
            _times.append(t[1])
    if not _times:
        return None
    if near_time is None:
        return _times[0]
    # 事件一定发生在抓包之前：取“事件之后最近的一次抓包”
    _after = [t for t in _times if t >= near_time]
    if _after:
        return min(_after)
    return max(_times)


def _guard_jira_time(issue: dict, value):
    """统一时间约束：所有文本/附件时间也要早于当前时间（视频上传约束由视频入口处理）"""
    if not value:
        return value
    try:
        from src.services.server_legacy import _guard_extracted_time
        return _guard_extracted_time(issue, value)
    except Exception:
        return value


def _extract_trigger_time_with_capture_guard(issue: dict, return_source: bool = False, skip_attachment: bool = False):
    """提取触发时间（在原有文本/字段/附件逻辑外增加方向校验）

    事件必然发生在日志抓包之前，所以文本/字段提取到的时间如果**晚于抓包时间 5 分钟以上**，
    说明抓到的是别的时间（隔天、隔小时），改为探测压缩包内 main 文件名时间做命中对比；
    压缩包不可用时回退日志附件名时间；兜底均不可用时返回空。
    """
    def _ret(time_str, source_label):
        return (time_str, source_label) if return_source else time_str

    if return_source:
        time_str, source = _extract_trigger_time_from_issue_impl(issue, return_source=True,
                                                                  skip_attachment=skip_attachment)
    else:
        time_str, source = _extract_trigger_time_from_issue_impl(issue,
                                                                 skip_attachment=skip_attachment), ""
    if not time_str:
        return _ret("", source)
    parsed = _parse_datetime_string(str(time_str))
    cap = get_log_capture_time(issue, near_time=parsed[1] if parsed else None)
    if cap is None:
        return _ret(time_str, source)
    if not parsed:
        return _ret(time_str, source)
    if (parsed[1] - cap).total_seconds() <= 300:
        return _ret(time_str, source)
    logger.warning("提取时间 %s 晚于日志抓包时间 %s，判定不可信", time_str, cap)
    if skip_attachment:
        return _ret("", "rejected_after_capture")
    # 优先探测压缩包内 main 时间做命中对比；压缩包不可用时回退日志附件名时间
    try:
        from src.services.server_legacy import _diag_gmlogger_main_times, _jira_att_auth
        _headers, _timeout = _jira_att_auth()
        _probe = _diag_gmlogger_main_times(
            attachments, _headers, _timeout, str(issue.get("key") or ""),
            include_non_gmlogger=True)
        main_times = [dt for _, dt in (_probe.get("main_times") or [])]
    except Exception as e:
        logger.warning("压缩包内 main 时间探测失败: %s", e)
        main_times = []
    if main_times:
        # 优先按完整时间比较；完整日期不同但时分接近（如跨天日志）时退化为时分秒比较
        _sec_of_day = lambda d: d.hour * 3600 + d.minute * 60 + d.second
        best = min(main_times, key=lambda d: abs((d - parsed[1]).total_seconds()))
        diff = abs((best - parsed[1]).total_seconds())
        if diff > 300:
            best = min(main_times, key=lambda d: abs(_sec_of_day(d) - _sec_of_day(parsed[1])))
            diff = abs(_sec_of_day(best) - _sec_of_day(parsed[1]))
        if diff <= 300:  # 5分钟内
            result = best.strftime("%Y-%m-%d %H:%M:%S")
            logger.info("改用压缩包内 main 文件名时间兜底: %s（差%d秒）", result, diff)
            return _ret(result, "main文件名(抓包时间兜底)")
    fallback = extract_attachment_time(issue)
    fb = _parse_datetime_string(str(fallback)) if fallback else None
    if fb and (fb[1] - cap).total_seconds() <= 300:
        # 附件名时间需命中压缩包内 main 时间或文本类附件内容时间才允许兑底
        if _attachment_name_time_verified(issue, fallback):
            logger.info("改用日志附件名时间兜底: %s", fallback)
            return _ret(fallback, "附件名(抓包时间兜底)")
        logger.info("附件名时间 %s 未命中压缩包内 main 时间/文本附件内容，不做抓包兜底", fallback)
    return _ret("", "rejected_after_capture")


def extract_trigger_time_from_issue(issue: dict, return_source: bool = False, skip_attachment: bool = False):
    # 优先采用 Jira「问题发生时间」字段（人工填写）：有值直接作为问题发生时间，跳过后续提取。
    # 该值是人工确认的权威时间，不做“晚于抓包时间”等合理性过滤。
    field_tt = extract_problem_time_field(issue)
    if field_tt:
        return (field_tt, "JIRA字段") if return_source else field_tt
    value = _extract_trigger_time_with_capture_guard(
        issue, return_source=return_source, skip_attachment=skip_attachment)
    if return_source and isinstance(value, tuple):
        return _guard_jira_time(issue, value[0]), value[1]
    return _guard_jira_time(issue, value)


def _extract_attachment_time_public(issue: dict) -> str:
    """从附件文件名提取触发时间（单独暴露，供视频/图片均失败后的最终兑底）"""
    return _extract_attachment_time(issue)


def extract_attachment_time(issue: dict) -> str:
    return _guard_jira_time(issue, _extract_attachment_time_public(issue))


def extract_attachment_time_verified(issue: dict) -> str:
    """附件名时间兜底（带命中校验）：必须命中包内 main 时间或文本附件内容时间。

    批量提取链路专用：附件名时间来自 gmlogger 外层文件名，是抓包时刻而非
    问题发生时刻，必须与包内权威时间对照后才允许写入。
    """
    att_tt = _extract_attachment_time(issue)
    if not att_tt:
        return ""
    if not _attachment_name_time_verified(issue, att_tt):
        logger.info("附件名时间 %s 未命中压缩包内 main 时间/文本附件内容，不做兑底", att_tt)
        return ""
    return _guard_jira_time(issue, att_tt)


def extract_latest_comment_time(issue: dict) -> str:
    return _guard_jira_time(issue, _extract_latest_comment_time_raw(issue))


# 构建信息块的关键特征：命中即整条评论无效（以 BUILD_TIMESTAMP 为主要标志）
_BUILD_INFO_MARKERS = (
    "BUILD_TIMESTAMP", "BUILD_ID=", "MANIFESTS_REVISION=", "MANIFEST_REVISION=",
    "MANIFEST_FILE=", "PATAC_BUILD_NUMBER=", "BUILD_MODE=", "TARGET_PRODUCT=",
    "BUILD_TAG=", "SECURE_BOOT=", "Bosch.Baseline=", "VIP_VERSION=",
)
# 同步工具标记：BOSCH_SYNC_TOOL 评论头部的写入时间不是问题发生时间
_SYNC_TOOL_MARKER = "BOSCH_SYNC_TOOL"


def _is_dirty_comment(body: str) -> bool:
    """构建信息类评论是脏数据，整条不参与时间提取。

    判定依据是评论内容里的构建字段（BUILD_TIMESTAMP 等），而非评论是否由
    同步工具发布——同步工具评论里往往带有真实的人工描述与日志行。
    """
    b = body or ""
    return any(k in b for k in _BUILD_INFO_MARKERS)


def _strip_invalid_comment_lines(body: str) -> str:
    """剔除评论中的无效行，保留评论正文。

    BOSCH_SYNC_TOOL 头部的 "Date: xxx +08:00" 是同步时刻而非问题发生时刻，
    必须屏蔽；但同一条评论里的人工描述与日志行（logcat 证据）仍然有效。
    """
    b = body or ""
    if not b.strip() or _SYNC_TOOL_MARKER not in b:
        return b
    keep = []
    for ln in b.split("\n"):
        if re.match(r"^\s*Date\s*:", ln, re.I):
            continue
        keep.append(ln)
    return "\n".join(keep)


def _extract_latest_comment_time_raw(issue: dict) -> str:
    """按“最新优先”提取评论时间。

    评论区同时有“正常情况/异常情况”时，异常段才是问题发生时间；
    优先取异常段里的 main.log 文件名时间，再看结论/日志分析语句。
    """
    fields = issue.get("fields") or {}
    raw = (fields.get("comment") or {}).get("comments") or []
    raw = sorted(raw, key=lambda c: c.get("created", ""), reverse=True)
    prefer_keys = ("结论", "日志分析", "分析结果", "触发时间", "问题时间", "时间：", "时间:")
    for c in raw:
        body = c.get("body") or ""
        if isinstance(body, dict):
            body = _extract_adf_text(body)
        body = _strip_invalid_comment_lines(body)
        if not body.strip() or _is_ai_analysis_comment(body) or _is_dirty_comment(body):
            continue
        # 只看“最新一条带日志行”的人工评论；普通讨论评论不参与取时间
        if not re.search(
                r"main\.log|logcat|----- pid|Cmd line|Build fingerprint|"
                r"\d{2}[-/]\d{1,2}\s+\d{1,2}:\d{2}:\d{2}|\d{4}/\d{1,2}/\d{1,2}",
                body, re.I):
            continue
        # 异常情况段：只认这一段里的 main.log 文件名时间
        if "异常" in body:
            _abn = body.split("异常情况", 1)[-1] if "异常情况" in body else body.split("异常", 1)[-1]
            _abn = _abn.split("正常情况", 1)[0]
            for _m in re.finditer(
                    r"main\.log_(\d{4})_(\d{1,2})_(\d{1,2})_(\d{1,2})_(\d{1,2})(?:_(\d{1,2}))?",
                    _abn):
                try:
                    _dt = datetime(int(_m.group(1)), int(_m.group(2)), int(_m.group(3)),
                                   int(_m.group(4)), int(_m.group(5)), int(_m.group(6) or 0))
                    logger.info("评论区异常段 main.log 时间: %s", _dt.strftime("%Y-%m-%d %H:%M:%S"))
                    return _dt.strftime("%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
        # 普通日志分析：同一行有多个时间时，只取 main.log 后面第一个时间，
        # 不能取该行后面的其他时间，否则会抓到更早/更晚的日志行。
        year = (c.get("created") or "")[:4]
        for _ln in body.split("\n"):
            if "main.log" not in _ln:
                continue
            # 不假设范围段：直接取 main.log 后位置最靠前的第一个时间
            _tail = _ln.split("main.log", 1)[1]
            _tm = re.search(r"(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})", _tail)
            if _tm:
                try:
                    _dt = datetime(int(year), int(_tm.group(1)), int(_tm.group(2)),
                                   int(_tm.group(3)), int(_tm.group(4)), int(_tm.group(5)))
                    logger.info("评论区 main.log 后第一个时间: %s", _dt.strftime("%Y-%m-%d %H:%M:%S"))
                    return _dt.strftime("%Y-%m-%d %H:%M:%S")
                except ValueError:
                    pass
        # 排除 ANR/logcat 头：----- pid 2478 at 2026-... -----
        _header_re = re.compile(r"^\s*-{3,}\s*pid\b.*\bat\b.*-{3,}\s*$", re.I)
        lines = [ln for ln in body.split("\n")
                 if ln.strip() and not _header_re.search(ln)]
        preferred = [ln for ln in lines if any(k in ln for k in prefer_keys)]
        for group in (preferred, lines):
            for ln in group:
                ts = _extract_times_from_text(ln, year)
                if ts:
                    logger.info("评论区最新时间: %s", ts[0][0])
                    return ts[0][0]
    return ""


def extract_trigger_time_from_comments(comments: list) -> str:
    """从评论文本列表中提取日志时间（仅支持完整格式）

    :param comments: 评论文本列表
    :return: 提取的时间字符串，未找到返回空字符串
    """
    all_times = []
    for body in comments:
        text = str(body)
        # 构建信息块整条无效；同步工具写入时间只屏蔽 Date 行
        if _is_dirty_comment(text):
            continue
        text = _strip_invalid_comment_lines(text)
        for match in _TIMESTAMP_FULL_RE.finditer(text):
            try:
                ts = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                all_times.append((match.group(1), ts))
            except ValueError:
                continue
    if not all_times:
        return ""
    if len(all_times) == 1:
        logger.info("从评论中提取到 1 个时间: %s", all_times[0][0])
        return all_times[0][0]
    # 去重后取均值最近
    seen = set()
    unique_times = []
    for t in all_times:
        if t[0] not in seen:
            seen.add(t[0])
            unique_times.append(t)
    if len(unique_times) == 1:
        logger.info("从评论中提取到 %d 个时间（去重后 1 个）: %s", len(all_times), unique_times[0][0])
        return unique_times[0][0]
    mean_ts = sum(t[1].timestamp() for t in unique_times) / len(unique_times)
    closest = min(unique_times, key=lambda t: abs(t[1].timestamp() - mean_ts))
    logger.info("从评论中提取到 %d 个时间（去重后 %d 个），均值附近最近: %s", len(all_times), len(unique_times), closest[0])
    return closest[0]


# Jira「问题发生时间」自定义字段（datetime 类型），人工填写值，作为提取的首选来源
PROBLEM_TIME_FIELD_ID = "customfield_14115"
# 字段值为空/无时的占位文案（JIRA 页面显示「无」时 API 返回 None，这里兼容字符串形态）
_EMPTY_FIELD_TEXTS = {"", "无", "none", "null", "n/a", "-", "--"}


def extract_problem_time_field(issue: dict) -> str:
    """读取 Jira「问题发生时间」自定义字段，返回标准时间字符串；无值返回空串。

    该字段由人工在 Jira 页面填写，属权威「问题发生时间」，批量提取时优先采用，
    有值即跳过常规提取链路。字段为新增字段，历史工单可能不存在该键，
    同样按无值处理并继续走常规提取。
    """
    fields = issue.get("fields") or {}
    raw = fields.get(PROBLEM_TIME_FIELD_ID)
    if raw is None:
        return ""
    text = str(raw).strip()
    if text.lower() in _EMPTY_FIELD_TEXTS:
        return ""
    # JIRA datetime 字段形如 2026-12-15T08:17:00.000+0800，截断时区后按标准格式解析
    parsed = _parse_datetime_string(text[:19])
    if not parsed:
        logger.info("Jira 问题发生时间字段值无法解析: %s", text)
        return ""
    return parsed[0]
