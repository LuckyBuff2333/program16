"""报表与数据管理服务：日报/周报/范围报告生成、多维表格写入、文档管理

从 server.py 提取，包含报告生成和数据操作的完整逻辑。
函数通过 server.py 的 _alias 导入保持向后兼容。
"""

import json
import os
import re
import threading
from datetime import datetime, timedelta

import pandas as pd
import yaml
from fastapi import Request

from src import config as cfg_module
from src import pipeline
from src.clients import ai_log_client, bug_source, jira_client
from src.clients import diana_client as _diana_client
from src.config import get_path, load_config, setup_logger, PROJECT_ROOT
from src.core import doc_generator
from src.services.version_filter import is_chinese_version

# 从共享模块导入公共工具和状态
from src.api.routes.shared import (
    bitable_text as _bitable_text,
    is_bitable_excluded as _is_bitable_excluded,
    flatten_bitable_record as _flatten_bitable_record,
    get_prod_ai_url as _get_prod_ai_url,
    ts_parse_datetime as _ts_parse_datetime,
    read_csv_rows as _read_csv_rows,
    parse_markdown_batch_table as _parse_markdown_batch_table,
    ok as _ok,
    fail as _fail,
    _bitable_bulk_cache,
    _BITABLE_CACHE_TTL,
    _pop_batch_placeholder_doc as _pop_batch_placeholder_doc,
)

logger = setup_logger("services.report_ops")


def _is_cancelled(chat_id: str) -> bool:
    """检查该会话的汇总任务是否被用户取消（复用共享的 bot_cancel_events）"""
    try:
        from src.api.routes.shared import bot_cancel_events
        ev = bot_cancel_events.get(chat_id)
        return bool(ev and ev.is_set())
    except Exception:
        return False


def _is_default_trigger_table(name: str) -> bool:
    """是否为系统自动创建的触发时间子表（触发时间_N）"""
    import re as _re
    return bool(_re.match(r"^触发时间_\d+$", (name or "").strip()))

# 云端批次记录缓存：{日期: {"ts": 缓存时间, "data": {jira号: 执行信息}}}
_cloud_batch_cache = {}
_CLOUD_CACHE_TTL = 300  # 缓存有效期 5 分钟

# 每日播报配置文件路径
_DAILY_BROADCAST_CONFIG_PATH = os.path.join(PROJECT_ROOT, "data", "daily_broadcast_config.json")
_DAILY_BROADCAST_FOLDER = "I8Bwf17aAl9LR1dazOic7Q70nic"  # 云端每日结论文件夹

# 需要从 server.py 延迟导入的函数（在函数体内 import）
# _bot_daily_broadcast 等 feishu bot 函数留在 server.py


def _batch_csv_to_markdown(csv_path: str) -> str:
    """将批量执行 CSV 转为 Markdown 格式文档，含统计摘要和完整表格"""
    rows = _read_csv_rows(csv_path)
    if not rows:
        return "# 批量执行记录\n\n无执行记录"
    success = sum(1 for r in rows if r.get("执行结果", "").strip() == "成功")
    fail = len(rows) - success
    times = [r.get("执行时间", "").strip() for r in rows if r.get("执行时间", "").strip()]
    time_range = f"{min(times)} ~ {max(times)}" if len(times) >= 2 else (times[0] if times else "未知")
    # 从第一条记录提取基础配置信息
    first = rows[0]
    concurrency = first.get("分析并发数", "").strip() or "-"
    download_concurrency = first.get("下载并发数", "").strip() or "-"
    model = first.get("模型", "").strip() or "-"
    trigger_source = first.get("触发来源", "").strip() or "-"
    # 构建 Markdown
    lines = [
        f"# 批量执行记录",
        f"",
        f"- 总条数：{len(rows)}",
        f"- 成功：{success}",
        f"- 失败：{fail}",
        f"- 执行时间：{time_range}",
        f"- 分析并发数：{concurrency}",
        f"- 下载并发数：{download_concurrency}",
        f"- 模型：{model}",
        f"- 触发来源：{trigger_source}",
        f"",
        f"## 执行明细",
        f"",
        "| Jira号 | 执行结果 | 触发时间 | 执行时间 | 开始时间 | 备注 |",
        "|--------|----------|----------|----------|----------|------|",
    ]
    for r in rows:
        jira = r.get("Jira号", "").strip() or r.get("jira号", "").strip()
        result = r.get("执行结果", "").strip()
        trigger_time = r.get("触发时间", "").strip()
        analysis_time = r.get("执行时间", "").strip() or r.get("分析执行时间", "").strip()
        start_time = r.get("开始时间", "").strip()
        note = r.get("备注", "").strip().replace("|", "\\|")[:100]
        lines.append(f"| {jira} | {result} | {trigger_time} | {analysis_time} | {start_time} | {note} |")
    return "\n".join(lines)


def _cleanup_batch_placeholder(doc_title: str):
    """正式批次文档上传成功后删除取号时创建的占位文档，保证一个批次号只留正式结果文档"""
    from src.clients import feishu_client
    m = re.search(r"线上批量执行\s+(\d{8}-\d{3,})", doc_title or "")
    if not m:
        return
    placeholder = _pop_batch_placeholder_doc(m.group(1))
    doc_id = (placeholder or {}).get("document_id", "")
    if not doc_id:
        return
    try:
        if feishu_client.delete_drive_file(doc_id, "docx"):
            logger.info("批次占位文档已清理: %s", m.group(1))
        else:
            logger.warning("批次占位文档清理失败（不影响主流程）: %s, doc_id=%s", m.group(1), doc_id)
    except Exception as e:
        logger.warning("批次占位文档清理异常（不影响主流程）: %s, %s", m.group(1), e)


def _upload_batch_to_cloud(csv_path: str, doc_title: str) -> str:
    """将批量执行 CSV 转为飞书在线文档并上传到云端日期子文件夹，返回文档 URL"""
    from src.clients import feishu_client
    cfg = load_config().get("feishu_bitable", {})
    root_folder = cfg.get("batch_folder_token", "")
    if not root_folder:
        logger.warning("未配置 batch_folder_token，跳过云端上传")
        return ""
    # 按日期创建子文件夹
    date_str = datetime.now().strftime("%Y-%m-%d")
    target_folder = _get_or_create_date_folder(root_folder, date_str)
    is_subfolder = target_folder != root_folder
    logger.info("上传目标: 日期=%s, 文件夹=%s (%s)", date_str, target_folder[:12], "子文件夹" if is_subfolder else "根文件夹")
    md_content = _batch_csv_to_markdown(csv_path)
    doc_result = feishu_client.create_docx_document(doc_title, md_content, folder_token=target_folder)
    cloud_url = doc_result.get("url", "")
    if cloud_url:
        logger.info("批量执行记录已上传云端: %s", cloud_url)
        # 正式文档已落地，清理取号时的占位文档
        _cleanup_batch_placeholder(doc_title)
    return cloud_url


def _get_or_create_date_folder(root_folder: str, date_str: str) -> str:
    """在根文件夹下获取或创建日期子文件夹，返回子文件夹 token"""
    from src.clients import feishu_client
    try:
        existing = feishu_client.list_folder_files(root_folder)
        for f in existing:
            if f.get("name") == date_str and f.get("type") == "folder":
                logger.info("日期文件夹已存在: %s (token=%s)", date_str, f["token"])
                return f["token"]
        result = feishu_client.create_folder(date_str, root_folder)
        token = result.get("token", "")
        if token:
            logger.info("日期文件夹已创建: %s (token=%s)", date_str, token)
            return token
    except Exception as e:
        logger.warning("获取/创建日期子文件夹失败: %s，将使用根文件夹", e)
    return root_folder


