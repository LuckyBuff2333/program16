"""Troubleshoot service layer - 排查诊断业务逻辑

将路由处理函数中的业务逻辑提取到独立服务模块，
路由层只负责 HTTP 解析和响应格式化。
"""
import csv
import os
from datetime import datetime
from typing import Optional

from src.config import load_config, PROJECT_ROOT, setup_logger
from src.clients import feishu_client
from src.services.version_filter import is_chinese_version

logger = setup_logger("service.troubleshoot")


# ── 飞书多维表格通用查询 ──


def _get_bitable_config() -> dict:
    """获取飞书多维表格配置，返回 cfg；缓存与文件不一致时自动从文件重新加载"""
    cfg = load_config().get("feishu_bitable", {})
    # 缓存中缺少关键配置时，强制从文件重新加载
    if not cfg.get("app_token") and not cfg.get("app_id"):
        try:
            import src.config as _cfg_mod
            _cfg_mod._CONFIG = None
            cfg = load_config().get("feishu_bitable", {})
            logger.info("已从配置文件重新加载 feishu_bitable 配置")
        except Exception:
            pass
    app_token = cfg.get("app_token", "")
    table_id = cfg.get("table_id", "")
    # 支持 wiki_token 自动转换为 app_token
    if not app_token and cfg.get("wiki_token"):
        try:
            if feishu_client._is_cookie_mode():
                app_token = feishu_client.cookie_get_app_token_from_wiki(cfg["wiki_token"])
            else:
                app_token = feishu_client.get_wiki_node_app_token(cfg["wiki_token"])
            cfg = dict(cfg)
            cfg["app_token"] = app_token
            logger.info("通过 wiki_token 获取 app_token: %s", app_token)
        except Exception as e:
            logger.warning("通过 wiki_token 获取 app_token 失败: %s", e)
            return None
    if not app_token or not table_id:
        return None
    return cfg


def _query_bitable_records(filter_expr: Optional[str] = None) -> list:
    """查询飞书多维表格记录，失败时抛出异常

    :param filter_expr: 可选的飞书过滤表达式。传入后由服务端过滤，避免把整表
        （当前 6000+ 条、13 页）全部拉回本地再筛选。
    """
    cfg = _get_bitable_config()
    if not cfg:
        raise ValueError("多维表格 app_token/table_id 未配置")
    return feishu_client.list_bitable_records(
        cfg["app_token"], cfg["table_id"], filter_expr=filter_expr, timeout=60
    )


def _bitable_text(val) -> str:
    """提取飞书多维表格文本字段的纯文本值"""
    if isinstance(val, list):
        return "".join(seg.get("text", "") for seg in val if isinstance(seg, dict))
    if isinstance(val, dict):
        return val.get("text", "")
    return str(val) if val else ""


