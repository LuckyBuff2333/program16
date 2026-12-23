"""ADP 分析管道：dpportal查附件 → ADP v2 SSE分析 → 提取结果 → 写入飞书多维表格

学习自 program17/adp_analysis_pipeline.py，适配项目风格。
"""
import os
import re
import json
import time
import uuid
import subprocess
import sys
import threading
from datetime import datetime
from urllib.parse import unquote

import httpx

from src.config import load_config, get_path, setup_logger

logger = setup_logger("adp_ops")

# SSE 已知事件类型（不触发未知事件日志）
_KNOWN_EVENT_TYPES = {
    "text.delta", "text.replace", "content.added", "reference.added", "response.created",
    "request_ack", "response.completed", "error", "message.done",
    "message.processing", "message.added", "response.processing",
}

# ===== 错误码分级（参考 docs/ADP接口问题判别与处理策略.md）=====

# 致命错误码：配置/账号级问题，发"继续"无效，应立即终止
FATAL_ERROR_CODES = {
    "4505004", "460001", "460004", "460026", "460048",
    "460501", "460032", "460702",
}

# 输出内容安全拦截：不是永久失败，先在同一会话发脱敏继续指令
CONTENT_SAFETY_CODES = {"460502"}
CONTENT_SAFETY_CONTINUE_PROMPT = (
    "上一条输出被平台内容安全策略拦截，请继续完成分析，不要重复输出被拦截的原文。"
    "后续只输出脱敏结论，不要输出完整 VIN、手机号、账号、Token、Cookie、SN、地址等敏感信息。"
    "如需引用日志，只保留字段名、行号、模块、时间和 traceid，敏感值用 *** 代替。"
    "请输出：结论、根因、影响模块、触发条件、修复建议，并生成 HTML 报告。"
)

# 迟到报告续接话术：仅在已有结论时要求补报告，避免断言“已完成”导致反弹
# 关键点：不重发原始消息（避免平台重新拉附件、重复整轮推理，339 万 input token 再跑一遍）
LATE_REPORT_CONTINUE_PROMPT = (
    "如果当前会话已经形成明确结论，请只做报告交付：基于当前结论生成 HTML 分析报告并上传，"
    "返回可下载链接，不要重新分析、不要重复已输出内容。"
    "如果尚未形成结论，请不要生成空报告，直接说明当前进度、缺失项和下一步。"
)

# 正文被截断/半句时的续写话术
CONTINUE_TAIL_PROMPT = (
    "请从上一轮中断的位置继续输出，接着补完最后一句和当前未完成的章节。"
    "不要重复已输出内容，不要重新分析；完成后再根据是否已有明确结论决定是否生成 HTML 报告。"
)

# 过程叙述/步骤未完成时的续接话术
CONTINUE_STEP_PROMPT = (
    "请继续执行当前会话尚未完成的步骤，只推进未完成部分。"
    "不要重复“继续等待”、不要重新规划、不要重复已完成的步骤；"
    "如果无法推进，请直接说明具体阻塞点和缺失项。"
)

# 已有结论、只补报告时使用的条件式话术
REPORT_READY_PROMPT = (
    "如果当前已经形成明确结论，请立即把当前结论生成 HTML 分析报告并给出下载链接。"
    "如果尚未形成结论，请不要生成空报告；先完成当前未完成的判定步骤，并在完成后返回当前进度。"
)

# 停止取证、强制收尾时的条件式话术
FORCE_FINAL_PROMPT = (
    "停止继续取证。仅基于当前会话已经收集到的证据输出最终结论和 HTML 报告。"
    "如果当前尚未形成结论，或存在日志/附件阻塞，请直接说明阻塞原因、已收集内容和缺失项，"
    "不要编造结论，也不要生成空报告。"
)

# 并发限流码：原样重发原始请求（会话是空的）
RATE_LIMIT_CODES = {"460011", "460031"}

# TPM 限流码（Token 级限流，退避 60s）
TPM_LIMIT_CODES = {
    "460701",   # 企业级 TPM
    "460711",   # 空间级 TPM
    "460721",   # 应用级 TPM
}

# 容量类限流码（QPM/RPM，分钟级窗口，退避 300s）
CAPACITY_LIMIT_CODES = {
    "460701",                       # 企业级 TPM（实测日志出现过）
    "460711", "460712", "460713",   # 空间级
    "460721", "460722", "460723",   # 应用级
}

# 可重试错误码（模型超时等，发"继续"即可恢复）
RETRYABLE_ERROR_CODES = {"460020", "460030"}

# 需换会话ID重试的错误码（会话级冲突，新ID可解决）
SESSION_CONFLICT_CODES = {"460919"}

# 拒答/澄清 ReplyMethod（response.completed 里的 ExtraInfo.ReplyMethod）
NO_REPORT_REPLY_METHODS = {"3", "15"}  # 3=拒答, 15=澄清确认
CONCURRENT_LIMIT_REPLY = "7"  # ReplyMethod=7 表示并发超限

# 澄清/索取信息话术关键词（仅短篇回复 < 4000 字时生效）
CLARIFY_KEYWORDS = [
    "请提供", "请补充", "请上传", "请确认", "请重新提供",
    "无法下载", "无法获取", "无法访问", "下载失败", "未找到日志",
    "缺少日志", "需要您提供", "需要您确认",
]

# 拒答话术关键词
REFUSAL_KEYWORDS = ["无法分析", "无法处理", "不能分析", "拒绝回答", "不予回答"]

# 回复完整收尾章节标志（出现 2 个以上说明分析主体已完成）
COMPLETE_SECTION_MARKERS = ["归因", "根因", "修复建议", "决策点", "待办与缺口", "结论"]


# ===== 配置读取 =====

def _get_adp_cfg() -> dict:
    """读取 adp 配置段，带默认值"""
    cfg = load_config().get("adp") or {}
    # jira_field 乱码兜底：历史配置被写坏（如 "Jira閾炬帴"）时回退到正确字段名
    _jf = cfg.get("jira_field") or ""
    if _jf and any(ch in _jf for ch in ("閾", "鏈", "锛", "�")):
        logger.warning("adp.jira_field 配置疑似乱码（%s），回退为 Jira链接", _jf)
        cfg = dict(cfg)
        cfg["jira_field"] = "Jira链接"
    return {
        "app_key": cfg.get("app_key", ""),
        "url": cfg.get("url", "https://wss.lke.cloud.tencent.com/adp/v2/chat"),
        "sandbox_base": cfg.get("sandbox_base", "https://sandbox.adp.cloud.tencent.com/files?path="),
        "attach_api": cfg.get("attach_api", "https://dpportal.apps.saic-gm.com/api/logAnalysis/attachments"),
        "attach_api_key": cfg.get("attach_api_key", ""),
        "attach_timeout": int(cfg.get("attach_timeout", 120)),
        "attach_retry_interval": int(cfg.get("attach_retry_interval", 10)),
        "attach_cache_ttl": int(cfg.get("attach_cache_ttl", 300)),
        "timeout": int(cfg.get("timeout", 3600)),
        "bitable_app_token": cfg.get("bitable_app_token", ""),
        "bitable_table_id": cfg.get("bitable_table_id", ""),
        "bitable_table_name": cfg.get("bitable_table_name", ""),
        "bitable_master_table_id": cfg.get("bitable_master_table_id", "") or "tblVezjvVi4oxh2a",
        "bitable_view_id": cfg.get("bitable_view_id", ""),
        "jira_field": cfg.get("jira_field", "Jira链接"),
        "save_dir": cfg.get("save_dir", "docs/adp_results"),
        "app_id": str(cfg.get("app_id", "") or ""),
        "space_id": str(cfg.get("space_id", "") or ""),
        # 企业级 API Key（Authorization: Bearer）：仅供 traceid 排查技能的只读查询使用，
        # 与应用级 AppKey 互不通用，兼容读取历史配置键 mcp_api_key
        "api_key": cfg.get("api_key", "") or cfg.get("mcp_api_key", "") or "",
        "trace_report_base": cfg.get("trace_report_base", "http://127.0.0.1:8060"),
        "trace_report_folder": cfg.get("trace_report_folder", ""),
        "sse_read_timeout": int(cfg.get("sse_read_timeout", 180)),
        # 迟到报告检测：第 1 轮等多久后用续接话术补报告（秒），第 2 轮全量重发兜底的等待（秒）
        "late_report_wait": int(cfg.get("late_report_wait", 120)),
        "late_report_wait2": int(cfg.get("late_report_wait2", 300)),
        "late_report_max_rounds": int(cfg.get("late_report_max_rounds", 2)),
        "report_folder": cfg.get("report_folder", ""),
        "batch_report_folder": cfg.get("batch_report_folder", ""),
    }


# ===== 工具函数 =====

def _fix_encoding(text: str) -> str:
    """修复 latin-1 误读的 UTF-8 乱码（ADP SSE 返回已知问题）"""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return text


# ===== traceid 排查技能（log-review-pan-scan）=====

_TRACE_SKILL_SUBDIR = os.path.join("tools", "skills", "log-review-pan-scan")


def _trace_skill_dir() -> str:
    from src.config import PROJECT_ROOT as _root
    return os.path.join(_root, _TRACE_SKILL_SUBDIR)


def _publish_md_to_feishu(title: str, md_content: str, folder_token: str = "") -> str:
    """把 Markdown 发布成飞书在线文档（可指定文件夹），返回长期链接（失败返回空串）"""
    try:
        from src.clients import feishu_client
        res = feishu_client.create_docx_document(title, md_content, folder_token=folder_token or "")
        url = (res or {}).get("url", "")
        if url:
            logger.info("已发布飞书文档: %s", url)
        return url
    except Exception as e:
        logger.warning("发布飞书文档失败: %s", str(e)[:150])
        return ""


def _run_trace_skill(jira_key: str, trace_id: str):
    """调用 log-review-pan-scan 技能导出 traceid 取证包，汇总为 md 报告。

    返回 (report_path, error)：成功 error 为空；失败 report_path 为空。
    """
    if not trace_id:
        return "", "无 trace_id", ""
    skill_dir = _trace_skill_dir()
    script = os.path.join(skill_dir, "scripts", "record_lookup.py")
    if not os.path.isfile(script):
        return "", "技能未安装（tools/skills/log-review-pan-scan）", ""
    cfg = _get_adp_cfg()
    evidence_dir = os.path.join(get_path("doc_dir"), "adp_results", jira_key, f"traceid_{trace_id[:8]}")
    os.makedirs(evidence_dir, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "ADP_API_KEY": str(cfg.get("api_key") or ""),
        "ADP_APP_ID": str(cfg.get("app_id") or ""),
        "ADP_SPACE_ID": str(cfg.get("space_id") or ""),
    })
    last_err = ""
    for days in (3, 1):
        try:
            proc = subprocess.run(
                [sys.executable, script, trace_id, "--days", str(days), "--refresh",
                 "--export", evidence_dir],
                cwd=skill_dir, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="ignore", timeout=240)
        except Exception as e:
            last_err = f"技能执行异常: {str(e)[:120]}"
            continue
        if proc.returncode == 0 and os.path.isfile(os.path.join(evidence_dir, "record.json")):
            break
        last_err = ((proc.stderr or "") + (proc.stdout or "")).strip()[:200] or f"exit={proc.returncode}"
    else:
        return "", last_err or "技能无输出", ""

    rec_path = os.path.join(evidence_dir, "record.json")
    if not os.path.isfile(rec_path):
        return "", last_err or "未生成 record.json", ""
    report_path = os.path.join(get_path("doc_dir"), "adp_results", jira_key, f"{jira_key}_traceid_report.md")
    try:
        with open(rec_path, encoding="utf-8") as f:
            rec = json.load(f)
        msg_path = os.path.join(evidence_dir, "session_messages.txt")
        messages = ""
        if os.path.isfile(msg_path):
            with open(msg_path, encoding="utf-8", errors="ignore") as f:
                messages = f.read()
        lines = [
            f"# {jira_key} traceid 排查报告",
            "",
            f"- traceid: `{trace_id}`",
            f"- 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "- 来源: log-review-pan-scan 1.0.0（record_lookup --export）",
            f"- 证据目录: `{evidence_dir}`",
            "",
            "## 智能体结论（answer）",
            "",
            str(rec.get("answer") or "（空）")[:8000],
            "",
            "## 用户问题（question）",
            "",
            str(rec.get("question") or "（空）")[:2000],
            "",
            "## 指标",
            "",
            "```json",
            json.dumps({k: v for k, v in rec.items() if k not in ("answer", "question")},
                       ensure_ascii=False, indent=2)[:2000],
            "```",
            "",
            "## 分析过程消息流（session_messages.txt）",
            "",
            "```text",
            messages[:12000] or "（空）",
            "```",
            "",
        ]
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        logger.info("traceid 排查报告已生成: %s", report_path)
        with open(report_path, encoding="utf-8") as f:
            _md = f.read()
        _folder = str(_get_adp_cfg().get("trace_report_folder") or "")
        _doc_url = _publish_md_to_feishu(f"{jira_key} traceid排查报告", _md, folder_token=_folder)
        return report_path, "", _doc_url
    except Exception as e:
        return "", f"报告生成失败: {str(e)[:120]}", ""


# ===== Step 1: dpportal 查询附件 =====

_ATTACH_CACHE = {}
_ATTACH_ROOT_CACHE = {}
_ATTACH_FALLBACK_ERROR = {}
_ATTACH_CACHE_LOCK = __import__("threading").Lock()
_ATTACH_CACHE_MAX_SIZE = 5000  # 缓存容量上限，超出时清理过期条目


def _set_attach_fallback_error(jira_key: str, reason: str) -> None:
    """记录当前 Jira 的 REST 兜底失败原因，供 run_adp_single 写回明确归因。"""
    with _ATTACH_CACHE_LOCK:
        if reason:
            _ATTACH_FALLBACK_ERROR[jira_key] = reason
        else:
            _ATTACH_FALLBACK_ERROR.pop(jira_key, None)


def get_attach_fallback_error(jira_key: str) -> str:
    """读取当前 Jira 的 REST 兜底失败原因。"""
    with _ATTACH_CACHE_LOCK:
        return str(_ATTACH_FALLBACK_ERROR.get(jira_key) or "")


def _prune_attach_cache():
    """清理过期的附件缓存条目（调用方须已持有锁）"""
    import time as _t
    now = _t.time()
    expired = [k for k, v in _ATTACH_CACHE.items() if now - v[0] > 600]  # 10分钟过期
    for k in expired:
        del _ATTACH_CACHE[k]
    # 同步清理 _ATTACH_ROOT_CACHE 中已不在 _ATTACH_CACHE 中的条目
    if expired:
        for k in expired:
            _ATTACH_ROOT_CACHE.pop(k, None)