def _save_bot_execution_results(results: list, batch_name: str = None, batch_meta: dict = None,
                                batch_id: str = None):
    """将机器人执行结果保存到本地 CSV（batch + daily）并上传云端"""
    import csv as _csv
    from src.core import report as report_module

    date_str = datetime.now().strftime("%Y-%m-%d")
    time_str = datetime.now().strftime("%H%M%S")
    # 批量执行元数据默认值（机器人触发默认 PC）
    _meta = batch_meta or {
        "分析并发数": "10", "下载并发数": "4", "模型": "deepseek-v-pro", "触发来源": "PC",
    }
    # 保存 batch CSV: docs/日期/batch_*.csv
    batch_csv = os.path.join(get_path("doc_dir"), date_str, f"batch_{batch_name or time_str}.csv")
    os.makedirs(os.path.dirname(batch_csv), exist_ok=True)
    fieldnames = ["jira号", "执行结果", "报告长度", "备注", "触发时间", "执行时间",
                  "分析并发数", "下载并发数", "模型", "触发来源"]
    with open(batch_csv, "w", newline="", encoding="utf-8-sig") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow({
                "jira号": r["jira号"],
                "执行结果": r["执行结果"],
                "报告长度": r["报告长度"],
                "备注": r["备注"],
                "触发时间": r.get("触发时间", ""),
                "执行时间": r.get("执行时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                **_meta,
            })
    # 写入每日结论报表
    try:
        daily_rows = [
            {"jira号": r["jira号"],
             "分析问题时间": r.get("触发时间", ""),
             "AI分析结果(飞书链接)": "", "AI评论总结": "",
             "rootcause": "", "结果置信度": ""} for r in results]
        report_module.generate_daily_csv(daily_rows, date_str=date_str)
    except Exception as e:
        logger.warning("机器人执行结果写入每日报表失败: %s", e)
    # 上传到飞书云端文件夹
    try:
        _sc = sum(1 for r in results if (r.get("执行结果") or "") == "成功")
        if batch_id:
            doc_title = f"线上批量执行 {batch_id} ({_sc}/{len(results)})"
        else:
            doc_title = f"批量执行 {date_str}_{batch_name or time_str} ({_sc}/{len(results)})"
        cloud_url = _upload_batch_to_cloud(batch_csv, doc_title)
        if cloud_url:
            logger.info("机器人批量执行已上传云端: %s", cloud_url)
    except Exception as e:
        logger.warning("机器人批量执行上传云端失败（不影响主流程）: %s", e)
    return batch_csv


def _bot_send_batch_results(chat_id: str, success: int, total: int, lines: list):
    """批量执行完成后统一发送结果（汇总头 + 每条10条分条，避免单条消息超长）"""
    from src.clients import feishu_client
    feishu_client.send_bot_message(chat_id, f"批量执行完成：成功 {success}/{total}")
    for i in range(0, len(lines), 10):
        feishu_client.send_bot_message(chat_id, "\n".join(lines[i:i + 10]))


def _load_daily_broadcast_config() -> dict:
    """加载每日播报配置：{chat_id: {enabled, report_time}}"""
    if os.path.exists(_DAILY_BROADCAST_CONFIG_PATH):
        try:
            with open(_DAILY_BROADCAST_CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_daily_broadcast_config(cfg: dict):
    """保存每日播报配置"""
    os.makedirs(os.path.dirname(_DAILY_BROADCAST_CONFIG_PATH), exist_ok=True)
    with open(_DAILY_BROADCAST_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _auto_disable_daily_broadcast(chat_id: str):
    """群解散或发送失败时自动关闭该群的每日播报"""
    cfg = _load_daily_broadcast_config()
    if chat_id in cfg and cfg[chat_id].get("enabled"):
        cfg[chat_id]["enabled"] = False
        _save_daily_broadcast_config(cfg)
        logger.warning("群 %s 发送失败，已自动关闭每日播报", chat_id[:12])


def get_daily_report_url() -> str:
    """获取结论报表云端文件夹 URL"""
    return f"https://my.feishu.cn/drive/folder/{_DAILY_BROADCAST_FOLDER}"


def _parse_dur_sec(raw) -> float:
    """解析耗时字段值为秒数，支持 '3分20秒' / '123.45s' / '123秒' / 纯数字等格式"""
    if not raw:
        return 0.0
    import re
    s = str(raw).strip()
    # 匹配 "X分Y秒" 格式
    m = re.match(r'(\d+)\s*分\s*(\d+)\s*秒?', s)
    if m:
        return float(m.group(1)) * 60 + float(m.group(2))
    # 匹配纯分: "3分"
    m = re.match(r'(\d+)\s*分$', s)
    if m:
        return float(m.group(1)) * 60
    try:
        return float(s.replace("s", "").replace("秒", "").strip())
    except (ValueError, TypeError):
        return 0.0


def _format_dur(sec: float) -> str:
    """将秒数格式化为可读时间字符串"""
    m = int(sec // 60)
    s = int(sec % 60)
    return f"{m}分{s}秒" if m else f"{s}秒"


def _generate_daily_report_from_table(date_str: str, local_only: bool = False) -> dict:
    """每日播报：直接统计数据沉淀中分析开始时间落在报告日期范围内的记录。

    不再依赖批量执行记录里的 Jira 号；失败与待分析统一计入失败数。
    :param local_only: 仅统计本机执行的记录（手动触发时使用）
    """
    report_dates = _get_report_date_range(date_str)
    date_set = set(report_dates)

    # ── 昨日新增Bug统计（暂时停用，将来恢复时取消注释）──
    yesterday_new = 0
    yesterday_done = 0
    # try:
    #     from src.clients import jira_client as _jc
    #     jql = 'issuetype = bug AND created >= startOfDay(\'-1d\') AND created <= endOfDay(\'-1d\')'
    #     issues = _jc.search_issues(jql, max_results=1000, fields="customfield_13714")
    #     yesterday_new = len(issues)
    #     for iss in issues:
    #         f = (iss.get("fields") or {}).get("customfield_13714")
    #         if f and str(f).strip() and str(f).strip().lower() not in ("none", "null"):
    #             yesterday_done += 1
    # except Exception as e:
    #     logger.warning("每日播报：昨日新增Bug查询失败: %s", e)

    from src.clients import feishu_client
    cfg = load_config().get("feishu_bitable", {})
    app_token, table_id = cfg.get("app_token", ""), cfg.get("table_id", "")
    bugid_field = cfg.get("bugid_field", "jira号")
    report_field = cfg.get("report_field", "AI分析结果(飞书链接)")
    rows = []
    # jira号 -> rows 下标，用于同一 Jira 多条记录去重时快速定位
    rows_index = {}
    # 回归统计：收集报告日期之前的历史 Jira 号，用于判断是否为回归执行
    earliest_date = min(report_dates)
    historical_jiras = set()
    # 手动触发时仅统计本机数据：读取本地批次记录获取本机 Jira 号集合
    local_jiras = None
    if local_only:
        local_jiras = set()
        for d in report_dates:
            local_records, _ = _read_local_batch_records(d)
            local_jiras.update(local_records.keys())
        logger.info("手动播报：本机执行 Jira 数 = %d", len(local_jiras))
    if app_token and table_id:
        try:
            # 按日期下界过滤：避免全量拉取上万条记录（实测 15072 条需 6.5 分钟，
            # 过滤后 367 条仅 5.3 秒）。下界取最早报告日期，覆盖本次统计区间。
            filter_expr = (f'CurrentValue.[分析开始时间] >= '
                           f'"{earliest_date} 00:00:00"')
            try:
                records = feishu_client.list_bitable_records(
                    app_token, table_id, filter_expr=filter_expr,
                    timeout=60, max_network_retries=2, deadline_seconds=240)
            except Exception as fe:
                # 过滤查询失败时退回全量，避免因服务端过滤能力异常导致播报中断
                logger.warning("每日播报：日期过滤查询失败，退回全量查询: %s", fe)
                records = feishu_client.list_bitable_records(app_token, table_id)
            for rec in records:
                fields = rec.get("fields", {})
                completed = _bitable_text(fields.get("分析开始时间", "")).strip()
                if not completed:
                    continue
                jira_key = _bitable_text(fields.get(bugid_field, ""))
                if not jira_key:
                    continue
                # 记录报告日期之前的所有执行 Jira 号（用于回归判断）
                if completed[:10] < earliest_date and jira_key:
                    historical_jiras.add(jira_key)
            # 过滤后的记录不含报告日期之前的历史数据，需单独查询回归所需的 Jira 号：
            # 先从本次记录取出 jira 号，再按号批量反查它们在报告日期之前是否执行过。
            _today_jiras = set()
            for rec in records:
                _f = rec.get("fields", {})
                _c = _bitable_text(_f.get("分析开始时间", "")).strip()
                if _c and _c[:10] in date_set:
                    _k = _bitable_text(_f.get(bugid_field, ""))
                    if _k:
                        _today_jiras.add(_k)
            if _today_jiras:
                # 飞书过滤表达式有长度上限（实测 202 个条件报 FilterLengthExceedLimit），
                # 按固定批量分块查询，每块失败不影响其他块。
                _all_jiras = list(_today_jiras)
                _CHUNK = 50
                for _i in range(0, len(_all_jiras), _CHUNK):
                    _chunk = _all_jiras[_i:_i + _CHUNK]
                    try:
                        _conds = [f'CurrentValue.[{bugid_field}] = "{b}"' for b in _chunk]
                        _expr = (_conds[0] if len(_conds) == 1
                                 else "OR(" + ",".join(_conds) + ")")
                        _hist = feishu_client.list_bitable_records(
                            app_token, table_id, filter_expr=_expr,
                            timeout=60, max_network_retries=1,
                            deadline_seconds=120) or []
                        for rec in _hist:
                            _f = rec.get("fields", {})
                            _c = _bitable_text(_f.get("分析开始时间", "")).strip()
                            _k = _bitable_text(_f.get(bugid_field, ""))
                            if _k and _c and _c[:10] < earliest_date:
                                historical_jiras.add(_k)
                    except Exception as he:
                        # 单块失败时回归数会偏低，但不阻断播报主流程
                        logger.warning("每日播报：回归历史查询失败(chunk=%d，回归数可能偏低): %s",
                                       len(_chunk), he)
            for rec in records:
                fields = rec.get("fields", {})
                completed = _bitable_text(fields.get("分析开始时间", "")).strip()
                if not completed or completed[:10] not in date_set:
                    continue
                version = _bitable_text(fields.get("版本号", "")).strip()
                if is_chinese_version(version):
                    continue
                # 仅统计线上数据，排除 PC（jira_analyze）来源
                source = _bitable_text(fields.get("触发来源", "")).strip()
                if source and source != "parseFullTicket":
                    continue
                row = _flatten_bitable_record_all(fields, report_field)
                row["jira号"] = _bitable_text(fields.get(bugid_field, "")) or row.get("jira号", "")
                row["分析开始时间"] = completed[:19]
                # 手动触发时仅统计本机执行的 Jira
                if local_jiras is not None and row["jira号"] not in local_jiras:
                    continue
                # 同一 Jira 可能因重试产生多条记录：优先人工审核记录，其次最新完成
                # 用字典索引定位已有行，避免每次线性扫描 rows（15072 条时实测 1.13s）
                jira_key_row = row["jira号"]
                idx = rows_index.get(jira_key_row)
                if idx is None:
                    rows_index[jira_key_row] = len(rows)
                    rows.append(row)
                else:
                    prev = rows[idx]
                    prev_review = _bitable_text(prev.get("人工审核结果", "")).strip()
                    cur_review = _bitable_text(row.get("人工审核结果", "")).strip()
                    prev_score = (1 if prev_review and prev_review not in ("-", "None") else 0,
                                  prev.get("分析开始时间", ""))
                    cur_score = (1 if cur_review and cur_review not in ("-", "None") else 0,
                                 row.get("分析开始时间", ""))
                    if cur_score > prev_score:
                        rows[idx] = row
        except Exception as e:
            logger.warning("每日播报：数据沉淀查询失败: %s", e)

    if not rows:
        return {"total": 0, "regression": 0, "new_count": 0, "success": 0, "fail": 0,
                "pending": 0, "failures": {}, "failure_jiras": {},
                "too_long": 0, "avg_total_duration": "-", "avg_analysis_duration": "-",
                "report_dates": report_dates, "rows": [], "dedup": 0,
                "pc_count": 0, "online_count": 0, "pc_dup": 0, "online_dup": 0,
                "pc_meta": {}, "online_meta": {}, "yesterday_new": yesterday_new,
                "yesterday_done": yesterday_done}

    success_count = 0
    fail_actual = 0
    pending_count = 0
    fail_cats = {}
    fail_jiras = {}
    durations = []
    analysis_durations = []
    too_long_count = 0
    too_long_threshold = 900  # 15分钟
    excluded_no_gmlogger = 0

    # 无日志附件属于测试数据缺失，不计入执行总数/成功/失败/耗时统计
    _kept_rows = []
    for _r in rows:
        _result = (_r.get("分析结果", "") or "").strip()
        if _result == "失败" and _classify_failure(_r.get("jira号", ""), _r) in ("无gmlogger", "无日志附件"):
            excluded_no_gmlogger += 1
            continue
        _kept_rows.append(_r)
    rows = _kept_rows

    for row in rows:
        result = (row.get("分析结果", "") or "").strip()
        raw_dur = row.get("总耗时", "")
        dur_sec = _parse_dur_sec(raw_dur)
        if dur_sec > 0:
            durations.append(dur_sec)
        raw_analysis = row.get("分析耗时", "")
        analysis_sec = _parse_dur_sec(raw_analysis)
        if analysis_sec > 0:
            analysis_durations.append(analysis_sec)
            if analysis_sec > too_long_threshold:
                too_long_count += 1

        if result == "成功":
            success_count += 1
        elif result == "失败":
            fail_actual += 1
            cat = _classify_failure(row.get("jira号", ""), row)
            row["失败分类"] = cat
            fail_cats[cat] = fail_cats.get(cat, 0) + 1
            fail_jiras.setdefault(cat, []).append({
                "jira号": row.get("jira号", ""),
                "错误信息": (_bitable_text(row.get("错误信息", "")) or "")[:80],
            })
        else:
            # 待分析/空结果：计入失败总数，但不参与失败原因分类
            pending_count += 1

    rows.sort(key=lambda r: r.get("jira号", ""))
    total = len(rows)
    fail_count = fail_actual + pending_count
    # 回归数：昨天的 Jira 号在昨天之前的主表格中有过执行记录的数量
    regression_count = sum(1 for r in rows if r.get("jira号", "") in historical_jiras)
    # 新执行数 = 昨日执行总数 - 回归数
    new_count = max(total - regression_count, 0)

    counted = total or 1
    avg_total_duration = _format_dur(sum(durations) / counted) if durations else "-"
    avg_analysis_duration = _format_dur(sum(analysis_durations) / counted) if analysis_durations else "-"

    online_rows = [r for r in rows if r.get("触发来源", "") == "parseFullTicket"]
    pc_rows = [r for r in rows if r not in online_rows]

    def _collect_meta(group_rows: list) -> dict:
        if not group_rows:
            return {}
        r = group_rows[0]
        return {
            "分析并发数": r.get("分析并发数", "") or "-",
            "下载并发数": r.get("下载并发数", "") or "-",
            "模型": r.get("模型", "") or "-",
            "版本": r.get("版本号", "") or "-",
        }

    return {
        "total": total, "regression": regression_count, "new_count": new_count,
        "success": success_count, "fail": fail_count,
        "excluded_no_gmlogger": excluded_no_gmlogger,
        "pending": pending_count, "failures": fail_cats, "failure_jiras": fail_jiras,
        "too_long": too_long_count,
        "avg_total_duration": avg_total_duration,
        "avg_analysis_duration": avg_analysis_duration,
        "pc_count": len(pc_rows), "online_count": len(online_rows),
        "pc_dup": 0, "online_dup": 0,
        "pc_meta": _collect_meta(pc_rows), "online_meta": _collect_meta(online_rows),
        "report_dates": report_dates, "rows": rows, "dedup": 0,
        "yesterday_new": yesterday_new, "yesterday_done": yesterday_done,
    }


def _generate_daily_report(date_str: str, bt_map: dict = None, preloaded_batch: tuple = None, local_only: bool = False) -> dict:
    """生成指定工作日的结论汇总，自动扩展到后续非工作日（含周末/法定假日）

    :param date_str: 日期字符串
    :param bt_map: 可选，预查询的多维表格数据 {jira_no: [records]}，避免重复查询
    :param preloaded_batch: 可选，预读取的批次记录 (jira_exec, dedup_count)，避免重复读取
    :param local_only: 仅统计本机执行的记录（手动触发时使用）
    """
    # 每日播报（不传批量预读数据）直接统计数据沉淀
    if bt_map is None and preloaded_batch is None:
        return _generate_daily_report_from_table(date_str, local_only=local_only)
    # 计算播报覆盖的日期范围（工作日 + 后续非工作日）
    report_dates = _get_report_date_range(date_str)
    # ── 昨日新增Bug / 昨日已完成（暂时停用，将来恢复时取消注释）──
    yesterday_new = 0
    yesterday_done = 0
    # try:
    #     from src.clients import jira_client as _jc
    #     jql = 'issuetype = bug AND created >= startOfDay(\'-1d\') AND created <= endOfDay(\'-1d\')'
    #     issues = _jc.search_issues(jql, max_results=1000, fields="customfield_13714")
    #     yesterday_new = len(issues)
    #     for iss in issues:
    #         f = (iss.get("fields") or {}).get("customfield_13714")
    #         if f and str(f).strip() and str(f).strip().lower() not in ("none", "null"):
    #             yesterday_done += 1
    # except Exception as e:
    #     logger.warning("每日播报：昨日新增Bug查询失败: %s", e)
    # 读取批次记录（支持外部传入，避免重复读取云端文档）
    if preloaded_batch is not None:
        jira_exec, dedup_count = preloaded_batch
    else:
        jira_exec, dedup_count = _read_multi_day_batch_records(report_dates)
    if not jira_exec:
        return {"total": 0, "regression": 0, "new_count": 0, "success": 0, "fail": 0,
                "pending": 0, "failures": {},
                "too_long": 0, "avg_total_duration": "-", "avg_analysis_duration": "-",
                "report_dates": report_dates, "rows": [], "dedup": 0,
                "yesterday_new": yesterday_new, "yesterday_done": yesterday_done}
    # 查多维表格（支持外部传入预查询数据，避免重复查询）
    from src.clients import feishu_client
    if bt_map is None:
        cfg = load_config().get("feishu_bitable", {})
        app_token, table_id = cfg.get("app_token", ""), cfg.get("table_id", "")
        bugid_field = cfg.get("bugid_field", "jira号")
        report_field = cfg.get("report_field", "AI分析结果(飞书链接)")
        bt_map = {}
        if app_token and table_id:
            try:
                records = feishu_client.list_bitable_records(app_token, table_id)
                for rec in records:
                    fields = rec.get("fields", {})
                    jira_key = _bitable_text(fields.get(bugid_field, ""))
                    if jira_key and jira_key in jira_exec:
                        bt_map.setdefault(jira_key, []).append(
                            _flatten_bitable_record_all(fields, report_field))
            except Exception as e:
                logger.warning("每日播报：多维表格查询失败: %s", e)
    # 匹配并统计
    success_count = 0
    fail_count = 0
    excluded_no_gmlogger = 0
    fail_cats = {}  # {分类: 数量}
    fail_jiras = {}  # {分类: [{jira号, 错误信息}]}
    durations = []
    analysis_durations = []
    too_long_count = 0
    too_long_threshold = 900  # 15分钟
    rows = []
    for jira_no, exec_info in jira_exec.items():
        # 仅统计线上数据，排除 PC（jira_analyze）来源
        if exec_info.get("触发来源", "") and exec_info.get("触发来源", "") != "parseFullTicket":
            continue
        bt_records = bt_map.get(jira_no, [])
        row = {"jira号": jira_no}
        row.update(exec_info)
        if bt_records:
            exec_time = exec_info.get("执行时间", "")
            candidates = [r for r in bt_records
                         if r.get("分析开始时间", "") and r["分析开始时间"] >= exec_time]
            if not candidates:
                candidates = bt_records
            candidates.sort(key=lambda x: x.get("分析开始时间", ""))
            # 智能去重：有成功则取成功，否则取最后一次失败
            success_records = [r for r in candidates if r.get("分析结果", "") == "成功"]
            if success_records:
                bf = success_records[0]  # 有成功优先取成功
            else:
                bf = candidates[-1]  # 全失败取最后一次
            if is_chinese_version(bf.get("版本号", "")):
                continue
            row.update(bf)
            # 保留批次记录中的原始触发来源，不被多维表格字段覆盖
            original_source = exec_info.get("触发来源", "")
            if original_source:
                row["触发来源"] = original_source
            result = bf.get("分析结果", "")
            # 无日志附件属于测试数据缺失，不计入执行总数/成功/失败/耗时统计
            if result == "失败" and _classify_failure(jira_no, bf) in ("无gmlogger", "无日志附件"):
                excluded_no_gmlogger += 1
                continue
            # 解析耗时
            raw_dur = bf.get("总耗时", "")
            dur_sec = _parse_dur_sec(raw_dur)
            if dur_sec > 0:
                durations.append(dur_sec)
            # 解析分析耗时
            raw_analysis = bf.get("分析耗时", "")
            analysis_sec = _parse_dur_sec(raw_analysis)
            if analysis_sec > 0:
                analysis_durations.append(analysis_sec)
                if analysis_sec > too_long_threshold:
                    too_long_count += 1
            if result == "成功":
                success_count += 1
            else:
                fail_count += 1
                # 失败分类
                cat = _classify_failure(jira_no, bf)
                fail_cats[cat] = fail_cats.get(cat, 0) + 1
                row["失败分类"] = cat
                if cat not in fail_jiras:
                    fail_jiras[cat] = []
                err_short = (_bitable_text(bf.get("错误信息", "")) or "")[:80]
                fail_jiras[cat].append({"jira号": jira_no, "错误信息": err_short})
        else:
            # 执行成功但多维表格无记录 → 计入统计，标记为"分析中"
            row["分析结果"] = "分析中"
        rows.append(row)
    rows.sort(key=lambda x: x["jira号"])
    regression_count = success_count + fail_count
    pending_count = sum(1 for r in rows if r.get("分析结果", "") == "分析中")
    regression_count += pending_count
    # 平均总耗时（按实际计入统计的记录数计算）
    counted = len(rows) or 1
    if durations:
        avg_total_sec = sum(durations) / counted
        avg_total_duration = _format_dur(avg_total_sec)
    else:
        avg_total_duration = "-"
    # 平均分析耗时
    if analysis_durations:
        avg_analysis_sec = sum(analysis_durations) / counted
        avg_analysis_duration = _format_dur(avg_analysis_sec)
    else:
        avg_analysis_duration = "-"
    # 统计 PC/线上数量（非线上的统一归为PC，确保 PC + 线上 = 总数）
    online_rows = [r for r in rows if r.get("触发来源", "") == "parseFullTicket"]
    pc_rows = [r for r in rows if r not in online_rows]
    pc_count = len(pc_rows)
    online_count = len(online_rows)
    # 分别统计 PC/线上的重复过滤数（非线上统一归为PC）
    online_dup = sum(1 for jno, info in jira_exec.items()
                     if info.get("触发来源", "") == "parseFullTicket" and jno not in bt_map)
    pc_dup = sum(1 for jno, info in jira_exec.items()
                   if info.get("触发来源", "") != "parseFullTicket" and jno not in bt_map)
    # 收集基础信息（取 PC/线上各自最常见的配置）
    def _collect_meta(group_rows: list) -> dict:
        if not group_rows:
            return {}
        # 取第一条的基础信息作为代表
        r = group_rows[0]
        return {
            "分析并发数": r.get("分析并发数", "") or "-",
            "下载并发数": r.get("下载并发数", "") or "-",
            "模型": r.get("模型", "") or "-",
            "版本": r.get("版本号", "") or "-",
        }
    pc_meta = _collect_meta(pc_rows)
    online_meta = _collect_meta(online_rows)
    return {"total": len(rows), "regression": regression_count,
            "success": success_count, "fail": fail_count,
            "excluded_no_gmlogger": excluded_no_gmlogger,
            "pending": pending_count, "failures": fail_cats, "failure_jiras": fail_jiras,
            "too_long": too_long_count,
            "avg_total_duration": avg_total_duration,
            "avg_analysis_duration": avg_analysis_duration,
            "pc_count": pc_count, "online_count": online_count,
            "pc_dup": pc_dup, "online_dup": online_dup,
            "pc_meta": pc_meta, "online_meta": online_meta,
            "report_dates": report_dates,
            "rows": rows,
            "dedup": dedup_count,
            "yesterday_new": yesterday_new,
            "yesterday_done": yesterday_done}


def _review_category(review: str) -> str:
    """按人工审核结果判定分类；返回空串表示未命中。"""
    review = (review or "").strip()
    if not review or review in ("-", "None"):
        return ""
    if "并发过多" in review or "接口拥堵" in review or "手动中断" in review:
        return "并发过多"
    if "模型调用失败" in review or "IT侧服务停止" in review or "服务停止" in review:
        return "IT侧服务停止"
    if "服务关闭" in review or "服务有报错" in review:
        return "服务关闭"
    if "待后端开发排查" in review:
        return "待分析"
    if "时间添加" in review or "时间异常" in review or "触发时间错误" in review or "触发时间问题" in review:
        return "触发时间问题"
    if "无日志附件" in review:
        return "无日志附件"
    if "无gmlogger" in review or "gmlogger文件已上传" in review:
        return "无gmlogger"
    if "压缩包损坏" in review or "日志文件已损坏" in review:
        return "压缩包损坏"
    if "日志不全" in review:
        return "日志不全"
    if "解压" in review or "unrar" in review or "RAR5" in review:
        return "解压问题"
    if "接口无响应" in review:
        return "接口响应问题"
    if "JIRA Server" in review or "过载" in review or "网络抖动" in review:
        return "并发过多"
    if "执行超时" in review or "JIRA 分析任务执行超时" in review:
        return "待人工排查"
    if "人工取消" in review:
        return "人工取消"
    if "无时间信息" in review or "未找到问题时间" in review:
        return "无时间信息"
    if "网络波动" in review or "网络通信失败" in review or "网络连接超时" in review:
        return "网络波动"
    if "IP配置错误" in review:
        return "IP配置错误"
    if "问题重复" in review:
        return "问题重复"
    if "未复现" in review or "不复现" in review:
        return "问题未复现"
    if "磁盘空间不足" in review:
        return "磁盘空间不足"
    if "待人工排查" in review:
        return "待人工排查"
    if "分析can信号导致超时" in review:
        return "分析can信号导致超时"
    if "日志行数过多" in review:
        return "日志行数过多，手动分析"
    if "待重试" in review:
        return "待重试"
    return review[:20]


def _classify_failure(jira_no: str, bf: dict) -> str:
    """失败分类：主要按人工审核结果判断，无人工审核时才看错误分类/错误信息。"""
    review = (bf.get("人工审核结果", "") or "").strip()
    review_cat = _review_category(review)
    if review_cat:
        return review_cat
    # 最高优先级：错误类型(ErrorType)精确映射
    error_type = _bitable_text(bf.get("错误类型", "")).strip()
    error_class = _bitable_text(bf.get("错误分类", "")).strip()
    if error_type or error_class:
        try:
            from src.services.troubleshoot_service import _diag_pre_classify
            cat = _diag_pre_classify("", error_class, error_type)
            if cat:
                return cat
        except Exception:
            pass
    cached = _load_diagnose_cache(jira_no)
    if cached and cached.get("category"):
        return cached["category"]
    import re
    err_info = (bf.get("错误信息", "") or "").strip()
    # 无错误信息 → 服务关闭（历史失败记录人工审核均为服务关闭）
    if not err_info:
        return "服务关闭"
    if err_info == "服务有报错":
        return "服务关闭"
    # JIRA API 调用失败：人工审核多数为并发过多
    if "JIRA API 调用失败" in err_info:
        return "并发过多"
    # 未预期的错误：按人工审核结果归并发过多
    if "未预期的错误" in err_info:
        return "并发过多"
    # JIRA 分析/网关超时、adjudication、reasoning → 待人工排查
    if "JIRA 分析任务执行超时" in err_info or "JIRA 网关分析任务执行超时" in err_info:
        return "待人工排查"
    if "adjudication" in err_info or ("reasoning 第" in err_info and "轮 LLM 调用失败" in err_info):
        return "待人工排查"
    # 504/502/503/500 网关错误 → IP配置错误
    if any(code in err_info for code in ("504 Gateway Timeout", "502 Bad Gateway",
                                         "503 Service Unavailable", "500 Internal Server Error",
                                         "Gateway Timeout", "Service Unavailable")):
        return "IP配置错误"
    # 分析任务被取消 → 人工取消
    if "分析任务被取消" in err_info:
        return "人工取消"
    # 未找到问题时间 → 无时间信息
    if "未找到问题时间" in err_info:
        return "无时间信息"
    # 网络通信失败/超时 → 网络波动
    if "网络通信失败" in err_info or "网络连接超时" in err_info:
        return "网络波动"
    # 没有可下载的日志附件 → 无日志附件
    if "没有可下载的日志附件" in err_info or "无日志附件" in err_info:
        return "无日志附件"
    # 解压后未找到可识别日志 → 压缩包损坏
    if "解压后未找到可识别的日志文件" in err_info:
        return "压缩包损坏"
    # 处理后未找到有效日志 → 日志不全
    if "处理后未找到有效的日志文件" in err_info:
        return "日志不全"
    # 分析报告生成失败 → 并发过多
    if "分析报告生成失败" in err_info:
        return "并发过多"
    # 模型调用失败 → IT侧服务停止
    if err_info.startswith("模型调用失败"):
        return "IT侧服务停止"
    # 磁盘空间不足
    if "no space left on device" in err_info.lower() or "Errno 28" in err_info:
        return "磁盘空间不足"
    # HTTPStatusError → 待分析
    if "HTTPStatusError" in err_info:
        return "待分析"
    return "待分析"


def _format_daily_report_msg(report: dict, date_str: str, cloud_url: str = "") -> str:
    """将日报结果格式化为飞书消息"""
    total = report["total"]
    success = report["success"]
    fail = report["fail"]
    pending = report.get("pending", 0)
    if total == 0:
        msg = f"📊 {date_str} 每日结论\n\n"
        # yn = report.get("yesterday_new", 0)
        # yd = report.get("yesterday_done", 0)
        # if yn or yd:
        #     msg += f"📝 昨日新增Bug：{yn} | 昨日已完成：{yd}\n\n"
        msg += "当日无分析记录"
        return msg
    rate = f"{success / total * 100:.0f}%" if total > 0 else "0%"
    # 日期标签：多天时显示范围
    report_dates = report.get("report_dates", [date_str])
    if len(report_dates) > 1:
        date_label = f"{report_dates[0]} ~ {report_dates[-1]}"
    else:
        date_label = date_str
    msg = f"📊 {date_label} 每日结论\n\n"
    # yesterday_new = report.get("yesterday_new", 0)
    # yesterday_done = report.get("yesterday_done", 0)
    # if yesterday_new or yesterday_done:
    #     msg += f"📝 昨日新增Bug：{yesterday_new} | 昨日已完成：{yesterday_done}\n"
    msg += f"执行总数：{total}\n"
    pc_count = report.get("pc_count", 0)
    online_count = report.get("online_count", 0)
    # 基础信息格式化函数
    def _meta_str(meta: dict, dup: int) -> str:
        if not meta:
            return ""
        parts = []
        ac = meta.get("分析并发数", "-")
        dc = meta.get("下载并发数", "-")
        model = meta.get("模型", "-")
        ver = meta.get("版本", "-")
        if ac != "-" or dc != "-" or model != "-":
            parts.append(f"并发{ac}/{dc}")
        if model != "-":
            parts.append(model)
        if ver != "-":
            parts.append(f"版本{ver}")
        if dup:
            parts.append(f"重复{dup}")
        return f"（{', '.join(parts)}）" if parts else ""
    if online_count:
        online_info = _meta_str(report.get("online_meta", {}), report.get("online_dup", 0))
        msg += f"🌐 线上：{online_count} {online_info}\n"
    regression = report.get("regression", 0)
    new_count = report.get("new_count", max(report.get("total", 0) - regression, 0))
    if new_count:
        msg += f"🆕 新执行：{new_count}\n"
    if regression:
        msg += f"🔁 回归：{regression}\n"
    msg += f"✅ 成功：{success}\n"
    msg += f"❌ 失败：{fail}\n"
    dedup = report.get("dedup", 0)
    if dedup:
        msg += f"🔀 去重：{dedup}\n"
    msg += f"成功率：{rate}\n"
    if report.get("avg_total_duration", "-") != "-":
        msg += f"平均总耗时：{report['avg_total_duration']}\n"
    if report.get("avg_analysis_duration", "-") != "-":
        too_long = report.get("too_long", 0)
        too_long_str = f"，耗时过长 {too_long} 条" if too_long else ""
        msg += f"平均分析耗时：{report['avg_analysis_duration']}{too_long_str}\n"
    else:
        too_long = report.get("too_long", 0)
        if too_long:
            msg += f"⚠️ 耗时过长：{too_long} 条\n"
    # 失败分类
    failures = report.get("failures", {})
    if failures:
        msg += "\n失败分析：\n"
        for cat, cnt in failures.items():
            msg += f"  · {cat}：{cnt}\n"
    msg += "\n"
    detail_url = cloud_url or get_daily_report_url()
    msg += detail_url
    return msg


def _generate_daily_report_md(report: dict, date_str: str) -> str:
    """生成每日结论 Markdown（用于固定飞书文档，按日期原地更新）"""
    report_dates = report.get("report_dates", [date_str])
    date_label = f"{report_dates[0]} ~ {report_dates[-1]}" if len(report_dates) > 1 else date_str
    total = report.get("total", 0)
    success = report.get("success", 0)
    fail = report.get("fail", 0)
    rate = f"{success / total * 100:.1f}%" if total else "0%"
    lines = [
        f"# 每日结论 · {date_label}",
        "",
        f"- 昨日新增Bug：{report.get('yesterday_new', 0)}",
        f"- 昨日已完成：{report.get('yesterday_done', 0)}",
        f"- 执行总数：{total}",
        f"- 新执行数：{report.get('new_count', max(total - report.get('regression', 0), 0))}",
        f"- 回归数：{report.get('regression', 0)}",
        f"- 成功：{success}",
        f"- 失败：{fail}",
        f"- 成功率：{rate}",
        f"- 平均总耗时：{report.get('avg_total_duration', '-')}",
        f"- 平均分析耗时：{report.get('avg_analysis_duration', '-')}",
        "",
    ]
    failures = report.get("failures", {}) or {}
    failure_jiras = report.get("failure_jiras", {}) or {}
    if failures:
        lines.append("## 失败分析")
        lines.append("")
        for cat, cnt in sorted(failures.items(), key=lambda x: -x[1]):
            lines.append(f"- {cat}：{cnt} 条")
        lines.append("")
        for cat, jiras in sorted(failure_jiras.items(), key=lambda x: -len(x[1])):
            if not jiras:
                continue
            lines.append(f"### {cat}（{len(jiras)}条）")
            lines.append("")
            for j in jiras:
                lines.append(f"- {j.get('jira号', '')}：{(j.get('错误信息', '') or '-')[:120]}")
            lines.append("")
    else:
        lines.append("## 失败分析")
        lines.append("")
        lines.append("无")
        lines.append("")

    # 分析耗时分布
    bins = [0, 120, 300, 600, 900, 1200]
    labels = ["<2min", "2-5min", "5-10min", "10-15min", "15-20min", "20min+"]
    counts = [0] * len(labels)
    for row in report.get("rows", []):
        sec = _parse_dur_sec(row.get("分析耗时", ""))
        if sec <= 0:
            continue
        for i in range(len(bins)):
            if i == len(bins) - 1:
                if sec >= bins[i]:
                    counts[i] += 1
                break
            if bins[i] <= sec < bins[i + 1]:
                counts[i] += 1
                break
    lines.append("## 分析耗时分布")
    lines.append("")
    max_count = max(counts) if counts else 1
    for label, count in zip(labels, counts):
        bar = "█" * max(1, round(count / max_count * 20)) if count else ""
        lines.append(f"- {label}：{bar} {count}")
    lines.append("")
    return "\n".join(lines)


def _generate_daily_report_html(report: dict, date_str: str) -> str:
    """生成每日结论 HTML 报告文件（仅线上数据），返回本地文件路径"""
    import json as _json
    report_dates = report.get("report_dates", [date_str])
    date_label = f"{report_dates[0]} ~ {report_dates[-1]}" if len(report_dates) > 1 else date_str
    title = f"每日结论 · {date_label}"
    total = report.get("total", 0)
    success = report.get("success", 0)
    fail = report.get("fail", 0)
    pending = report.get("pending", 0)
    regression = report.get("regression", 0)
    new_count = report.get("new_count", max(total - regression, 0))
    dedup = report.get("dedup", 0)
    too_long = report.get("too_long", 0)
    rate = f"{success / total * 100:.1f}" if total > 0 else "0"
    online_meta = report.get("online_meta", {})
    failures = report.get("failures", {})
    failure_jiras = report.get("failure_jiras", {})
    avg_total = report.get("avg_total_duration", "-")
    avg_analysis = report.get("avg_analysis_duration", "-")
    # 线上元信息
    def _meta_str(meta):
        if not meta:
            return "-"
        parts = []
        ac, dc, model, ver = meta.get("分析并发数", "-"), meta.get("下载并发数", "-"), meta.get("模型", "-"), meta.get("版本", "-")
        if ac != "-" or dc != "-": parts.append(f"并发{ac}/{dc}")
        if model != "-": parts.append(model)
        if ver != "-": parts.append(ver if ver.startswith("v") else f"v{ver}")
        return ", ".join(parts) or "-"
    online_info = _meta_str(online_meta)
    # 失败详情行
    fail_rows_html = ""
    for cat, jiras in sorted(failure_jiras.items(), key=lambda x: -len(x[1])):
        for j in jiras:
            err = (j.get("错误信息", "") or "-").replace("<", "&lt;").replace(">", "&gt;")
            jira = j.get("jira号", "")
            fail_rows_html += f'<tr><td><span class="tag tag-fail">{cat}</span></td><td style="font-weight:600">{jira}</td><td style="font-size:11px;color:var(--muted)">{err}</td></tr>\n'
    if not fail_rows_html:
        fail_rows_html = '<tr><td colspan="3" style="text-align:center;color:var(--muted)">无失败记录</td></tr>'
    # 失败分类标签
    fail_tags_html = ""
    for cat, cnt in sorted(failures.items(), key=lambda x: -x[1]):
        fail_tags_html += f'<span class="src-pill" style="background:rgba(239,68,68,.12);color:var(--red)">{cat}：{cnt}</span>\n'
    # 耗时分布数据（服务端直接生成静态 SVG，避免依赖浏览器 JS）
    durations_sec = []
    dur_count = 0
    for row in report.get("rows", []):
        d = _parse_dur_sec(row.get("分析耗时", ""))
        if d > 0:
            durations_sec.append(round(d))
            dur_count += 1
    _bins = [0, 120, 300, 600, 900, 1200]
    _bin_labels = ["<2min", "2-5min", "5-10min", "10-15min", "15-20min", "20min+"]
    _bin_colors = ["#22c55e", "#22c55e", "#3b82f6", "#3b82f6", "#f59e0b", "#ef4444"]
    _bin_counts = [0] * len(_bin_labels)
    for d in durations_sec:
        for i in range(len(_bins)):
            if i == len(_bins) - 1:
                if d >= _bins[i]:
                    _bin_counts[i] += 1
                break
            if _bins[i] <= d < _bins[i + 1]:
                _bin_counts[i] += 1
                break
    # 耗时公式
    avg_total_sec = sum(durations_sec) / dur_count if dur_count else 0
    total_dur_sum = sum(durations_sec)
    avg_analysis_sec = 0
    analysis_dur_list = []
    for row in report.get("rows", []):
        d = _parse_dur_sec(row.get("分析耗时", ""))
        if d > 0:
            analysis_dur_list.append(d)
    if analysis_dur_list:
        avg_analysis_sec = sum(analysis_dur_list) / len(analysis_dur_list)
    formula_total = f"Σ总耗时({total_dur_sum:.0f}s) ÷ {dur_count}条 = {avg_total_sec:.0f}s" if dur_count else "-"
    formula_analysis = f"Σ分析耗时({sum(analysis_dur_list):.0f}s) ÷ {len(analysis_dur_list)}条 = {avg_analysis_sec:.0f}s" if analysis_dur_list else "-"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 服务端生成静态 SVG 柱状图：飞书 HTML 预览不执行 JS，静态图才能正常显示
    _svg_w, _svg_h = 1100, 340
    _left, _right, _top, _bottom = 55, 20, 25, 50
    _plot_w = _svg_w - _left - _right
    _plot_h = _svg_h - _top - _bottom
    _max_count = max(_bin_counts) if _bin_counts else 0
    _scale_max = max(_max_count, 1)
    _slot = _plot_w / len(_bin_labels)
    _bar_w = min(100, _slot * 0.62)
    _svg = [f'<svg viewBox="0 0 {_svg_w} {_svg_h}" width="100%" height="320" role="img" aria-label="分析耗时分布柱状图" xmlns="http://www.w3.org/2000/svg">']
    # 横向网格与 Y 轴刻度
    for _t in range(6):
        _val = round(_scale_max * _t / 5)
        _y = _top + _plot_h * (1 - _t / 5)
        _svg.append(f'<line x1="{_left}" y1="{_y:.1f}" x2="{_svg_w - _right}" y2="{_y:.1f}" stroke="#2a2d3e" stroke-width="1"/>')
        _svg.append(f'<text x="{_left - 10}" y="{_y + 4:.1f}" text-anchor="end" font-size="11" fill="#8892a8">{_val}</text>')
    _svg.append(f'<text x="16" y="{_top + _plot_h / 2:.1f}" transform="rotate(-90 16 {_top + _plot_h / 2:.1f})" text-anchor="middle" font-size="11" fill="#8892a8">Bug数</text>')
    # 柱子和标签
    for _i, (_label, _count, _color) in enumerate(zip(_bin_labels, _bin_counts, _bin_colors)):
        _cx = _left + _slot * (_i + 0.5)
        _x = _cx - _bar_w / 2
        _h = (_count / _scale_max) * _plot_h
        _y = _top + _plot_h - _h
        _svg.append(f'<rect x="{_x:.1f}" y="{_y:.1f}" width="{_bar_w:.1f}" height="{_h:.1f}" rx="3" fill="{_color}"/>')
        _svg.append(f'<text x="{_cx:.1f}" y="{_y - 6:.1f}" text-anchor="middle" font-size="11" fill="#8892a8">{_count}</text>')
        _svg.append(f'<text x="{_cx:.1f}" y="{_svg_h - 16}" text-anchor="middle" font-size="12" fill="#8892a8">{_label}</text>')
    _svg.append(f'<line x1="{_left}" y1="{_top + _plot_h}" x2="{_svg_w - _right}" y2="{_top + _plot_h}" stroke="#2a2d3e" stroke-width="1"/>')
    _svg.append('</svg>')
    svg_chart = "".join(_svg)
    # ── HTML 模板 ──
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>
:root{{--bg:#0f1117;--card:#1a1d2e;--border:#2a2d3e;--text:#e2e8f0;--muted:#8892a8;--accent:#6366f1;--green:#22c55e;--red:#ef4444;--orange:#f59e0b;--blue:#3b82f6;--cyan:#06b6d4;--purple:#a78bfa}}
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;background:var(--bg);color:var(--text);line-height:1.7;padding:20px}}
.container{{max-width:1200px;margin:0 auto}}
h1{{font-size:26px;font-weight:700;background:linear-gradient(135deg,#6366f1,#a78bfa);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}}
.subtitle{{color:var(--muted);font-size:13px;margin:4px 0 24px}}
.grid-2{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.grid-4{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}}
.grid-5{{display:grid;grid-template-columns:repeat(5,1fr);gap:12px}}
.grid-6{{display:grid;grid-template-columns:repeat(6,1fr);gap:12px}}
@media(max-width:900px){{.grid-2,.grid-4,.grid-5,.grid-6{{grid-template-columns:1fr}}}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px}}
.card-label{{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}}
.card-value{{font-size:28px;font-weight:700;margin:4px 0}}
.card-sub{{font-size:11px;color:var(--muted)}}
.section{{margin:28px 0}}
.section-title{{font-size:16px;font-weight:600;margin-bottom:14px;display:flex;align-items:center;gap:8px}}
.section-title::before{{content:'';display:inline-block;width:4px;height:18px;background:var(--accent);border-radius:2px}}
.chart-box{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px;margin-bottom:20px}}
.chart-title{{font-size:14px;font-weight:600;margin-bottom:10px}}
table{{width:100%;border-collapse:collapse;font-size:12px}}
th,td{{padding:8px 10px;text-align:left;border-bottom:1px solid var(--border)}}
th{{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.3px;position:sticky;top:0;background:var(--card)}}
tr:hover{{background:rgba(99,102,241,.06)}}
.tag{{display:inline-block;padding:2px 8px;border-radius:4px;font-size:10px;font-weight:600}}
.tag-ok{{background:rgba(34,197,94,.15);color:var(--green)}}
.tag-fail{{background:rgba(239,68,68,.15);color:var(--red)}}
.tag-warn{{background:rgba(245,158,11,.15);color:var(--orange)}}
.green{{color:var(--green)}}.red{{color:var(--red)}}.orange{{color:var(--orange)}}.blue{{color:var(--blue)}}.cyan{{color:var(--cyan)}}.purple{{color:var(--purple)}}
.table-wrap{{max-height:500px;overflow:auto;border-radius:8px;border:1px solid var(--border)}}
.src-pill{{display:inline-flex;align-items:center;gap:4px;padding:3px 10px;border-radius:20px;font-size:11px;font-weight:600}}
.conclusion{{background:linear-gradient(135deg,rgba(99,102,241,.08),rgba(167,139,250,.05));border:1px solid rgba(99,102,241,.25);border-radius:12px;padding:20px;margin-top:24px}}
.conclusion h3{{font-size:15px;color:var(--accent);margin-bottom:12px}}
.conclusion li{{margin:6px 0;font-size:13px;line-height:1.7}}
</style>
</head>
<body>
<div class="container">
<h1>📊 每日结论 · {date_label}</h1>
<p class="subtitle">数据来源：多维表格线上数据沉淀 · 生成时间：{now_str} · {online_info}</p>
<!-- KPI 概览 -->
<div class="grid-6">
  <div class="card"><div class="card-label">执行总数</div><div class="card-value cyan">{total}</div><div class="card-sub">线上</div></div>
  <div class="card"><div class="card-label">🆕 新执行</div><div class="card-value green">{new_count}</div><div class="card-sub">执行总数 - 回归数</div></div>
  <div class="card"><div class="card-label">🔁 回归</div><div class="card-value orange">{regression}</div><div class="card-sub">历史已执行过的 Jira</div></div>
  <div class="card"><div class="card-label">成功率</div><div class="card-value {"green" if float(rate or 0) >= 85 else "orange"}">{rate}%</div><div class="card-sub">成功 {success} / 失败 {fail}</div></div>
  <div class="card"><div class="card-label">去重</div><div class="card-value purple">{dedup}</div><div class="card-sub">待分析 {pending}</div></div>
  <div class="card"><div class="card-label">耗时过高</div><div class="card-value {"red" if too_long else "green"}">{too_long}</div><div class="card-sub">阈值 &gt;15min</div></div>
</div>
<!-- 图表区 -->
<div class="section">
  <div class="section-title">分析耗时分布</div>
  <div class="chart-box">
    <div class="chart-title">分析耗时分布</div>
    {svg_chart}
  </div>
</div>
<!-- 失败分析 -->
<div class="section">
  <div class="section-title">失败分析</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px">{fail_tags_html}</div>
  <div class="table-wrap">
  <table>
    <thead><tr><th>失败分类</th><th>Jira号</th><th>错误信息</th></tr></thead>
    <tbody>{fail_rows_html}</tbody>
  </table>
  </div>
</div>
<!-- 耗时统计 -->
<div class="section">
  <div class="section-title">耗时统计</div>
  <div class="grid-2">
    <div class="card">
      <div class="card-label">平均总耗时</div>
      <div class="card-value cyan">{avg_total}</div>
      <div class="card-sub">{formula_total}</div>
    </div>
    <div class="card">
      <div class="card-label">平均分析耗时</div>
      <div class="card-value purple">{avg_analysis}</div>
      <div class="card-sub">{formula_analysis}</div>
    </div>
  </div>
</div>
<!-- 结论 -->
<div class="conclusion">
  <h3>核心结论</h3>
  <ol>
    <li><strong>{date_label} 线上共执行 {total} 条</strong></li>
    <li><strong>成功率 {rate}%</strong>（成功 {success}，失败 {fail}，待分析 {pending}）</li>
    {"<li><strong>失败分布</strong>：" + "、".join(f"{k} {v}条" for k,v in sorted(failures.items(), key=lambda x:-x[1])) + "</li>" if failures else "<li>无失败记录 ✅</li>"}
    <li><strong>平均分析耗时 {avg_analysis}</strong>，{f"其中 {too_long} 条超过15分钟" if too_long else "无超时记录"}</li>
  </ol>
</div>
</div>
</body>
</html>"""
    # 保存到本地
    reports_dir = os.path.join(PROJECT_ROOT, "reports")
    os.makedirs(reports_dir, exist_ok=True)
    if len(report_dates) > 1:
        fname = f"每日结论_{report_dates[0]}~{report_dates[-1]}.html"
    else:
        fname = f"每日结论_{date_str}.html"
    fpath = os.path.join(reports_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(html)
    logger.info("每日结论 HTML 已生成: %s", fpath)
    return fpath


def _upload_daily_report_to_cloud(report: dict, date_str: str) -> str:
    """生成静态 SVG 的 HTML 日报并上传到云端文件夹，返回当天最新 HTML 链接。

    先上传新文件，成功后再删除同日旧 HTML，保证当天始终有一个可用 HTML；
    同日期重跑链接会变化。
    """
    from src.clients import feishu_client
    report_dates = report.get("report_dates", [date_str])
    html_url = ""
    try:
        # 只记录同日旧文件，先不删除；上传成功后再清理
        old_tokens = []
        existing = feishu_client.list_folder_files(_DAILY_BROADCAST_FOLDER)
        for f in existing:
            fname = str(f.get("name") or "")
            ftoken = str(f.get("token") or "")
            if not ftoken or not fname.endswith(".html"):
                continue
            if len(report_dates) == 1 and fname.startswith(f"每日结论_{date_str}") and fname.endswith(".html"):
                old_tokens.append((ftoken, fname))
            elif len(report_dates) > 1 and (report_dates[0] in fname or report_dates[-1] in fname):
                old_tokens.append((ftoken, fname))
        html_path = _generate_daily_report_html(report, date_str)
        if html_path and os.path.isfile(html_path):
            result = feishu_client.upload_file_to_drive(
                html_path, folder_token=_DAILY_BROADCAST_FOLDER, content_type="text/html")
            html_url = result.get("url", "")
            if html_url:
                logger.info("每日结论 HTML 已上传: %s", html_url)
                # 新文件成功后，清理同日旧文件
                for ftoken, fname in old_tokens:
                    try:
                        feishu_client.delete_drive_file(ftoken, file_type="file")
                        logger.info("已删除旧日报: %s", fname)
                    except Exception as e:
                        logger.warning("删除旧日报失败: %s: %s", fname, e)
            try:
                os.remove(html_path)
            except Exception:
                pass
    except Exception as e:
        logger.warning("每日结论 HTML 上传失败: %s", e)
    return html_url


def _sync_daily_stats_to_bitable(report: dict, date_str: str):
    """将每日播报数据同步到数据沉淀统计表，写入后按日期降序排列"""
    try:
        from src.clients import feishu_client
        app_token = load_config().get("feishu_bitable", {}).get("app_token", "")
        stats_table_id = "tbl2R1L3Xz9NyS7i"  # 统计表 table_id
        if not app_token:
            return
        total = report.get("total", 0)
        if total == 0:
            logger.info("统计表同步跳过: %s 无数据", date_str)
            return
        # 日期转毫秒时间戳
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        date_ts = int(dt.timestamp() * 1000)
        # 成功率
        success = report.get("success", 0)
        fail = report.get("fail", 0)
        rate_val = round(success / total * 100, 1) if total else 0
        # 失败分析标签（多选字段需要数组格式）
        failures = report.get("failures", {})
        fail_tags = [f"{cat} {cnt}条" for cat, cnt in sorted(failures.items(), key=lambda x: -x[1])]
        # 耗时转秒数，文本字段需要字符串格式
        avg_total_sec = report.get("avg_total_duration", "-")
        avg_analysis_sec = report.get("avg_analysis_duration", "-")
        fields_to_write = {
            "日期": date_ts,
            "测试总数": int(total),
            "PC端": int(report.get("pc_count", 0)),
            "jira线上": int(report.get("online_count", 0)),
            "成功": int(success),
            "失败": int(fail),
            "成功率": float(rate_val),
            "平均总耗时": avg_total_sec,
            "平均分析耗时": avg_analysis_sec,
            "失败分析": fail_tags if fail_tags else [],
        }
        # 查找是否已有同日记录，有则更新，无则新建
        records = feishu_client.list_bitable_records(app_token, stats_table_id)
        existing_id = None
        for rec in records:
            f = rec.get("fields", {})
            rd = f.get("日期", 0)
            if isinstance(rd, (int, float)) and int(rd) == date_ts:
                existing_id = rec.get("record_id")
                break
        if existing_id:
            feishu_client.update_bitable_records(app_token, stats_table_id,
                                                  [{"record_id": existing_id, "fields": fields_to_write}])
            logger.info("统计表已更新: %s (total=%d)", date_str, total)
        else:
            feishu_client.batch_create_records(app_token, stats_table_id, [{"fields": fields_to_write}])
            logger.info("统计表已新增: %s (total=%d)", date_str, total)
    except Exception as e:
        logger.warning("统计表同步失败: %s", e)


def _get_week_dates(date_str: str) -> dict:
    """根据给定日期计算所在 ISO 周的工作日列表

    :return: {"week_label", "week_id", "working_days", "monday", "sunday"}
    """
    from datetime import timedelta
    base = datetime.strptime(date_str, "%Y-%m-%d").date()
    # ISO 周：周一=0
    monday = base - timedelta(days=base.weekday())
    sunday = monday + timedelta(days=6)
    iso_year, iso_week, _ = base.isocalendar()
    week_id = f"{iso_year}W{iso_week:02d}"
    week_label = f"{iso_year}年第{iso_week}周"
    # 收集本周工作日（周一到周日中属于中国工作日的）
    working_days = []
    for i in range(7):
        day = monday + timedelta(days=i)
        if _is_chinese_workday(day):
            working_days.append(day.strftime("%Y-%m-%d"))
    return {"week_label": week_label, "week_id": week_id,
            "working_days": working_days,
            "monday": monday.strftime("%Y-%m-%d"),
            "sunday": sunday.strftime("%Y-%m-%d")}


def _generate_weekly_report(date_str: str, chat_id: str = "") -> dict:
    """生成指定日期所在周的汇总报告，聚合本周所有工作日的每日播报数据"""
    week_info = _get_week_dates(date_str)
    working_days = week_info["working_days"]
    if not working_days:
        return {"total": 0, "success": 0, "fail": 0, "pending": 0, "dedup": 0,
                "regression": 0, "too_long": 0, "failures": {},
                "daily_breakdown": [], "rows": [], "week_info": week_info,
                "pc_count": 0, "online_count": 0}
    # 优化：先收集所有天的 jira 号，只查询一次多维表格
    all_jira = set()
    day_batch_data = {}  # {day: (jira_exec, dedup_count)}
    for day in working_days:
        report_dates = _get_report_date_range(day)
        jira_exec, dedup_count = _read_multi_day_batch_records(report_dates)
        day_batch_data[day] = (jira_exec, dedup_count)
        all_jira.update(jira_exec.keys())
        logger.info("每周汇总: %s 读取到 %d 条记录", day, len(jira_exec))
    # 一次性查询多维表格
    bt_map = {}
    if all_jira:
        from src.clients import feishu_client
        cfg = load_config().get("feishu_bitable", {})
        app_token, table_id = cfg.get("app_token", ""), cfg.get("table_id", "")
        bugid_field = cfg.get("bugid_field", "jira号")
        report_field = cfg.get("report_field", "AI分析结果(飞书链接)")
        if app_token and table_id:
            try:
                records = feishu_client.list_bitable_records(app_token, table_id)
                for rec in records:
                    fields = rec.get("fields", {})
                    jira_key = _bitable_text(fields.get(bugid_field, ""))
                    if jira_key and jira_key in all_jira:
                        bt_map.setdefault(jira_key, []).append(
                            _flatten_bitable_record_all(fields, report_field))
                logger.info("每周汇总: 多维表格查询完成, %d 条记录匹配", len(bt_map))
            except Exception as e:
                logger.warning("每周汇总: 多维表格查询失败: %s", e)
    # 逐日生成报告（使用共享的多维表格数据）
    daily_breakdown = []
    all_rows = []
    all_failures = {}
    all_failure_jiras = {}
    total = success = fail = pending = dedup = regression = too_long = 0
    pc_count = online_count = 0
    for day in working_days:
        if chat_id and _is_cancelled(chat_id):
            logger.info("每周汇总: 被用户取消")
            break
        # 跳过无数据的工作日
        preloaded = day_batch_data.get(day)
        if preloaded and not preloaded[0]:
            daily_breakdown.append({"date": day, "total": 0, "success": 0, "fail": 0,
                                    "pending": 0, "dedup": 0, "rate": "-", "avg_analysis": "-"})
            continue
        try:
            day_report = _generate_daily_report(day, bt_map=bt_map, preloaded_batch=preloaded)
        except Exception as e:
            logger.error("每周汇总: %s 日报生成失败: %s", day, e)
            day_report = {"total": 0, "success": 0, "fail": 0, "pending": 0,
                          "dedup": 0, "regression": 0, "too_long": 0, "failures": {},
                          "rows": [], "avg_analysis_duration": "-"}
        dt = day_report.get("total", 0)
        ds = day_report.get("success", 0)
        df = day_report.get("fail", 0)
        dp = day_report.get("pending", 0)
        dd = day_report.get("dedup", 0)
        dr = day_report.get("regression", 0)
        dtl = day_report.get("too_long", 0)
        rate = f"{ds / dt * 100:.0f}%" if dt else "-"
        daily_breakdown.append({
            "date": day, "total": dt, "success": ds, "fail": df,
            "pending": dp, "dedup": dd, "rate": rate,
            "avg_analysis": day_report.get("avg_analysis_duration", "-"),
        })
        total += dt; success += ds; fail += df; pending += dp
        dedup += dd; regression += dr; too_long += dtl
        pc_count += day_report.get("pc_count", 0)
        online_count += day_report.get("online_count", 0)
        for cat, cnt in day_report.get("failures", {}).items():
            all_failures[cat] = all_failures.get(cat, 0) + cnt
        for cat, jlist in day_report.get("failure_jiras", {}).items():
            all_failure_jiras.setdefault(cat, []).extend(jlist)
        for r in day_report.get("rows", []):
            r["日期"] = day
            all_rows.append(r)
    all_rows.sort(key=lambda x: (x.get("日期", ""), x.get("jira号", "")))
    weekly_rate = f"{success / total * 100:.1f}%" if total else "0%"
    return {"total": total, "success": success, "fail": fail, "pending": pending,
            "dedup": dedup, "regression": regression, "too_long": too_long,
            "failures": all_failures, "failure_jiras": all_failure_jiras,
            "daily_breakdown": daily_breakdown, "rows": all_rows,
            "week_info": week_info, "weekly_rate": weekly_rate,
            "pc_count": pc_count, "online_count": online_count}


def _generate_range_report(start_date: str, end_date: str, chat_id: str = "") -> dict:
    """生成自定义时间段汇总报告，聚合指定日期范围内所有工作日的每日播报数据"""
    from datetime import timedelta as _td
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d")
    if start > end:
        start, end = end, start
        start_date, end_date = end_date, start_date
    # 收集范围内所有工作日
    working_days = []
    cur = start
    while cur <= end:
        if _is_chinese_workday(cur):
            working_days.append(cur.strftime("%Y-%m-%d"))
        cur += _td(days=1)
    range_label = f"{start_date} ~ {end_date}"
    range_info = {"range_label": range_label, "start": start_date, "end": end_date,
                  "working_days": working_days}
    if not working_days:
        return {"total": 0, "success": 0, "fail": 0, "pending": 0, "dedup": 0,
                "regression": 0, "too_long": 0, "failures": {},
                "daily_breakdown": [], "rows": [], "range_info": range_info,
                "weekly_rate": "0%", "pc_count": 0, "online_count": 0}
    # 复用周报的核心逻辑：先收集 jira + 一次 bitable 查询 + 逐日生成
    all_jira = set()
    day_batch_data = {}
    for day in working_days:
        report_dates = _get_report_date_range(day)
        jira_exec, dedup_count = _read_multi_day_batch_records(report_dates)
        day_batch_data[day] = (jira_exec, dedup_count)
        all_jira.update(jira_exec.keys())
        logger.info("时间段汇总: %s 读取到 %d 条记录", day, len(jira_exec))
    bt_map = {}
    if all_jira:
        from src.clients import feishu_client
        cfg = load_config().get("feishu_bitable", {})
        app_token, table_id = cfg.get("app_token", ""), cfg.get("table_id", "")
        bugid_field = cfg.get("bugid_field", "jira号")
        report_field = cfg.get("report_field", "AI分析结果(飞书链接)")
        if app_token and table_id:
            try:
                records = feishu_client.list_bitable_records(app_token, table_id)
                for rec in records:
                    fields = rec.get("fields", {})
                    jira_key = _bitable_text(fields.get(bugid_field, ""))
                    if jira_key and jira_key in all_jira:
                        bt_map.setdefault(jira_key, []).append(
                            _flatten_bitable_record_all(fields, report_field))
                logger.info("时间段汇总: 多维表格查询完成, %d 条记录匹配", len(bt_map))
            except Exception as e:
                logger.warning("时间段汇总: 多维表格查询失败: %s", e)
    # 逐日生成报告
    daily_breakdown = []
    all_rows = []
    all_failures = {}
    all_failure_jiras = {}
    total = success = fail = pending = dedup = regression = too_long = 0
    pc_count = online_count = 0
    for day in working_days:
        if chat_id and _is_cancelled(chat_id):
            break
        preloaded = day_batch_data.get(day)
        if preloaded and not preloaded[0]:
            daily_breakdown.append({"date": day, "total": 0, "success": 0, "fail": 0,
                                    "pending": 0, "dedup": 0, "rate": "-", "avg_analysis": "-"})
            continue
        try:
            day_report = _generate_daily_report(day, bt_map=bt_map, preloaded_batch=preloaded)
        except Exception as e:
            logger.error("时间段汇总: %s 日报生成失败: %s", day, e)
            day_report = {"total": 0, "success": 0, "fail": 0, "pending": 0,
                          "dedup": 0, "regression": 0, "too_long": 0, "failures": {},
                          "rows": [], "avg_analysis_duration": "-"}
        dt = day_report.get("total", 0)
        ds = day_report.get("success", 0)
        df = day_report.get("fail", 0)
        dp = day_report.get("pending", 0)
        dd = day_report.get("dedup", 0)
        dr = day_report.get("regression", 0)
        dtl = day_report.get("too_long", 0)
        rate = f"{ds / dt * 100:.0f}%" if dt else "-"
        daily_breakdown.append({
            "date": day, "total": dt, "success": ds, "fail": df,
            "pending": dp, "dedup": dd, "rate": rate,
            "avg_analysis": day_report.get("avg_analysis_duration", "-"),
        })
        total += dt; success += ds; fail += df; pending += dp
        dedup += dd; regression += dr; too_long += dtl
        pc_count += day_report.get("pc_count", 0)
        online_count += day_report.get("online_count", 0)
        for cat, cnt in day_report.get("failures", {}).items():
            all_failures[cat] = all_failures.get(cat, 0) + cnt
        for cat, jlist in day_report.get("failure_jiras", {}).items():
            all_failure_jiras.setdefault(cat, []).extend(jlist)
        for r in day_report.get("rows", []):
            r["日期"] = day
            all_rows.append(r)
    all_rows.sort(key=lambda x: (x.get("日期", ""), x.get("jira号", "")))
    weekly_rate = f"{success / total * 100:.1f}%" if total else "0%"
    return {"total": total, "success": success, "fail": fail, "pending": pending,
            "dedup": dedup, "regression": regression, "too_long": too_long,
            "failures": all_failures, "failure_jiras": all_failure_jiras,
            "daily_breakdown": daily_breakdown, "rows": all_rows,
            "range_info": range_info, "weekly_rate": weekly_rate,
            "pc_count": pc_count, "online_count": online_count}


def _format_weekly_report_msg(report: dict, date_str: str, cloud_url: str = "") -> str:
    """将每周汇总格式化为飞书消息"""
    wi = report["week_info"]
    days = wi["working_days"]
    day_range = f"{days[0][5:]}~{days[-1][5:]}" if days else ""
    total = report["total"]
    if total == 0:
        return f"📊 每周汇总 {wi['week_label']} ({day_range})\n\n本周无批量执行记录"
    success = report["success"]
    msg = f"📊 每周汇总 {wi['week_label']} ({day_range})\n\n"
    msg += f"执行总数：{total}\n"
    pc = report.get("pc_count", 0)
    ol = report.get("online_count", 0)
    if pc or ol:
        msg += f"💻 PC：{pc}\n"
        msg += f"🌐 线上：{ol}\n"
    msg += f"🔁 回归：{report.get('regression', 0)}\n"
    msg += f"✅ 成功：{success}\n"
    msg += f"❌ 失败：{report['fail']}\n"
    if report.get("pending"):
        msg += f"⏳ 待分析：{report['pending']}\n"
    if report.get("dedup"):
        msg += f"🔀 去重：{report['dedup']}\n"
    msg += f"成功率：{report.get('weekly_rate', '0%')}\n"
    # 每日统计
    msg += "\n每日统计：\n"
    for db in report.get("daily_breakdown", []):
        d = db["date"][5:]  # MM-DD
        msg += f"  {d}：{db['total']}条 成功{db['success']} 失败{db['fail']} {db['rate']}\n"
    # 失败分类
    failures = report.get("failures", {})
    if failures:
        msg += "\n失败分析：\n"
        for cat, cnt in failures.items():
            msg += f"  · {cat}：{cnt}\n"
    msg += "\n"
    detail_url = cloud_url or get_daily_report_url()
    msg += detail_url
    return msg


def _upload_weekly_report_to_cloud(report: dict, date_str: str) -> str:
    """将每周汇总上传到云端文件夹（原地覆盖）"""
    from src.clients import feishu_client
    wi = report["week_info"]
    doc_title = f"每周汇总_{wi['week_id']}"
    # 查找同名文档
    existing_docs = []
    try:
        existing = feishu_client.list_folder_files(_DAILY_BROADCAST_FOLDER)
        for f in existing:
            if f.get("name") == doc_title and f.get("type") == "docx":
                existing_docs.append((f["token"], f.get("url", "")))
    except Exception as e:
        logger.warning("查找每周汇总文档失败: %s", e)
    # 生成 Markdown
    total = report["total"]
    success = report["success"]
    fail = report["fail"]
    rate = report.get("weekly_rate", "0%")
    days = wi["working_days"]
    day_range = f"{days[0][5:]}~{days[-1][5:]}" if days else ""
    lines = [f"# {doc_title}", "",
             f"## {wi['week_label']} ({day_range})", "",
             "## 结论", "",
             f"- 执行总数：{total}",
             f"- 💻 PC：{report.get('pc_count', 0)}",
             f"- 🌐 线上：{report.get('online_count', 0)}",
             f"- 回归：{report.get('regression', 0)}",
             f"- 成功：{success}",
             f"- 失败：{fail}",
             f"- 待分析：{report.get('pending', 0)}",
             f"- 去重：{report.get('dedup', 0)}",
             f"- 成功率：{rate}", ""]
    # 每日统计表
    lines.append("## 每日统计")
    lines.append("")
    lines.append("| 日期 | 总数 | 成功 | 失败 | 去重 | 成功率 | 平均分析耗时 |")
    lines.append("|------|------|------|------|------|--------|------------|")
    for db in report.get("daily_breakdown", []):
        lines.append(f"| {db['date']} | {db['total']} | {db['success']} | {db['fail']} | {db.get('dedup', 0)} | {db['rate']} | {db.get('avg_analysis', '-')} |")
    lines.append("")
    # 失败分析
    failures = report.get("failures", {})
    if failures:
        lines.append("## 失败分析")
        lines.append("")
        for cat, cnt in sorted(failures.items(), key=lambda x: -x[1]):
            lines.append(f"- {cat}：{cnt} 条")
        lines.append("")
    # 执行详情（合并所有天，按日期分组）
    lines.append("## 执行详情")
    lines.append("")
    rows = report.get("rows", [])
    too_long_threshold = 900
    failed_rows, pending_rows, too_long_rows, normal_rows = [], [], [], []
    for r in rows:
        ar = r.get("分析结果", "") or ""
        asec = _parse_dur_sec(r.get("分析耗时", ""))
        is_tl = asec > too_long_threshold if asec > 0 else False
        if ar == "失败":
            failed_rows.append(r)
        elif not ar or ar == "分析中":
            pending_rows.append(r)
        elif is_tl:
            too_long_rows.append(r)
        else:
            normal_rows.append(r)
    detail_header = ["| 日期 | Jira号 | 执行时间 | 分析耗时 | 分析结果 |",
                     "|------|--------|----------|----------|----------|"]
    def _detail_row(r):
        return (f"| {r.get('日期', '')} | {r.get('jira号', '')} | "
                f"{r.get('执行时间', '')} | {r.get('分析耗时', '')} | "
                f"{r.get('分析结果', '') or r.get('备注', '')[:50]} |")
    for label, group in [(f"分析失败（{len(failed_rows)}条）", failed_rows),
                         (f"待分析（{len(pending_rows)}条）", pending_rows),
                         (f"耗时过长（{len(too_long_rows)}条）", too_long_rows),
                         (f"分析成功（{len(normal_rows)}条）", normal_rows)]:
        lines.append(f"### {label}")
        lines.append("")
        if group:
            lines.extend(detail_header)
            for r in group:
                lines.append(_detail_row(r))
        else:
            lines.append("无")
        lines.append("")
    md_content = "\n".join(lines)
    # 上传：原地覆盖
    try:
        if existing_docs:
            main_token, main_url = existing_docs[0]
            ok = feishu_client.update_docx_content(main_token, md_content)
            if ok:
                logger.info("每周汇总文档已原地覆盖: %s", main_url)
                return main_url
            logger.warning("每周汇总文档原地覆盖失败")
            return ""
        # 无同名文档：创建新文档
        doc_result = feishu_client.create_docx_document(
            doc_title, md_content, folder_token=_DAILY_BROADCAST_FOLDER)
        url = doc_result.get("url", "")
        if url:
            logger.info("每周汇总文档已创建: %s", url)
        return url
    except Exception as e:
        logger.warning("每周汇总文档上传失败: %s", e)
        return ""


_WORKDAY_FALLBACK_WARNED = False


def _is_chinese_workday(dt) -> bool:
    """判断是否为中国法定工作日（含调休补班），无法判断时回退到周一~周五"""
    global _WORKDAY_FALLBACK_WARNED
    try:
        from chinese_calendar import is_workday
        return is_workday(dt.date() if hasattr(dt, 'date') else dt)
    except Exception as e:
        # 回退到普通工作日判断；只提示一次，避免刷日志
        if not _WORKDAY_FALLBACK_WARNED:
            _WORKDAY_FALLBACK_WARNED = True
            logger.warning("chinese_calendar 不可用或该年份数据缺失，工作日判断退化为周一~周五（节假日/调休将不准确）: %s", e)
        return dt.weekday() < 5


def _get_prev_chinese_workday(dt) -> str:
    """获取指定日期之前的最近一个中国法定工作日（含调休补班）

    :param dt: 当前日期（datetime 或 date）
    :return: 前一工作日字符串 YYYY-MM-DD
    """
    from datetime import timedelta
    current = dt.date() if hasattr(dt, 'date') and callable(dt.date) else dt
    for i in range(1, 31):  # 最多回朔 30 天
        prev = current - timedelta(days=i)
        try:
            from chinese_calendar import is_workday
            if is_workday(prev):
                return prev.strftime("%Y-%m-%d")
        except Exception:
            if prev.weekday() < 5:
                return prev.strftime("%Y-%m-%d")
    # 回退到前一天
    prev = current - timedelta(days=1)
    return prev.strftime("%Y-%m-%d")


def _get_report_date_range(date_str: str) -> list:
    """根据指定工作日计算播报应覆盖的日期范围（包含当天及之后所有非工作日，直到下一个工作日之前）

    场景：
    - 周五 → [周五, 周六, 周日]
    - 春节前最后一个工作日 → [工作日, 假1, 假2, ..., 下一工作日前一天]
    - 普通工作日且次日也是工作日 → [当天]
    """
    from datetime import timedelta
    base = datetime.strptime(date_str, "%Y-%m-%d").date()
    dates = [date_str]
    for i in range(1, 31):  # 最多往后看 30 天
        next_day = base + timedelta(days=i)
        if _is_chinese_workday(next_day):
            break  # 遇到下一个工作日就停止
        dates.append(next_day.strftime("%Y-%m-%d"))
    return dates


def _read_local_batch_records(date_str: str) -> tuple:
    """仅读取本机批量执行记录（docs + data/unanalyzed，不含云端）。

    用于手动触发播报时判断本机是否有该日数据。
    :return: (dict, int) - {jira_no: {...}}, dedup_count
    """
    jira_exec = {}
    dedup_count = 0

    def _process(rows: list) -> dict:
        has_success = any((r.get("执行结果") or "").strip() == "成功" for r in rows)
        if not has_success:
            return {}
        result = {}
        for r in rows:
            jira_no = (r.get("jira号") or r.get("Jira号") or "").strip()
            if not jira_no:
                continue
            if (r.get("执行结果") or "").strip() != "成功":
                continue
            result[jira_no] = {"执行时间": (r.get("执行时间") or "").strip()}
        return result

    # 路径1：docs/日期/batch_*.csv
    doc_dir = get_path("doc_dir")
    day_dir = os.path.join(doc_dir, date_str)
    if os.path.isdir(day_dir):
        for fname in sorted(os.listdir(day_dir)):
            if not fname.lower().startswith("batch_") or not fname.lower().endswith(".csv"):
                continue
            rows = _read_csv_rows(os.path.join(day_dir, fname))
            jira_exec.update(_process(rows))

    # 路径2：data/unanalyzed/prod_batch_{日期}_*.csv
    unanalyzed_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "unanalyzed")
    if os.path.isdir(unanalyzed_dir):
        prefix = f"prod_batch_{date_str}_"
        for fname in sorted(os.listdir(unanalyzed_dir)):
            if not fname.startswith(prefix) or not fname.endswith(".csv"):
                continue
            rows = _read_csv_rows(os.path.join(unanalyzed_dir, fname))
            jira_exec.update(_process(rows))

    return jira_exec, dedup_count


def _read_today_batch_records(date_str: str) -> tuple:
    """读取今日所有批量执行记录，兼容 docs + data/unanalyzed + 云端 三个路径

    规则：
    1. 整个批次CSV全部失败 → 跳过
    2. 仅返回执行成功的记录

    :return: (dict, int) - {jira_no: {...}}, dedup_count
    """
    jira_exec = {}
    dedup_count = 0  # 去重数量

    def _process_batch(rows: list) -> dict:
        """处理一批CSV行，返回成功记录"""
        # 整个批次全部失败则跳过
        has_success = any((r.get("执行结果") or "").strip() == "成功" for r in rows)
        if not has_success:
            return {}
        result = {}
        for r in rows:
            # 兼容 jira号 / Jira号 两种字段名
            jira_no = (r.get("jira号") or r.get("Jira号") or "").strip()
            if not jira_no:
                continue
            exec_result = (r.get("执行结果") or "").strip()
            if exec_result != "成功":
                continue
            exec_time = (r.get("执行时间") or "").strip()
            trigger_time = (r.get("触发时间") or "").strip()
            if jira_no in result:
                # 同一Jira重复执行，去重保留执行时间最晚的
                dedup_count += 1
                if exec_time > result[jira_no].get("执行时间", ""):
                    result[jira_no] = {
                        "执行结果": exec_result,
                        "触发时间": trigger_time,
                        "执行时间": exec_time,
                        "分析并发数": (r.get("分析并发数") or "").strip(),
                        "下载并发数": (r.get("下载并发数") or "").strip(),
                        "模型": (r.get("模型") or "").strip(),
                        "触发来源": (r.get("触发来源") or "").strip(),
                    }
            else:
                result[jira_no] = {
                    "执行结果": exec_result,
                    "触发时间": trigger_time,
                    "执行时间": exec_time,
                    "分析并发数": (r.get("分析并发数") or "").strip(),
                    "下载并发数": (r.get("下载并发数") or "").strip(),
                    "模型": (r.get("模型") or "").strip(),
                    "触发来源": (r.get("触发来源") or "").strip(),
                }
        return result

    # 路径1：docs/日期/batch_*.csv（PC侧批量执行 + 机器人批量执行）
    doc_dir = get_path("doc_dir")
    day_dir = os.path.join(doc_dir, date_str)
    if os.path.isdir(day_dir):
        for fname in sorted(os.listdir(day_dir)):
            if not fname.lower().startswith("batch_") or not fname.lower().endswith(".csv"):
                continue
            rows = _read_csv_rows(os.path.join(day_dir, fname))
            jira_exec.update(_process_batch(rows))

    # 路径2：data/unanalyzed/prod_batch_{日期}_*.csv（线上批量执行）
    unanalyzed_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "unanalyzed")
    if os.path.isdir(unanalyzed_dir):
        prefix = f"prod_batch_{date_str}_"
        for fname in sorted(os.listdir(unanalyzed_dir)):
            if not fname.startswith(prefix) or not fname.endswith(".csv"):
                continue
            rows = _read_csv_rows(os.path.join(unanalyzed_dir, fname))
            jira_exec.update(_process_batch(rows))

    # 路径3：云端批次执行记录（其他机器/飞书机器人执行的记录）
    import time as _time
    cached = _cloud_batch_cache.get(date_str)
    if cached and (_time.time() - cached["ts"]) < _CLOUD_CACHE_TTL:
        jira_exec.update(cached["data"])
        return jira_exec, dedup_count
    try:
        from src.clients import feishu_client
        folder_token = load_config().get("feishu_bitable", {}).get("batch_folder_token", "")
        if folder_token:
            all_files = feishu_client.list_folder_files(folder_token, recursive=True)
            cloud_docs = [f for f in all_files
                         if f.get("folder", "") == date_str and f.get("type") == "docx"
                         and (f.get("name", "").startswith("批量执行")
                              or f.get("name", "").startswith("线上批量执行"))]
            cloud_data = {}
            for doc in cloud_docs:
                doc_token = doc.get("token", "")
                doc_name = doc.get("name", "")
                if not doc_token:
                    continue
                try:
                    md = feishu_client.fetch_docx_as_markdown(doc_token)
                    batch_rows = _parse_markdown_batch_table(md)
                    if batch_rows:
                        # 根据文档名补全触发来源（云端表格可能无该列）
                        inferred_source = "parseFullTicket" if doc_name.startswith("线上批量执行") else "jira_analyze"
                        for r in batch_rows:
                            if not (r.get("触发来源") or "").strip():
                                r["触发来源"] = inferred_source
                        cloud_data.update(_process_batch(batch_rows))
                except Exception as e:
                    logger.warning("云端批次记录读取失败 %s: %s", doc_name, e)
            if cloud_data:
                _cloud_batch_cache[date_str] = {"ts": _time.time(), "data": cloud_data}
                jira_exec.update(cloud_data)
                logger.info("云端批次记录: %s 读取到 %d 条成功记录", date_str, len(cloud_data))
    except Exception as e:
        logger.warning("读取云端批次记录失败: %s", e)

    return jira_exec, dedup_count


def _read_multi_day_batch_records(dates: list) -> tuple:
    """读取多天的批量执行记录，合并去重（同一 Jira 取执行时间最晚的）

    :return: (dict, int) - {jira_no: {...}}, total_dedup_count
    """
    merged = {}
    total_dedup = 0
    for d in dates:
        day_records, day_dedup = _read_today_batch_records(d)
        total_dedup += day_dedup
        for jira_no, info in day_records.items():
            exec_time = info.get("执行时间", "")
            if jira_no in merged:
                total_dedup += 1
                if exec_time > merged[jira_no].get("执行时间", ""):
                    merged[jira_no] = info
            else:
                merged[jira_no] = info
    return merged, total_dedup


def _daily_csv_path(date_str: str = None) -> str:
    """每日分析结论报表路径：docs/日期/YYYY-MM-DD_daily.csv"""
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")
    return os.path.join(get_path("doc_dir"), date_str, f"{date_str}_daily.csv")


def _spotcheck_csv_path(filename: str, date_str: str = None) -> str:
    """抽查报表路径：spotcheck/日期/filename"""
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")
    return os.path.join(get_path("report_dir"), "spotcheck", date_str, filename)


def _load_all_doc_jira_keys() -> set:
    """扫描 docs/ 和 data/unanalyzed/ 下所有 CSV 文件，收集已测试的 jira 号集合"""
    tested = set()
    # 扫描 docs/ 目录
    doc_dir = get_path("doc_dir")
    if os.path.isdir(doc_dir):
        for root, _dirs, files in os.walk(doc_dir):
            for fname in files:
                if not fname.lower().endswith(".csv"):
                    continue
                fpath = os.path.join(root, fname)
                for r in _read_csv_rows(fpath):
                    jira_no = (r.get("jira号") or "").strip()
                    if jira_no:
                        tested.add(jira_no)
    # 扫描 data/unanalyzed/ 目录（批量执行产出的未分析批次文件）
    unanalyzed_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "unanalyzed")
    if os.path.isdir(unanalyzed_dir):
        for fname in os.listdir(unanalyzed_dir):
            if not fname.lower().endswith(".csv"):
                continue
            fpath = os.path.join(unanalyzed_dir, fname)
            for r in _read_csv_rows(fpath):
                jira_no = (r.get("Jira号") or r.get("jira号") or "").strip()
                if jira_no:
                    tested.add(jira_no)
    return tested


def _flatten_bitable_record_all(fields: dict, report_field: str) -> dict:
    """提取多维表格单条记录的所有字段，URL 字段取 link"""
    result = {}
    for key, val in fields.items():
        if isinstance(val, dict) and "link" in val:
            # URL 字段取 link
            result[key] = str(val.get("link", "") or "").strip()
        else:
            result[key] = _bitable_text(val)
    # 飞书报告链接字段单独处理（可能是配置的字段名）
    if report_field and report_field in fields:
        report_val = fields[report_field]
        if isinstance(report_val, dict):
            result["飞书报告链接"] = str(report_val.get("link", "") or "").strip()
    return result


def _load_bitable_success_jiras() -> set:
    """从多维表格加载分析结果为“成功”的 jira 号集合，用于缓存过期判断"""
    import time
    _ck = "success_jiras"
    cached = _bitable_bulk_cache.get(_ck)
    if cached and time.time() - cached[0] < _BITABLE_CACHE_TTL:
        logger.info("多维表格成功记录缓存命中（TTL内）: %d 条", len(cached[1]))
        return cached[1]
    try:
        from src.clients import feishu_client
        cfg = load_config().get("feishu_bitable", {})
        app_token = cfg.get("app_token", "")
        table_id = cfg.get("table_id", "")
        bugid_field = cfg.get("bugid_field", "jira号")
        if not app_token or not table_id:
            return set()
        records = feishu_client.list_bitable_records(app_token, table_id)
        success_set = set()
        for rec in records:
            fields = rec.get("fields", {})
            result = _bitable_text(fields.get("分析结果", ""))
            if result == "成功":
                jk = _bitable_text(fields.get(bugid_field, ""))
                if jk:
                    success_set.add(jk)
        logger.info("多维表格成功记录加载完成: %d 条", len(success_set))
        _bitable_bulk_cache[_ck] = (time.time(), success_set)
        return success_set
    except Exception as e:
        logger.warning("加载多维表格成功记录失败: %s", e)
        return set()


def _minute_of(ts: str) -> str:
    """把 YYYY-MM-DD HH:MM[:SS] 统一为 YYYY-MM-DD HH:MM:00（人工审核/展示到分）"""
    s = str(ts or "").strip().replace("/", "-")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?$", s)
    return f"{m.group(1)} {m.group(2)}:00" if m else s


def _generate_troubleshoot_report(bugid: str, category: str, err_msg: str, detail: str,
                                   problem_time: str = "", verify_status: str = "",
                                   suggested_time: str = "", archive_files: list = None) -> dict:
    """根据诊断归类生成问题排查报告内容（对应截图中的飞书文档格式）

    返回结构化报告字段，前端按统一格式渲染。
    """
    msg = err_msg or ""
    low = msg.lower()

    # 默认模板
    ai_reason = msg or "无"
    human_reason = ""
    retry_result = ""
    final_category = category

    if category == "服务关闭" or "all connection attempts failed" in low or "server disconnected" in low or msg == "服务有报错":
        ai_reason = msg or "服务连接异常/报错/无错误信息"
        human_reason = "服务关闭"
        retry_result = ""
        final_category = "服务关闭"
    elif category == "IT侧服务停止" or msg.startswith("模型调用失败"):
        ai_reason = msg or "模型调用失败"
        human_reason = "IT侧服务停止"
        retry_result = ""
        final_category = "IT侧服务停止"
    elif category == "待分析" or "HTTPStatusError" in msg:
        ai_reason = msg or "HTTPStatusError"
        human_reason = "待分析"
        retry_result = ""
        final_category = "待分析"
    elif category == "磁盘空间不足":
        ai_reason = msg or "No space left on device"
        human_reason = "磁盘空间不足"
        retry_result = ""
        final_category = "磁盘空间不足"
    elif category == "并发过多" or "adjudication" in low or "llm 调用失败" in low or "reasoning 第" in msg:
        ai_reason = msg or "分析报告生成失败: LLM 调用失败或 adjudication 失败"
        human_reason = "并发过多"
        retry_result = ""
        final_category = "并发过多"
    elif category == "日志待补充":
        ai_reason = msg or "仅有无后缀 logcat，未形成可用的完整时间日志"
        human_reason = "日志待补充"
        retry_result = ""
        final_category = "日志待补充"
    elif category == "无gmlogger" or category == "无gmlogger文件":
        ai_reason = msg or "处理后未找到有效的日志文件（可能所有文件都不时间范围内，或文件格式不支持）"
        human_reason = "无gmlogger文件"
        retry_result = ""
        final_category = "无gmlogger"
    elif category == "解压问题":
        ai_reason = msg or "gmlogger 包内时间戳与错误时间匹配，但日志为空无法解析"
        human_reason = "解压问题，待排查"
        retry_result = ""
        final_category = "解压问题"
    elif category == "正常":
        ai_reason = msg or "触发时间与 gmlogger 文件名时间一致"
        _normal_time = _minute_of(suggested_time or problem_time)
        human_reason = f"时间添加为{_normal_time}" if _normal_time else "触发时间正常"
        retry_result = ""
        final_category = "正常"
    elif category == "无参考":
        ai_reason = msg or "无法验证触发时间（无参考时间）"
        human_reason = "无参考时间，待人工排查"
        retry_result = ""
        final_category = "无参考"
    elif category == "触发时间问题":
        ai_reason = msg or "未找到问题时间: JIRA 自定义字段、标题、description、LLM 及评论区均未能提取到问题发生时间，请在请求中显式传入 problem_time 参数（格式: YYYY-MM-DD HH:MM:SS）"
        if suggested_time:
            human_reason = f"时间添加为{_minute_of(suggested_time)}"
        else:
            human_reason = "时间异常无对应日志，应该添加为正确的触发时间"
        retry_result = ""
        final_category = "触发时间问题"
    elif category == "服务关闭":
        ai_reason = "无"
        human_reason = "服务关闭"
        retry_result = ""
        final_category = "服务关闭"
    elif category == "分析任务执行超时，跳过排查":
        ai_reason = msg or "JIRA 分析任务执行超时或被取消"
        human_reason = "JIRA 分析任务执行超时"
        retry_result = ""
        final_category = "分析任务执行超时，跳过排查"
    elif category == "IP配置错误":
        ai_reason = msg or "504/502/503/500 网关错误，IP 配置错误"
        human_reason = "IP配置错误"
        retry_result = ""
        final_category = "IP配置错误"
    elif category == "人工取消":
        ai_reason = msg or "分析任务被人工取消"
        human_reason = "人工取消"
        retry_result = ""
        final_category = "人工取消"
    elif category == "无时间信息":
        ai_reason = msg or "未找到问题时间"
        human_reason = "无时间信息"
        retry_result = ""
        final_category = "无时间信息"
    elif category == "网络波动":
        ai_reason = msg or "网络通信失败/网络连接超时"
        human_reason = "网络波动"
        retry_result = ""
        final_category = "网络波动"
    elif category == "待人工排查":
        ai_reason = msg or "需要人工查看线上 app.log 对应时刻的报错信息"
        human_reason = "待人工排查"
        retry_result = ""
        final_category = "待人工排查"
    elif category == "问题重复":
        ai_reason = "评论区存在“问题重复”标记"
        human_reason = "问题重复，无需排查"
        retry_result = ""
        final_category = "问题重复"
    elif category == "问题未复现":
        ai_reason = msg or "重新触发分析后未复现该问题"
        human_reason = "问题未复现"
        retry_result = ""
        final_category = "问题未复现"

    # 兜底：人工审核结果不允许为空（未知分类至少给出待人工排查）
    if not human_reason:
        human_reason = "待人工排查"

    return {
        "ai_reason": ai_reason,
        "human_reason": human_reason,
        "retry_result": retry_result,
        "final_category": final_category,
    }


def _troubleshoot_cache_dir() -> str:
    """获取诊断结果本地缓存目录"""
    cache_dir = os.path.join(PROJECT_ROOT, "data", "troubleshoot")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


# 诊断缓存版本：时间提取逻辑升级后自增，旧缓存自动失效（避免旧结论一直生效）
# v3: main.log 时间改为优先取 main.log 后面的日志时间（前面的包名/目录名多为创建时间）
# v4: 视频帧 OCR 内容优先；只有时分时按 main.log 文件名时分最近的日期拼凑
# v5: 建议时间必须早于当前时间；视频拼凑时间必须早于视频上传时间
# v6: 问题排查优先按「错误分类」预归类，新增 IP配置错误/人工取消/无时间信息/网络波动
_DIAG_CACHE_VERSION = 6


def _load_diagnose_cache(bugid: str) -> dict:
    """从本地缓存读取诊断结果，未命中返回 None"""
    cache_dir = _troubleshoot_cache_dir()
    cache_path = os.path.join(cache_dir, f"{bugid}.json")
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("_v") != _DIAG_CACHE_VERSION:
            logger.info("诊断缓存版本过期(%s != %s)，重新诊断: %s",
                        data.get("_v"), _DIAG_CACHE_VERSION, bugid)
            return None
        logger.info("诊断结果本地缓存命中: %s", bugid)
        # 验证 verify_status 是否为有效值
        valid_status = {"success", "manual", "corrected", ""}
        if data.get("verify_status") not in valid_status:
            data["verify_status"] = ""
        # 兼容旧缓存：时间判定正常的记录可能没有人工审核结论，读取时补齐，避免前端显示为空
        report = data.get("report")
        if isinstance(report, dict):
            _hr = report.get("human_reason") or ""
            if _hr:
                # 人工审核里的“时间添加为...”统一到分（秒补 00）
                report["human_reason"] = re.sub(
                    r"(时间添加为\s*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}):\d{2}",
                    r"\1:00", _hr)
            else:
                sug = data.get("suggested_time") or ""
                status = (data.get("time_check") or {}).get("status")
                if (status == "正常" or data.get("category") == "正常") and sug:
                    report["human_reason"] = f"时间添加为{_minute_of(sug)}"
                elif data.get("category") == "正常":
                    report["human_reason"] = "触发时间正常"
                elif data.get("category") == "无参考":
                    report["human_reason"] = "无参考时间，待人工排查"
        return data
    except Exception as e:
        logger.warning("读取诊断缓存失败 %s: %s", bugid, e)
        return None


def _save_diagnose_cache(bugid: str, result: dict):
    """将诊断结果保存到本地缓存"""
    cache_dir = _troubleshoot_cache_dir()
    cache_path = os.path.join(cache_dir, f"{bugid}.json")
    try:
        payload = dict(result)
        payload["_v"] = _DIAG_CACHE_VERSION
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info("诊断结果已缓存: %s", cache_path)
    except Exception as e:
        logger.warning("诊断结果缓存失败 %s: %s", bugid, e)


def _delete_default_bitable_table(app_token: str, keep_table_id: str, keep_table_ids: set = None):
    """删除飞书创建 bitable 时自动生成的默认空数据表（保留我们自己创建的表）

    只删除名称匹配默认模式的表（如"数据表"），绝不删除以"触发时间"开头的自定义表。
    keep_table_id 和 keep_table_ids 作为双重保险。

    :param keep_table_ids: 额外的合法表 ID 集合，这些表也会被保留
    """
    import httpx as _httpx
    from src.clients.feishu_client import _bitable_headers, _FEISHU_API
    all_keep = {keep_table_id}
    if keep_table_ids:
        all_keep.update(keep_table_ids)
    try:
        headers = _bitable_headers()
        url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables"
        resp = _httpx.get(url, headers=headers, timeout=15, verify=False)
        tables = resp.json().get("data", {}).get("items", [])
        for t in tables:
            tid = t.get("table_id", "")
            tname = t.get("name", "")
            if not tid or tid in all_keep:
                continue
            # 安全检查：只删除名称匹配默认模式的表，绝不删除自定义表
            if tname.startswith("触发时间"):
                logger.info("跳过自定义触发时间表: %s (%s)", tname, tid)
                continue
            if not _is_default_trigger_table(tname):
                logger.info("跳过非默认表（可能是用户手动创建）: %s (%s)", tname, tid)
                continue
            del_url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{tid}"
            _httpx.delete(del_url, headers=headers, timeout=15, verify=False)
            logger.info("已删除默认数据表: %s (%s)", tname, tid)
    except Exception as e:
        logger.warning("删除默认数据表失败: %s", e)




def _scan_all_batch_records(after_date: str = "") -> list:
    """扫描所有批量执行记录（本地 + 云端），返回批次列表

    :param after_date: 日期过滤（YYYY-MM-DD），跳过该日期之前的批次
    :return: [{batch_id, date, name, source, total, success, fail, base_info, jira_list}]
    """
    batches = []
    doc_dir = get_path("doc_dir")
    cutoff_date = after_date[:10] if after_date else ""  # YYYY-MM-DD
    # 从配置读取 Jira 号字段名，兼容旧版 CSV 的 "jira号"/"Jira号" 列名
    _jira_col = load_config().get("feishu_bitable", {}).get("bugid_field", "jira号")

    def _process_csv(path: str, date_str: str, name: str) -> dict:
        """处理单个 CSV 文件，返回批次信息"""
        rows = _read_csv_rows(path)
        if not rows:
            return None
        jira_list = []
        success = 0
        source = ""
        base_info = {"分析并发数": "", "下载并发数": "", "模型": ""}
        for r in rows:
            jira_no = (r.get(_jira_col) or r.get("jira号") or r.get("Jira号") or "").strip()
            if jira_no:
                jira_list.append(jira_no)
            if (r.get("执行结果") or "").strip() == "成功":
                success += 1
            src = (r.get("触发来源") or "").strip()
            if src:
                source = src
            # 取第一条的基础信息
            if not base_info["分析并发数"]:
                base_info["分析并发数"] = (r.get("分析并发数") or "").strip()
                base_info["下载并发数"] = (r.get("下载并发数") or "").strip()
                base_info["模型"] = (r.get("模型") or "").strip()
        return {
            "date": date_str, "name": name, "source": source,
            "total": len(rows), "success": success, "fail": len(rows) - success,
            "base_info": base_info, "jira_list": jira_list,
        }

    # 路径1：本地 docs/日期/batch_*.csv
    if os.path.isdir(doc_dir):
        for date_folder in sorted(os.listdir(doc_dir), reverse=True):
            if cutoff_date and date_folder < cutoff_date:
                continue
            day_dir = os.path.join(doc_dir, date_folder)
            if not os.path.isdir(day_dir):
                continue
            for fname in sorted(os.listdir(day_dir)):
                if not fname.lower().startswith("batch_") or not fname.endswith(".csv"):
                    continue
                info = _process_csv(os.path.join(day_dir, fname), date_folder, fname.replace(".csv", ""))
                if info:
                    info["batch_id"] = f"{date_folder}/{fname.replace('.csv', '')}"
                    batches.append(info)

    # 路径2：本地 data/unanalyzed/prod_batch_*.csv 和 regression_*.csv
    unanalyzed_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "unanalyzed")
    if os.path.isdir(unanalyzed_dir):
        for fname in sorted(os.listdir(unanalyzed_dir)):
            if not fname.endswith(".csv"):
                continue
            is_prod = fname.startswith("prod_batch_")
            is_regr = fname.startswith("regression_")
            if not is_prod and not is_regr:
                continue
            parts = fname.replace(".csv", "").split("_")
            date_str = f"{parts[2]}-{parts[3]}-{parts[4]}" if len(parts) >= 5 else ""
            if cutoff_date and date_str and date_str < cutoff_date:
                continue
            info = _process_csv(os.path.join(unanalyzed_dir, fname), date_str, fname.replace(".csv", ""))
            if info:
                info["batch_id"] = f"unanalyzed/{fname.replace('.csv', '')}"
                batches.append(info)

    # 路径3：云端批次记录
    try:
        from src.clients import feishu_client
        folder_token = load_config().get("feishu_bitable", {}).get("batch_folder_token", "")
        if folder_token:
            all_files = feishu_client.list_folder_files(folder_token, recursive=True)
            seen_ids = {b["batch_id"] for b in batches}
            for f in all_files:
                if f.get("type") != "docx":
                    continue
                fname = f.get("name", "")
                f_folder = f.get("folder", "")  # 日期子文件夹名，如 2026-10-11
                # 按日期跳过旧文件夹
                if cutoff_date and f_folder and f_folder < cutoff_date:
                    continue
                doc_token = f.get("token", "")
                if not doc_token or not fname.startswith(("批量执行", "线上批量执行")):
                    continue
                bid = f"cloud/{f_folder}/{fname}"
                if bid in seen_ids:
                    continue
                try:
                    md = feishu_client.fetch_docx_as_markdown(doc_token)
                    batch_rows = _parse_markdown_batch_table(md)
                    if not batch_rows:
                        continue
                    jira_list = []
                    success = 0
                    source = ""
                    base_info = {"分析并发数": "", "下载并发数": "", "模型": ""}
                    for r in batch_rows:
                        jira_no = (r.get(_jira_col) or r.get("jira号") or r.get("Jira号") or "").strip()
                        if jira_no:
                            jira_list.append(jira_no)
                        if (r.get("执行结果") or "").strip() == "成功":
                            success += 1
                        src = (r.get("触发来源") or "").strip()
                        if src:
                            source = src
                        if not base_info["分析并发数"]:
                            base_info["分析并发数"] = (r.get("分析并发数") or "").strip()
                            base_info["下载并发数"] = (r.get("下载并发数") or "").strip()
                            base_info["模型"] = (r.get("模型") or "").strip()
                    # 云端批次 source 推断：优先从 CSV 字段读取，否则从文档名推断
                    if not source:
                        if fname.startswith("线上批量执行"):
                            source = "parseFullTicket"
                        elif fname.startswith("批量执行") and "_bot_online_" in fname:
                            source = "parseFullTicket"
                        elif fname.startswith("批量执行"):
                            source = "jira_analyze"
                    batches.append({
                        "batch_id": bid, "date": f_folder, "name": fname,
                        "source": source,
                        "total": len(batch_rows), "success": success,
                        "fail": len(batch_rows) - success,
                        "base_info": base_info, "jira_list": jira_list,
                    })
                    seen_ids.add(bid)
                except Exception as e:
                    logger.warning("读取云端批次 %s 失败: %s", fname, e)
    except Exception as e:
        logger.warning("扫描云端批次记录失败: %s", e)

    # 按日期倒序
    batches.sort(key=lambda x: x.get("date", ""), reverse=True)
    return batches