def _ts_parse_datetime(s) -> Optional[datetime]:
    """解析多种日期格式为 datetime 对象（支持毫秒时间戳/字符串/ISO 8601）"""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        try:
            return datetime.fromtimestamp(s / 1000)
        except (ValueError, OSError, OverflowError):
            return None
    s_str = str(s).strip()
    # 纯数字视为毫秒时间戳
    if s_str.isdigit() and len(s_str) >= 10:
        try:
            return datetime.fromtimestamp(int(s_str) / 1000)
        except (ValueError, OSError, OverflowError):
            return None
    import re
    iso_m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", s_str)
    if iso_m:
        try:
            return datetime.strptime(f"{iso_m.group(1)} {iso_m.group(2)}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(s_str, fmt)
        except ValueError:
            continue
    return None


def _pick_error_info(fields: dict) -> str:
    """从多维表格字段中提取错误信息摘要"""
    for key in ("错误信息", "error_info", "报错信息"):
        val = fields.get(key, "")
        text = _bitable_text(val)
        if text:
            return text[:500]
    return ""


_BUGID_FALLBACK_FIELDS = ("jira号", "Jira号", "jira", "Jira", "bugid")
_ASCII_FIELD_RE = __import__("re").compile(r"^[A-Za-z0-9_\-\s\(\)]+$")


def _resolve_bugid_field(cfg: dict, fields: dict = None) -> str:
    """解析「Jira 号」字段名

    历史配置里 bugid_field 可能被写成乱码（如 jira鍙?），直接取字段会得到空值，
    导致查询结果全部被跳过（问题排查查 0 条）。这里按三层兜底：
    1) 配置值确实存在于当前记录字段 → 用它
    2) 记录里有已知候选字段（jira号/Jira号/jira/...）→ 用候选
    3) 配置值看起来已损坏（含非 ASCII 且不在候选里）→ 回退 jira号
    """
    configured = str((cfg or {}).get("bugid_field") or "").strip()
    if configured and fields and configured in fields:
        return configured
    if fields:
        for name in _BUGID_FALLBACK_FIELDS:
            if name in fields:
                return name
    if configured and (configured in _BUGID_FALLBACK_FIELDS or _ASCII_FIELD_RE.match(configured)):
        return configured
    return _BUGID_FALLBACK_FIELDS[0]


def _extract_record_row(fields: dict, cfg: dict) -> dict:
    """从飞书记录字段提取标准化的排查行"""
    done_dt = _ts_parse_datetime(fields.get("分析开始时间", ""))
    report_field = cfg.get("report_field", "AI分析结果(飞书链接)")
    report_val = fields.get(report_field, "")
    report_link = ""
    if isinstance(report_val, dict):
        report_link = report_val.get("link", "")
    return {
        "jira号": _bitable_text(fields.get(_resolve_bugid_field(cfg, fields), "")),
        "分析结果": _bitable_text(fields.get("分析结果", "")),
        "版本号": _bitable_text(fields.get("版本号", "")),
        "触发来源": _bitable_text(fields.get("触发来源", "")),
        "分析开始时间": done_dt.strftime("%Y-%m-%d %H:%M:%S") if done_dt else _bitable_text(fields.get("分析开始时间", "")),
        "分析问题时间": _bitable_text(fields.get("分析问题时间", "")),
        "错误信息": _pick_error_info(fields),
        "错误分类": _bitable_text(fields.get("错误分类", "")),
        "错误类型": _bitable_text(fields.get("错误类型", "")),
        "人工审核结果": _bitable_text(fields.get("人工审核结果", "")),
        "飞书报告链接": report_link,
    }


# ── 业务方法 ──


def query_records(
    after_time: str = "",
    result_filter: str = "",
    source_filter: str = "",
    dedup: bool = True,
    no_manual_review: bool = False,
    exclude_same_source_success: bool = False,
) -> dict:
    """按条件查询排查记录

    Returns:
        {"rows": [...], "count": int, "message": str}
    """
    cutoff = _ts_parse_datetime(after_time)
    if not cutoff:
        raise ValueError("请选择有效的排查时间（分析开始时间起点）")

    cfg = _get_bitable_config()
    if not cfg:
        raise ValueError("多维表格 app_token/table_id 未配置")

    # 服务端先按“分析开始时间”过滤：只拉取时间窗口内的记录。
    # 该字段在表里是文本（YYYY-MM-DD HH:MM:SS），字符串比较等价于时间比较。
    # 之前每次查询都把全表 6000+ 条分页拉回本地再筛选，耗时 60~180s，会超过前端 120s 超时。
    filter_expr = (
        f'CurrentValue.[分析开始时间] > "'
        f'{cutoff.strftime("%Y-%m-%d %H:%M:%S")}"'
    )
    try:
        records = _query_bitable_records(filter_expr=filter_expr)
        logger.info("按分析开始时间过滤查询: after=%s, 返回 %d 条", after_time, len(records))
    except ValueError as e:
        # 字段被改名/过滤语法不支持时回退全表，保证功能可用（只牺牲速度）
        if "1254018" in str(e) or "InvalidFilter" in str(e):
            logger.warning("按时间过滤查询失败(%s)，回退为全表查询", e)
            records = _query_bitable_records()
        else:
            raise
    bugid_field = _resolve_bugid_field(cfg)
    picked = {}
    reviewed_jiras = set()  # 任一记录有人工审核结果，则整个 Jira 视为已审核

    for rec in records:
        fields = rec.get("fields", {})
        done_dt = _ts_parse_datetime(fields.get("分析开始时间", ""))
        if not done_dt or done_dt <= cutoff:
            continue
        jira_no = _bitable_text(fields.get(bugid_field, ""))
        if not jira_no:
            continue
        # 先收集人工审核标记，不受结果/来源筛选影响
        row = _extract_record_row(fields, cfg)
        if is_chinese_version(row.get("版本号", "")):
            continue
        if row["人工审核结果"]:
            reviewed_jiras.add(jira_no)
        result_status = _bitable_text(fields.get("分析结果", ""))
        if result_filter and result_status != result_filter:
            continue
        if source_filter:
            trigger_source = _bitable_text(fields.get("触发来源", ""))
            if trigger_source != source_filter:
                continue
        prev = picked.get(jira_no)
        if not dedup or prev is None or row["分析开始时间"] > prev["分析开始时间"]:
            picked[jira_no] = row

    if no_manual_review:
        picked = {j: r for j, r in picked.items() if j not in reviewed_jiras}

    rows = sorted(picked.values(), key=lambda r: r["分析开始时间"])
    matched_rows = []
    filtered_success_count = 0
    if exclude_same_source_success:
        # 同 Jira + 同触发来源存在成功记录时，失败行移到“已有成功”表
        # 成功记录可能早于本次查询时间窗口，单独按“分析结果=成功”拉取
        try:
            success_records = _query_bitable_records(
                filter_expr='CurrentValue.[分析结果] = "成功"')
            logger.info("同来源成功过滤: 全量成功记录 %d 条", len(success_records))
        except Exception as _e:
            logger.warning("同来源成功过滤拉取成功记录失败，回退时间窗口内记录: %s", _e)
            success_records = records
        success_keys = set()
        for rec in success_records:
            f = rec.get("fields", {})
            if _bitable_text(f.get("分析结果", "")) != "成功":
                continue
            j = _bitable_text(f.get(bugid_field, ""))
            src = _bitable_text(f.get("触发来源", ""))
            if j:
                success_keys.add((j, src))
        kept = []
        for r in rows:
            if r.get("分析结果") == "失败" and (r.get("jira号", ""), r.get("触发来源", "")) in success_keys:
                matched_rows.append(r)
            else:
                kept.append(r)
        rows = kept
        filtered_success_count = len(matched_rows)
    source_label = {"parseFullTicket": "线上", "feishu_bot": "飞书机器人", "jira_analyze": "PC"}.get(source_filter, "全部")
    message = f"{after_time} 之后执行完成 {len(rows)} 条（结果：{result_filter or '全部'}，来源：{source_label}，去重：{'是' if dedup else '否'}"
    if exclude_same_source_success:
        message += f"，同来源已成功过滤 {filtered_success_count} 条"
    message += "）"
    return {"rows": rows, "count": len(rows), "matched_rows": matched_rows,
            "filtered_success_count": filtered_success_count, "message": message}


def query_by_bugids(bugids: list[str]) -> dict:
    """按 Jira 号列表精确查询

    Returns:
        {"rows": [...], "count": int, "not_found": [...], "message": str}
    """
    cfg = _get_bitable_config()
    if not cfg:
        raise ValueError("多维表格 app_token/table_id 未配置")

    records = _query_bitable_records()
    bugid_field = _resolve_bugid_field(cfg)
    target_set = set(b.strip().upper() for b in bugids if b.strip())
    picked = {}

    for rec in records:
        fields = rec.get("fields", {})
        jira_no = _bitable_text(fields.get(bugid_field, "")).upper()
        if not jira_no or jira_no not in target_set:
            continue
        row = _extract_record_row(fields, cfg)
        if is_chinese_version(row.get("版本号", "")):
            continue
        prev = picked.get(jira_no)
        if prev is None or row["分析开始时间"] > prev["分析开始时间"]:
            picked[jira_no] = row

    rows = sorted(picked.values(), key=lambda r: r["分析开始时间"])
    not_found = sorted(target_set - set(picked.keys()))
    message = f"查询到 {len(rows)} 条匹配记录"
    if not_found:
        message += f"，未找到: {', '.join(not_found[:5])}{'...' if len(not_found) > 5 else ''}"
    return {"rows": rows, "count": len(rows), "not_found": not_found, "message": message}


def search_by_keyword(keyword: str) -> dict:
    """按关键词模糊搜索 Jira 号

    Returns:
        {"rows": [...], "count": int, "message": str}
    """
    cfg = _get_bitable_config()
    if not cfg:
        raise ValueError("多维表格 app_token/table_id 未配置")

    records = _query_bitable_records()
    bugid_field = _resolve_bugid_field(cfg)
    keyword_upper = keyword.strip().upper()
    rows = []

    for rec in records:
        fields = rec.get("fields", {})
        jira_no = _bitable_text(fields.get(bugid_field, "")).upper()
        if not jira_no or keyword_upper not in jira_no:
            continue
        done_dt = _ts_parse_datetime(fields.get("分析开始时间", ""))
        version = _bitable_text(fields.get("版本号", ""))
        if is_chinese_version(version):
            continue
        rows.append({
            "jira号": _bitable_text(fields.get(bugid_field, "")),
            "分析结果": _bitable_text(fields.get("分析结果", "")),
            "版本号": version,
            "分析开始时间": done_dt.strftime("%Y-%m-%d %H:%M:%S") if done_dt else "",
            "分析问题时间": _bitable_text(fields.get("分析问题时间", "")),
            "错误信息": _pick_error_info(fields),
            "错误分类": _bitable_text(fields.get("错误分类", "")),
            "人工审核结果": _bitable_text(fields.get("人工审核结果", "")),
        })

    rows.sort(key=lambda r: r["分析开始时间"] or "", reverse=True)
    return {"rows": rows, "count": len(rows), "message": f"找到 {len(rows)} 条匹配记录"}


def batch_write_review(items: list[dict], only_empty_review: bool = False) -> dict:
    """批量写入人工审核结果到多维表格

    Returns:
        {"matched": int, "unmatched": int, "skipped": int, "updated": int, "message": str}
    """
    cfg = _get_bitable_config()
    if not cfg:
        raise ValueError("多维表格 app_token/table_id 未配置")

    app_token = cfg["app_token"]
    table_id = cfg["table_id"]
    bugid_field = _resolve_bugid_field(cfg)
    review_field = cfg.get("review_field", "人工审核结果")

    # 只按待写入 Jira 搜索记录，避免为 20 条写入把整表 7000+ 条全部拉回
    _bugids = []
    for _it in items:
        _b = str(_it.get("bugid", "")).strip()
        if _b and _b not in _bugids:
            _bugids.append(_b)
    records = []
    try:
        for _i in range(0, len(_bugids), 20):
            _chunk = _bugids[_i:_i + 20]
            _expr = "OR(" + ",".join(
                f'CurrentValue.[{bugid_field}] = "{_b}"' for _b in _chunk) + ")"
            records.extend(_query_bitable_records(filter_expr=_expr))
        logger.info("batch_write_review: 按 %d 个 Jira 搜索到 %d 条记录", len(_bugids), len(records))
    except Exception as _e:
        logger.warning("batch_write_review: 按 Jira 搜索失败，回退全表: %s", _e)
        records = feishu_client.list_bitable_records(app_token, table_id)
    index = {}
    # 同时建立 bugid -> [record_ids] 索引用于兑底匹配
    bugid_index = {}
    # 建立 bugid -> [record_ids of failures] 索引，用于同一 Jira 所有失败记录同步写入
    bugid_failure_index = {}
    for rec in records:
        fields = rec.get("fields", {})
        jira_no = _bitable_text(fields.get(bugid_field, ""))
        done_dt = _ts_parse_datetime(fields.get("分析开始时间", ""))
        done_time = done_dt.strftime("%Y-%m-%d %H:%M:%S") if done_dt else ""
        result_status = _bitable_text(fields.get("分析结果", "")).strip()
        if jira_no and done_time:
            index[(jira_no, done_time)] = rec["record_id"]
        if jira_no:
            bugid_index.setdefault(jira_no, []).append(rec["record_id"])
            if result_status == "失败":
                bugid_failure_index.setdefault(jira_no, []).append(rec["record_id"])

    updates = []
    matched, unmatched, skipped = 0, 0, 0
    updated_rids = set()  # 防止同一 record 被重复写入
    for item in items:
        bugid = item.get("bugid", "")
        done_time = item.get("done_time", "")
        human_reason = item.get("human_reason", "")
        if not bugid or not human_reason:
            continue
        # 优先写入该 Jira 的所有失败记录（去重场景下多条重复失败同步审核结果）
        failure_rids = bugid_failure_index.get(bugid, [])
        if failure_rids:
            written = 0
            for rid in failure_rids:
                if rid in updated_rids:
                    continue
                if only_empty_review:
                    cur = next((r for r in records if r["record_id"] == rid), None)
                    if cur:
                        existing = _bitable_text(cur.get("fields", {}).get(review_field, ""))
                        if existing:
                            skipped += 1
                            continue
                updates.append({"record_id": rid, "fields": {review_field: human_reason}})
                updated_rids.add(rid)
                written += 1
            if written:
                matched += 1
            else:
                skipped += 1
            continue
        # 无失败记录时兑底：取该 bugid 最新的一条记录
        rid = index.get((bugid, done_time))
        if not rid:
            fallback_ids = bugid_index.get(bugid, [])
            if fallback_ids:
                for k, v in index.items():
                    if k[0] == bugid and v in fallback_ids:
                        rid = v
                        break
                if not rid:
                    rid = fallback_ids[0]
                logger.info("batch_write_review: (%s, '%s') 未精确匹配，兑底用 record_id=%s", bugid, done_time, rid)
            else:
                logger.warning("batch_write_review: bugid=%s 在多维表格中不存在", bugid)
        if rid and rid not in updated_rids:
            if only_empty_review:
                cur = next((r for r in records if r["record_id"] == rid), None)
                if cur:
                    existing = _bitable_text(cur.get("fields", {}).get(review_field, ""))
                    if existing:
                        skipped += 1
                        continue
            updates.append({"record_id": rid, "fields": {review_field: human_reason}})
            updated_rids.add(rid)
            matched += 1
        elif not rid:
            unmatched += 1

    if not updates:
        hint = f"（跳过 {skipped} 条已有审核结果）" if skipped else ""
        raise ValueError(f"未匹配到任何记录（共 {len(items)} 条待写入，0 条匹配{hint}）")

    for i in range(0, len(updates), 500):
        batch = updates[i:i + 500]
        feishu_client.update_bitable_records(app_token, table_id, batch)

    message = f"批量写入完成: {matched}/{len(items)} 条 Jira 匹配，共写入 {len(updates)} 条记录"
    if unmatched:
        message += f"，{unmatched} 条未匹配"
    if skipped:
        message += f"，{skipped} 条已有审核结果已跳过"
    return {"matched": matched, "unmatched": unmatched, "skipped": skipped, "updated": len(updates), "message": message}


def export_trigger_time_issues(items: list[dict], folder_token: str = "") -> dict:
    """导出触发时间问题到本地 CSV 和飞书多维表格

    Returns:
        {"count": int, "csv_path": str, "cloud_url": str, "message": str}
    """
    date_str = datetime.now().strftime("%Y-%m-%d")
    time_str = datetime.now().strftime("%H%M%S")
    local_dir = os.path.join(PROJECT_ROOT, "data", "troubleshoot", "trigger_time_issues")
    os.makedirs(local_dir, exist_ok=True)
    csv_path = os.path.join(local_dir, f"trigger_time_issues_{date_str}_{time_str}.csv")

    fieldnames = ["jira号", "问题归类", "分析开始时间", "错误时间", "诊断详情", "修正建议", "人工审核结果"]
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for it in items:
            writer.writerow({k: it.get(k, "") for k in fieldnames})

    cloud_url = ""
    try:
        bitable_name = f"触发时间问题_{date_str}_{time_str}"
        result = feishu_client.create_bitable(bitable_name, folder_token)
        app_token = result.get("app_token", "")
        if app_token:
            fields = [{"field_name": fn, "type": 1} for fn in fieldnames]
            table_id = feishu_client.create_bitable_table(app_token, "触发时间问题", fields)
            records = [{"fields": {k: it.get(k, "") for k in fieldnames}} for it in items]
            feishu_client.batch_create_records(app_token, table_id, records)
            cloud_url = result.get("url", "")
    except Exception as e:
        logger.warning("云端上传失败: %s", e)

    message = f"已生成触发时间问题表格: {len(items)} 条"
    if cloud_url:
        message += f"，云端: {cloud_url}"
    else:
        message += "，云端上传失败"
    return {"count": len(items), "csv_path": csv_path, "cloud_url": cloud_url, "message": message}


# ── 预归类与开发者通知 ──

# 无需深入分析的预归类类别（前端优先展示，单独成表）
# 注意：待人工排查不在此集合，必须进入深度分析，不能当作“跳过”。
_SKIP_ANALYSIS_CATEGORIES = {
    "待分析", "磁盘空间不足", "服务关闭",
    "并发过多", "IT侧服务停止", "接口连接问题", "接口响应问题",
    "分析任务执行超时，跳过排查", "问题重复", "问题未复现",
    "无gmlogger", "无gmlogger文件", "无日志附件",
    "日志待补充",
    "IP配置错误", "人工取消", "无时间信息", "网络波动",
    "解压问题", "压缩包损坏", "日志不全",
    "日志行数过多，手动分析",
    "待重试",
}

# 上游 ErrorType 枚举 → 错误分类映射
# 精确匹配优先，未命中时回退到 错误分类/错误信息 文本匹配
_ERROR_TYPE_MAP = {
    "JIRA_API_ERROR": "并发过多",
    "NO_PROBLEM_TIME": "无时间信息",
    "NO_LOG_ATTACHMENT": "无日志附件",
    "ATTACHMENT_INCOMPLETE": "",  # 走深度分析，判断附件是否真的缺失
    "EXTRACTION_NO_LOG": "日志不全",
    "EXTRACTION_TIME_FILTERED": "触发时间问题",
    "TIME_FILTER_EMPTY": "触发时间问题",
    "LLM_CALL_FAILED": "待重试",
    "REPORT_EMPTY": "待重试",
    "ANALYSIS_PARTIAL": "待重试",
    "REPORT_DELIVERY_FAILED": "待重试",
    "POST_RESULT_FAILED": "待重试",
    "TASK_TIMEOUT": "并发过多",
    "TASK_CANCELLED": "人工取消",
    "NETWORK_TIMEOUT": "网络波动",
    "NETWORK_ERROR": "网络波动",
    "UNEXPECTED_ERROR": "并发过多",
}


def _diag_pre_classify(err_msg: str, error_class: str = "", error_type: str = "") -> str:
    """优先按「错误分类」区分无日志具体场景，其次按「错误类型」精确映射，最后回退文本匹配。

    返回空串表示需要走正常深度分析。
    """
    # 0. 无日志类按「错误分类」的具体描述优先区分；ErrorType 只在描述缺失时兜底
    msg = (err_msg or "").strip()
    ec = (error_class or "").strip()
    et = (error_type or "").strip().upper()

    if ec:
        if "解压后未找到可识别的日志文件" in ec:
            return "压缩包损坏"
        if "处理后未找到有效的日志文件" in ec:
            return "日志不全"
        if "没有可下载的日志附件" in ec or "无日志附件" in ec:
            return "无日志附件"

    if et == "NO_LOG_ATTACHMENT":
        return "无日志附件"
    if et in ("EXTRACTION_NO_LOG", "ATTACHMENT_INCOMPLETE"):
        return "日志不全"
    if et and et in _ERROR_TYPE_MAP:
        return _ERROR_TYPE_MAP[et]

    if ec:
        # 时间过滤为空：归类为触发时间问题，但仍走正常深度分析
        if "时间过滤后日志为空" in ec:
            return "触发时间问题"
        # 日志文件均不在时间范围内：触发时间问题，走深度排查
        if "日志文件均不在时间范围内" in ec:
            return "触发时间问题"
        # JIRA 分析超时 / adjudication / reasoning：转人工，查 app.log
        if "JIRA 分析任务执行超时" in ec or "JIRA 网关分析任务执行超时" in ec:
            return "待人工排查"
        if "adjudication" in ec or ("reasoning 第" in ec and "LLM 调用失败" in ec):
            return "待人工排查"
        # 504/502/503/500：IP 配置错误
        if any(k in ec for k in ("504 Gateway Timeout", "502 Bad Gateway",
                                 "503 Service Unavailable", "500 Internal Server Error",
                                 "HTTP 504", "HTTP 502", "HTTP 503", "HTTP 500")):
            return "IP配置错误"
        if "分析任务被取消" in ec:
            return "人工取消"
        if "未找到问题时间" in ec:
            return "无时间信息"
        if "网络通信失败" in ec or "网络连接超时" in ec:
            return "网络波动"
        # 分卷不完整：走深度分析，由深度排查判断附件是否真的缺失
        if "分卷压缩包不完整" in ec:
            return ""
        # 依据人工审核结果：JIRA API 失败 30/31 为并发过多；未预期错误也按并发过多
        if "JIRA API 调用失败" in ec:
            return "并发过多"
        if "未预期的错误" in ec:
            return "并发过多"
        # 分析完成但包含部分错误：待重试
        if "分析完成但包含部分错误" in ec:
            return "待重试"
        # 分析报告生成失败（报告为空）：待重试
        if "分析报告生成失败" in ec:
            return "待重试"
        if ec == "服务有报错":
            return "服务关闭"
        if "All connection attempts failed" in ec or "Server disconnected" in ec:
            return "服务关闭"
        if "No space left on device" in ec or "Errno 28" in ec:
            return "磁盘空间不足"
        # 模型调用失败：待重试
        if "模型调用失败" in ec:
            return "待重试"
        # 飞书文档创建或发送失败：待重试
        if "飞书文档创建或发送失败" in ec:
            return "待重试"
        # JIRA 网关回填分析结果失败：待重试
        if "JIRA 网关回填分析结果失败" in ec:
            return "待重试"
        if "分析任务执行超时" in ec:
            return "并发过多"
        if "日志行数过多" in ec:
            return "日志行数过多，手动分析"
        # 未识别的错误分类：继续用错误信息兜底
        if not msg:
            return "服务关闭"

    if not msg:
        # 失败但错误分类和错误信息都为空：历史 40 条人工审核均为“服务关闭”
        return "服务关闭"
    if "未找到问题时间" in msg:
        return "无时间信息"
    if "没有可下载的日志附件" in msg or "无日志附件" in msg:
        return "无日志附件"
    if "JIRA API 调用失败" in msg:
        return "并发过多"
    if "未预期的错误" in msg:
        return "并发过多"
    # JIRA/网关超时 / adjudication / reasoning → 待人工排查（查 app.log）
    if "JIRA 分析任务执行超时" in msg or "JIRA 网关分析任务执行超时" in msg:
        return "待人工排查"
    if "adjudication" in msg or ("reasoning 第" in msg and "轮 LLM 调用失败" in msg):
        return "待人工排查"
    if "分析任务被取消" in msg:
        return "人工取消"
    if "网络通信失败" in msg or "网络连接超时" in msg:
        return "网络波动"
    if "分析任务执行超时" in msg:
        return "并发过多"
    if "no space left on device" in msg.lower() or "Errno 28" in msg:
        return "磁盘空间不足"
    if msg.startswith("模型调用失败"):
        return "待重试"
    if "分析报告生成失败" in msg:
        return "待重试"
    if "分析完成但包含部分错误" in msg:
        return "待重试"
    if "飞书文档创建或发送失败" in msg:
        return "待重试"
    if "JIRA 网关回填分析结果失败" in msg:
        return "待重试"
    # 504/502/503/500 → IP 配置错误
    if any(k in msg for k in ("504 Gateway Timeout", "502 Bad Gateway",
                              "503 Service Unavailable", "500 Internal Server Error",
                              "HTTP 504", "HTTP 502", "HTTP 503", "HTTP 500")):
        return "IP配置错误"
    if "server disconnected" in msg.lower() or "disconnected without sending" in msg.lower():
        return "服务关闭"
    if msg == "服务有报错":
        return "服务关闭"
    low = msg.lower()
    if ("all connection attempts failed" in low or "connecterror" in low
            or "连接失败" in msg or "无法连接" in msg or "connection refused" in low):
        return "服务关闭"
    if "HTTPStatusError" in msg:
        return "待分析"
    # 时间过滤为空：触发时间问题，走正常深度分析
    if "时间过滤后日志为空" in msg:
        return "触发时间问题"
    # 处理后未找到有效日志：预处理阶段归为日志不全
    if "处理后未找到有效的日志文件" in msg:
        return "日志不全"
    # 解压后未找到可识别日志：归为压缩包损坏
    if "解压后未找到可识别的日志文件" in msg:
        return "压缩包损坏"
    return ""


def batch_pre_classify(records: list[dict]) -> dict:
    """批量预归类：根据错误信息和人工审核结果快速分类，跳过无需深度分析的记录"""
    from src.services.report_ops import _generate_troubleshoot_report
    from src.services.server_legacy import _load_diagnose_cache, _save_diagnose_cache
    if not records:
        return {"skip": [], "need_analysis": [], "message": "无记录"}
    skip_list, need_list = [], []
    auto_review = []
    for rec in records:
        bugid = rec.get("bugid", "")
        err_msg = rec.get("err_msg", "") or ""
        error_class = rec.get("error_class", "") or rec.get("错误分类", "") or ""
        error_type = rec.get("error_type", "") or rec.get("错误类型", "") or ""
        human_review = rec.get("human_review", "") or ""
        done_time = rec.get("done_time", "")
        problem_time = rec.get("problem_time", "")
        category = ""
        # 0. 优先检查本地诊断缓存，有则直接复用历史结果
        cached = _load_diagnose_cache(bugid) if bugid else None
        if cached and cached.get("category"):
            cached_cat = cached["category"]
            if "无时间信息" in str(human_review or ""):
                cached_cat = "无时间信息"
            entry = {
                "bugid": bugid, "category": cached_cat,
                "done_time": done_time or cached.get("done_time", ""),
                "problem_time": problem_time or cached.get("problem_time", ""),
                "err_msg": err_msg[:200],
                "error_class": error_class[:100],
                "report": cached.get("report", {}),
                "detail": cached.get("detail", ""),
                "needs_analysis": cached_cat not in _SKIP_ANALYSIS_CATEGORIES,
                "suggested_time": cached.get("suggested_time", ""),
                "verify_status": cached.get("verify_status", ""),
                "existing_review": human_review or "",
            }
            if cached_cat in _SKIP_ANALYSIS_CATEGORIES:
                skip_list.append(entry)
            else:
                need_list.append(entry)
            continue
        # 1. 最高优先级：错误类型(ErrorType)精确映射，其次错误分类/错误信息文本匹配
        if err_msg or error_class or error_type:
            category = _diag_pre_classify(err_msg, error_class, error_type)
        # 2. 错误信息/错误分类都没命中时，人工审核结果兜底
        if not category and human_review and human_review not in ("-", "None"):
            if "并发过多" in human_review or "接口拥堵" in human_review or "手动中断" in human_review:
                category = "并发过多"
            elif "模型调用失败" in human_review or "IT侧服务停止" in human_review or "服务停止" in human_review:
                category = "IT侧服务停止"
            elif "服务关闭" in human_review or "服务有报错" in human_review:
                category = "服务关闭"
            elif "待后端开发排查" in human_review:
                category = "待分析"
            elif "接口无响应" in human_review or "连接失败" in human_review:
                category = "接口响应问题"
            elif "JIRA Server" in human_review or "过载" in human_review or "网络抖动" in human_review:
                category = "并发过多"
            elif "执行超时" in human_review or "JIRA 分析任务执行超时" in human_review:
                category = "待人工排查"
            elif "问题重复" in human_review:
                category = "问题重复"
            elif "未复现" in human_review or "不复现" in human_review:
                category = "问题未复现"
            elif "无日志附件" in human_review:
                category = "无日志附件"
            elif "无gmlogger" in human_review or "无gmlogger文件" in human_review:
                category = "无gmlogger"
            elif "gmlogger文件已上传" in human_review:
                category = "无日志附件"
            elif "压缩包损坏" in human_review or "日志文件已损坏" in human_review:
                category = "压缩包损坏"
            elif "日志不全" in human_review:
                category = "日志不全"
            elif "磁盘空间不足" in human_review:
                category = "磁盘空间不足"
            elif "无时间信息" in human_review:
                category = "无时间信息"
            elif "时间添加" in human_review or "时间异常" in human_review or "触发时间错误" in human_review or "触发时间问题" in human_review:
                category = "触发时间问题"
            elif "解压" in human_review or "unrar" in human_review or "RAR5" in human_review:
                category = "解压问题"
            elif "分析can信号" in human_review:
                category = "分析can信号导致超时"
            elif "日志行数过多" in human_review:
                category = "日志行数过多，手动分析"
        if not category and not err_msg and not error_class and not error_type:
            category = "服务关闭"
        entry = {"bugid": bugid, "category": category or "", "done_time": done_time,
                 "problem_time": problem_time, "err_msg": err_msg[:200],
                 "error_class": error_class[:100],
                 "existing_review": human_review or ""}
        # 结论明确的归类自动生成报告并跳过深度诊断
        if category and category in _SKIP_ANALYSIS_CATEGORIES:
            report = _generate_troubleshoot_report(bugid, category, err_msg, f"预归类：{category}")
            entry["report"] = report
            entry["detail"] = f"根据失败原因/人工审核预归类：{category}"
            entry["needs_analysis"] = False
            # 持久化到本地诊断缓存，下次批量诊断直接复用
            if bugid:
                _save_diagnose_cache(bugid, {
                    "bugid": bugid, "category": category, "problem_time": problem_time,
                    "archive_files": [], "detail": entry["detail"],
                    "verify_status": "", "suggested_time": "", "report": report, "done_time": done_time,
                })
            skip_list.append(entry)
            if category in ("无gmlogger", "无日志附件") and not human_review:
                auto_review.append({"bugid": bugid, "done_time": done_time,
                                    "human_reason": "无日志附件" if category == "无日志附件" else "无gmlogger文件"})
        else:
            entry["needs_analysis"] = True
            need_list.append(entry)
    if auto_review:
        try:
            _wr = batch_write_review(auto_review, only_empty_review=True)
            logger.info("无gmlogger 自动写入人工审核: %s", _wr.get("message"))
        except Exception as _e:
            logger.warning("无gmlogger 自动写入人工审核失败: %s", _e)
    logger.info("批量预归类: 共 %d 条 → 跳过 %d 条, 需分析 %d 条", len(records), len(skip_list), len(need_list))
    return {"skip": skip_list, "need_analysis": need_list,
            "message": f"预归类完成: 跳过 {len(skip_list)} 条, 需分析 {len(need_list)} 条"}


def send_to_developer(records: list[dict]) -> dict:
    """将自动归类记录通过飞书机器人发送给后端开发者"""
    if not records:
        raise ValueError("发送列表为空")
    lines = [f"\U0001f514 AI日志分析失败 - 待后端排查记录（{len(records)} 条）",
             "", "| # | Jira号 | 分析开始时间 | 错误信息 |",
             "|---|--------|-------------|----------|"]
    for i, rec in enumerate(records, 1):
        bugid = rec.get("bugid", "")
        done_time = rec.get("done_time", "") or "-"
        err_msg = (rec.get("err_msg", "") or "-")[:80]
        lines.append(f"| {i} | {bugid} | {done_time} | {err_msg} |")
    cat_count: dict[str, int] = {}
    for rec in records:
        cat = rec.get("category", "未知")
        cat_count[cat] = cat_count.get(cat, 0) + 1
    lines.append("")
    lines.append("分类统计: " + ", ".join(f"{k}({v})" for k, v in sorted(cat_count.items(), key=lambda x: -x[1])))
    msg_text = "\n".join(lines)
    notify_chat = load_config().get("feishu_bot", {}).get("notify_chat_id", "")
    if not notify_chat:
        raise ValueError("未配置 feishu_bot.notify_chat_id，无法发送")
    sent = feishu_client.send_bot_message(notify_chat, msg_text)
    if sent:
        logger.info("已发送 %d 条待后端排查记录给开发者", len(records))
        return {"message": f"已成功发送 {len(records)} 条记录给后端开发"}
    raise ValueError("发送失败，请检查飞书机器人配置")