def _pick_attach_root_cause(payload) -> str:
    """从查附件链接接口响应中提取 rootcause（兼容常见字段名）。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("rootCause", "root_cause", "rootcause", "rootCauseDesc",
                "root_cause_desc", "rootCauseText"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in ("data", "result"):
        val = payload.get(key)
        if isinstance(val, dict):
            got = _pick_attach_root_cause(val)
            if got:
                return got
    return ""


def get_attach_root_cause(jira_key: str) -> str:
    with _ATTACH_CACHE_LOCK:
        return str(_ATTACH_ROOT_CACHE.get(jira_key) or "")


def _cache_attach_root_cause(jira_key: str, payload) -> None:
    root = _pick_attach_root_cause(payload)
    if root:
        with _ATTACH_CACHE_LOCK:
            _ATTACH_ROOT_CACHE[jira_key] = root


def _query_attachments_dpportal(jira_key: str):
    """查询 dpportal 附件，返回带签名的、ADP 可直接下载的 URL。"""
    adp_cfg = _get_adp_cfg()
    attach_key = adp_cfg.get("attach_api_key") or os.environ.get("ADP_ATTACH_API_KEY", "")
    if not attach_key:
        logger.warning("dpportal 附件查询缺少 attach_api_key/ADP_ATTACH_API_KEY")
        return None
    import time as _t

    ttl = adp_cfg.get("attach_cache_ttl", 300)
    with _ATTACH_CACHE_LOCK:
        if len(_ATTACH_CACHE) >= _ATTACH_CACHE_MAX_SIZE:
            _prune_attach_cache()
        hit = _ATTACH_CACHE.get(jira_key)
        if hit and _t.time() - hit[0] < ttl:
            logger.info("dpportal 附件查询: %s 命中缓存（%d 个附件）", jira_key, len(hit[1]))
            return list(hit[1])

    logger.info("dpportal 查询附件: %s", jira_key)
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = httpx.post(
                adp_cfg["attach_api"],
                headers={"Content-Type": "application/json", "X-API-Key": attach_key},
                json={"jiraKey": jira_key},
                timeout=adp_cfg.get("attach_timeout", 120),
            )
            body_head = (resp.text or "")[:200].replace("\n", " ")
            if resp.status_code != 200:
                raise httpx.HTTPError(f"HTTP {resp.status_code}: {body_head}")
            try:
                data = resp.json()
            except Exception:
                raise httpx.HTTPError(f"响应非 JSON: {body_head!r}")
            if data.get("code") != 0:
                logger.warning("dpportal 附件查询业务错误: %s -> %s", jira_key, body_head)
                return []
            _cache_attach_root_cause(jira_key, data)
            attachments = data.get("data", {}).get("attachments", [])
            logger.info("dpportal 附件查询: %s 找到 %d 个附件", jira_key, len(attachments))
            with _ATTACH_CACHE_LOCK:
                _ATTACH_CACHE[jira_key] = (_t.time(), list(attachments))
            return attachments
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.HTTPError) as e:
            if attempt < max_attempts:
                wait = adp_cfg.get("attach_retry_interval", 10) * (2 ** (attempt - 1))
                logger.warning("dpportal 附件查询异常（第 %d/%d 次）: %s -> %s，%ds 后重试",
                               attempt, max_attempts, jira_key, str(e)[:120], wait)
                _t.sleep(wait)
                continue
            logger.error("dpportal 附件查询异常（重试耗尽）: %s -> %s", jira_key, str(e)[:150])
            return None
        except Exception as e:
            logger.error("dpportal 附件查询异常（不可重试）: %s -> %s", jira_key, e)
            return None
    return None


def _normalize_rest_attachments(raw_attachments: list) -> list:
    """把 Jira REST 附件元数据转换成现有附件过滤逻辑可识别的结构。"""
    normalized = []
    for att in raw_attachments or []:
        content = str(att.get("content") or att.get("url") or "").strip()
        if not content:
            continue
        item = dict(att)
        item["downloadUrl"] = content  # 仅用于本地过滤，下载后会替换为签名 URL
        if _is_valid_attachment(item):
            normalized.append(item)
    return normalized


def _download_rest_attachment(jira_key: str, att: dict, cfg: dict, deadline: float, stop_event=None) -> str:
    """下载单个 Jira 附件到本地缓存并校验大小，返回本地路径。"""
    from src.core import attachment_guard
    from src.services.adp_attachment_fallback import cache_path, jira_auth_headers

    path = cache_path(jira_key, att)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    remaining = max(1, int(deadline - time.time()))
    max_bytes = int(cfg.get("max_file_bytes") or attachment_guard.MAX_ATTACHMENT_BYTES)
    attachment_guard.stream_download(
        str(att.get("content") or att.get("url") or ""),
        jira_auth_headers(), path,
        timeout=int(cfg.get("download_timeout_seconds") or 1800),
        bugid=jira_key, max_bytes=max_bytes, filename=att.get("filename", ""),
        use_cache=True, stop_event=stop_event, deadline_seconds=remaining)
    expected = int(att.get("size") or 0)
    actual = os.path.getsize(path)
    if expected and actual != expected:
        raise RuntimeError(f"附件大小不一致: 期望 {expected}，实际 {actual}")
    return path


def _query_attachments_jira_rest(jira_key: str, progress_cb=None, stop_event=None) -> list:
    """dpportal 连续异常后的单 Jira 兜底：Jira REST 下载 → 本地签名 URL。"""
    from src.clients import jira_client
    from src.services.adp_attachment_fallback import (cleanup_expired, get_config,
                                                      is_ready, register_file,
                                                      remove_jira_files)

    cfg = get_config()
    if not is_ready(cfg):
        _set_attach_fallback_error(jira_key, "Jira REST 兜底未配置公网地址或签名密钥")
        logger.warning("Jira REST 附件兜底未启用: %s", jira_key)
        return None
    try:
        cleanup_expired(cfg=cfg)
        if progress_cb:
            progress_cb("attachments", "running", "dpportal 连续异常，切换 Jira REST 获取附件")
        issue = jira_client.fetch_issue(jira_key)
        raw = (issue.get("fields") or {}).get("attachment") or []
        attachments = _normalize_rest_attachments(raw)
        if not attachments:
            _set_attach_fallback_error(jira_key, "")
            logger.info("Jira REST 兜底: %s 无有效日志附件", jira_key)
            return []
        total_size = sum(int(a.get("size") or 0) for a in attachments)
        if cfg.get("max_total_bytes") and total_size > int(cfg["max_total_bytes"]):
            raise RuntimeError(f"Jira 附件总量超过限制: {total_size} bytes")
        started = time.time()
        deadline = started + int(cfg.get("download_timeout_seconds") or 1800)
        result = []
        for idx, att in enumerate(attachments, 1):
            if stop_event is not None and stop_event.is_set():
                raise TimeoutError("用户停止")
            if progress_cb:
                progress_cb("attachments", "running",
                            f"Jira REST 下载附件 {idx}/{len(attachments)}: {att.get('filename', '')}")
            path = _download_rest_attachment(jira_key, att, cfg, deadline, stop_event)
            registered = register_file(path, att.get("filename", ""), jira_key,
                                       att.get("mimeType", ""), cfg=cfg)
            item = {k: v for k, v in att.items() if k not in ("content", "url", "downloadUrl")}
            item.update({"filename": att.get("filename", ""), "size": att.get("size", 0),
                         "downloadUrl": registered["url"], "source": "jira_rest_fallback",
                         "attachment_id": att.get("id", "")})
            result.append(item)
        _set_attach_fallback_error(jira_key, "")
        logger.info("Jira REST 兜底完成: %s，%d 个附件", jira_key, len(result))
        return result
    except Exception as e:
        remove_jira_files(jira_key, cfg=cfg)
        reason = f"Jira REST 附件兜底失败: {str(e)[:160]}"
        _set_attach_fallback_error(jira_key, reason)
        logger.warning("%s (%s)", reason, jira_key, exc_info=True)
        return None


def query_attachments(jira_key: str, progress_cb=None, stop_event=None):
    """查询 JIRA 附件列表：默认走 dpportal，连续异常时单 Jira 走 REST 兜底。

    dpportal 返回签名 URL，可被 ADP 沙箱匿名下载；REST 兜底会先下载到本地，
    再生成 1 小时有效的公网签名 URL，绝不把 Jira 登录 URL 直接传给 ADP。
    """
    adp_cfg = _get_adp_cfg()
    if not (adp_cfg.get("attach_api_key") or os.environ.get("ADP_ATTACH_API_KEY", "")):
        logger.warning("dpportal 附件查询未配置 attach_api_key，不启用 REST 兜底: %s", jira_key)
        return None
    attachments = _query_attachments_dpportal(jira_key)
    if attachments is not None:
        _set_attach_fallback_error(jira_key, "")
        return attachments
    return _query_attachments_jira_rest(jira_key, progress_cb=progress_cb, stop_event=stop_event)


# ===== Step 2: 构建消息 + 调用 ADP SSE =====

def _build_signal(error_code: str, error_msg: str, reply_method: str,
                  response_status: str, has_cards: bool, request_ack: bool,
                  stream_exc: str, conversation_id: str = "", record_id: str = "") -> dict:
    """构造信号信息字典（SSE 流中采集的各类判别信号）"""
    return {
        "error_code": error_code,
        "error_msg": error_msg,
        "reply_method": reply_method,
        "response_status": response_status,
        "has_cards": has_cards,
        "request_ack": request_ack,
        "stream_exc": stream_exc,
        "conversation_id": conversation_id,
        "record_id": record_id,
    }


# 有效附件后缀（压缩包或 txt/log），用于过滤非日志附件
# 有效附件：压缩包（含任意分卷）/ 日志 / 文本
# 分卷覆盖：.zip.001 / .7z.001 / .001、.z01、.r00、.part01.rar、.tar.gz.001 等
_VALID_ATTACH_RE = re.compile(
    r'(?:\.(?:zipx?|rar|7z|tar|tgz|gz|bz2|xz|zst|lz4|cab|log|txt)'
    r'(?:\.(?:gz|bz2|xz|zst|lz4))?'
    r'(?:\.\d{1,4}|\.z\d{1,3}|\.r\d{2,3}|\.part\d{1,3}\.rar)?'
    r'|\.part\d{1,3}\.rar'
    r'|\.z\d{1,3}'
    r'|\.r\d{2,3}'
    r'|\.\d{3,4})$',
    re.IGNORECASE)


def _is_suffixless_logcat_name(name: str) -> bool:
    base = str(name or "").replace("\\", "/").split("/")[-1].strip().lower()
    return base == "logcat"


def _is_valid_attachment(att: dict) -> bool:
    """判断附件是否为有效的日志/分析文件（压缩包、txt 或无后缀 logcat）"""
    name = att.get("filename", "")
    url = att.get("downloadUrl", "")
    if not url:
        return False
    return bool(_VALID_ATTACH_RE.search(name)) or _is_suffixless_logcat_name(name)


def build_adp_message(jira_key: str, description: str, trigger_time: str, attachments: list) -> str:
    """拼接 ADP 入参消息，传递所有有效附件链接

    无后缀 logcat 优先级最低：只要还有其他有效日志附件，就不传 logcat；
    只有在没有其他有效附件时才使用 logcat 链接。
    """
    msg = f"JIRA号{jira_key}，描述: {description}，触发时间: {trigger_time}\n"
    msg += "日志附件下载链接：\n"
    valid = [att for att in attachments if _is_valid_attachment(att)]
    preferred = [att for att in valid if not _is_suffixless_logcat_name(att.get("filename", ""))]
    chosen = preferred or [att for att in valid if _is_suffixless_logcat_name(att.get("filename", ""))]
    count = 0
    for att in chosen:
        name = att.get("filename", "")
        size_mb = att.get("size", 0) / 1024 / 1024
        url = att.get("downloadUrl", "")
        msg += f"- {name} ({size_mb:.1f}MB): {url}\n"
        count += 1
    logger.info("ADP 消息: %s 附件链接（共 %d 个附件，过滤后 %d 个）", jira_key, len(attachments), count)
    return msg


def call_adp_sse_stream(message: str, keepalive_cb=None, max_retries: int = 3, stop_event=None,
                        conversation_id: str = None) -> tuple:
    """
    调用 ADP v2 SSE 接口（流式读取，支持心跳回调、自动重试和续接）
    :param keepalive_cb: 可选回调 fn(elapsed_sec)，每 30 秒调用一次用于 SSE 心跳
    :param max_retries: 连接失败时最大重试次数（默认 3 次）
    :param stop_event: 可选 threading.Event，设置后尽快中止流式读取
    :param conversation_id: 可选会话 ID（用于续接场景，复用同一会话上下文）
    返回: (full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, signal_info)
           signal_info 包含: error_code, error_msg, reply_method, response_status,
                             has_cards, request_ack, stream_exc
    """
    import time

    def _should_stop():
        return stop_event is not None and stop_event.is_set()

    def _interruptible_sleep(total_sec):
        """可中断的 sleep：每 0.5 秒检查 stop_event"""
        elapsed = 0.0
        while elapsed < total_sec:
            if _should_stop():
                return True
            time.sleep(min(0.5, total_sec - elapsed))
            elapsed += 0.5
        return False
    adp_cfg = _get_adp_cfg()
    # 是否为首次调用：传入 conversation_id 说明这是续接轮。
    # 续接轮由外层 run_adp_single 统一做续接决策，本层再检测会内外嵌套、放大耗时
    _is_first_call = conversation_id is None
    # 支持续接场景：复用传入的 conversation_id，否则生成新的
    conv_id = conversation_id or uuid.uuid4().hex[:32]
    if _should_stop():
        logger.info("ADP 调用前收到停止信号，直接中止: conv=%s", conv_id[:12])
        return "", [], None, 0, 0, "", _build_signal(
            "", "", "", "", False, False, "已停止", conversation_id=conv_id)
    payload = {
        "RequestId": uuid.uuid4().hex[:32],
        "ConversationId": conv_id,
        "AppKey": adp_cfg["app_key"],
        "VisitorId": "jira_analysis_user",
        "Contents": [{"Type": "text", "Text": message}],
        "Incremental": True,
        "Stream": "enable",
        "StreamingThrottle": 5,
    }
    logger.info("ADP 调用 SSE 接口（流式，超时 %ds，最多重试 %d 次，conv=%s）...",
                adp_cfg["timeout"], max_retries, conv_id[:12])
    last_err = None
    event_types_seen = set()
    logged_unknown = set()
    trace_id = ""
    conv_seen = ""  # response.created 里的 ConversationId（续接必须复用）
    record_seen = ""  # response.created 里的 RecordId（表格 recordid）
    # 信号采集变量（跨尝试累计，不重置）
    error_code = ""
    error_msg = ""
    reply_method = ""
    response_status = ""
    has_cards = False
    request_ack = False
    stream_exc = ""
    last_event_ts = 0.0
    for attempt in range(1, max_retries + 1):
        full_text = ""
        file_urls = []
        closeout_data = None
        start_ts = 0
        end_ts = 0
        t0 = time.time()
        last_keepalive = t0
        # 每次尝试重置流级信号（error_code 等保留最后一次）
        stream_exc = ""
        try:
            with httpx.stream(
                "POST", adp_cfg["url"],
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=httpx.Timeout(adp_cfg["timeout"], connect=30, read=int(adp_cfg.get("sse_read_timeout", 180))),
            ) as resp:
                if resp.status_code != 200:
                    logger.error("ADP SSE HTTP %d", resp.status_code)
                    return "", [], None, 0, 0, trace_id, _build_signal(
                        error_code, error_msg, reply_method, response_status, has_cards,
                        request_ack, f"HTTP {resp.status_code}", conversation_id=conv_seen, record_id=record_seen)
                if _should_stop():
                    logger.info("ADP SSE 收到停止信号，中止读取")
                    return full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, _build_signal(
                        error_code, error_msg, reply_method, response_status, has_cards,
                        request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
                for line in resp.iter_lines():
                    if _should_stop():
                        logger.info("ADP SSE 收到停止信号，中止读取")
                        return full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, _build_signal(
                            error_code, error_msg, reply_method, response_status, has_cards,
                            request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
                    # 心跳回调
                    now = time.time()
                    if keepalive_cb and now - last_keepalive >= 30:
                        keepalive_cb(round(now - t0, 1))
                        last_keepalive = now
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        continue
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    et = data.get("Type", "")
                    ts = int(data.get("Timestamp", 0))
                    _now_evt = time.time()
                    if et == "heartbeat" and last_event_ts and _now_evt - last_event_ts > 90:
                        logger.warning("ADP SSE 心跳间隔 %.0fs（>90s，疑似工具执行阻塞）",
                                       _now_evt - last_event_ts)
                    last_event_ts = _now_evt
                    event_types_seen.add(et)
                    # 未知事件类型每种只打一次（诊断用，不刷屏）
                    if et and et not in _KNOWN_EVENT_TYPES and et not in logged_unknown:
                        logged_unknown.add(et)
                        logger.info("ADP SSE 未知事件: Type=%s", et)
                    if et == "response.created":
                        if ts > 0:
                            start_ts = ts
                        _resp = data.get("Response") or {}
                        _conv = str(_resp.get("ConversationId") or "")
                        if _conv:
                            conv_seen = _conv
                        _rid = str(_resp.get("RecordId") or "")
                        if _rid:
                            record_seen = _rid
                        _extra = _resp.get("ExtraInfo") or {}
                        _tid = str(_extra.get("TraceId") or "").split(" / ")[0].strip()
                        # 以最后一次 response.created 的 traceid 为准
                        if _tid:
                            trace_id = _tid
                        elif _conv and not trace_id:
                            trace_id = _conv
                        # 兼容旧字段名（顶层）
                        for tid_key in ("TraceId", "trace_id", "TraceID", "ConversationId", "conversation_id"):
                            v = data.get(tid_key, "")
                            if v and not trace_id:
                                trace_id = str(v)
                                break
                        # 记录关键字段（不打印整段 JSON，避免日志被截断误读）
                        logger.info("ADP response.created: conv=%s record=%s trace=%s status=%s",
                                    _conv, _resp.get("RecordId", ""), trace_id,
                                    _resp.get("Status", ""))
                    # ---- 新增：request_ack 事件（请求被受理）----
                    if et == "request_ack":
                        request_ack = True
                        logger.debug("ADP request_ack: 请求已被受理")
                    # ---- 新增：error 事件（平台错误：致命/限流/安全拦截）----
                    if et == "error":
                        err_obj = data.get("Error") or {}
                        error_code = str(err_obj.get("Code") or "")
                        error_msg = str(err_obj.get("Message") or "")[:400]
                        logger.warning("ADP SSE 错误事件: code=%s msg=%s", error_code, error_msg[:120])
                        # 致命错误立即终止，不再消费后续事件
                        if error_code in FATAL_ERROR_CODES:
                            logger.error("ADP 致命错误 %s，立即终止", error_code)
                            break
                        # 限流错误也终止本轮（由上层决策是否重发）
                        if error_code in RATE_LIMIT_CODES or error_code in CAPACITY_LIMIT_CODES:
                            logger.warning("ADP 限流错误 %s，终止本轮", error_code)
                            break
                        # 可重试错误终止本轮（上层发"继续"续接）
                        if error_code in RETRYABLE_ERROR_CODES:
                            logger.warning("ADP 可重试错误 %s（模型超时等），终止本轮", error_code)
                            break
                        # 会话冲突终止本轮（上层换新ID重试）
                        if error_code in SESSION_CONFLICT_CODES:
                            logger.warning("ADP 会话冲突 %s，需换新ID重试", error_code)
                            break
                    # ---- 新增：response.completed 事件（本轮响应完成）----
                    if et == "response.completed":
                        resp_obj = data.get("Response") or {}
                        response_status = str(resp_obj.get("Status") or "")
                        extra_info = resp_obj.get("ExtraInfo") or {}
                        reply_method = str(extra_info.get("ReplyMethod") or "")
                        # 从 response.completed 的 Messages 兜底取完整回复
                        if not full_text:
                            for msg in (resp_obj.get("Messages") or []):
                                for c in (msg.get("Contents") or []):
                                    if c.get("Type") == "text":
                                        full_text += _fix_encoding(c.get("Text") or "")
                        logger.info("ADP response.completed: status=%s reply_method=%s",
                                    response_status, reply_method)
                    if ts > 0:
                        end_ts = ts
                    if et == "text.delta":
                        full_text += _fix_encoding(data.get("Text", ""))
                    elif et == "text.replace":
                        raw = _fix_encoding(data.get("Text", ""))
                        if '"ok"' in raw and '"html"' in raw:
                            try:
                                closeout_data = json.loads(raw)
                                logger.info("ADP closeout_data keys: %s", list(closeout_data.keys()))
                            except json.JSONDecodeError:
                                pass
                    elif et == "content.added":
                        content = data.get("Content", {})
                        ctype = content.get("Type") or ""
                        if ctype == "file":
                            finfo = content.get("File", {})
                            fname = finfo.get("FileName", "")
                            furl = finfo.get("FileUrl", "")
                            file_urls.append({"name": fname, "url": furl})
                            if fname.endswith(".html"):
                                logger.info("ADP SSE 捕获 HTML 文件: %s", fname)
                        # 新增：追问卡片/问卷检测
                        elif ctype in ("option_cards", "questionnaire"):
                            has_cards = True
                            logger.warning("ADP 智能体发出追问信号: type=%s", ctype)
                    elif et == "reference.added":
                        _ref = data.get("Reference") or data.get("Content") or {}
                        _ref_type = _ref.get("Type") or _ref.get("type") or ""
                        if _ref_type == "file":
                            _finfo = _ref.get("File") or _ref
                            _fname = _finfo.get("FileName") or _finfo.get("file_name") or ""
                            _furl = _finfo.get("FileUrl") or _finfo.get("file_url") or ""
                            if _fname and _furl and not any(f.get("name") == _fname for f in file_urls):
                                file_urls.append({"name": _fname, "url": _furl})
                                if _fname.endswith(".html"):
                                    logger.info("ADP SSE reference.added 捕获 HTML 文件: %s", _fname)
                        else:
                            # 首次出现的非 file 类型 reference.added，打日志便于排查数据结构
                            logger.info("ADP SSE reference.added 非 file 类型: type=%s keys=%s",
                                        _ref_type, list(_ref.keys()))
        except httpx.ReadTimeout:
            # 读超时（60s 无新数据）：非连接错误，检查停止信号后返回已收集的数据
            stream_exc = "读超时（60s 无新数据）"
            if _should_stop():
                logger.info("ADP SSE 读超时且收到停止信号，中止")
            else:
                logger.warning("ADP SSE 读超时（60s 无新数据），已收集 %d 字符", len(full_text))
            return full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, _build_signal(
                error_code, error_msg, reply_method, response_status, has_cards, request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
        except Exception as e:
            last_err = e
            stream_exc = "%s: %s" % (type(e).__name__, e)
            # 连接级错误（DNS/超时/断连）可重试，已收到数据则不重试
            is_conn_err = any(kw in str(e).lower() for kw in ["getaddrinfo", "connect", "timed out", "timeout", "connection"])
            if is_conn_err and not full_text and attempt < max_retries:
                wait = 10 * attempt
                logger.warning("ADP SSE 连接失败（第 %d/%d 次）: %s，%ds 后重试...", attempt, max_retries, e, wait)
                if keepalive_cb:
                    keepalive_cb(round(time.time() - t0, 1))
                if _interruptible_sleep(wait):
                    logger.info("ADP SSE 重试等待中被停止")
                    return "", [], None, 0, 0, trace_id, _build_signal(
                        error_code, error_msg, reply_method, response_status, has_cards, request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
                continue
            logger.error("ADP SSE 流式读取异常: %s", e)
            return full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, _build_signal(
                error_code, error_msg, reply_method, response_status, has_cards, request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
        # 成功完成，跳出重试循环
        break
    else:
        # 所有重试均失败
        stream_exc = "连接失败，已重试 %d 次: %s" % (max_retries, last_err)
        logger.error("ADP SSE %s", stream_exc)
        return "", [], None, 0, 0, trace_id, _build_signal(
            error_code, error_msg, reply_method, response_status, has_cards, request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)
    # closeout 兜底
    if closeout_data is None:
        for pattern in [r'\{[^{}]*"ok"\s*:\s*true[^{}]*"html"[^{}]*\}', r'\{[^{}]*"case_id"[^{}]*\}']:
            m = re.search(pattern, full_text)
            if m:
                try:
                    closeout_data = json.loads(m.group())
                    break
                except json.JSONDecodeError:
                    pass
    # ---- 迟到报告检测：仅在流耗时 > 5 分钟时触发，短流说明连接异常中断 ----
    def _has_downloadable_report():
        """检查是否有真正可下载的报告链接（agent.adp-cos.com CDN 或 file_urls 中的 HTML）"""
        if re.search(r'agent\.adp-cos\.com', full_text):
            return True
        if any(f.get("name", "").endswith(".html") and "meta" not in f.get("name", "").lower()
               for f in file_urls):
            return True
        return False

    stream_sec = (end_ts - start_ts) / 1000 if start_ts and end_ts else 0
    # 内容安全拦截（460502）不在本层处理：交外层 run_adp_single 发脱敏续接话术。
    # 本层若全量重发，会把被拦截的原文再送一遍，大概率再次触发拦截，还白白重跑整轮推理
    _late_rounds = int(adp_cfg.get("late_report_max_rounds", 2))
    # 正文结尾没形成完整句子 → 属于"没写完"，交外层发"继续"推进，
    # 不能在这里发"只补报告"话术（此时无结论可投影，智能体只会反过来确认意图）
    _tail_incomplete = _ends_with_incomplete_sentence(full_text or "")
    if _tail_incomplete:
        logger.info("ADP 正文结尾不完整（%s），跳过迟到报告检测，交外层发继续",
                    (full_text or "").rstrip()[-20:])
    if (full_text and len(full_text) > 500 and not _has_downloadable_report()
            and error_code not in FATAL_ERROR_CODES
            and error_code not in CONTENT_SAFETY_CODES
            and _is_first_call
            and not _tail_incomplete):
        if stream_sec <= 300:
            logger.info("ADP 正常收口但无报告（%.0fs < 5分钟），跳过迟到检测", stream_sec)
        else:
            for round_idx in range(_late_rounds):
                # 第 1 轮短等待 + 续接话术；第 2 轮长等待 + 全量重发兜底
                wait_sec = (int(adp_cfg.get("late_report_wait", 120)) if round_idx == 0
                            else int(adp_cfg.get("late_report_wait2", 300)))
                logger.info("ADP 无 HTML 报告信号（conv=%s trace=%s），%d 秒后尝试第 %d 轮续接...",
                            conv_id[:12], trace_id[:12], wait_sec, round_idx + 1)
                if keepalive_cb:
                    keepalive_cb(round(time.time() - t0, 1))
                if _interruptible_sleep(wait_sec):
                    logger.info("ADP 续接等待中被停止")
                    break
                # 第 1 轮用我们的续接话术（复用同一会话，平台基于已有上下文补报告，
                # 不重拉附件、不重复整轮推理）；第 2 轮回退全量重发，保证报告最终能落地
                _use_prompt = (round_idx == 0)
                logger.info("续接 ADP 会话（第 %d 轮，%s）...", round_idx + 1,
                            "续接话术" if _use_prompt else "全量重发兜底")
                prev_text_len = len(full_text)
                prev_file_count = len(file_urls)
                if _should_stop():
                    logger.info("ADP 内层续接前收到停止信号，取消第 %d 轮: conv=%s", round_idx + 1, conv_id[:12])
                    break
                try:
                    payload2 = dict(payload)
                    payload2["RequestId"] = uuid.uuid4().hex[:32]
                    # 复用平台认可的会话（平台 response.created 返回的 ConversationId 优先），
                    # 保证续接时上下文不丢、不会另起一轮全量分析
                    if conv_seen:
                        payload2["ConversationId"] = conv_seen
                    if _use_prompt:
                        payload2["Contents"] = [{"Type": "text", "Text": LATE_REPORT_CONTINUE_PROMPT}]
                    client2 = httpx.Client(timeout=httpx.Timeout(adp_cfg["timeout"], connect=30))
                    try:
                        with client2.stream("POST", adp_cfg["url"], json=payload2,
                                            headers={"Content-Type": "application/json"}) as sse_resp:
                            if sse_resp.status_code == 200:
                                new_text_len = 0
                                for line in sse_resp.iter_lines():
                                    if _should_stop():
                                        logger.info("ADP 续接 SSE 收到停止信号")
                                        break
                                    if not line or not line.startswith("data: "):
                                        continue
                                    data_str = line[6:]
                                    if data_str == "[DONE]":
                                        break
                                    try:
                                        data = json.loads(data_str)
                                    except json.JSONDecodeError:
                                        continue
                                    et = data.get("Type", "")
                                    ts = int(data.get("Timestamp", 0))
                                    event_types_seen.add(et)
                                    if et and et not in _KNOWN_EVENT_TYPES and et not in logged_unknown:
                                        logged_unknown.add(et)
                                        logger.info("ADP 续接 SSE 未知事件: Type=%s", et)
                                    if ts > 0:
                                        end_ts = ts
                                    if et == "text.delta":
                                        chunk = _fix_encoding(data.get("Text", ""))
                                        full_text += chunk
                                        new_text_len += len(chunk)
                                    elif et == "text.replace":
                                        raw = _fix_encoding(data.get("Text", ""))
                                        if '"ok"' in raw and '"html"' in raw:
                                            try:
                                                closeout_data = json.loads(raw)
                                            except json.JSONDecodeError:
                                                pass
                                    elif et == "content.added":
                                        content = data.get("Content", {})
                                        if content.get("Type") == "file":
                                            finfo = content.get("File", {})
                                            fname = finfo.get("FileName", "")
                                            furl = finfo.get("FileUrl", "")
                                            file_urls.append({"name": fname, "url": furl})
                                            if fname.endswith(".html"):
                                                logger.info("ADP 续接 SSE 捕获 HTML 文件: %s", fname)
                                    elif et == "reference.added":
                                        _ref = data.get("Reference") or data.get("Content") or {}
                                        _ref_type = _ref.get("Type") or _ref.get("type") or ""
                                        if _ref_type == "file":
                                            _finfo = _ref.get("File") or _ref
                                            _fname = _finfo.get("FileName") or _finfo.get("file_name") or ""
                                            _furl = _finfo.get("FileUrl") or _finfo.get("file_url") or ""
                                            if _fname and _furl and not any(f.get("name") == _fname for f in file_urls):
                                                file_urls.append({"name": _fname, "url": _furl})
                                                if _fname.endswith(".html"):
                                                    logger.info("ADP 续接 SSE reference.added 捕获 HTML 文件: %s", _fname)
                                        else:
                                            logger.info("ADP 续接 SSE reference.added 非 file 类型: type=%s keys=%s",
                                                        _ref_type, list(_ref.keys()))
                                logger.info("ADP 续接第 %d 轮完成: 新增 %d 字符, file_urls=%d, closeout=%s",
                                            round_idx + 1, new_text_len, len(file_urls), closeout_data is not None)
                    finally:
                        client2.close()
                except Exception as e:
                    logger.warning("ADP 续接会话第 %d 轮失败: %s", round_idx + 1, e)
                    break
                # 有报告信号了，不再等待
                if _has_downloadable_report():
                    logger.info("ADP 续接第 %d 轮检测到 HTML 报告信号", round_idx + 1)
                    break
                # 无变化：第 1 轮（续接话术）没拿到报告时继续第 2 轮全量重发兜底；
                # 只有最后一轮仍无变化才真的停止
                has_change = (len(full_text) > prev_text_len or len(file_urls) > prev_file_count)
                if not has_change:
                    if round_idx == 0 and _late_rounds > 1:
                        logger.info("ADP 续接第 1 轮无新内容，继续第 2 轮全量重发兜底")
                        continue
                    logger.info("ADP 续接第 %d 轮无新内容，停止等待", round_idx + 1)
                    break
    elapsed_sec = (end_ts - start_ts) / 1000 if start_ts and end_ts else 0
    # trace_id 兑底：从 closeout_data 或 payload 中获取
    if not trace_id and closeout_data:
        for tid_key in ("trace_id", "TraceId", "TraceID", "conversation_id", "ConversationId"):
            v = closeout_data.get(tid_key, "")
            if v:
                trace_id = str(v)
                break
    if not trace_id:
        trace_id = payload.get("ConversationId", "")
    logger.info("ADP 分析完成: %d 字符, 耗时 %.0fs, trace_id=%s, SSE 事件类型: %s",
                len(full_text), elapsed_sec, trace_id, sorted(event_types_seen))
    return full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, _build_signal(
        error_code, error_msg, reply_method, response_status, has_cards, request_ack, stream_exc, conversation_id=conv_seen, record_id=record_seen)


def call_adp_sse(message: str) -> tuple:
    """调用 ADP v2 SSE 接口（兼容旧调用）"""
    return call_adp_sse_stream(message)


# ADP 调用链路：统一使用 SSE 流式通道（AppKey + /adp/v2/chat），支持流式增量进度与同会话续接。



# ===== Step 3: 提取分析结果 =====

def _strip_module_pid(value: str) -> str:
    """去掉模块名里的 pid 信息，例如 GmDeviceConnectionPlan（pid 2489）。"""
    text = str(value or "")
    text = re.sub(r"\s*[（(]\s*pid\s*[:=]?\s*\d+\s*[）)]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*pid\s*[:=]\s*\d+", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip(" ，,;；")


def _extract_problem_module(text: str) -> str:
    """从分析文本中提取问题模块（归位/问题所在域）"""
    # ADP 专有模式：全文搜索取最后匹配（高度特异，不会误匹配中间文本）
    adp_patterns = [
        r"断点模块[：:：]\s*(.+?)(?:（pid|\(pid|\n|$)",       # ADP 标准格式
    ]
    for p in adp_patterns:
        matches = re.findall(p, text, re.IGNORECASE)
        if matches:
            return _strip_module_pid(matches[-1].strip("*").strip())
    # 通用模式：仅搜索末尾 5000 字符（避免误匹配中间分析文本）
    tail = text[-5000:] if len(text) > 5000 else text
    generic_patterns = [
        r"问题在\s*\*?\*?(上游[^\uff0c\u3002\n]+|车端[^\uff0c\u3002\n]+|云端[^\uff0c\u3002\n]+)",
        r"归位[：:]\s*(\S+)",
        r"归位.*?(external|internal|上游|车端|云端)",
        r"问题所在模块[：:：]*\s*[\*]*(.+?)[\*]*(?:\n|$)",
        r"问题(?:归属|所在|模块)[^\n]*[：:：]\s*(.+?)(?:\n|$)",
        r"(?:归因|归属|定位|问题域|责任方)[：:：]\s*(.+?)(?:\n|$)",
        r"(?:属于|定位到|定位在|归因于|归到)\s*(.{4,40}?)(?:[\uff0c\u3002\n。]|$)",
    ]
    for p in generic_patterns:
        m = re.search(p, tail, re.IGNORECASE)
        if m:
            return _strip_module_pid(m.group(1).strip("*").strip())
    return ""


def _extract_module_from_html(html_path: str) -> str:
    """从 HTML 报告中提取断点模块/现象承载模块值（优先级最高）"""
    if not html_path or not os.path.isfile(html_path):
        return ""
    try:
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        # HTML 结构：<strong>断点模块：</strong>值<br> 或 <strong>现象承载模块：</strong>值<br>
        for kw in ("断点模块", "现象承载模块"):
            m = re.search(
                rf'<strong>\s*{kw}[：:]\s*</strong>\s*(.+?)(?:<br|<strong|</div)',
                content, re.DOTALL)
            if m:
                val = re.sub(r'<[^>]+>', '', m.group(1)).strip()
                if val:
                    return _strip_module_pid(val)
        # 降级纯文本匹配
        for kw in ("断点模块", "现象承载模块"):
            m = re.search(rf'{kw}[：:：]\s*(.+?)(?:\n|$)', content)
            if m:
                val = re.sub(r'<[^>]+>', '', m.group(1)).strip()
                if val:
                    return _strip_module_pid(val)
    except Exception:
        pass
    return ""


def _extract_repo_from_html(html_path: str) -> str:
    """从 HTML 报告中提取「所属仓库」值。

    报告里该字段有两种写法：
      <strong>所属仓库：</strong>PATACSettings<br>
      <strong>所属仓库（需复核）：</strong>PATACSettings / SGMOnlineMusicS<br>
    """
    if not html_path or not os.path.isfile(html_path):
        return ""
    try:
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        m = re.search(
            r"<strong>\s*所属仓库(?:（[^）]*）)?[：:]\s*</strong>\s*(.+?)(?:<br|<strong|</div)",
            content, re.DOTALL)
        if not m:
            # 降级纯文本匹配
            m = re.search(r"所属仓库(?:（[^）]*）)?[：:：]\s*(.+?)(?:\n|$)", content)
        if m:
            val = re.sub(r"<[^>]+>", "", m.group(1)).strip()
            return val
    except Exception:
        pass
    return ""


def _extract_root_cause(text: str) -> str:
    """从分析文本中提取 root cause（支持 ADP 根因归属、现象级归因、定位归因等格式）"""
    # ADP 专有模式：全文搜索取最后匹配（高度特异）
    adp_patterns = [
        r"根因归属[：:：]\s*(.+?)(?:\n|$)",                 # ADP 标准格式
        r"现象级归因[：:：]\s*(.+?)(?:\n|$)",                # ADP 现象级归因
        r"##\s*定位归因[^\n]*\n+\*\*结论\*\*[：:：]\s*(.+?)(?:\n|$)",  # 定位归因 + **结论**：
        r"###\s*归因[（(][^\n)]*[）)]\s*\n+(.{10,300}?)(?:\n\n|\n(?=###)|$)",  # ### 归因（为什么断）
    ]
    for p in adp_patterns:
        matches = re.findall(p, text, re.IGNORECASE)
        if matches:
            val = matches[-1].strip()
            # 清除 HTML 标签残留
            val = re.sub(r'<[^>]+>', '', val).strip()
            return val
    # 通用模式：仅搜索末尾 5000 字符
    tail = text[-5000:] if len(text) > 5000 else text
    generic_patterns = [
        r"结论[：:：]\s*(.+?)(?:\n|$)",
        r"\*\*结论\*\*[：:：]\s*(.+?)(?:\n|$)",              # **结论**：加粗格式
        r"根因[：:：]\s*(.+?)(?:\n|$)",
        r"根本原因[：:：]\s*(.+?)(?:\n|$)",
        r"根本原因[是：:：]\s*(.+?)(?:\*\*|\n)",
        r"root\s*cause[：:：]\s*(.+?)(?:\n|$)",
        r"分析结论[^\n]*\n+(.{10,200}?)(?:\n\n|$)",
        r"##\s*结论\s*\n+(.{10,200}?)(?:\n\n|$)",
        r"诊断结论[：:：]*\s*(.+?)(?:\n|$)",
        r"(?:最终|总结|收案)[^\n]*结论[：:：]*\s*(.{10,200}?)(?:\n|$)",
        r"(?:rootcause|根因分析|故障原因|问题原因)[：:：]\s*(.{5,200}?)(?:\n|$)",
        r"判定[：:：]\s*(.{10,200}?)(?:\n|$)",
    ]
    for p in generic_patterns:
        m = re.search(p, tail, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            val = re.sub(r'<[^>]+>', '', val).strip()
            return val
    return ""


def _extract_confidence(text: str) -> str:
    """从分析文本中提取置信度（支持多种格式，返回值范围 0~1 的小数或百分比）

    修复：旧版 ``[0-9]+\\.?[0-9]*`` 在 'confidence 我给 0.7' 等中文间隔场景下
    findall 最后一条可能为空匹配，导致返回空字符串。
    新版策略：只取有效数值匹配，并做 0~1 范围校验。
    """
    # 精确模式（高优先级，有明确分隔符）
    precise_patterns = [
        r"自评置信度\s*([0-9]+\.?[0-9]*)",                # 自评置信度 0.85
        r"置信度\s*[:：：]\s*自评\s*([0-9]+\.?[0-9]*)",     # 置信度：自评 0.85
        r"confidence\s*[=：:]\s*([0-9]+\.?[0-9]*)",       # confidence=0.7 / confidence: 0.7
        r"置信度\s*[:：：]?\s*([0-9]+\.?[0-9]*)",          # 置信度 0.85
        r"置信度\s*[:：：]?\s*([0-9]+%)",                  # 置信度 85%
    ]
    # 宽松模式（ADP 特有格式：中文间隔、上下文提及）
    loose_patterns = [
        r"confidence\s*[给为定填评]\s*([0-9]+\.?[0-9]*)",  # confidence 我给 0.7 / confidence 定为 0.8
        r"confidence\s+(?:should\s+be\s+)?([0-9]\.[0-9]+)",  # confidence 0.7 / confidence should be 0.8
        r"conf(?:idence)?\s*[=：:]\s*([0-9]\.[0-9]+)",     # conf=0.7 / conf: 0.8
        r"置信\s*[:：：]?\s*([0-9]+\.?[0-9]*)",            # 置信 0.85 / 置信：0.85（无"度"字）
    ]
    # 第一步：精确模式全文搜索，取最后匹配
    for p in precise_patterns:
        matches = re.findall(p, text, re.IGNORECASE)
        # 过滤空匹配和无效值
        valid = [m for m in matches if m and m not in ("0", "0.0")]
        if valid:
            return _validate_confidence(valid[-1])
    # 第二步：宽松模式全文搜索，取最后匹配
    for p in loose_patterns:
        matches = re.findall(p, text, re.IGNORECASE)
        valid = [m for m in matches if m]
        if valid:
            return _validate_confidence(valid[-1])
    return ""


def _validate_confidence(raw: str) -> str:
    """校验置信度值有效性，返回规范化字符串或空串"""
    if not raw:
        return ""
    # 百分比格式
    if raw.endswith("%"):
        try:
            v = float(raw[:-1])
            return raw if 0 < v <= 100 else ""
        except ValueError:
            return ""
    # 小数格式
    try:
        v = float(raw)
        if 0 < v <= 1:
            return raw
        if 1 < v <= 100:
            # 可能是百分数漏了%，转换
            return f"{v / 100:.2f}"
        return ""
    except ValueError:
        return ""


def _resolve_lke_short_link(url: str, timeout: int = 15) -> str:
    """解析 lke.cloud.tencent.com 短链，跟随 302 跳转拿到签名 URL。
    成功返回签名 URL；失败或无跳转则返回原始 url。
    """
    if not url or "lke.cloud.tencent.com" not in url:
        return url
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            resp = client.get(url)
            if resp.status_code in (301, 302, 303, 307, 308):
                resolved = resp.headers.get("location", "")
                if resolved and resolved != url:
                    logger.info("ADP lke 短链解析成功: %s -> %s",
                                url[:60], resolved[:80])
                    return resolved
            logger.warning("ADP lke 短链解析失败: %s (HTTP %d)", url[:60], resp.status_code)
    except Exception as e:
        logger.warning("ADP lke 短链解析异常: %s -> %s", url[:60], e)
    return url


def _generated_report_path(text: str) -> str:
    """从交付物文本中还原报告 HTML 的完整 /workdir 路径。

    ADP 常把目录和相对文件名分两行输出，例如：
      /workdir/case_.../
      - 分析报告：out/report_full_....html
    """
    base_m = re.search(r"(/workdir/case_[A-Za-z0-9_\-]+/)", text or "")
    name_m = re.search(r"out/(report_(?:full|degraded|sanitized)[A-Za-z0-9_\-]*\.html)", text or "")
    if base_m and name_m:
        return base_m.group(1) + "out/" + name_m.group(1)
    full_m = re.search(r"(/workdir/case_[A-Za-z0-9_\-]+/out/report_[A-Za-z0-9_\-]+\.html)", text or "")
    return full_m.group(1) if full_m else ""


def _extract_report_url(text: str, file_urls: list) -> tuple:
    """从文本或 file_urls 中提取报告链接。

    优先级：
      1) 文本中 signed agent.adp-cos.com
      2) file_urls 中 signed .html
      3) lke 短链（解析成功才用；失败继续 fallback）
      4) 无签名 HTML
      5) sandbox 报告路径
    """
    # 1. 文本中 agent.adp-cos.com 的签名/无签名 URL
    signed_url, signed_name = "", ""
    unsigned_url, unsigned_name = "", ""
    for m in re.finditer(r'(https?://agent\.adp-cos\.com/[^\s)"\']*(?:report_|out/)[^\s)"\']*\.html[^\s)"\']*)', text):
        url = m.group(1)
        name_m = re.search(r'(report_[^\s)"\'/?]*\.html)', url)
        name = name_m.group(1) if name_m else url.split("/")[-1].split("?")[0]
        if "q-sign" in url and not signed_url:
            signed_url, signed_name = url, name
        elif "q-sign" not in url and not unsigned_url:
            unsigned_url, unsigned_name = url, name
    if signed_url:
        return signed_name, signed_url

    # 2. file_urls 中 signed .html（优先于 lke 短链，避免短链 404 时丢掉真报告）
    signed_fu, unsigned_fu = None, None
    lke_candidates = []
    for f in (file_urls or []):
        name = f.get("name", "")
        url = f.get("url", "")
        if not (name.endswith(".html") and "meta" not in name.lower() and url):
            continue
        if "lke.cloud.tencent.com" in url:
            resolved = _resolve_lke_short_link(url)
            if resolved and resolved != url:
                if "q-sign" in resolved and not signed_fu:
                    signed_fu = (name, resolved)
                else:
                    lke_candidates.append((name, resolved))
            else:
                lke_candidates.append((name, url))
            continue
        if "q-sign" in url and not signed_fu:
            signed_fu = (name, url)
        elif not unsigned_fu:
            unsigned_fu = (name, url)
    if signed_fu:
        return signed_fu

    # 3. 文本中的 lke 短链：解析失败不能直接返回原短链，继续 fallback
    m = re.search(r'(https?://lke\.cloud\.tencent\.com/s/[A-Za-z0-9]+)', text)
    if m:
        url = m.group(1)
        name = re.search(r'(report_[A-Za-z0-9_\-]+\.html)', text[max(0, m.start() - 500):m.end() + 200])
        resolved = _resolve_lke_short_link(url)
        if resolved and resolved != url:
            return (name.group(1) if name else "adp_report.html"), resolved
        logger.warning("ADP lke 短链未能解析，继续使用 file_urls/无签名报告 fallback: %s", url)

    # 4. 无签名 HTML（file_urls 优先于文本裸链接）
    if unsigned_fu:
        return unsigned_fu
    if unsigned_url:
        return unsigned_name, unsigned_url

    # 5. sandbox 报告路径（401 不可下载，仅作链接展示）
    mm = re.search(r'(https?://sandbox\.adp\.cloud\.tencent\.com/files\?path=[^\s)"\']*report_[^\s)"\']*\.html)', text)
    if mm:
        url = mm.group(1)
        name = re.search(r'(report_[^\s)"\'/?]*\.html)', url)
        return (name.group(1) if name else "report.html"), url
    path = _generated_report_path(text)
    if path:
        name = path.rsplit("/", 1)[-1]
        return name, f"https://sandbox.adp.cloud.tencent.com/files?path={path}"
    return "", ""


# ===== 回复形态判断辅助函数 =====

# 结尾残缺：句子停在连接符上（逗号、顿号、冒号、未闭合括号等）
DANGLING_TAIL_CHARS = "，,、：:；;（(【[「《\"'“”‘’~-—"
# 结尾残缺：以引导词收尾（后面本该有内容却没写出来）
DANGLING_TAIL_PATTERN = re.compile(
    r"(如下表|如下所示|如下|以下|例如|比如|包括|首先|其次|然后|最后|因此|所以|因为|由于|"
    r"但是|然而|以及|或者|具体|详见|即|第[一二三][步点项条个]?)$"
)


# 末字属于"未完成/半途"词尾时，才认为句子是被硬切断的；
# 末字是实词（如"证据材料""建议"）→ 是完整短语，只是没写句末标点，不按半句处理
CUT_OFF_TAIL_CHARS = set(
    "下中里内外前后间时仍在未待要将正把被给和与或但而并则且就都也又再更最很太"
)


def _ends_with_cut_off(reply: str) -> bool:
    """末行是被硬切断的半句话 → 判为"没写完"。

    典型场景：正文最后停在"仍在下""数据层准备（档 0 下"这类半句上，
    说明流被中断而不是正常收尾。这类正文没有结论可投影，不能按"只补报告"
    处理（智能体只会反过来确认意图），应由外层发"继续"让它接着写完。
    """
    import re as _re
    text = (reply or "").rstrip()
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    raw = lines[-1]
    last = _re.sub(r"^(?:[-*+•>#]+\s*|\d+[.、)）]\s*|\([^)]{0,8}\)\s*)+", "", raw).strip()
    if not last or not _re.search(r"[\w一-鿿]", last):
        return False
    # 已有句末标点 → 是完整句子
    if _re.search(r"[。！？!?…）)】」》\"'”’]", last):
        return False
    # 含其它标点（逗号/冒号/括号等）→ 是短语而不是被切断的半句
    if _re.search(r"[，,、：:；;（）()【】\[\]「」《》…~—\-\"“”']", last):
        return False
    # 标题行 / 表格行 / 代码行 / 链接行 → 不是句子
    if raw.startswith("#") or raw.startswith("```") or "|" in raw:
        return False
    if "http" in last or "www." in last:
        return False
    # 纯耗时/容量行（如"已处理 22m49s"）→ 不是句子
    if _re.search(r"\d+(\.\d+)?\s*(ms|s|秒|分钟|分|小时|h|MB|GB|KB|%)$", last, _re.I):
        return False
    # 末字不是"未完成"词尾 → 是完整短语（只是没写句末标点）
    if last[-1] not in CUT_OFF_TAIL_CHARS:
        return False
    # 末行过长通常是被截在中间的正常段落，不按半句处理
    return len(last) <= 8


def _ends_with_incomplete_sentence(reply: str) -> bool:
    """结尾没有形成完整的一句话 → 判为截断。

    只看最后一行（剥掉列表符号与 markdown 标记），避免把正常的列表收尾误判成截断。
    """
    import re as _re
    text = (reply or "").rstrip()
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    last = _re.sub(r"^(?:[-*+•>#]+\s*|\d+[.、)）]\s*|\([^)]{0,8}\)\s*)+", "", lines[-1]).strip()
    if not last:
        return False
    # 纯符号行（分隔线、标题符等）不是句子，不参与判定
    if not _re.search(r"[\w一-鿿]", last):
        return False
    # 括号/引号不成对 → 断在半截
    for _l, _r in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]"),
                   ("「", "」"), ("《", "》"), ("“", "”")):
        if last.count(_l) != last.count(_r):
            return True
    # 停在连接符上 → 句子没写完
    if last[-1] in DANGLING_TAIL_CHARS:
        return True
    # 以引导词收尾 → 后面本该有内容却没有
    if DANGLING_TAIL_PATTERN.search(last):
        return True
    # 末行是被硬切断的半句话（如"仍在下"）→ 同样是没写完
    if _ends_with_cut_off(text):
        return True
    return False


def _looks_truncated(reply: str) -> bool:
    """疑似截断：
    1) 长文 + 无收尾章节 + 非终止符结尾（原三条件）；
    2) 结尾没有形成完整的一句话（停在连接符/未闭合符号/引导词处）。
    """
    text = reply or ""
    if not text:
        return False
    if len(text) >= 2000:
        if any(k in text for k in COMPLETE_SECTION_MARKERS):
            # 已有收尾章节时，只在结尾明显残缺时才判截断
            return _ends_with_incomplete_sentence(text)
        if text.rstrip()[-1:] not in "。！？!?…）)】」》\"'":
            return True
        return _ends_with_incomplete_sentence(text)
    # 短文本：只判「结尾没形成完整句子」，并排除澄清/拒答话术（它们不是截断）
    if len(text) < 10:
        return False
    # 末行被硬切断 → 一定是没写完（不受澄清/拒答关键词排除影响）
    if _ends_with_cut_off(text):
        return True
    if any(k in text for k in CLARIFY_KEYWORDS) or any(k in text for k in REFUSAL_KEYWORDS):
        return False
    return _ends_with_incomplete_sentence(text)


CONCLUDED_MARKERS = ["没有可推进", "分析完成", "无更多工作", "请给新指令",
                    "已收口", "无进一步", "没有更多", "无实质工作"]

# 智能体"收案"信号：ADP 判读流程的 closeout 动作，出现即表示报告已渲染完成、
# 只差上传，属于"报告即将产出"的强信号（此时发"继续"即可推动其完成交付）
CASE_CLOSED_MARKERS = ["收案成功", "收案完成"]

# 智能体回复"继续"后表示"已完成/要交付报告"的关键词
DELIVERY_MARKERS = [
    "生成可观测性分析报告", "生成分析报告", "生成 HTML 报告", "生成HTML报告",
    "上传文件", "生成报告并上传", "交付", "收口",
    "继续完成任务", "分析已完成", "生成最终报告",
]


def _looks_concluded(reply: str) -> bool:
    """智能体明确表示已收口/没有可推进的工作"""
    text = reply or ""
    return any(k in text for k in CONCLUDED_MARKERS)


def _looks_case_closed(reply: str) -> bool:
    """智能体已完成"收案"（closeout）：报告已渲染、只差上传，报告快要出了"""
    text = reply or ""
    return any(k in text for k in CASE_CLOSED_MARKERS)


def _looks_truncated_mid_tool(reply: str) -> bool:
    """结尾卡在工具调用/参数标签内，或标签未成对 → 判为流中断"""
    import re as _re
    text = (reply or "").rstrip()
    if not text:
        return False
    low = text.lower()
    # 结尾是半截标签名（</inv、</param、<parameter 等）
    if _re.search(r"</?(inv|invoke|param|parameter)[a-z]*$", low):
        return not _looks_concluded(text)
    if text.endswith(("</parameter>", "</invoke>", "<parameter>", "<parameter")):
        return not _looks_concluded(text)
    if low.count("<invoke") != low.count("</invoke>"):
        return True
    if low.count("<parameter") != low.count("</parameter>"):
        return True
    return False


def _looks_like_clarify_or_refusal(reply: str, reply_method: str) -> tuple:
    """智能体正常收口但在等用户补充/拒答 → 发"继续"无意义。
    返回 (is_clarify_or_refusal, reason)"""
    # 平台结构化信号优先于文本猜测
    if reply_method in NO_REPORT_REPLY_METHODS:
        if reply_method == "3":
            return True, "ReplyMethod=3（智能体拒答）"
        return True, "ReplyMethod=15（澄清确认，智能体在等用户补充信息）"
    # 文本关键词兜底（仅短篇回复 < 4000 字时生效）
    hit_c = [k for k in CLARIFY_KEYWORDS if k in reply]
    if hit_c and len(reply) < 4000:
        return True, "澄清/索取信息话术: %s" % ",".join(hit_c[:3])
    hit_r = [k for k in REFUSAL_KEYWORDS if k in reply]
    if hit_r and len(reply) < 4000:
        return True, "拒答话术: %s" % ",".join(hit_r[:3])
    return False, ""


def _looks_complete_no_report(reply: str) -> bool:
    """分析主体完整但缺报告链接（≥ 800 字且命中 ≥ 2 个收尾章节标志）"""
    if len(reply) < 800:
        return False
    hits = [k for k in COMPLETE_SECTION_MARKERS if k in reply]
    return len(hits) >= 2


# 过程叙述关键词：出现 ≥2 个且无报告时，判为“还在干活”，值得再发一轮“继续”
PROCESS_NARRATION_KEYWORDS = [
    "让我", "我先", "我将", "现在", "接下来", "继续下载", "重新下载", "重试",
    "manifest", "预热", "report_data", "baseline", "verdict", "schema", "再看",
]


def _looks_like_process_narration(reply: str) -> bool:
    """疑似“过程叙述”：文本不长不短、带多个进行时关键词"""
    if not reply or len(reply) < 300:
        return False
    hits = [k for k in PROCESS_NARRATION_KEYWORDS if k in reply]
    return len(hits) >= 2


# 续接终止信号：输入/证据硬阻塞与智能体明确拒答/无结论
_EVIDENCE_BLOCKER_MARKERS = (
    "下载链接过期", "链接已过期", "签名URL已过期", "expires 时间戳已过",
    "分卷缺失", "缺少分卷", "无法正常解包", "无法关联分卷", "无法解包", "分卷缺",
    "链接过期", "签名无效", "证据不可达", "没有任何日志", "没有日志证据",
    "连一条日志都读不到", "日志包缺失", "从未下载成功", "无法下载成功",
    "没有 main.log", "无法补全", "分析因日志包缺失而无法启动",
)
_REFUSAL_BLOCKER_MARKERS = (
    "我不能执行这个请求", "没有可以继续", "没有可以“继续”的东西",
    "没有可以'继续'的东西", "本会话没有产生任何", "当前会话并没有",
    "我不会假装", "不会编造", "不会伪造",
)
_NO_CONCLUSION_BLOCKER_MARKERS = (
    "没有任何结论", "没有结论可产出", "无法完成定位归因",
    "尚未完成判读三件套", "没有完成任何实质性",
)
_REPORT_JIRA_RE = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def _detect_response_blocker(reply: str) -> tuple:
    """识别明确的证据阻塞/拒答/无结论返回，返回 (简明分类, 命中证据)。"""
    text = str(reply or "")
    for marker in _EVIDENCE_BLOCKER_MARKERS:
        if marker in text:
            return "证据不可达", marker
    if "不存在任何" in text and "分析结论" in text:
        return "报告未产出", "不存在任何分析结论"
    for marker in _REFUSAL_BLOCKER_MARKERS:
        if marker in text:
            return "智能体拒答", marker
    for marker in _NO_CONCLUSION_BLOCKER_MARKERS:
        if marker in text:
            return "报告未产出", marker
    return "", ""


def _report_identity_matches(jira_key: str, html_file: str = "", report_url: str = "") -> bool:
    """报告文件名/URL 中出现 Jira 号时，必须与当前 Jira 一致。"""
    keys = set(_REPORT_JIRA_RE.findall(f"{html_file or ''} {report_url or ''}"))
    return not keys or jira_key in keys


def _apply_report_identity_guard(jira_key: str, results: dict) -> bool:
    """拦截串案报告；不匹配时清空报告链接，避免挂载到错误 Jira。"""
    if not isinstance(results, dict):
        return True
    html_file = str(results.get("_html_file") or "")
    report_url = str(results.get("_report_url") or "")
    if not html_file and not report_url:
        return True
    if _report_identity_matches(jira_key, html_file, report_url):
        return True
    logger.warning("ADP 报告归属不匹配，忽略: jira=%s html=%s url=%s",
                   jira_key, html_file, report_url[:160])
    results["_report_url"] = ""
    results["_html_file"] = ""
    results.pop("报告链接（分析报告、可观测报告）", None)
    results["_report_identity_rejected"] = True
    return False


def _round_has_structured_progress(cont_text: str, cont_urls, cont_close, before_results: dict,
                                   after_results: dict) -> bool:
    """判断续接轮是否有结构化进展，避免用几百字过程文本充当进展。"""
    if cont_close or cont_urls:
        return True
    if after_results.get("_report_url") and not before_results.get("_report_url"):
        return True
    if after_results.get("_report_file_token") and not before_results.get("_report_file_token"):
        return True
    text = str(cont_text or "").strip()
    if not text:
        return False
    if _detect_response_blocker(text)[0]:
        return False
    if _looks_like_process_narration(text):
        return False
    if _looks_concluded(text) and not after_results.get("_report_url"):
        return False
    if any(k in text for k in ("收案成功", "收案完成", "findings", "report_meta", "source_ref", "证据行")):
        return True
    return len(text) >= 800


def _stop_requested(stop_event) -> bool:
    return bool(stop_event is not None and stop_event.is_set())


def _record_continuation_round(rounds: list, jira_key: str, round_no: int, prompt: str,
                               conv: str, trace_id: str, response_text: str,
                               urls, closeout, signal_info: dict, stopped: bool = False):
    """保存每轮续接的话术、返回摘要和产物证据，供复盘与失败归因使用。"""
    if rounds is None:
        return
    sig = signal_info or {}
    excerpt = " ".join(str(response_text or "").split())[:500]
    entry = {
        "jira_key": jira_key,
        "round": round_no,
        "prompt": prompt,
        "conversation_id": conv,
        "trace_id": trace_id,
        "response_excerpt": excerpt,
        "new_chars": len(response_text or ""),
        "file_urls": len(urls or []),
        "closeout": bool(closeout),
        "error_code": sig.get("error_code", ""),
        "error_msg": str(sig.get("error_msg", ""))[:200],
        "stopped": bool(stopped),
    }
    rounds.append(entry)
    logger.info("ADP 续接轮次证据: jira=%s round=%d prompt=%s conv=%s trace=%s chars=%d files=%d closeout=%s error=%s stopped=%s excerpt=%s",
                jira_key, round_no, (prompt or "")[:40], (conv or "")[:12], (trace_id or "")[:12],
                entry["new_chars"], entry["file_urls"], entry["closeout"], entry["error_code"],
                entry["stopped"], excerpt[:200])


# 错误分类（对外统一写入的短分类，避免长句影响筛选/统计）
FAILURE_CATEGORIES = [
    "证据不可达", "附件接口异常", "无日志附件", "平台限流", "平台配置错误",
    "内容安全", "模型超时", "流式中断", "报告未产出", "报告下载失败",
    "报告归属异常", "无有效进展", "智能体拒答", "智能体追问", "会话冲突",
    "网络异常", "待人工排查",
]

_CATEGORY_RULES = [
    (("报告归属异常",), "报告归属异常"),
    (("证据不可达", "链接过期", "链接已失效", "分卷缺", "缺少分卷", "分卷缺失",
      "无法解包", "签名无效", "证据缺失", "日志包缺失", "无法补全"), "证据不可达"),
    (("无日志附件",), "无日志附件"),
    (("附件接口异常", "dpportal"), "附件接口异常"),
    (("报告下载失败", "报告下载被拒绝", "报告下载服务端错误"), "报告下载失败"),
    (("不能执行这个请求", "没有可以继续", "拒答"), "智能体拒答"),
    (("追问", "澄清", "问卷"), "智能体追问"),
    (("输入内容安全", "输出内容安全", "内容安全"), "内容安全"),
    (("模型超时", "分析超时", "超时自动取消", "单条任务超时"), "模型超时"),
    (("截断", "工具调用", "MaxTokens", "max_tokens", "流中断", "流式中断",
      "SSE", "未完成", "疑似流中断", "无返回"), "流式中断"),
    (("报告渲染", "未产出HTML", "报告链接", "收口无报告", "未拿到 HTML",
      "分析完成但未产出", "分析过程未完成", "不存在任何分析结论", "报告未产出"), "报告未产出"),
    (("无有效进展", "连续无进展", "无结构化进展"), "无有效进展"),
    (("限流", "并发超限", "容量", "TPM"), "平台限流"),
    (("配置错误", "余额", "AppKey 无效", "Token 校验失败", "应用不存在",
      "应用停用", "应用未发布"), "平台配置错误"),
    (("会话冲突",), "会话冲突"),
    (("连接超时", "网络异常"), "网络异常"),
]


def short_failure_category(detail: str) -> str:
    """把详细归因映射成统一的简明失败分类。"""
    text = str(detail or "")
    for keywords, category in _CATEGORY_RULES:
        if any(k in text for k in keywords):
            return category
    return "待人工排查"


def classify_adp_failure(error: str = "", full_text: str = "", attachment_count: int = 0,
                         signal_info: dict = None) -> str:
    """根据错误信息、分析返回内容和 SSE 信号，自动归类 ADP 分析失败原因"""
    sig = signal_info or {}
    error_code = sig.get("error_code", "")
    reply_method = sig.get("reply_method", "")
    has_cards = sig.get("has_cards", False)
    stream_exc = sig.get("stream_exc", "")

    # ---- 1. 致命错误码（配置/账号级问题）----
    if error_code in FATAL_ERROR_CODES:
        code_map = {
            "4505004": "AppKey 无效",
            "460001": "Token 校验失败",
            "460004": "应用不存在",
            "460026": "应用停用或欠费",
            "460048": "应用未发布",
            "460501": "输入内容安全拦截",
            "460502": "输出内容安全拦截",
            "460032": "模型余额不足",
            "460702": "专属模型余额不足",
        }
        return "ADP平台配置错误: %s(%s)" % (code_map.get(error_code, "未知"), error_code)

    # ---- 1b. 输出内容安全拦截（可脱敏续接）----
    if error_code in CONTENT_SAFETY_CODES:
        return "输出内容安全拦截(460502，可脱敏续接)"

    # ---- 2. 限流错误（并发/容量超限）----
    if error_code in RATE_LIMIT_CODES:
        return "ADP并发限流(%s)" % error_code
    if error_code in CAPACITY_LIMIT_CODES:
        return "ADP容量限流(%s)" % error_code

    # ---- 2b. 可重试错误（模型超时等）----
    if error_code in RETRYABLE_ERROR_CODES:
        return "ADP模型超时(%s)" % error_code

    # ---- 2c. 会话冲突（需换ID重试）----
    if error_code in SESSION_CONFLICT_CODES:
        return "ADP会话冲突(%s)" % error_code

    # ---- 3. 追问卡片（智能体在等用户作答）----
    if has_cards:
        return "ADP智能体追问（需人工作答）"

    # ---- 4. ReplyMethod 判断（拒答/澄清/并发超限）----
    if reply_method == CONCURRENT_LIMIT_REPLY:
        return "ADP并发超限(ReplyMethod=7)"
    if reply_method in NO_REPORT_REPLY_METHODS and full_text:
        is_cr, reason = _looks_like_clarify_or_refusal(full_text, reply_method)
        if is_cr:
            return "ADP智能体收口无报告(%s)" % reason

    # ---- 5. 前置条件不满足 ----
    if error in ("无附件", "无日志附件") or error.startswith("没有日志附件"):
        return "无日志附件"
    if error == "ADP附件接口异常":
        return "ADP附件接口异常"
    if error == "ADP 无返回":
        return "ADP连接超时或网络异常"

    # ---- 6. 分析 ADP 返回的 full_text ----
    if full_text:
        text_short = full_text[:2000]
        text_lower = text_short.lower()
        # 回复形态判断：截断
        if _looks_truncated(full_text):
            return "ADP分析输出被截断(%d字、结尾不完整)" % len(full_text)
        # 回复形态判断：澄清/拒答（文本关键词）
        is_cr, reason = _looks_like_clarify_or_refusal(full_text, reply_method)
        if is_cr:
            return "ADP智能体收口无报告(%s)" % reason
        # 回复形态判断：主体完整但无报告
        if _looks_complete_no_report(full_text):
            return "ADP报告渲染环节异常(分析主体完整但无报告链接)"
        # 输入质量问题（ADP 短文本回复，要求澄清/补充）
        if len(full_text) < 1500:
            if any(kw in text_short for kw in ("日志附件下载链接", "日志包路径", "日志包下载链接")) \
               and any(kw in text_short for kw in ("缺失", "空", "补充", "请提供", "请补充")):
                return "输入质量问题（日志附件链接为空）"
            for kw in ("请先明确", "请先确认", "确认", "无法启动", "矛盾", "不一致", "不明确"):
                if kw in text_short:
                    return "输入质量问题（描述矛盾或信息不足）"
        # 下载链接失效（含 404 / 传输中断 / 体积对账误判）
        if ("404" in text_short and ("下载" in text_short or "链接" in text_short)) or "链接已失效" in text_short:
            return "下载链接失效"
        if ("rc=18" in text_short or "transfer closed" in text_lower or "下载中断" in text_short) \
            and "残件" in text_short:
            return "下载链接失效（传输中断）"
        if "expect=46" in text_short or ("体积对账" in text_short and "误判" in text_short):
            return "下载链接失效（签名URL响应异常）"
        # 分析过程未完成
        if any(kw in text_short for kw in ("下载", "解包", "索引", "fetch_raw", "unpack")) \
           and len(full_text) > 3000:
            return "分析过程未完成"

    # ---- 7. 流异常 / 连接超时 ----
    if stream_exc:
        return "ADP流异常: %s" % stream_exc[:100]
    err_lower = (error or "").lower()
    if "connect" in err_lower or "timed out" in err_lower or "timeout" in err_lower:
        return "ADP连接超时或网络异常"
    return "分析完成但未产出HTML报告"


def normalize_adp_status(status: str) -> str:
    """统一 ADP 完成状态，只保留：完成/降级完成/降级完成-但没模块信息/分析失败/无法分析。"""
    s = str(status or "").strip()
    aliases = {
        "无法复现": "无法分析",
        "分析完成": "完成",
        "超时未完成": "分析失败",
    }
    s = aliases.get(s, s)
    if s in ("完成", "降级完成", "降级完成-但没模块信息", "分析失败", "无法分析"):
        return s
    if "完成" in s:
        return "降级完成"
    if "失败" in s:
        return "分析失败"
    return "无法分析"


def extract_adp_results(full_text: str, closeout_data: dict, start_ts: int, end_ts: int, file_urls: list = None) -> dict:
    """从 ADP 返回内容中提取需要写入飞书的 6 个字段"""
    result = {"完成状态": "完成"}
    # 报告链接（多来源提取）
    html_file, report_url = _extract_report_url(full_text, file_urls or [])
    if report_url:
        _has_sig = "q-sign" in report_url
        logger.info("ADP 报告URL提取: %s (签名=%s, 来源=%s)", html_file, _has_sig,
                     "file_urls签名" if _has_sig and "agent-file" in report_url else
                     "reply文本签名" if _has_sig else "无签名降级")
        result["报告链接（分析报告、可观测报告）"] = report_url
    elif html_file:
        result["报告链接（分析报告、可观测报告）"] = html_file
    # 置信度：优先 closeout_data，其次从文本提取，最后校验
    confidence = ""
    if closeout_data:
        raw_conf = closeout_data.get("confidence")
        if raw_conf is not None:
            confidence = _validate_confidence(str(raw_conf))
    if not confidence:
        confidence = _extract_confidence(full_text)
    result["置信度"] = confidence
    # 耗时(分)
    if start_ts and end_ts:
        elapsed_min = round((end_ts - start_ts) / 1000 / 60, 1)
        result["耗时(分)"] = str(elapsed_min)
        result["_adp_elapsed_min"] = str(elapsed_min)
        # 仅作为模型阶段耗时留存，不写入表格字段
        result["_model_elapsed_sec"] = round((end_ts - start_ts) / 1000, 1)
    # 问题模块 + root cause
    problem_module = _extract_problem_module(full_text)
    result["agent分析的问题模块"] = _strip_module_pid(problem_module)
    result["agent分析的root cause"] = _extract_root_cause(full_text)
    # 额外返回报告直链（供前端展示，不写入飞书）
    result["_report_url"] = report_url
    result["_html_file"] = html_file
    return result


# ===== Step 4: 保存本地文件 =====

def save_adp_local(jira_key: str, full_text: str, closeout_data: dict,
                   file_urls: list = None, description: str = "", trigger_time: str = "",
                   attachment_count: int = 0, results: dict = None, elapsed_sec: float = 0,
                   trace_id: str = "", continuation_rounds: list = None) -> str:
    """保存完整分析报告到本地 docs/adp_results/{jira_key}/"""
    adp_cfg = _get_adp_cfg()
    save_dir = get_path("doc_dir") if adp_cfg["save_dir"] == "docs/adp_results" else adp_cfg["save_dir"]
    out_dir = os.path.join(save_dir, "adp_results", jira_key)
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 保存完整分析 MD
    analysis_path = os.path.join(out_dir, f"{jira_key}_full_analysis.md")
    with open(analysis_path, "w", encoding="utf-8-sig") as f:
        f.write(f"# {jira_key} ADP 分析报告\n\n")
        f.write(f"> 生成时间: {ts}\n\n")
        # 入参
        f.write("## 入参\n\n")
        f.write(f"- **Jira号**: {jira_key}\n")
        f.write(f"- **描述**: {description[:300]}{'...' if len(description) > 300 else ''}\n")
        f.write(f"- **触发时间**: {trigger_time}\n")
        f.write(f"- **附件数**: {attachment_count}\n")
        f.write(f"- **耗时**: {elapsed_sec:.1f}s\n")
        if trace_id:
            f.write(f"- **Trace ID**: {trace_id}\n")
        f.write("\n")
        # 提取结果
        if results:
            f.write("## 提取结果\n\n")
            for k, v in results.items():
                if k.startswith("_"):  # 跳过内部字段
                    continue
                f.write(f"- **{k}**: {v}\n")
            report_url = results.get("_report_url", "")
            if report_url:
                f.write(f"\n报告下载: {report_url}\n")
            f.write("\n")
        # closeout_data
        if closeout_data:
            f.write("## Closeout Data\n\n")
            f.write(f"```json\n{json.dumps(closeout_data, ensure_ascii=False, indent=2)}\n```\n\n")
        # file_urls
        if file_urls:
            f.write("## 文件链接\n\n")
            for fu in file_urls:
                name = fu.get("name", "")
                url = fu.get("url", "")
                f.write(f"- [{name}]({url})\n" if url else f"- {name}\n")
            f.write("\n")
        # 完整分析文本
        f.write("---\n\n## 完整分析文本\n\n")
        f.write(full_text)
    # 保存原始结构化数据 JSON
    raw_path = os.path.join(out_dir, f"{jira_key}_raw_data.json")
    raw_data = {
        "jira_key": jira_key,
        "description": description[:500],
        "trigger_time": trigger_time,
        "attachment_count": attachment_count,
        "elapsed_sec": elapsed_sec,
        "trace_id": trace_id,
        "closeout_data": closeout_data,
        "file_urls": file_urls or [],
        "results": {k: v for k, v in (results or {}).items() if not k.startswith("_")},
        "_report_url": (results or {}).get("_report_url", ""),
        "continuation_rounds": continuation_rounds or [],
        "full_text_length": len(full_text),
        "saved_at": ts,
    }
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(raw_data, f, ensure_ascii=False, indent=2)
    logger.info("ADP 本地保存: %s (raw: %s)", analysis_path, raw_path)
    return out_dir


# ===== 下载 HTML 报告并上传多维表格附件 =====

def download_adp_report(jira_key: str, report_url: str, html_file: str) -> dict:
    """下载 ADP HTML 报告到本地，再上传为多维表格附件，返回 {file_token, local_path, error_code}

    对 lke 短链增加 404 重试：先尝试重新解析短链拿到新签名 URL，再重试下载。
    """
    from src.config import PROJECT_ROOT
    from src.clients import feishu_client
    if not report_url:
        return {"file_token": "", "local_path": "", "error_code": ""}
    save_dir = os.path.join(PROJECT_ROOT, "reports", "adp", jira_key)
    os.makedirs(save_dir, exist_ok=True)
    filename = html_file or report_url.split("/")[-1].split("?")[0]
    local_path = os.path.join(save_dir, filename)
    # 下载到本地（含 404 重试逻辑）
    download_url = report_url
    for _attempt in range(2):
        try:
            with httpx.Client(timeout=120, follow_redirects=True) as client:
                resp = client.get(download_url)
                resp.raise_for_status()
                with open(local_path, "wb") as f:
                    f.write(resp.content)
            logger.info("ADP 报告下载成功: %s (%d bytes)", jira_key, len(resp.content))
            break
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            # 404 且是 lke 短链：尝试重新解析获取新签名 URL
            if status_code == 404 and _attempt == 0 and "lke.cloud.tencent.com" in report_url:
                logger.warning("ADP 报告下载 404（lke 短链可能已失效），尝试重新解析: %s", jira_key)
                resolved = _resolve_lke_short_link(report_url)
                if resolved and resolved != report_url:
                    download_url = resolved
                    continue
            logger.error("ADP 报告下载失败: %s -> HTTP %d (%s)", jira_key, status_code, e)
            return {"file_token": "", "local_path": "", "error_code": f"HTTP_{status_code}"}
        except Exception as e:
            logger.error("ADP 报告处理失败: %s -> %s", jira_key, e)
            return {"file_token": "", "local_path": "", "error_code": "OTHER"}
    # 上传为多维表格附件
    try:
        adp_cfg = _get_adp_cfg()
        file_token = feishu_client.upload_bitable_attachment(
            adp_cfg["bitable_app_token"], local_path, content_type="text/html")
        if file_token:
            logger.info("ADP 报告附件上传成功: %s -> %s", jira_key, file_token)
        return {"file_token": file_token, "local_path": local_path, "error_code": ""}
    except Exception as e:
        logger.error("ADP 报告上传失败: %s -> %s", jira_key, e)
        return {"file_token": "", "local_path": local_path, "error_code": "UPLOAD_FAIL"}


def upload_adp_raw_json(jira_key: str, out_dir: str) -> str:
    """上传本次执行的原始 raw_data.json 到云端报告文件夹，返回文件 URL。

    与 HTML 报告分开发布；HTML 仍作为多维表格附件，JSON 作为独立文件链接。
    """
    from src.clients import feishu_client
    raw_path = os.path.join(out_dir or "", f"{jira_key}_raw_data.json")
    if not out_dir or not os.path.isfile(raw_path):
        logger.warning("ADP 原始JSON不存在，跳过上传: %s", raw_path)
        return ""
    folder = str(_get_adp_cfg().get("report_folder") or "")
    if not folder:
        logger.warning("ADP report_folder 未配置，跳过原始JSON上传: %s", jira_key)
        return ""
    try:
        result = feishu_client.upload_file_to_drive(
            raw_path, folder_token=folder, content_type="application/json")
        url = result.get("url", "")
        if url:
            logger.info("ADP 原始JSON已上传: %s -> %s", jira_key, url)
        return url
    except Exception as e:
        logger.warning("ADP 原始JSON上传失败 %s: %s", jira_key, e)
        return ""


# ===== Step 5: 写入飞书多维表格（独立 ADP 表格）=====

def _parse_total_minutes(value) -> float:
    try:
        return float(str(value or "").strip())
    except (TypeError, ValueError):
        return 0.0


def batch_wall_minutes(results: list) -> float:
    """批次实际耗时（分）：批次内最早 start_time ~ 最晚 end_time 的差值。

    口径：总耗时按「执行这一批的实际耗时」累加，而不是把每条记录的耗时相加。
    并行执行的批次，墙钟耗时约等于最长的那条，而不是各条之和。
    """
    from datetime import datetime as _dt
    starts, ends = [], []
    for r in results or []:
        for key, bucket in (("start_time", starts), ("end_time", ends)):
            try:
                bucket.append(_dt.strptime(str(r.get(key) or "").strip(),
                                           "%Y-%m-%d %H:%M:%S"))
            except (TypeError, ValueError):
                continue
    if not starts or not ends:
        return 0.0
    minutes = (max(ends) - min(starts)).total_seconds() / 60.0
    return round(max(0.0, minutes), 1)


_BATCH_DURATION_EXCLUDED_STATUSES = {"", "分析失败", "无法分析"}
_TABLE_BATCH_NO_RE = re.compile(r"^(\d{4})-(\d{2,})$")
_TABLE_BATCH_NO_LOCK = threading.RLock()


def _field_text(value) -> str:
    """兼容飞书文本/链接/富文本字段取值。"""
    if isinstance(value, list):
        return " ".join(str((x.get("text") or x.get("link") or "") if isinstance(x, dict) else x)
                        for x in value if x)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("link") or "")
    return "" if value is None else str(value)


def next_adp_table_batch_no(app_token: str, table_id: str, now=None) -> str:
    """按表内日期+序号生成批次号，例如 1223-01、1223-02。"""
    from src.clients import feishu_client
    with _TABLE_BATCH_NO_LOCK:
        records = feishu_client.list_bitable_records(app_token, table_id)
        prefix = (now or datetime.now()).strftime("%m%d")
        max_seq = 0
        for rec in records:
            value = _field_text((rec.get("fields") or {}).get("批次号", "")).strip()
            m = _TABLE_BATCH_NO_RE.match(value)
            if m and m.group(1) == prefix:
                max_seq = max(max_seq, int(m.group(2)))
        return f"{prefix}-{max_seq + 1:02d}"


def _parse_record_datetime(value):
    try:
        return datetime.strptime(_field_text(value).strip(), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _table_batch_minutes(records: list) -> tuple:
    """按批次号计算墙钟耗时，返回 ({批次号: 分钟}, 总分钟)。"""
    groups = {}
    for rec in records or []:
        fields = rec.get("fields") or {}
        batch_no = _field_text(fields.get("批次号", "")).strip()
        if not batch_no:
            continue
        if _field_text(fields.get("完成状态", "")).strip() in _BATCH_DURATION_EXCLUDED_STATUSES:
            continue
        start = _parse_record_datetime(fields.get("start_time", ""))
        end = _parse_record_datetime(fields.get("end_time", ""))
        if not start or not end or end < start:
            continue
        groups.setdefault(batch_no, []).append((start, end))
    minutes = {}
    for batch_no, pairs in groups.items():
        start = min(s for s, _ in pairs)
        end = max(e for _, e in pairs)
        minutes[batch_no] = round((end - start).total_seconds() / 60.0, 1)
    return minutes, round(sum(minutes.values()), 1)


def recompute_adp_table_total(app_token: str, table_id: str, records: list = None) -> float:
    """按表内批次号重算总耗时，并写回同一子表全部记录。"""
    from src.clients import feishu_client
    records = records if records is not None else feishu_client.list_bitable_records(app_token, table_id)
    if not any(_field_text((r.get("fields") or {}).get("批次号", "")).strip() for r in records):
        logger.warning("ADP 表总耗时重算跳过：表 %s 没有批次号", table_id[:8])
        return 0.0
    batch_minutes, total = _table_batch_minutes(records)
    field_names = {str(f.get("field_name") or "")
                   for f in feishu_client.list_bitable_fields(app_token, table_id)}
    updates = []
    for r in records:
        if not r.get("record_id"):
            continue
        fields = {"总耗时(分)": f"{total:.1f}"}
        batch_no = _field_text((r.get("fields") or {}).get("批次号", "")).strip()
        if "批次总耗时" in field_names and batch_no:
            fields["批次总耗时"] = f"{batch_minutes.get(batch_no, 0.0):.1f}"
        updates.append({"record_id": r.get("record_id"), "fields": fields})
    for i in range(0, len(updates), 100):
        feishu_client.update_bitable_records(app_token, table_id, updates[i:i + 100])
    logger.info("ADP 表总耗时重算: 表 %s 批次 %s，合计 %.1f 分",
                table_id[:8], batch_minutes, total)
    return total


def apply_adp_batch_total(app_token: str, selected_table_id: str,
                          batch_minutes: float, batch_has_success: bool):
    """累加本次执行所选表的「总耗时(分)」（历史表兼容口径）。"""
    if not batch_has_success or not selected_table_id:
        return
    from src.clients import feishu_client
    try:
        minutes = round(float(batch_minutes or 0), 1)
        if minutes <= 0:
            logger.info("ADP 本批次实际耗时为 0，不累加总耗时")
            return
        records = feishu_client.list_bitable_records(app_token, selected_table_id)
        base = max((_parse_total_minutes((r.get("fields") or {}).get("总耗时(分)"))
                    for r in records), default=0.0)
        total = round(base + minutes, 1)
        updates = [{"record_id": r.get("record_id"), "fields": {"总耗时(分)": f"{total:.1f}"}}
                   for r in records if r.get("record_id")]
        for i in range(0, len(updates), 100):
            feishu_client.update_bitable_records(app_token, selected_table_id, updates[i:i + 100])
        logger.info("ADP 总耗时累计: 表 %s 当前 %.1f 分 + 本批次实际耗时 %.1f 分 = %.1f 分",
                    selected_table_id[:8], base, minutes, total)
    except Exception as e:
        logger.warning("ADP 总耗时写入失败: %s", e)


def ensure_adp_field(app_token: str, table_id: str, field_name: str, field_type: int = 1) -> bool:
    """确保多维表格存在指定字段（不存在则创建），用于 sessionid 等新增字段。"""
    try:
        from src.clients import feishu_client
        names = {str(f.get("field_name") or "") for f in feishu_client.list_bitable_fields(app_token, table_id)}
        if field_name in names:
            return True
        feishu_client.create_bitable_field(app_token, table_id, field_name, field_type)
        logger.info("ADP 表格字段已创建: %s.%s", table_id, field_name)
        return True
    except Exception as e:
        logger.warning("ADP 表格字段检查/创建失败 %s.%s: %s", table_id, field_name, e)
        return False


# 目标表字段缓存：(app_token, table_id) -> 字段名集合，避免每次写回都查一次字段定义
_TABLE_FIELDS_CACHE = {}


def _table_has_field(app_token: str, table_id: str, field_name: str) -> bool:
    """检查目标表是否存在某列（只读，不创建），带进程内缓存。"""
    if not app_token or not table_id or not field_name:
        return False
    key = (app_token, table_id)
    names = _TABLE_FIELDS_CACHE.get(key)
    if names is None:
        try:
            from src.clients import feishu_client
            names = {str(f.get("field_name") or "")
                     for f in feishu_client.list_bitable_fields(app_token, table_id)}
        except Exception as e:
            logger.warning("ADP 表格字段查询失败 %s: %s", table_id, e)
            return False
        _TABLE_FIELDS_CACHE[key] = names
    return field_name in names


def _is_specific_module(module: str) -> bool:
    """判断模块字段是否是具体模块；—/-/unknown/未知等视为无模块信息。"""
    s = str(module or "").strip()
    if not s:
        return False
    if s.lower() in {"-", "—", "–", "_", "/", "n/a", "na", "none", "null",
                     "unknown", "未知", "待确认", "待定"}:
        return False
    if not any(ch.isalnum() for ch in s):
        return False
    return True


def _has_module_and_confidence(module: str, confidence: str) -> bool:
    """断点模块（现象承载模块）和置信度都必须有值，任一为空都不算。"""
    return _is_specific_module(module) and bool(str(confidence or "").strip())


def _report_visible_text(html: str) -> str:
    """提取报告 HTML 的可见正文：去掉 script/style 代码块、注释和全部标签。

    报告是 React 单页应用，HTML 里绝大部分体积是脚本；只看可见正文才能
    反映人眼在报告里看到的内容。
    """
    s = str(html or "")
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?s)<!--.*?-->", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return s


def _report_is_degraded(text: str) -> bool:
    """报告正文出现“降级”即视为降级交付。

    只把报告本身的可见正文喂进来，不认智能体回复正文：回复正文是分析过程
    叙述，会引用被分析代码里的“降级”字样（如“扫描被降级为只调度不扫描”），
    拿它判定会把正常分析误标成降级完成。
    """
    return "降级" in str(text or "")


def _report_html_is_degraded(html: str) -> bool:
    """按报告 HTML 判定是否降级交付。"""
    return _report_is_degraded(_report_visible_text(html))


def write_adp_to_feishu(jira_key: str, fields_dict: dict) -> dict:
    """写入 ADP 独立多维表格，返回 {ok, record_id, message}"""
    from src.clients import feishu_client
    adp_cfg = _get_adp_cfg()
    app_token = adp_cfg["bitable_app_token"]
    table_id = adp_cfg["bitable_table_id"]
    jira_field = adp_cfg["jira_field"]
    if not app_token or not table_id:
        return {"ok": False, "record_id": "", "message": "ADP 多维表格未配置"}
    try:
        # 确保 sessionid 字段存在（老表没有该列时自动补）
        if fields_dict.get("sessionid"):
            ensure_adp_field(app_token, table_id, "sessionid", 1)
        if fields_dict.get("conversationid"):
            ensure_adp_field(app_token, table_id, "conversationid", 1)
        if fields_dict.get("recordid"):
            ensure_adp_field(app_token, table_id, "recordid", 1)
        # 查找已有记录：优先按 jira号 + 本次 traceid 精确匹配
        records = feishu_client.list_bitable_records(app_token, table_id)
        record_id = None
        prev_status = ""
        prev_duration = ""
        prev_root = ""
        matches = []
        for item in records:
            fv = item.get("fields", {}).get(jira_field, "")
            if isinstance(fv, list) and fv:
                fv_text = fv[0].get("text", "") if isinstance(fv[0], dict) else str(fv[0])
            else:
                fv_text = str(fv)
            if jira_key in fv_text:
                matches.append(item)
        if matches:
            target_tid = str(fields_dict.get("traceid", "") or "").strip()
            chosen = None
            if target_tid:
                for item in matches:
                    if str(item.get("fields", {}).get("traceid", "") or "").strip() == target_tid:
                        chosen = item
                        break
            if chosen is None:
                chosen = matches[0]
            record_id = chosen.get("record_id", "")
            prev_status = str(chosen.get("fields", {}).get("完成状态", "") or "")
            prev_duration = chosen.get("fields", {}).get("耗时(分)", "")
            prev_root = str(chosen.get("fields", {}).get("root cause", "") or "").strip()
        # 不存在则新建
        if not record_id:
            created = feishu_client.batch_create_records(app_token, table_id, [{"fields": {jira_field: jira_key}}])
            recs = ((created or {}).get("data") or {}).get("records") or []
            record_id = recs[0].get("record_id", "") if recs else ""
        if not record_id:
            return {"ok": False, "record_id": "", "message": "无法获取 record_id"}
        # 写入字段白名单
        allowed = ["完成状态", "报告链接（分析报告、可观测报告）", "耗时(分)",
                    "agent分析的问题模块", "agent分析的root cause", "root cause",
                    "置信度", "分析失败归因", "traceid", "sessionid", "conversationid", "recordid",
                    "start_time", "end_time", "traceid排查", "所属仓库"]
        write_fields = {k: v for k, v in fields_dict.items() if k in allowed}
        # 目标表没有「所属仓库」列时剔除该字段，避免整批 FieldNameNotFound 失败
        if "所属仓库" in write_fields and not _table_has_field(app_token, table_id, "所属仓库"):
            write_fields.pop("所属仓库")
            logger.info("ADP 目标表无「所属仓库」列，本次不写该字段: %s", table_id)
        if write_fields.get("完成状态"):
            write_fields["完成状态"] = normalize_adp_status(write_fields.get("完成状态", ""))
        if prev_root:
            write_fields.pop("root cause", None)
        if write_fields.get("agent分析的问题模块"):
            write_fields["agent分析的问题模块"] = _strip_module_pid(write_fields["agent分析的问题模块"])
        if str(write_fields.get("完成状态", "")) == "降级完成" and not _has_module_and_confidence(
                write_fields.get("agent分析的问题模块", ""),
                write_fields.get("置信度", "")):
            write_fields["完成状态"] = "降级完成-但没模块信息"
            write_fields.pop("agent分析的问题模块", None)
        if write_fields.get("分析失败归因"):
            write_fields["分析失败归因"] = short_failure_category(write_fields["分析失败归因"])
        if str(write_fields.get("完成状态", "")) in ("分析失败", "无法分析"):
            write_fields.pop("置信度", None)
        # root cause 只来自查附件链接接口；已有值时不覆盖
        # 一致性校验：完成/降级完成必须有 HTML、断点模块和置信度
        if str(write_fields.get("完成状态", "")) in ("完成", "降级完成"):
            _module = str(write_fields.get("agent分析的问题模块", "") or "").strip()
            _confidence = str(write_fields.get("置信度", "") or "").strip()
            _has_report = bool(fields_dict.get("_report_file_token"))
            _report_val = write_fields.get("报告链接（分析报告、可观测报告）")
            if isinstance(_report_val, list):
                _has_report = _has_report or any(
                    isinstance(x, dict) and x.get("file_token") for x in _report_val)
            if not _has_report:
                write_fields["完成状态"] = "分析失败"
                write_fields.setdefault("分析失败归因", "报告未产出")
            elif not _has_module_and_confidence(_module, _confidence):
                write_fields["完成状态"] = "降级完成-但没模块信息"
                write_fields.pop("agent分析的问题模块", None)
            elif str(write_fields.get("完成状态", "")) == "完成" and fields_dict.get("_report_degraded"):
                write_fields["完成状态"] = "降级完成"
        # 状态优先级：完成 > 降级完成 > 降级完成-但没模块信息 > 失败
        _status_rank = {"完成": 3, "降级完成": 2, "降级完成-但没模块信息": 1}
        _prev_rank = _status_rank.get(prev_status, 0)
        _cur_rank = _status_rank.get(str(write_fields.get("完成状态", "")), 0)
        if _prev_rank > _cur_rank:
            logger.info("ADP %s 已有更高优先级状态(%s)，忽略本次(%s)结果",
                        jira_key, prev_status, write_fields.get("完成状态", ""))
            return {"ok": True, "record_id": record_id,
                    "message": f"保留已有状态 {prev_status}，忽略本次低优先级结果"}
        # 只记录本次分析耗时，不叠加历史值
        _cur_dur = write_fields.get("耗时(分)")
        if _cur_dur not in (None, ""):
            try:
                # 多维表格“耗时(分)”是数字字段，必须传 number，传字符串会 NumberFieldConvFail
                write_fields["耗时(分)"] = round(float(_cur_dur), 1)
            except (TypeError, ValueError):
                write_fields.pop("耗时(分)", None)
        # traceid排查 是 URL 类型字段，必须用 {link, text} 格式，空值则移除
        tid_check = write_fields.get("traceid排查", "")
        if tid_check and isinstance(tid_check, str) and tid_check.startswith("http"):
            write_fields["traceid排查"] = {"link": tid_check, "text": tid_check}
        else:
            write_fields.pop("traceid排查", None)
        # 附件字段"报告链接"处理：file_token 为附件格式，沙箱 URL 不写入附件字段（链接已追加到 root cause）
        file_token = fields_dict.get("_report_file_token", "")
        report_url = fields_dict.get("_report_url", "")
        is_sandbox = bool(report_url and "sandbox.adp" in report_url)
        if file_token:
            write_fields["报告链接（分析报告、可观测报告）"] = [{"file_token": file_token}]
        else:
            write_fields.pop("报告链接（分析报告、可观测报告）", None)
            if report_url and not is_sandbox:
                logger.info("ADP 报告链接不可下载，未写入表: %s", report_url[:160])
        feishu_client.update_bitable_records(app_token, table_id,
                                              [{"record_id": record_id, "fields": write_fields}])
        # 单条流程：单条即一批，按该条实际耗时（start_time ~ end_time）累加总耗时
        if fields_dict.get("完成状态") in ("完成", "降级完成"):
            try:
                _wall = batch_wall_minutes([{
                    "start_time": fields_dict.get("start_time", ""),
                    "end_time": fields_dict.get("end_time", ""),
                }])
                apply_adp_batch_total(app_token, table_id, _wall, True)
            except Exception as _te:
                logger.warning("ADP 单条总耗时累加失败: %s", _te)
        logger.info("ADP 飞书写入成功: %s -> %s", jira_key, list(write_fields.keys()))
        return {"ok": True, "record_id": record_id, "message": "写入成功", "fields": write_fields}
    except Exception as e:
        logger.error("ADP 飞书写入失败: %s -> %s", jira_key, e)
        return {"ok": False, "record_id": "", "message": str(e)}


# ===== 完整单条执行流程 =====

def _save_adp_fail_snapshot(jira_key: str, full_text: str, description: str = "",
                            trigger_time: str = "", error: str = "", results: dict = None) -> str:
    """失败时保存快照（含完整 ADP 返回内容），返回 md 路径供前端「查看完整报告」

    失败场景下完整文本同样有价值（能看出 ADP 分析到哪一步断的），
    因此这里不做截断，整段写入文件。
    """
    adp_cfg = _get_adp_cfg()
    save_dir = get_path("doc_dir") if adp_cfg["save_dir"] == "docs/adp_results" else adp_cfg["save_dir"]
    out_dir = os.path.join(save_dir, "adp_results", jira_key)
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"{jira_key}_fail_{ts}.md")
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(f"# {jira_key} ADP 分析失败\n\n> 时间: {ts}\n\n")
        f.write(f"## 错误信息\n\n{error or '-'}\n\n")
        if description:
            f.write(f"## 问题描述\n\n{description}\n\n")
        if trigger_time:
            f.write(f"## 触发时间\n\n{trigger_time}\n\n")
        if results:
            clean = {k: v for k, v in results.items() if not str(k).startswith("_")}
            f.write("## 已提取字段\n\n```json\n")
            f.write(json.dumps(clean, ensure_ascii=False, indent=2, default=str))
            f.write("\n```\n\n")
        f.write("## ADP 返回内容\n\n")
        f.write(full_text or "（无返回内容）")
    logger.info("ADP 失败快照已保存: %s（%d 字）", path, len(full_text or ""))
    return path


def run_adp_single(jira_key: str, description: str, trigger_time: str, progress_cb=None, keepalive_cb=None, skip_feishu: bool = False, stop_event=None) -> dict:
    """
    完整 ADP 分析流程（单条）
    :param progress_cb: 可选回调 fn(step_name, status, detail) 用于 SSE 推送
    :param keepalive_cb: 可选回调 fn(elapsed_sec)，ADP 分析期间每 30s 触发
    :param stop_event: 可选 threading.Event，设置后尽快中止分析
    :return: {ok, jira_key, description, trigger_time, attachment_count, results, feishu, elapsed_sec, error}
    """
    import time
    t0 = time.time()
    out = {"ok": False, "jira_key": jira_key, "description": description, "trigger_time": trigger_time}
    signal_info = {}  # SSE 判别信号（reply_method / response_status 等），失败时写入 error 便于排查

    def _stamp_elapsed():
        # 单次 Jira 的累计耗时：所有早退分支也要带上，写回时才能累加
        _e = round(time.time() - t0, 1)
        out["elapsed_sec"] = _e
        out["total_elapsed"] = _e
        _r = out.get("results")
        if isinstance(_r, dict) and not _r.get("_adp_elapsed_min"):
            _r["耗时(分)"] = str(round(_e / 60, 1))

    def _progress(step, status, detail=""):
        if progress_cb:
            progress_cb(step, status, detail)

    # Step 1: 查附件
    _progress("attachments", "running")
    attachments = query_attachments(jira_key, progress_cb=_progress, stop_event=stop_event)
    _attach_root_cause = get_attach_root_cause(jira_key)
    if _attach_root_cause:
        out["attach_root_cause"] = _attach_root_cause
    # 接口异常（非 JSON/网关错误）：不是“无附件”，标分析失败，交由人工/下次重跑
    if attachments is None:
        _fallback_reason = get_attach_fallback_error(jira_key)
        out["error"] = _fallback_reason or "ADP附件接口异常"
        out["failure_detail"] = out["error"]
        out["results"] = {"完成状态": "分析失败",
                          "分析失败归因": "附件接口异常"}
        out["fail_type"] = "附件接口异常"
        _progress("attachments", "fail", out["error"])
        _stamp_elapsed()
        return out
    out["attachment_count"] = len(attachments)
    # 确实没有附件：无法分析，不重试，直接下一条
    if not attachments:
        out["error"] = "无日志附件"
        out["results"] = {"完成状态": "无法分析", "分析失败归因": "无日志附件"}
        out["fail_type"] = "无日志附件"
        _progress("attachments", "fail", "无日志附件")
        _stamp_elapsed()
        return out
    # 检查过滤后是否有有效日志附件
    valid_atts = [a for a in attachments if _is_valid_attachment(a)]
    if not valid_atts:
        file_names = [a.get('filename', '?') for a in attachments]
        out["error"] = "无日志附件"
        out["results"] = {"完成状态": "无法分析", "分析失败归因": "无日志附件"}
        out["fail_type"] = "无日志附件"
        _progress("attachments", "fail", f"无日志附件（已有: {', '.join(file_names[:5])}）")
        _stamp_elapsed()
        return out
    _progress("attachments", "done", f"{len(valid_atts)} 个有效附件（共 {len(attachments)} 个）")

    # Step 2: 构建消息 + 调用 ADP
    if _stop_requested(stop_event):
        out["stopped"] = True
        out["error"] = "收到停止信号，未调用 ADP"
        out["results"] = {"完成状态": "分析失败", "分析失败归因": "流式中断"}
        out["fail_type"] = "流式中断"
        _stamp_elapsed()
        return out
    _progress("adp_analysis", "running")
    message = build_adp_message(jira_key, description, trigger_time, attachments)
    full_text, file_urls, closeout_data, start_ts, end_ts, trace_id, signal_info = call_adp_sse_stream(
        message, keepalive_cb=keepalive_cb, stop_event=stop_event)
    out["trace_id"] = trace_id
    _session_id = str(signal_info.get("conversation_id") or "")
    if _session_id:
        out["sessionid"] = _session_id
    _record_id = str(signal_info.get("record_id") or "")
    if _record_id:
        out["recordid"] = _record_id
    # 致命错误/限流早判：无需进入提取流程
    err_code = signal_info.get("error_code", "")
    # 输出内容安全拦截：先在同一会话发脱敏继续指令，最多 2 次
    if err_code in CONTENT_SAFETY_CODES:
        _conv_safety = signal_info.get("conversation_id") or trace_id
        for _safe_try in range(2):
            logger.warning("ADP 输出内容安全拦截，发脱敏继续指令（第 %d/2 次）: %s",
                           _safe_try + 1, jira_key)
            _progress("adp_continue", "running", f"内容安全拦截，脱敏继续（第{_safe_try+1}次）")
            try:
                _st, _su, _sc, _ss, _se, _stid, _ssig = call_adp_sse_stream(
                    CONTENT_SAFETY_CONTINUE_PROMPT,
                    keepalive_cb=keepalive_cb, stop_event=stop_event,
                    conversation_id=_conv_safety)
            except Exception as _safe_e:
                logger.warning("ADP 内容安全续接失败: %s", _safe_e)
                break
            if _st:
                full_text = (_st + "\n" + full_text).strip()
                file_urls = list(file_urls or []) + list(_su or [])
            if _sc:
                closeout_data = _sc
            if _stid:
                trace_id = _stid
            signal_info.update({k: v for k, v in (_ssig or {}).items() if k in
                                ("error_code", "error_msg", "reply_method", "response_status",
                                 "has_cards", "request_ack", "stream_exc", "conversation_id")})
            err_code = (_ssig or {}).get("error_code", "")
            if err_code not in CONTENT_SAFETY_CODES and full_text:
                break
        if err_code in CONTENT_SAFETY_CODES and not full_text:
            fail_reason = "输出内容安全拦截(460502，已尝试脱敏续接)"
            out["error"] = fail_reason
            out["failure_detail"] = fail_reason
            out["results"] = {"完成状态": "分析失败", "分析失败归因": "内容安全"}
            out["fail_type"] = "内容安全"
            _progress("adp_analysis", "fail", fail_reason)
            _stamp_elapsed()
            return out
    if err_code in FATAL_ERROR_CODES:
        fail_reason = classify_adp_failure(error="", full_text="", signal_info=signal_info)
        out["error"] = fail_reason
        out["failure_detail"] = fail_reason
        out["results"] = {"完成状态": "分析失败",
                          "分析失败归因": short_failure_category(fail_reason)}
        out["fail_type"] = out["results"]["分析失败归因"]
        _progress("adp_analysis", "fail", fail_reason)
        _stamp_elapsed()
        return out
    if not full_text:
        out["error"] = "ADP 无返回（待重试）"
        out["retry_empty"] = True
        out["results"] = {"完成状态": "分析失败", "分析失败归因": "流式中断"}
        out["fail_type"] = "流式中断"
        _progress("adp_analysis", "fail", "无返回，已记录待重试")
        _stamp_elapsed()
        return out
    elapsed_sec = (end_ts - start_ts) / 1000 if start_ts and end_ts else 0
    out["elapsed_sec"] = round(elapsed_sec, 1)
    # 先记录预览：后续步骤即使失败，前端也能看到 ADP 返回内容
    out["text_len"] = len(full_text)
    out["text_preview"] = full_text[:2000]
    _progress("adp_analysis", "done", f"{len(full_text)} 字符, {elapsed_sec:.0f}s")

    try:
        # Step 3: 提取结果
        _progress("extract", "running")
        results = extract_adp_results(full_text, closeout_data, start_ts, end_ts, file_urls)
        _report_ok = _apply_report_identity_guard(jira_key, results)
        _terminal_failure = not _report_ok
        if not _report_ok:
            results["完成状态"] = "分析失败"
            results["分析失败归因"] = "报告归属异常"
            out["error"] = "报告归属异常"
            out["failure_detail"] = "报告文件名/URL 与当前 Jira 不一致"
        out["results"] = results
        out["full_text"] = full_text  # 返回完整分析文本供前端展示
        out["file_urls"] = file_urls
        continuation_rounds = []
        out["continuation_rounds"] = continuation_rounds
        _progress("extract", "done", f"完成状态={results.get('完成状态', '')}")
        # 将 trace_id 写入结果（供飞书表格展示）
        if trace_id:
            results["traceid"] = trace_id
        # traceid 排查报告：保留首次调用的链接（与首次 trace_id 对齐）
        _first_trace_check = results.get("_report_url", "") or out.get("_sandbox_url", "") or ""
        results["traceid排查"] = _first_trace_check

        # 前置判断：没有任何报告链接 → 标记“可疑未完成”，供续接与失败归因区分
        if not results.get("_report_url"):
            results["_suspected_unfinished"] = True
            logger.info("ADP 无报告链接，进入可疑未完成分支（%d 字）", len(full_text or ""))

        # Step 3.3: 续接机制（截断/无报告/过程叙述 → 发"继续"；限流/首轮未开工 → 重发原始消息）
        # 续接上限：单条最多 6 轮（见 docs/ADP接口问题判别与处理策略.md 11.3）；仍受 90 分钟单条超时保护
        max_continues = int(_get_adp_cfg().get("max_continues", 6))
        _trunc_mid = False
        _concluded = False
        _report_requested = 0  # 已请求补报告的轮数，允许连续追链接
        _questionnaire_replied = False
        _no_progress_rounds = 0
        _force_final = False
        _content_safety_rounds = 0
        _delivery_detected = False  # 续接响应含交付/收口意图，下一轮直接要报告
        for cont_idx in range(max_continues):
            if _terminal_failure:
                break
            if _stop_requested(stop_event):
                logger.info("ADP 续接前检测到停止信号，停止续接: %s", jira_key)
                out["stopped"] = True
                break
            if err_code in CONTENT_SAFETY_CODES:
                _content_safety_rounds += 1
                if _content_safety_rounds > 2:
                    results["完成状态"] = "分析失败"
                    results["分析失败归因"] = "内容安全"
                    logger.warning("ADP 内容安全拦截连续失败，停止续接: %s", jira_key)
                    break
            # 报告已捕获：不再发“继续分析/追问应答”，只做后续下载或上传校验
            _has_captured_report = bool(
                results.get("_report_url") or results.get("_report_file_token")
                or any(str(f.get("name", "")).endswith(".html") for f in (file_urls or [])))
            if _has_captured_report:
                if signal_info.get("has_cards") or signal_info.get("questionnaire"):
                    logger.info("ADP 已捕获报告，跳过追问自动应答: %s", jira_key)
                break
            # 输入/证据硬阻塞或智能体明确拒答/无结论：立即停止自动续接
            _blocker_cat, _blocker_marker = _detect_response_blocker(full_text)
            _reply_method = str(signal_info.get("reply_method", "") or "")
            if not _blocker_cat and _reply_method in NO_REPORT_REPLY_METHODS:
                _blocker_cat = "智能体拒答" if _reply_method == "3" else "智能体追问"
                _blocker_marker = f"ReplyMethod={_reply_method}"
            if _blocker_cat:
                logger.warning("ADP 检测到终止性返回，停止续接: jira=%s category=%s marker=%s",
                               jira_key, _blocker_cat, _blocker_marker)
                results["完成状态"] = "分析失败"
                results["分析失败归因"] = _blocker_cat
                out["failure_detail"] = f"响应命中终止信号: {_blocker_marker}"
                _progress("adp_continue", "fail", f"终止续接：{_blocker_cat}")
                break
            # 前置判断：没有任何报告链接 → 视为“可疑未完成”，参与续接决策
            _no_report = not results.get("_report_url")
            _has_closing = any(k in full_text for k in COMPLETE_SECTION_MARKERS)
            _clarify, _ = _looks_like_clarify_or_refusal(full_text, signal_info.get("reply_method", ""))
            _short_no_report = (_no_report and not _clarify and not _has_closing)
            _trunc_mid = _looks_truncated_mid_tool(full_text)
            # 句子完整性前置判断（2026-12-18 增量）：正文结尾没形成完整一句话时，
            # 一律先发"继续"，不走"只补报告/收口追链接/强制收尾"等其它续接话术。
            # 完整句子则按原有正常逻辑逐项判断该发哪句话术。
            _tail_incomplete = _ends_with_incomplete_sentence(full_text or "")
            if _tail_incomplete:
                logger.info("ADP 正文结尾未成完整句子（%s），优先发继续，不走其它续接话术",
                            (full_text or "").rstrip()[-20:])
            # 交付意图检测：续接响应含“生成报告/上传文件”等关键词 → 视为收口
            if _delivery_detected:
                _concluded = True
                _delivery_detected = False  # 重置，避免重复触发
            else:
                _concluded = bool(_no_report and _looks_concluded(full_text))
            _continue_prompt = CONTINUE_TAIL_PROMPT if _tail_incomplete else CONTINUE_STEP_PROMPT
            _has_report_path = bool(_generated_report_path(full_text or "")
                                    or re.search(r"(report_(?:full|degraded|sanitized)[^\s<>`]*\.html)", full_text or ""))
            # 已收案（输出含“收案成功”）：报告已渲染、只差上传，报告快要出了
            _case_closed = _looks_case_closed(full_text)
            if (not _tail_incomplete) and (_concluded or (_trunc_mid and _has_report_path)):
                if _report_requested >= 3:
                    if not _case_closed:
                        results["完成状态"] = "分析失败"
                        results["分析失败归因"] = "智能体收口无报告"
                        logger.warning("ADP 已收口且连续 3 次补报告仍无链接: %s", jira_key)
                        break
                    # 已收案：报告已渲染、只差上传 → 定向追链接 3 次无果后改发“继续”推进交付
                    logger.info("ADP 已收案且定向追链接 3 次无果，转发继续: %s", jira_key)
                    _continue_prompt = CONTINUE_STEP_PROMPT
                else:
                    _report_requested += 1
                    _report_path = _generated_report_path(full_text or "")
                    _html_m = re.search(r"(report_(?:full|degraded|sanitized)[^\s<>`]*\.html)", full_text or "")
                    if _report_path:
                        _continue_prompt = (
                            f"报告文件 {_report_path} 已生成，请只执行 FileToURL 上传这个精确路径并返回下载链接，"
                            "不要重新分析，不要重复生成报告；若该路径不存在，请先确认实际报告路径后再上传"
                        )
                    elif _html_m:
                        _continue_prompt = (
                            f"报告文件 {_html_m.group(1)} 已生成，请只执行 FileToURL 上传该文件并返回下载链接，"
                            "不要重新分析，不要重复生成报告；若该路径不存在，请先确认实际报告路径后再上传"
                        )
                    else:
                        _continue_prompt = REPORT_READY_PROMPT
            if _force_final and not _tail_incomplete:
                _continue_prompt = FORCE_FINAL_PROMPT
            if err_code in CONTENT_SAFETY_CODES:
                _continue_prompt = CONTENT_SAFETY_CONTINUE_PROMPT
            need_continue = (
                results.get("完成状态") == "分析失败"
                and results.get("分析失败归因") in (
                    "分析完成但未产出HTML报告", "未完成（疑似流中断）",
                )
                # 结尾没写完（前置最高优先级）→ 发"继续"
                or _tail_incomplete
                # 结尾没写完 → 发"继续"；已拿到报告链接或智能体在追问澄清时不再续接
                or (_looks_truncated(full_text) and not results.get("_report_url")
                    and not _clarify)
                or _trunc_mid
                or _concluded
                or (not _clarify and _no_report and _looks_like_process_narration(full_text))
                or _short_no_report
                or err_code in RETRYABLE_ERROR_CODES
                or err_code in CONTENT_SAFETY_CODES
            )
            need_resend = (
                err_code in RATE_LIMIT_CODES
                or err_code in TPM_LIMIT_CODES
                or (not full_text and signal_info.get("request_ack")
                    and not signal_info.get("stream_exc"))
            )
            # TPM 墙必须优先退避重发，不能被“继续”分支提前截走
            if err_code in TPM_LIMIT_CODES:
                need_continue = False
                need_resend = True
            need_new_session = err_code in SESSION_CONFLICT_CODES
            if signal_info.get("has_cards") or signal_info.get("questionnaire"):
                if _questionnaire_replied:
                    results["完成状态"] = "分析失败"
                    results["分析失败归因"] = "需要澄清（ADP智能体追问，需人工作答）"
                    logger.warning("ADP 追问自动应答后仍在追问，归因需要澄清: %s", jira_key)
                    _progress("adp_continue", "fail", "智能体仍在追问，需人工")
                    break
                # 第一次追问：自动回复让智能体继续，不再等人
                _questionnaire_replied = True
                need_continue = True
                _continue_prompt = "按现有描述和附件继续分析，不需要澄清，直接输出最终结论和 HTML 报告"
                logger.info("ADP 智能体追问，自动应答继续: %s", jira_key)
                _progress("adp_continue", "running", "智能体追问，自动应答继续")
            if not need_continue and not need_resend and not need_new_session:
                break
            _before_results = dict(results)
            if need_new_session:
                # 会话冲突：换新会话ID重发原始消息
                if _stop_requested(stop_event):
                    logger.info("ADP 换新会话前检测到停止信号，取消重试: %s", jira_key)
                    out["stopped"] = True
                    break
                new_conv_id = uuid.uuid4().hex[:32]
                _progress("adp_continue", "running", f"会话冲突({err_code})，换新ID重试")
                logger.warning("ADP 会话冲突 %s，换新会话ID %s 重试", err_code, new_conv_id[:12])
                _round_prompt, _round_conv = "换新会话重发原始消息", new_conv_id
                cont_text, cont_urls, cont_close, cont_start, cont_end, cont_tid, cont_sig = call_adp_sse_stream(
                    message, keepalive_cb=keepalive_cb, stop_event=stop_event, conversation_id=new_conv_id)
            elif need_continue:
                # 续接必须复用原会话：优先用 response.created 里的 ConversationId
                _conv_use = signal_info.get("conversation_id") or trace_id
                if _stop_requested(stop_event):
                    logger.info("ADP 续接调用前检测到停止信号，取消本轮: %s", jira_key)
                    out["stopped"] = True
                    break
                _progress("adp_continue", "running", f"第{cont_idx+1}轮续接")
                logger.info("ADP 续接第%d次（jira=%s prompt=%s, conv=%s）", cont_idx + 1, jira_key,
                            _continue_prompt[:20], (_conv_use or "")[:12])
                _round_prompt, _round_conv = _continue_prompt, _conv_use or ""
                cont_text, cont_urls, cont_close, cont_start, cont_end, cont_tid, cont_sig = call_adp_sse_stream(
                    _continue_prompt, keepalive_cb=keepalive_cb, stop_event=stop_event, conversation_id=_conv_use)
            else:
                if err_code in TPM_LIMIT_CODES:
                    backoff = 60          # TPM 墙：60 秒
                elif err_code in CAPACITY_LIMIT_CODES:
                    backoff = 300         # QPM/RPM：300 秒
                else:
                    backoff = 60          # 并发限流
                _progress("adp_continue", "running", f"限流退避{backoff}s后重发")
                logger.warning("ADP %s（%s），%ds后重发原始消息", err_code, signal_info.get("error_msg", "")[:60], backoff)
                # 可中断退避：每 0.5s 检查 stop_event
                _waited = 0.0
                while _waited < backoff:
                    if _stop_requested(stop_event):
                        logger.info("ADP 限流退避等待中被停止")
                        _stamp_elapsed()
                        return out
                    time.sleep(min(0.5, backoff - _waited))
                    _waited += 0.5
                _conv_use = signal_info.get("conversation_id") or trace_id
                if _stop_requested(stop_event):
                    logger.info("ADP 限流重发前检测到停止信号，取消重发: %s", jira_key)
                    out["stopped"] = True
                    break
                _round_prompt, _round_conv = "限流退避后重发原始消息", _conv_use or ""
                cont_text, cont_urls, cont_close, cont_start, cont_end, cont_tid, cont_sig = call_adp_sse_stream(
                    message, keepalive_cb=keepalive_cb, stop_event=stop_event, conversation_id=_conv_use)
            _round_stopped = _stop_requested(stop_event)
            _record_continuation_round(
                continuation_rounds, jira_key, cont_idx + 1, _round_prompt, _round_conv,
                cont_tid or trace_id, cont_text, cont_urls, cont_close, cont_sig or signal_info,
                stopped=_round_stopped)
            if _round_stopped:
                logger.info("ADP 续接返回后检测到停止信号，停止后续续接: %s", jira_key)
                out["stopped"] = True
                break
            # 续接后保留第一次开始时间，结束时间更新为最后一次返回
            if need_new_session and cont_start:
                start_ts = cont_start
            elif cont_start and not start_ts:
                start_ts = cont_start
            if cont_end:
                end_ts = cont_end
            # 合并结果
            full_text += ("\n" + cont_text) if cont_text else ""
            file_urls.extend(cont_urls)
            if cont_tid:
                # 保留首次调用的 trace_id（与 records API 对齐），续接 trace_id 仅记录日志
                if not trace_id:
                    trace_id = cont_tid
                elif cont_tid != trace_id:
                    logger.info("ADP 续接 trace_id 不同: 首次=%s 续接=%s（保留首次）", trace_id, cont_tid)
            _sig_conv = (cont_sig or {}).get("conversation_id") or ""
            if _sig_conv:
                signal_info["conversation_id"] = _sig_conv
            _sig_rid = (cont_sig or {}).get("record_id") or ""
            if _sig_rid:
                signal_info["record_id"] = _sig_rid
            # 同步续接信号，避免上一轮的 questionnaire/has_cards 残留
            for _sk in ("error_code", "error_msg", "reply_method", "response_status",
                        "has_cards", "request_ack", "stream_exc"):
                if _sk in (cont_sig or {}):
                    signal_info[_sk] = cont_sig[_sk]
            if cont_close:
                closeout_data = cont_close
            # 重新提取
            results = extract_adp_results(full_text, closeout_data, start_ts, end_ts, file_urls)
            if not _apply_report_identity_guard(jira_key, results):
                results["完成状态"] = "分析失败"
                results["分析失败归因"] = "报告归属异常"
                out["error"] = "报告归属异常"
                out["failure_detail"] = "续接返回的报告文件名/URL 与当前 Jira 不一致"
                out["results"] = results
                _terminal_failure = True
                logger.warning("ADP 续接报告归属异常，停止续接: %s", jira_key)
                break
            if trace_id:
                results["traceid"] = trace_id
            # 续接后 results 被重建，恢复首次调用的 traceid排查
            if _first_trace_check:
                results["traceid排查"] = _first_trace_check
            elif not results.get("traceid排查"):
                _cont_url = results.get("_report_url", "") or out.get("_sandbox_url", "") or ""
                results["traceid排查"] = _cont_url
            out["text_len"] = len(full_text)
            out["text_preview"] = full_text[:2000]
            out["trace_id"] = trace_id
            if trace_id:
                results["traceid"] = trace_id
            out["results"] = results
            if results.get("_report_url"):
                logger.info("ADP 续接第%d次成功（%d字）", cont_idx + 1, len(full_text))
                _progress("adp_continue", "done", f"续接成功，{len(full_text)}字")
                break
            logger.warning("ADP 续接第%d次仍未产出报告", cont_idx + 1)
            _progress("adp_continue", "running", f"第{cont_idx+1}次续接仍无报告")
            # 续接返回本身出现证据阻塞/拒答/无结论：不再继续堆“继续”
            _post_blocker, _post_marker = _detect_response_blocker(cont_text)
            if _post_blocker:
                logger.warning("ADP 续接返回终止信号，停止后续续接: jira=%s category=%s marker=%s",
                               jira_key, _post_blocker, _post_marker)
                results["完成状态"] = "分析失败"
                results["分析失败归因"] = _post_blocker
                out["failure_detail"] = f"续接响应命中终止信号: {_post_marker}"
                break
            # 结构化进展判断：报告上传/补报告话术仍按 8.1 的 3 次上限；
            # 普通“继续”话术连续 2 轮无结构化进展就停止，不再无脑续满 6 轮。
            _round_prompt_text = str(_round_prompt or "")
            _is_report_prompt = any(k in _round_prompt_text for k in (
                "生成 HTML 分析报告", "生成HTML报告", "FileToURL", "上传这个精确路径", "上传该文件"))
            _tail_now = _ends_with_cut_off(full_text or "")
            if _is_report_prompt:
                _no_progress_rounds = 0
            else:
                _structured_progress = _round_has_structured_progress(
                    cont_text, cont_urls, cont_close, _before_results, results)
                if _structured_progress:
                    _no_progress_rounds = 0
                else:
                    _no_progress_rounds += 1
                    logger.info("ADP 续接第%d次无结构化进展（连续%d轮）: %s",
                                cont_idx + 1, _no_progress_rounds, jira_key)
                if _no_progress_rounds >= 2 and not _tail_now:
                    results["完成状态"] = "分析失败"
                    results["分析失败归因"] = "无有效进展"
                    out["failure_detail"] = "续接连续2轮无结构化进展"
                    logger.warning("ADP 续接连续2轮无结构化进展，停止: %s", jira_key)
                    _progress("adp_continue", "fail", "连续无有效进展，停止续接")
                    break
            # 本轮无新内容返回：按既有规则切换为直接输出结论与报告
            if not (cont_text or "").strip() and not cont_urls:
                _force_final = True
                logger.warning("ADP 续接第%d次无新内容返回，切换为直接出报告: %s", cont_idx + 1, jira_key)
                _progress("adp_continue", "running", "本轮无新内容，切换为直接出报告")
            # 检测续接响应是否含交付/收口意图（生成报告、上传文件等）
            if cont_text and any(k in cont_text for k in DELIVERY_MARKERS):
                _delivery_detected = True
                logger.info("ADP 续接响应含交付意图，下一轮直接请求报告: %s", jira_key)
            # 更新 err_code 为本次续接返回的错误码
            err_code = (cont_sig or {}).get("error_code", "")
            # 致命错误（如 460502 内容安全拦截）：续接无意义，立即退出
            if err_code in FATAL_ERROR_CODES:
                logger.error("ADP 续接第%d次返回致命错误 %s，停止续接", cont_idx + 1, err_code)
                _progress("adp_continue", "fail", f"致命错误 {err_code}")
                break
            # 限流退避：避免连续请求再次触发限流
            if err_code in TPM_LIMIT_CODES:
                _backoff = 60
            elif err_code in CAPACITY_LIMIT_CODES or err_code in RATE_LIMIT_CODES:
                _backoff = 120
            else:
                _backoff = 0
            if _backoff > 0:
                logger.warning("ADP 续接触发限流 %s，退避 %ds 后重试", err_code, _backoff)
                _progress("adp_continue", "running", f"限流退避{_backoff}s")
                _waited = 0.0
                while _waited < _backoff:
                    if stop_event is not None and stop_event.is_set():
                        logger.info("ADP 限流退避等待中被停止")
                        _stamp_elapsed()
                        return out
                    time.sleep(min(0.5, _backoff - _waited))
                    _waited += 0.5
        # 本次 Jira 从开始到当前的总耗时（含 SSE 重试、续接轮次）
        _total_elapsed_sec = round(time.time() - t0, 1)
        out["elapsed_sec"] = _total_elapsed_sec
        # 表格耗时优先使用 ADP 返回的起止时间差（第一次开始 → 最后一次结束）
        if start_ts and end_ts and end_ts > start_ts:
            _adp_min = round((end_ts - start_ts) / 1000 / 60, 1)
            results["_adp_elapsed_min"] = str(_adp_min)
            results["耗时(分)"] = str(_adp_min)
        else:
            results["耗时(分)"] = str(round(_total_elapsed_sec / 60, 1))

        # 续接后仍无报告：平台错误码优先，其次终止/进展归因，最后文本形态
        if results.get("完成状态") == "分析失败":
            _existing_reason = results.get("分析失败归因", "")
            if signal_info.get("error_code"):
                _detail = classify_adp_failure(
                    error=out.get("error", ""), full_text=full_text,
                    attachment_count=len(attachments), signal_info=signal_info)
                results["分析失败归因"] = short_failure_category(_detail)
                out["failure_detail"] = _detail
            elif _existing_reason:
                results["分析失败归因"] = short_failure_category(_existing_reason)
            elif _trunc_mid:
                results["分析失败归因"] = "流式中断"
            elif _concluded or _report_requested:
                results["分析失败归因"] = "报告未产出"
            else:
                _detail = classify_adp_failure(
                    error=out.get("error", ""), full_text=full_text,
                    attachment_count=len(attachments), signal_info=signal_info)
                results["分析失败归因"] = short_failure_category(_detail)
                out["failure_detail"] = _detail
            out["fail_type"] = results["分析失败归因"]

        # Step 3.5: 下载 HTML 报告到本地，上传为多维表格附件
        report_url = results.get("_report_url", "")
        html_file = results.get("_html_file", "")
        is_sandbox = bool(report_url and "sandbox.adp" in report_url)
        if report_url and not is_sandbox:
            _progress("download_report", "running")
            dl_result = download_adp_report(jira_key, report_url, html_file)
            file_token = dl_result.get("file_token", "")
            local_path = dl_result.get("local_path", "")
            error_code = dl_result.get("error_code", "")
            if file_token:
                results["_report_file_token"] = file_token
                results["报告链接（分析报告、可观测报告）"] = f"附件: {html_file or 'report.html'}"
                out["_report_file_token"] = file_token
                # 置信度可能在 HTML 报告正文中（raw results 没提取到）
                if not str(results.get("置信度", "") or "").strip() and local_path:
                    try:
                        import re as _re_conf
                        with open(local_path, encoding="utf-8", errors="ignore") as _cf:
                            _ctext = _re_conf.sub(r"<[^>]+>", " ", _cf.read())
                        _cm = (_re_conf.search(r"自评置信度\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", _ctext)
                               or _re_conf.search(r"置信度\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)", _ctext))
                        if _cm:
                            results["置信度"] = _cm.group(1)
                    except Exception:
                        pass
                # root cause 也可能只在 HTML 报告正文中
                if not str(results.get("agent分析的root cause", "") or "").strip() and local_path:
                    try:
                        import re as _re_rc
                        with open(local_path, encoding="utf-8", errors="ignore") as _rf:
                            _rtext = _re_rc.sub(r"\s+", " ",
                                                _re_rc.sub(r"<[^>]+>", " ", _rf.read()))
                        _rm = _re_rc.search(
                            r"根因归属\s*[:：]\s*(.*?)(?:\｜\s*归责|置信|核心依据|$)", _rtext)
                        if _rm:
                            results["agent分析的root cause"] = _rm.group(1).strip()
                    except Exception:
                        pass
            else:
                # 下载失败：根据错误码区分归类
                results["完成状态"] = "分析失败"
                if error_code == "HTTP_403":
                    _dl_detail = "报告下载被拒绝（403 Forbidden，签名URL可能已过期）"
                elif error_code.startswith("HTTP_4"):
                    _dl_detail = f"报告下载失败（{error_code}，链接可能已失效）"
                elif error_code.startswith("HTTP_5"):
                    _dl_detail = f"报告下载服务端错误（{error_code}）"
                else:
                    _dl_detail = "分析完成但未产出HTML报告"
                results["分析失败归因"] = short_failure_category(_dl_detail)
                out["failure_detail"] = _dl_detail
                out["fail_type"] = results["分析失败归因"]
                results.pop("报告链接（分析报告、可观测报告）", None)
            # HTML 报告中的"断点模块"优先级高于文本提取，覆盖"问题模块"字段
            html_module = _extract_module_from_html(local_path)
            if html_module:
                results["agent分析的问题模块"] = html_module
            # 报告里的「所属仓库」一并提取，随每条分析结果回写表格
            html_repo = _extract_repo_from_html(local_path)
            if html_repo:
                results["所属仓库"] = html_repo
            # 降级只以报告 HTML 的可见正文为准，不看智能体回复正文
            _degraded = False
            if local_path:
                try:
                    with open(local_path, "r", encoding="utf-8", errors="ignore") as _df:
                        _degraded = _report_html_is_degraded(_df.read())
                except Exception:
                    logger.warning("ADP 报告降级判定读取 HTML 失败: %s", jira_key)
            results["_report_degraded"] = _degraded
            # 拿到 HTML 但断点模块或置信度任一为空 → 降级完成-但没模块信息
            if file_token and not _has_module_and_confidence(
                    html_module, results.get("置信度", "")):
                results["完成状态"] = "降级完成-但没模块信息"
                results.pop("agent分析的问题模块", None)
            elif file_token and _degraded:
                results["完成状态"] = "降级完成"
            _progress("download_report", "done" if file_token else "fail")
        elif is_sandbox:
            # 沙箱 URL 不可下载：没有实际拿到 HTML 报告 → 分析失败
            results["完成状态"] = "分析失败"
            results["分析失败归因"] = "报告下载失败"
            out["failure_detail"] = "沙箱报告不可下载，未拿到 HTML 报告"
            out["fail_type"] = results["分析失败归因"]
            rc = results.get("agent分析的root cause", "") or ""
            if report_url and report_url not in rc:
                results["agent分析的root cause"] = (rc + f"\n报告链接: {report_url}").strip()
            out["_sandbox_url"] = report_url
            _progress("download_report", "fail", "沙箱链接（不可下载）")
        else:
            # 无任何报告链接：保留已判定的截断/收口分类
            results["完成状态"] = "分析失败"
            _existing = results.get("分析失败归因") or ""
            if _existing and _existing not in ("流中断（工具调用截断）", "智能体收口无报告", "ADP 无返回"):
                results["分析失败归因"] = short_failure_category(_existing)
            else:
                _has_closing_text = any(k in full_text for k in COMPLETE_SECTION_MARKERS)
                _unfinished_hint = (
                    _trunc_mid
                    or bool(signal_info.get("stream_exc"))
                    or _looks_like_process_narration(full_text)
                    or (len(full_text or "") >= 300 and not _has_closing_text)
                )
                if _trunc_mid:
                    results["分析失败归因"] = "流式中断"
                elif _unfinished_hint:
                    results["分析失败归因"] = "流式中断"
                else:
                    results["分析失败归因"] = "报告未产出"
            out["fail_type"] = results["分析失败归因"]
            results.pop("报告链接（分析报告、可观测报告）", None)

        # traceid 排查：仅成功记录生成；失败记录改用云端 ADP 报告链接
        _trace_report, _trace_err, _trace_doc = ("", "", "")
        if results.get("_report_file_token"):
            _trace_report, _trace_err, _trace_doc = _run_trace_skill(jira_key, trace_id)
        if _trace_report:
            _base = str((_get_adp_cfg().get("trace_report_base") or "http://127.0.0.1:8060")).rstrip("/")
            results["traceid排查"] = _trace_doc or f"{_base}/api/test/adp_trace_report?jira_key={jira_key}"
            out["traceid_report_path"] = _trace_report
            out["traceid_report_doc_url"] = _trace_doc
        else:
            out["traceid_skill_error"] = _trace_err
            logger.warning("traceid 排查技能失败 %s: %s（回退 ADP 报告链接）", jira_key, _trace_err)
            if not results.get("traceid排查") and out.get("_sandbox_url"):
                results["traceid排查"] = out["_sandbox_url"]

        # 失败归因：分析失败但没有明确原因时，按 ADP 返回内容自动归类（失败类型）
        if results.get("完成状态") == "分析失败" and not results.get("分析失败归因"):
            results["分析失败归因"] = classify_adp_failure(
                error=out.get("error", ""), full_text=full_text,
                attachment_count=len(attachments), signal_info=signal_info)

        # Step 4: 保存本地
        _progress("save_local", "running")
        report_dir = save_adp_local(jira_key, full_text, closeout_data, file_urls,
                                    description=description, trigger_time=trigger_time,
                                    attachment_count=len(attachments), results=results,
                                    elapsed_sec=out.get("elapsed_sec", 0),
                                    trace_id=out.get("trace_id", ""),
                                    continuation_rounds=out.get("continuation_rounds", []))
        # 原始 JSON 与 HTML 分开发布：JSON 上传到云端报告文件夹，HTML 仍为附件
        _raw_json_url = upload_adp_raw_json(jira_key, report_dir)
        if _raw_json_url:
            # 原始JSON只上传到云端文件夹，不写入多维表格字段
            out["raw_json_url"] = _raw_json_url
        # 完整文本只落盘、不随响应回传：前端只拿预览 + 报告路径（避免几十 MB 的 SSE/JSON 响应）
        out["report_path"] = os.path.join(report_dir, f"{jira_key}_full_analysis.md") if report_dir else ""
        # 发布完整分析为飞书文档：服务关闭后仍可访问
        try:
            if out.get("report_path") and os.path.isfile(out["report_path"]):
                with open(out["report_path"], encoding="utf-8") as f:
                    _full_md = f.read()
                _rfolder = str(_get_adp_cfg().get("report_folder") or "")
                out["report_doc_url"] = _publish_md_to_feishu(f"{jira_key} ADP 分析报告", _full_md, folder_token=_rfolder)
                if out.get("report_doc_url") and results.get("完成状态") in ("分析失败", "无法分析"):
                    results["traceid排查"] = out["report_doc_url"]
        except Exception as _e:
            logger.warning("发布完整分析报告失败 %s: %s", jira_key, str(_e)[:120])
        _progress("save_local", "done")

        # Step 5: 写入飞书（可跳过，由调用方自行写回）
        # 写表前统一刷新最终 wall time，确保表格拿到的是完整执行耗时
        _attach_root_cause = out.get("attach_root_cause") or get_attach_root_cause(jira_key)
        if _attach_root_cause:
            results["root cause"] = _attach_root_cause
        _session_id = str(signal_info.get("conversation_id") or out.get("sessionid") or "")
        if _session_id:
            results["sessionid"] = _session_id
            results["conversationid"] = _session_id
            out["sessionid"] = _session_id
            out["conversationid"] = _session_id
        # 任务开始/完成时间：表格是文本字段，统一写本地时间字符串
        try:
            if start_ts:
                results["start_time"] = datetime.fromtimestamp(start_ts / 1000).strftime("%Y-%m-%d %H:%M:%S")
            if end_ts:
                results["end_time"] = datetime.fromtimestamp(end_ts / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        _record_id = str(signal_info.get("record_id") or out.get("recordid") or "")
        if _record_id:
            results["recordid"] = _record_id
            out["recordid"] = _record_id
        _stamp_elapsed()
        # 失败记录也要带 traceid，后续重试以最后一次 traceid 覆盖
        if trace_id:
            results["traceid"] = trace_id
        if skip_feishu:
            _progress("write_feishu", "done", "跳过（由调用方写回）")
            out["feishu"] = {"ok": True, "record_id": "", "message": "跳过"}
            out["ok"] = bool(out.get("results", {}).get("_report_file_token", ""))
        else:
            _progress("write_feishu", "running")
            fs_result = write_adp_to_feishu(jira_key, results)
            out["feishu"] = fs_result
            _progress("write_feishu", "done" if fs_result["ok"] else "fail", fs_result["message"])
            out["ok"] = fs_result["ok"]
    except Exception as e:
        logger.error("ADP 后续处理失败 %s: %s", jira_key, e, exc_info=True)
        _results = out.get("results") or {}
        _results.setdefault("完成状态", "分析失败")
        _results.setdefault("分析失败归因", f"处理异常: {str(e)[:120]}")
        out["results"] = _results
        out["error"] = out.get("error") or f"处理异常: {str(e)[:200]}"
        out["ok"] = False
        # 失败也把 ADP 返回内容落盘，前端可点「查看完整报告」
        try:
            out["report_path"] = _save_adp_fail_snapshot(
                jira_key, full_text, description=description, trigger_time=trigger_time,
                error=out["error"], results=_results)
            _progress("save_local", "done")
        except Exception as save_err:
            logger.warning("保存 ADP 失败快照失败 %s: %s", jira_key, save_err)

    # 失败快照/异常报告也发布到飞书文件夹，保证「查看完整报告」长期可用
    if out.get("report_path") and not out.get("report_doc_url") and os.path.isfile(out["report_path"]):
        try:
            with open(out["report_path"], encoding="utf-8") as f:
                _fail_md = f.read()
            _rfolder = str(_get_adp_cfg().get("report_folder") or "")
            out["report_doc_url"] = _publish_md_to_feishu(
                f"{jira_key} ADP 分析报告（失败快照）", _fail_md, folder_token=_rfolder)
        except Exception as _e:
            logger.warning("发布失败快照失败 %s: %s", jira_key, str(_e)[:120])

    # 失败时同样保留 traceid，且以最后一次尝试为准
    if not out.get("ok"):
        _res = out.get("results") or {}
        _tid = str(out.get("trace_id", "") or _res.get("traceid", "")).strip()
        if _tid:
            _res["traceid"] = _tid
        _doc = out.get("report_doc_url") or ""
        if _doc:
            _res["traceid排查"] = _doc
        else:
            _res.pop("traceid排查", None)
        out["results"] = _res

    # 失败类型：成功时为空；失败时优先用已有归因，其次自动归类，保证前端总能拿到明确分类
    if out.get("ok"):
        out["fail_type"] = ""
    else:
        _res = out.get("results") or {}
        _ft = _res.get("分析失败归因") or out.get("fail_type") or ""
        if not _ft:
            if _res.get("完成状态") == "完成":
                _ft = "飞书写入失败"   # 分析本身成功，仅写回飞书失败
            else:
                _ft = classify_adp_failure(error=out.get("error", ""), full_text=full_text,
                                           attachment_count=len(attachments), signal_info=signal_info)
        out["fail_type"] = _ft
        # 失败时始终覆盖为本次最新原因；分析失败归因直接用短分类，不再写“原因”字段
        _short_ft = short_failure_category(_ft) if _ft else "待人工排查"
        out["fail_type"] = _short_ft
        _res["分析失败归因"] = _short_ft
        _res.pop("原因", None)
        if _res.get("完成状态") in ("分析失败", "无法分析"):
            _res.pop("置信度", None)
        out["results"] = _res

    # 失败时记录 SSE 判别信号（reply_method / response_status），便于区分正常收口与异常断开
    if not out.get("ok"):
        _sig_dbg = "reply_method=%s; response_status=%s" % (
            signal_info.get("reply_method", ""), signal_info.get("response_status", ""))
        out["signal_debug"] = _sig_dbg
        # 执行报错优先写 ADP 接口返回的错误/响应内容，而不是内部 signal 调试串
        _prev_err = out.get("error") or ""
        if not _prev_err:
            _api_msg = str(signal_info.get("error_msg") or "").strip()
            _resp_tail = str(full_text or "").strip()
            _resp_tail = _resp_tail[-500:] if _resp_tail else ""
            _reason = str((out.get("results") or {}).get("分析失败归因") or "").strip()
            out["error"] = (_api_msg or _resp_tail or _reason or _sig_dbg)[:500]

    _stamp_elapsed()
    return out


# ===== ADP 执行批次记录（本地 CSV + 云端已有表格）=====

import threading as _threading

_ADP_BATCH_LOG_LOCK = _threading.Lock()

# 批次计数器本地持久化文件
_ADP_BATCH_LOG_STATE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "adp_batch_log_state.json",
)


def _load_adp_batch_state() -> dict:
    """读取 ADP 批次记录状态（批次计数）"""
    try:
        if os.path.exists(_ADP_BATCH_LOG_STATE_FILE):
            with open(_ADP_BATCH_LOG_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.warning("ADP 批次记录状态读取失败: %s", e)
    return {"batch_count": 0}


def _save_adp_batch_state(state: dict):
    """持久化 ADP 批次记录状态"""
    try:
        os.makedirs(os.path.dirname(_ADP_BATCH_LOG_STATE_FILE), exist_ok=True)
        with open(_ADP_BATCH_LOG_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("ADP 批次记录状态保存失败: %s", e)


def save_adp_batch_log(results: list, total_elapsed: float = 0) -> dict:
    """ADP 每次执行完成后，将批次记录写入本地 CSV

    云端表格（回归测试第一批次）的写入已由 write_adp_to_feishu / _write_back 负责，
    本函数只做本地 CSV 批次留痕（含 traceid、traceid排查）。

    :param results: 执行结果列表，每条包含:
        - jira_key: Jira 号
        - ok: 是否成功
        - error: 错误信息
        - fail_type: 失败类型
        - traceid: trace ID
        - traceid排查: 排查报告链接
    :param total_elapsed: 本批次总执行耗时（秒），0 表示未统计
    :return: {"batch_no": int, "csv_path": str}
    """
    if not results:
        return {}
    with _ADP_BATCH_LOG_LOCK:
        return _save_adp_batch_log_inner(results, total_elapsed)


def _save_adp_batch_log_inner(results: list, total_elapsed: float = 0) -> dict:
    """批次记录写入核心逻辑（已在锁内调用，线程安全）"""
    import csv as _csv
    import re as _re

    state = _load_adp_batch_state()
    state_count = state.get("batch_count", 0)

    # 扫描本地已有 CSV 文件，取最大批次号（防止 state 文件丢失导致号冲突）
    _log_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data", "adp_batch_logs",
    )
    file_max = 0
    if os.path.isdir(_log_dir):
        for _fn in os.listdir(_log_dir):
            _m = _re.match(r"adp_batch_(\d+)\.csv", _fn)
            if _m:
                file_max = max(file_max, int(_m.group(1)))

    # 扫描云端文件夹，取最大批次号（防止多台电脑批次号冲突）
    cloud_max = 0
    _folder = str(_get_adp_cfg().get("batch_report_folder") or "")
    if _folder:
        try:
            from src.clients import feishu_client as _fc
            _cloud_files = _fc.list_folder_files(_folder, recursive=False)
            for _cf in _cloud_files:
                _cm = _re.match(r"adp_batch_(\d+)\.csv", _cf.get("name", ""))
                if _cm:
                    cloud_max = max(cloud_max, int(_cm.group(1)))
            if cloud_max > 0:
                logger.info("ADP 批次号: 云端最大=%d, 本地最大=%d", cloud_max, file_max)
        except Exception as _ce:
            logger.warning("ADP 扫描云端批次号失败: %s", str(_ce)[:120])

    # 取 state 计数、本地文件和云端文件最大值的较大者 +1，确保不与已有批次冲突
    batch_no = max(state_count, file_max, cloud_max) + 1
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 格式化总执行时间
    elapsed_str = ""
    if total_elapsed > 0:
        mins, secs = divmod(int(total_elapsed), 60)
        hours, mins = divmod(mins, 60)
        elapsed_str = f"{hours}时{mins:02d}分{secs:02d}秒" if hours else f"{mins}分{secs:02d}秒"

    # 字段定义
    fieldnames = ["Jira号", "执行结果", "任务开始时间", "执行完成时间", "执行报错",
                  "错误分类", "traceid", "traceid排查", "总执行时间"]

    # 构建行数据
    rows = []
    for r in results:
        rows.append({
            "Jira号": r.get("jira_key", ""),
            "执行结果": "成功" if r.get("ok") else "失败",
            "任务开始时间": r.get("start_time") or "",
            "执行完成时间": r.get("end_time") or now_str,
            "执行报错": (r.get("error") or "")[:500],
            "错误分类": r.get("fail_type") or "",
            "traceid": r.get("traceid") or "",
            "traceid排查": r.get("traceid排查") or "",
            "总执行时间": elapsed_str,
        })

    # ── 本地 CSV ──
    log_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data", "adp_batch_logs",
    )
    os.makedirs(log_dir, exist_ok=True)
    csv_path = os.path.join(log_dir, f"adp_batch_{batch_no}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    # ── 云端归档：批次 CSV 上传到指定飞书文件夹 ──
    folder_token = str(_get_adp_cfg().get("batch_report_folder") or "")
    if folder_token:
        try:
            from src.clients import feishu_client
            up = feishu_client.upload_file_to_drive(
                csv_path, folder_token=folder_token, content_type="text/csv")
            logger.info("ADP 批次记录已上传云端: %s -> %s",
                        os.path.basename(csv_path), (up or {}).get("url") or (up or {}).get("file_token", ""))
        except Exception as e:
            logger.warning("ADP 批次记录上传云端失败: %s", str(e)[:150])

    # 更新批次计数
    state["batch_count"] = batch_no
    _save_adp_batch_state(state)

    success_count = sum(1 for r in results if r.get("ok"))
    logger.info("ADP 批次记录已保存: 批次%d（成功 %d/%d），本地: %s",
                batch_no, success_count, len(results), csv_path)

    return {"batch_no": batch_no, "csv_path": csv_path}
