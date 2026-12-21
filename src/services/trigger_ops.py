"""触发时间管理服务：自学习、云端缓存、触发时间 CRUD

从 server.py 提取，包含触发时间的完整生命周期管理。
函数通过 server.py 的 _alias 导入保持向后兼容。
"""

import json
import os
import re
import threading
import time
from datetime import datetime

import pandas as pd
import yaml

from src import config as cfg_module
from src import pipeline
from src.clients import ai_log_client, bug_source, jira_client
from src.clients import diana_client as _diana_client
from src.config import get_path, load_config, setup_logger, PROJECT_ROOT
from src.core import doc_generator
from src.services.report_ops import _delete_default_bitable_table

_CACHE_BATCH_PROGRESS_FILE = os.path.join(PROJECT_ROOT, "data", "cache_batch_progress.json")

# 云端触发表字段名：历史表统一改名为“问题发生时间”，读取兼容旧名
_TT_FIELD = "问题发生时间"
_TT_FIELD_LEGACY = "触发时间"


def _read_trigger_time(fields: dict) -> str:
    if _TT_FIELD in fields:
        return _bitable_text(fields.get(_TT_FIELD, ""))
    return _bitable_text(fields.get(_TT_FIELD_LEGACY, ""))

# ── 云端缓存状态 ──
_trigger_time_table_cache = {"app_token": "", "table_ids": [], "inited": False, "synced_ts": 0.0}
_trigger_time_bugid_cache = {}  # {jira号: (table_id, record_id, trigger_time)}
_invalid_trigger_tables = set()  # 已被云端删除的子表 ID，避免继续发无效请求
_TRIGGER_TIME_TABLE_SYNC_TTL = 300  # 子表清单同步有效期（秒），到期后以云端为准重新对齐

# 从共享模块导入公共工具和状态
from src.api.routes.shared import (
    bitable_text as _bitable_text,
    is_bitable_excluded as _is_bitable_excluded,
    flatten_bitable_record as _flatten_bitable_record,
    get_prod_ai_url as _get_prod_ai_url,
    ts_parse_datetime as _ts_parse_datetime,
    read_csv_rows as _read_csv_rows,
    ok as _ok,
    fail as _fail,
    _bitable_bulk_cache,
    _BITABLE_CACHE_TTL,
)

logger = setup_logger("services.trigger_ops")

# ── 触发时间自学习状态 ──
_TIMESTUDY_DIR = os.path.join(PROJECT_ROOT, "data", "timestudy")
_TIMESTUDY_RECORDS = os.path.join(_TIMESTUDY_DIR, "records.csv")
_TIMESTUDY_CSV_HEADERS = [
    "jira号", "记录时间", "提取来源", "提取结果", "是否正确",
    "错误类型", "错误详情", "修正后时间",
    "视频数量", "gmlogger数量", "参考时间",
    "OCR原文", "匹配差秒", "12h转换", "jira创建时间",
    "trace_steps"
]
_timestudy_ctx: dict = {}
_timestudy_lock = threading.Lock()
_record_write_lock = threading.Lock()

# 单条记录缓存：bugid -> (table_id, record_id, trigger_time)
_trigger_time_bugid_cache = {}

# 单表记录上限：单表 12000 行（飞书单表硬上限 2 万行，取 60% 留增长余量；
# 12000 = 24×500，保证每表行数是分页大小的整数倍，全量拉取无尾页浪费）
_TRIGGER_TIME_TABLE_LIMIT = 12000

# 需要从 server.py 延迟导入的函数（在函数体内 import）
# _bot_get_trigger_times 等依赖 diagnostics 的函数留在 server.py


def _timestudy_init_ctx(bugid: str):
    """初始化提取上下文（每次提取前调用）"""
    with _timestudy_lock:
        _timestudy_ctx[bugid] = {
            "source": "", "error_type": "", "error_detail": "",
            "video_count": 0, "gm_count": 0, "ref_times": "",
            "ocr_text": "", "match_diff": "", "h12": "no",
            "jira_created": "",
            "trace": []  # 提取流水线步骤记录
        }


def _timestudy_trace(bugid: str, step: str):
    """追加一条流水线步骤记录（溯源用）"""
    with _timestudy_lock:
        ctx = _timestudy_ctx.get(bugid)
        if ctx and isinstance(ctx.get("trace"), list):
            ctx["trace"].append(step)


def _timestudy_update_ctx(bugid: str, **kwargs):
    """更新提取上下文"""
    with _timestudy_lock:
        ctx = _timestudy_ctx.get(bugid)
        if ctx:
            ctx.update(kwargs)


def _timestudy_get_ctx(bugid: str) -> dict:
    """获取并清除提取上下文"""
    with _timestudy_lock:
        return _timestudy_ctx.pop(bugid, None) or {}


def _timestudy_record(bugid: str, result: str, source: str,
                      error_type: str = "", error_detail: str = "",
                      correction: str = "", ctx: dict = None):
    """写入一条自学习记录到 timestudy/records.csv"""
    import csv as _csv
    os.makedirs(_TIMESTUDY_DIR, exist_ok=True)
    ctx = ctx or {}
    record_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    file_exists = os.path.exists(_TIMESTUDY_RECORDS)
    row = [
        bugid, record_time, source, result, "unknown",
        error_type, error_detail, correction,
        str(ctx.get("video_count", 0)),
        str(ctx.get("gm_count", 0)),
        ctx.get("ref_times", ""),
        ctx.get("ocr_text", ""),
        ctx.get("match_diff", ""),
        ctx.get("h12", "no"),
        ctx.get("jira_created", ""),
        "→".join(ctx.get("trace", [])),  # trace_steps: 用箭头连接各步骤
    ]
    try:
        with _record_write_lock:
            with open(_TIMESTUDY_RECORDS, "a", newline="", encoding="utf-8-sig") as f:
                writer = _csv.writer(f)
                if not file_exists:
                    writer.writerow(_TIMESTUDY_CSV_HEADERS)
                writer.writerow(row)
    except Exception as e:
        logger.warning("自学习记录写入失败 %s: %s", bugid, e)


def _save_trigger_time_to_csv(bugid: str, trigger_time: str):
    """将提取到的触发时间记录到 data/日期/ 目录"""
    import csv as _csv
    date_str = datetime.now().strftime("%Y-%m-%d")
    tt_dir = os.path.join(PROJECT_ROOT, "data", date_str)
    os.makedirs(tt_dir, exist_ok=True)
    csv_path = os.path.join(tt_dir, f"trigger_times_{date_str}.csv")
    file_exists = os.path.exists(csv_path)
    try:
        with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
            writer = _csv.writer(f)
            if not file_exists:
                writer.writerow(["jira号", "触发时间", "提取时间"])
            writer.writerow([bugid, trigger_time, datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    except Exception as e:
        logger.warning("触发时间保存失败: %s", e)


def _load_trigger_times_from_local() -> dict:
    """从 data/ 目录加载所有已提取的触发时间，返回 {jira号: 触发时间}"""
    import csv as _csv
    data_dir = os.path.join(PROJECT_ROOT, "data")
    result = {}
    if not os.path.isdir(data_dir):
        return result
    for root, _dirs, files in os.walk(data_dir):
        for filename in files:
            if not filename.startswith("trigger_times_") or not filename.endswith(".csv"):
                continue
            csv_path = os.path.join(root, filename)
            try:
                with open(csv_path, "r", encoding="utf-8-sig") as f:
                    reader = _csv.DictReader(f)
                    for row in reader:
                        jira_no = (row.get("jira号") or "").strip()
                        tt = (row.get("触发时间") or "").strip()
                        if jira_no and tt:
                            result[jira_no] = tt
            except Exception as e:
                logger.warning("加载触发时间文件失败 %s: %s", filename, e)
    return result


def _get_trigger_time_table_cfg() -> tuple:
    """获取触发时间云端多维表格配置，首次调用时自动创建并回填

    :return: (app_token, table_ids_list)
    """
    from src.clients import feishu_client
    import time as _time
    cache = _trigger_time_table_cache
    # 清单有效期内的缓存直接复用；到期后以云端实际存在的子表为准重新对齐
    if (cache["inited"] and cache["app_token"] and cache["table_ids"]
            and _time.time() - cache["synced_ts"] < _TRIGGER_TIME_TABLE_SYNC_TTL):
        return cache["app_token"], list(cache["table_ids"])
    cfg = load_config().get("feishu_bitable", {})
    app_token = cfg.get("trigger_time_app_token", "")
    # 优先读 table_ids 列表，兼容旧版 table_id 单值；已确认失效的子表不再使用
    # 复制一份，避免后续追加/剔除时直接改到配置对象（否则写回判断永远相等）
    table_ids = [t for t in (cfg.get("trigger_time_table_ids", []) or []) if t not in _invalid_trigger_tables]
    if not table_ids:
        old_id = cfg.get("trigger_time_table_id", "")
        if old_id and old_id not in _invalid_trigger_tables:
            table_ids = [old_id]
    folder = cfg.get("trigger_time_folder", "NgdFfKVhtlg3RPdPiqAcUStNnop")
    if app_token and table_ids:
        # 以云端为准对齐子表清单：剔除已删除的、纳入新增的
        try:
            cloud_tables = feishu_client.list_bitable_tables(app_token)
            # 用云端全部表判定是否存在，避免子表被重命名后误判为已删除
            live_ids = {t.get("table_id", "") for t in cloud_tables if t.get("table_id")}
            # 云端列表为空时不做剔除，避免接口异常误删全部表
            removed = [t for t in table_ids if live_ids and t not in live_ids]
            if removed:
                logger.warning("剔除云端已删除的触发时间子表: %s",
                               ", ".join(t[:8] for t in removed))
                _invalid_trigger_tables.update(removed)
            table_ids = [t for t in table_ids if t not in removed]
            for t in cloud_tables:
                tname = t.get("name", "")
                tid = t.get("table_id", "")
                if tid and tname.startswith("触发时间") and tid not in table_ids:
                    table_ids.append(tid)
                    logger.warning("自动发现云端触发时间表: [%s] %s", tname, tid)
            # 表集合与 config 不一致（新增或剔除）时写回配置，保持自愈结果持久化
            if set(table_ids) != set(cfg.get("trigger_time_table_ids", []) or []):
                _update_config_table_ids(app_token, table_ids)
        except Exception as e:
            logger.warning("查询云端表列表失败，仅使用 config 中的 %d 张表: %s", len(table_ids), e)
        cache["app_token"], cache["table_ids"], cache["inited"] = app_token, list(table_ids), True
        cache["synced_ts"] = _time.time()
        return app_token, list(table_ids)
    # 首次运行：自动创建多维表格
    logger.info("触发时间云端表格未配置，自动创建中...")
    result = feishu_client.create_bitable("触发时间记录", folder)
    app_token = result["app_token"]
    fields = [
        {"field_name": "jira号", "type": 1},
        {"field_name": _TT_FIELD, "type": 1},
        {"field_name": "提取时间", "type": 1},
        # 新建表时直接带上扩展列，避免新表缺列导致 FieldNameNotFound
    ]
    for _name in _TRIGGER_TIME_EXTRA_FIELDS:
        fields.append({"field_name": _name, "type": 1})
    table_id = feishu_client.create_bitable_table(app_token, "触发时间", fields)
    _delete_default_bitable_table(app_token, table_id)
    # 写回 config.yaml
    import yaml
    from src.config import CONFIG_PATH
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    config.setdefault("feishu_bitable", {})["trigger_time_app_token"] = app_token
    config["feishu_bitable"]["trigger_time_table_ids"] = [table_id]
    config["feishu_bitable"].pop("trigger_time_table_id", None)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
    import src.config as _cfg_module
    _cfg_module._CONFIG = None
    cache["app_token"], cache["table_ids"], cache["inited"] = app_token, [table_id], True
    logger.info("触发时间云端表格已创建并回填: app_token=%s, table_ids=%s", app_token, [table_id])
    _migrate_local_trigger_times_to_cloud(app_token, table_id)
    return app_token, [table_id]


def _drop_invalid_table(app_token: str, tid: str, reason: str = ""):
    """剔除云端已删除的触发时间子表：同步清理本地清单、失效集合与 config"""
    _invalid_trigger_tables.add(tid)
    cache = _trigger_time_table_cache
    if tid in cache["table_ids"]:
        cache["table_ids"] = [t for t in cache["table_ids"] if t != tid]
    if app_token and cache["table_ids"]:
        _update_config_table_ids(app_token, cache["table_ids"])
    logger.warning("触发时间子表已失效并剔除: %s (%s)", tid[:8], reason)


def _migrate_local_trigger_times_to_cloud(app_token: str, table_id: str):
    """一次性迁移：将本地 CSV 中的触发时间批量写入云端 bitable"""
    from src.clients import feishu_client
    local_times = _load_trigger_times_from_local()
    if not local_times:
        return
    # 只迁移命中的时间：本地 CSV 中的空值（提取失败标记）不写入云端
    records = [{"fields": {
        "jira号": bugid, _TT_FIELD: tt
    }} for bugid, tt in local_times.items() if tt]
    try:
        feishu_client.batch_create_records(app_token, table_id, records)
        logger.info("本地触发时间已迁移到云端: %d 条", len(records))
    except Exception as e:
        logger.warning("本地触发时间迁移失败: %s", e)


def _sync_local_to_cloud(cloud_times: dict, cloud_keys: set):
    """将本地 CSV 中有触发时间但云端缺失的记录同步到云端

    在云端缓存加载成功后调用，确保本地数据不会因云端写入失败而丢失。
    同步成功后就地更新 cloud_times 和 cloud_keys，使上层 need_fetch 判断
    能跳过这些已同步的记录，避免不必要的附件下载。
    """
    try:
        local_times = _load_trigger_times_from_local()
        if not local_times:
            return
        # 找出本地有但云端没有的触发时间
        missing = {k: v for k, v in local_times.items() if k not in cloud_keys and v}
        if not missing:
            return
        logger.info("本地-云端差值同步: 发现 %d 条本地有但云端无的触发时间", len(missing))
        ok = _batch_save_trigger_times_to_cloud(
            missing, {k: "本地CSV同步" for k in missing})
        if ok:
            # 写入成功，就地更新内存缓存，避免上层重复提取
            cloud_times.update(missing)
            cloud_keys.update(missing.keys())
            logger.info("本地-云端差值同步完成: %d 条已写入并更新内存缓存", len(missing))
        else:
            # 写入失败，仍然更新内存缓存（本地 CSV 保底），避免重复下载附件
            cloud_times.update(missing)
            cloud_keys.update(missing.keys())
            logger.warning("本地-云端差值同步: 云端写入失败但已更新内存缓存（本地CSV保底）")
    except Exception as e:
        logger.warning("本地-云端差值同步失败: %s", e)


def _load_cloud_trigger_cache() -> tuple:
    """每次直接从云端加载触发时间，返回 (times_dict, keys_set)

    不使用内存 TTL 缓存，确保每次都能拿到云端最新数据。
    云端不可用时降级读本地 CSV。
    任一子表加载失败时视为部分加载，本轮跳过本地-云端差值同步。

    :return: ({jira号: 触发时间}, {已记录的jira号})
    """
    from src.clients import feishu_client
    try:
        app_token, table_ids = _get_trigger_time_table_cfg()
        times = {}
        keys = set()
        partial = False  # 部分子表加载失败标记

        def _read_one(tid):
            import time as _time
            for _attempt in range(3):
                try:
                    return tid, feishu_client.list_bitable_records(app_token, tid), None
                except Exception as e:
                    if 'TooManyRequest' in str(e) or '1254290' in str(e):
                        _time.sleep(1.5 * (_attempt + 1))
                        continue
                    return tid, None, e
            return tid, None, e

        # 多张触发时间表并行读取（最多 6 路），避免串行 16 表拖慢启动
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(table_ids)))) as _pool:
            for tid, records, err in _pool.map(_read_one, table_ids):
                if err is not None:
                    logger.warning("加载触发时间表 %s 失败，已跳过: %s", tid, err)
                    partial = True
                    continue
                for rec in records or []:
                    fields = rec.get("fields", {})
                    jira_no = _bitable_text(fields.get("jira号", ""))
                    if not jira_no:
                        continue
                    keys.add(jira_no)
                    tt = _read_trigger_time(fields)
                    if tt:
                        times[jira_no] = tt
                    # 始终更新索引缓存，确保写入时定位到最新记录
                    _trigger_time_bugid_cache[jira_no] = (tid, rec.get("record_id", ""), tt)
        logger.info("云端触发时间缓存加载完成: %d 条有触发时间, %d 条已记录%s",
                    len(times), len(keys), " (部分加载)" if partial else "")
        # 部分加载时云端数据不完整，跳过差值同步，避免误判“云端没有”而重复写入
        if partial:
            logger.warning("云端触发时间为部分加载，本轮跳过本地-云端差值同步")
        else:
            # 同步本地 CSV 中云端缺失的数据到云端
            _sync_local_to_cloud(times, keys)
        return times, keys
    except Exception as e:
        logger.warning("云端触发时间缓存加载失败，降级读本地 CSV: %s", e)
        return _load_trigger_times_from_local(), set()


def _load_trigger_times_from_cloud(force_refresh: bool = False) -> dict:
    """每次从云端多维表格加载所有触发时间（支持多表），云端不可用时降级读本地 CSV

    :return: {jira号: 触发时间}
    """
    global _trigger_cloud_cache, _trigger_cloud_cache_ts
    _now = time.time()
    if not force_refresh and _trigger_cloud_cache is not None and _now - _trigger_cloud_cache_ts < _TRIGGER_CLOUD_CACHE_TTL:
        return _trigger_cloud_cache
    from src.clients import feishu_client
    try:
        app_token, table_ids = _get_trigger_time_table_cfg()
        result = {}

        def _read_one(tid):
            try:
                return tid, feishu_client.list_bitable_records(app_token, tid), None
            except Exception as e:
                _msg = str(e)
                if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
                    _drop_invalid_table(app_token, tid, _msg)
                    return tid, None, None
                return tid, None, e

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(table_ids)))) as _pool:
            for tid, records, err in _pool.map(_read_one, table_ids):
                if err is not None:
                    logger.warning("加载触发时间表 %s 失败，已跳过: %s", tid, err)
                    continue
                for rec in records or []:
                    fields = rec.get("fields", {})
                    jira_no = _bitable_text(fields.get("jira号", ""))
                    tt = _read_trigger_time(fields)
                    if jira_no and tt:
                        result[jira_no] = tt
        _trigger_cloud_cache = result
        _trigger_cloud_cache_ts = time.time()
        logger.info("云端触发时间加载完成: %d 条", len(result))
        return result
    except Exception as e:
        logger.warning("云端触发时间加载失败，降级读本地 CSV: %s", e)
        return _load_trigger_times_from_local()


def _load_cloud_trigger_keys() -> set:
    """加载云端所有已记录的 jira 号（含空触发时间标记），用于跳过已处理记录

    :return: {jira号}
    """
    from src.clients import feishu_client
    try:
        app_token, table_ids = _get_trigger_time_table_cfg()
        keys = set()
        for tid in table_ids:
            try:
                records = feishu_client.list_bitable_records(app_token, tid)
                for rec in records:
                    jira_no = _bitable_text((rec.get("fields") or {}).get("jira号", ""))
                    if jira_no:
                        keys.add(jira_no)
            except Exception as e:
                logger.warning("加载触发时间表keys %s 失败，已跳过: %s", tid, e)
        logger.info("云端触发时间keys加载完成: %d 个", len(keys))
        return keys
    except Exception as e:
        logger.warning("云端触发时间keys加载失败: %s", e)
        return set()


def _load_all_cloud_trigger_records() -> list:
    """加载云端全量触发时间记录（含空触发时间），用于重新提取扫描

    :return: [{jira_no, trigger_time, table_id, record_id}]
    """
    from src.clients import feishu_client
    app_token, table_ids = _get_trigger_time_table_cfg()
    all_records = []
    valid_tables = 0
    for tid in table_ids:
        try:
            records = feishu_client.list_bitable_records(app_token, tid)
            valid_tables += 1
            for rec in records:
                fields = rec.get("fields", {})
                jira_no = _bitable_text(fields.get("jira号", ""))
                tt = _read_trigger_time(fields)
                if jira_no:
                    all_records.append({
                        "jira_no": jira_no,
                        "trigger_time": tt,
                        "table_id": tid,
                        "record_id": rec["record_id"],
                    })
        except Exception as e:
            logger.warning("加载触发时间表 %s 失败，已跳过: %s", tid, e)
    logger.info("云端全量触发时间加载完成: %d 条（%d/%d 个表成功）", len(all_records), valid_tables, len(table_ids))
    return all_records


def _ensure_trigger_time_bugid_cache():
    """懒加载触发时间缓存：首次访问时从云端加载所有表的 jira号 索引"""
    if _trigger_time_bugid_cache:
        return  # 缓存已填充
    from src.clients import feishu_client
    app_token, table_ids = _get_trigger_time_table_cfg()
    for tid in table_ids:
        try:
            records = feishu_client.list_bitable_records(app_token, tid)
            for rec in records:
                fields = rec.get("fields", {})
                jira_no = _bitable_text(fields.get("jira号", ""))
                trigger_time = _read_trigger_time(fields)
                if jira_no:
                    _trigger_time_bugid_cache[jira_no] = (tid, rec["record_id"], trigger_time)
        except Exception as e:
            logger.warning("初始化触发时间缓存失败(表 %s): %s", tid, e)
    logger.info("触发时间缓存已加载: %d 条记录", len(_trigger_time_bugid_cache))


# ── 按需搜索：少量查询时用 search API 结构化过滤逐表搜索，避免全量加载 ──
_FILTER_SEARCH_THRESHOLD = 100  # bugid 数量 < 此值时走 search 分块搜索，超过走全量加载
_TRIGGER_CLOUD_CACHE_TTL = 60  # 全量触发时间缓存 60 秒，避免重复加载 20+ 张表
_trigger_cloud_cache = None
_trigger_cloud_cache_ts = 0.0
_table_counts_cache = {}  # {tid: count} 表记录数缓存
_table_counts_ts = [0.0]  # 缓存时间戳
_table_write_lock = threading.RLock()  # 触发时间表新增写入临界区锁（计数→分配→建表→写入→回写计数）


def _invalidate_trigger_cloud_cache():
    global _trigger_cloud_cache, _trigger_cloud_cache_ts
    _trigger_cloud_cache = None
    _trigger_cloud_cache_ts = 0.0


def _query_trigger_records(app_token: str, tid: str, bugids: list) -> list:
    """用 search API 结构化过滤查询单表记录

    search API 的 is 条件走字段索引，实测比 GET + CurrentValue OR 表达式快一个量级，
    0 命中表约 0.2s（表达式过滤需 5~10s）。注意 value 必须是单元素数组，
    多值数组会报 InvalidFilter(1254018)，isAny/containsAny 算子不被支持。
    """
    from src.clients import feishu_client
    filter_obj = {
        "conjunction": "or",
        "conditions": [{"field_name": "jira号", "operator": "is", "value": [b]}
                       for b in bugids],
    }
    try:
        return feishu_client.search_bitable_records(
            app_token, tid, filter_obj=filter_obj,
            field_names=["jira号", _TT_FIELD], timeout=15)
    except ValueError as e:
        if "FieldNameNotFound" not in str(e):
            raise
        # 表结构差异导致裁剪字段缺失（含仅存旧字段的表）：退化为全字段查询保证结果完整
        logger.warning("表 %s 缺少裁剪字段，改为全字段查询: %s", tid[:8], e)
        return feishu_client.search_bitable_records(
            app_token, tid, filter_obj=filter_obj, timeout=15)


def _search_trigger_time_single(bugid: str) -> dict:
    """用 search API 逐表搜索单个 Jira 号，命中即停

    :return: {"table_id", "record_id", "trigger_time"} 或 None
    """
    app_token, table_ids = _get_trigger_time_table_cfg()
    for tid in table_ids:
        try:
            records = _query_trigger_records(app_token, tid, [bugid])
            if records:
                rec = records[0]
                fields = rec.get("fields", {})
                tt = _read_trigger_time(fields)
                result = {"table_id": tid, "record_id": rec["record_id"], "trigger_time": tt}
                # 填充缓存
                _trigger_time_bugid_cache[bugid] = (tid, rec["record_id"], tt)
                logger.info("触发时间搜索命中: %s -> %s (表 %s)", bugid, tt or "(空)", tid[:8])
                return result
        except Exception as e:
            logger.warning("搜索触发时间失败(表 %s, bugid=%s): %s", tid[:8], bugid, e)
    return None


def _search_trigger_time_batch(bugids: list) -> tuple:
    """用 search API 结构化过滤分块搜索 Jira 号，返回 ({bugid: trigger_time}, {已记录的bugid})

    每次查 50 个，最多 10 轮（500 条），适合 < 500 个 bugid 的场景。
    超过 500 条应走全量加载 _load_cloud_trigger_cache。
    第二个返回值为云端已存在的所有 bugid（含空时间记录），用于避免重复提取。
    """
    if not bugids:
        return {}, set()
    app_token, table_ids = _get_trigger_time_table_cfg()
    result = {}
    all_found_keys = set()  # 云端已存在的所有 jira号（含空时间）
    remaining = list(bugids)
    chunk_size = 50
    max_rounds = 10
    total_rounds = 0
    import concurrent.futures as _cf

    def _query_one(tid, chunk):
        import time as _time
        if tid in _invalid_trigger_tables:
            return tid, [], None
        _last_err = None
        for _attempt in range(3):
            try:
                return tid, _query_trigger_records(app_token, tid, chunk), None
            except Exception as e:
                _last_err = e
                _msg = str(e)
                # 子表已被云端删除：立即剔除，不再对该表发请求
                if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
                    _drop_invalid_table(app_token, tid, _msg)
                    return tid, [], None
                # 429 限流（含触发频率超限）：等待后重试
                if ('TooManyRequest' in _msg or '1254290' in _msg
                        or 'trigger frequency limit' in _msg or '99991400' in _msg):
                    _time.sleep(1.5 * (_attempt + 1))
                    continue
                return tid, [], e
        return tid, [], _last_err

    for round_idx in range(max_rounds):
        if not remaining:
            break
        chunk = remaining[:chunk_size]
        remaining = remaining[chunk_size:]
        # 并发查询各表，命中足够即停（workers=8 实测稳定，10 会触发飞书限流）
        remaining_set = set(chunk)
        with _cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(table_ids)))) as pool:
            futures = {pool.submit(_query_one, tid, chunk): tid for tid in table_ids}
            for fut in _cf.as_completed(futures):
                tid, records, err = fut.result()
                if err:
                    logger.warning("批量搜索触发时间失败(表 %s): %s", tid[:8], err)
                    continue
                for rec in records:
                    fields = rec.get("fields", {})
                    jira_no = _bitable_text(fields.get("jira号", ""))
                    if jira_no and jira_no in remaining_set:
                        tt = _read_trigger_time(fields)
                        if tt:
                            result[jira_no] = tt
                        all_found_keys.add(jira_no)
                        _trigger_time_bugid_cache[jira_no] = (tid, rec["record_id"], tt)
                        remaining_set.discard(jira_no)
                if not remaining_set:
                    # 全部找到，取消未完成的查询
                    for _f in futures:
                        _f.cancel()
                    break
        logger.info("触发时间搜索第 %d/%d 轮: %d 条中 %d 命中",
                    round_idx + 1, max_rounds, len(chunk), len(chunk) - len(remaining_set))
        total_rounds = round_idx + 1
        # 轮次间小延迟，避免连续查询触发限流
        if remaining:
            import time as _time
            _time.sleep(0.5)
    found = len(bugids) - len(remaining)
    logger.info("触发时间批量搜索: %d/%d 命中（%d 轮），%d 条已记录",
                len(result), len(bugids), total_rounds, len(all_found_keys))
    return result, all_found_keys


def _count_table_records(app_token: str, tid: str) -> int:
    """取单表的真实记录总数（list 接口 total 字段，1 次请求）

    不能用 _trigger_time_bugid_cache 统计：那是去重后的 jira 数，
    同一 jira 存在多行时会漏计，导致表实际行数超过上限。
    """
    import httpx as _httpx
    from src.clients.feishu_client import _bitable_headers, _FEISHU_API
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{tid}/records"
    resp = _httpx.get(url, headers=_bitable_headers(), params={"page_size": 1},
                      timeout=30, verify=False)
    resp.raise_for_status()
    data = resp.json().get("data", {})
    return int(data.get("total") or 0)


def _refresh_table_counts():
    """刷新各子表的真实记录数缓存（按云端 total 统计，5 分钟有效）"""
    import time
    if time.time() - _table_counts_ts[0] < 300 and _table_counts_cache:  # 5分钟有效
        return _table_counts_cache
    app_token, table_ids = _get_trigger_time_table_cfg()
    counts = {}
    for tid in table_ids:
        try:
            counts[tid] = _count_table_records(app_token, tid)
        except Exception as e:
            _msg = str(e)
            if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
                # 子表已被删除：剔除后不再参与写入表选择
                _drop_invalid_table(app_token, tid, _msg)
                continue
            logger.warning("统计触发时间表行数失败 %s: %s", tid, e)
            # 统计失败的表视为已满，避免被选为写入目标
            counts[tid] = _TRIGGER_TIME_TABLE_LIMIT
    _table_counts_cache.clear()
    _table_counts_cache.update(counts)
    _table_counts_ts[0] = time.time()
    logger.info("表记录数缓存已刷新(实际行数): %s", {k[:8]: v for k, v in counts.items()})
    return _table_counts_cache


def _count_tables_realtime(app_token: str, table_ids: list) -> dict:
    """写入前实时统计各子表真实行数（不走 5 分钟缓存；统计失败的表视为已满）"""
    counts = {}
    for tid in table_ids:
        try:
            counts[tid] = _count_table_records(app_token, tid)
        except Exception as e:
            _msg = str(e)
            if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
                _drop_invalid_table(app_token, tid, _msg)
                continue
            logger.warning("实时统计触发时间表行数失败 %s: %s", tid, e)
            counts[tid] = _TRIGGER_TIME_TABLE_LIMIT
    _table_counts_cache.clear()
    _table_counts_cache.update(counts)
    _table_counts_ts[0] = time.time()
    return counts


def _find_available_table() -> str:
    """找到第一个未满 500 条的表，用于新记录写入"""
    counts = _refresh_table_counts()
    for tid, count in counts.items():
        if count < _TRIGGER_TIME_TABLE_LIMIT:
            return tid
    return ""


# ── 触发时间扩展字段（P0-1）：时间来源 / 参考时间 / 时间差秒 / 窗口命中 / 时间状态 ──
_TRIGGER_TIME_EXTRA_FIELDS = ["时间来源", "参考时间", "时间差秒", "窗口命中", "时间状态", "时间精度", "备注"]
_TRIGGER_TIME_FIELDS_ENSURED = {"done": False}
_TRIGGER_TIME_REF_CACHE = {}


def remember_ref_time(bugid: str, ref_time) -> None:
    """提取阶段把日志包参考时间登记下来，写表时自动用于自检列"""
    if not bugid or not ref_time:
        return
    _TRIGGER_TIME_REF_CACHE[str(bugid)] = str(ref_time)[:19]
    if len(_TRIGGER_TIME_REF_CACHE) > 5000:   # 简单限长，避免长跑进程无限增长
        for k in list(_TRIGGER_TIME_REF_CACHE)[:1000]:
            _TRIGGER_TIME_REF_CACHE.pop(k, None)


def _lookup_ref(bugid: str, ref_times: dict = None) -> str:
    if ref_times and ref_times.get(bugid):
        return ref_times[bugid]
    return _TRIGGER_TIME_REF_CACHE.get(bugid, "")
# AI 侧实际日志过滤窗口中位约 6 秒、P90 约 30 秒，因此以 30 秒作为“窗口命中”阈值
_TIME_WINDOW_SEC = 30
_TIME_WARN_SEC = 30      # 超过即标记「待确认」
_TIME_REJECT_SEC = 300   # 晚于抓包超过该值即「不可用」（抓包后不可能触发）
_TIME_EARLY_OK_SEC = 900     # 早于抓包 ≤15 分钟：正常（事件本就发生在抓包前）
_TIME_EARLY_WARN_SEC = 3600  # 早于抓包 15~60 分钟：待确认

# ── 时间精度分级（H1/M12）：提取侧标记精度，消费侧按精度放宽窗口 ──
_TIME_PRECISION_CACHE = {}            # {bugid: "minute"/"second"} 提取阶段登记的精度提示
_TIME_WINDOW_SEC_MINUTE = 120        # 分钟级精度（秒位为00）时的放宽窗口
_UNAVAILABLE_SELF_CHECK_NOTE = "时间待确认-自检不可用"  # 自检不可用时的待办标记（M11）


def _infer_time_precision(trigger_time) -> str:
    """按秒位推断时间精度：秒位为"00"视为分钟级(minute)，否则为秒级(second)

    背景：视频 OCR 时钟普遍只显示到分钟，提取结果秒位被补 00（实测占比约 83%），
    此类时间存在最多 ±60 秒的截断不确定度，不能按秒级精度做窗口判定。
    """
    s = str(trigger_time or "").strip()
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        return "minute"  # 无秒位（HH:MM 或纯日期）同样按分钟级处理
    return "minute" if (m.group(3) or "00") == "00" else "second"


def remember_time_precision(bugid: str, precision: str) -> None:
    """提取阶段登记触发时间精度（"minute"/"second"），写表自检时自动采用"""
    if not bugid or precision not in ("minute", "second"):
        return
    _TIME_PRECISION_CACHE[str(bugid)] = precision
    if len(_TIME_PRECISION_CACHE) > 5000:   # 简单限长，避免长跑进程无限增长
        for k in list(_TIME_PRECISION_CACHE)[:1000]:
            _TIME_PRECISION_CACHE.pop(k, None)


def _resolve_time_precision(bugid: str = "", trigger_time="") -> str:
    """解析触发时间精度：登记值 > 视频缓存 precision 字段 > 按秒位推断（旧缓存默认 minute）"""
    if bugid:
        p = _TIME_PRECISION_CACHE.get(str(bugid))
        if p in ("minute", "second"):
            return p
        # 回查视频缓存中的 precision 标记（M12）
        try:
            from src.services.server_legacy import _load_video_time_cache
            tt = str(trigger_time or "").strip()[:19]
            prefix = f"{bugid}:"
            for k, v in _load_video_time_cache().items():
                if not k.startswith(prefix) or not isinstance(v, dict):
                    continue
                if tt and str(v.get("time", ""))[:19] != tt:
                    continue
                vp = v.get("precision")
                if vp in ("minute", "second"):
                    return vp
                return _infer_time_precision(v.get("time", ""))  # 旧缓存无标记：按秒位推断
        except Exception:
            pass
    return _infer_time_precision(trigger_time)


def _parse_time_text(text) -> "datetime | None":
    """宽松解析时间文本（支持 YYYY-MM-DD HH:MM:SS / HH:MM / 日期）"""
    if not text:
        return None
    if isinstance(text, datetime):
        return text
    s = str(text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    return None


def self_check_trigger_time(trigger_time, ref_time="", warn_sec: int = None,
                            reject_sec: int = None, early_ok_sec: int = None,
                            early_warn_sec: int = None, precision: str = "second") -> dict:
    """触发时间自检：与日志包“抓包时间”比对（方向敏感）

    :param precision: 时间精度（"second"/"minute"，H1）。分钟级精度（秒位为00）存在
                      最多 ±60 秒截断误差，窗口命中阈值从 30s 放宽到 120s，
                      「待确认」阈值同步放宽，避免把精度问题误判为时间错误。
    关键语义：参考时间是 gmlogger 的抓包时间，事件一定发生在抓包**之前**，
    所以“提取时间早于抓包”是正常现象（实测 139 条里中位早 156 秒），
    不能按对称偏差判错，否则会把大量正确结果标成待确认/不可用。
    - 晚于抓包 > reject_sec(300s)：参考不一致（抓包可能是补抓/旧包，仅提示）
    - 晚于抓包 warn_sec~reject_sec：待确认（时钟抖动）
    - 早于抓包 ≤ early_ok_sec(15min)：正常
    - 早于抓包 15~60min：待确认
    - 早于抓包 > 60min：参考不一致（可能是日期/时钟错，但不直接判不可用）
    """
    warn_sec = _TIME_WARN_SEC if warn_sec is None else int(warn_sec)
    reject_sec = _TIME_REJECT_SEC if reject_sec is None else int(reject_sec)
    early_ok = _TIME_EARLY_OK_SEC if early_ok_sec is None else int(early_ok_sec)
    early_warn = _TIME_EARLY_WARN_SEC if early_warn_sec is None else int(early_warn_sec)
    # H1：分钟级精度自动放宽窗口（30s → 120s），仅在调用方未显式指定阈值时生效
    window_sec = _TIME_WINDOW_SEC
    if str(precision or "second").lower() == "minute":
        window_sec = _TIME_WINDOW_SEC_MINUTE
        if warn_sec == _TIME_WARN_SEC:
            warn_sec = max(warn_sec, window_sec)
    tt = _parse_time_text(trigger_time)
    ref = _parse_time_text(ref_time)
    if tt is None or ref is None:
        return {"diff_sec": None, "window_hit": "无参考", "status": "无参考"}
    delta = int((tt - ref).total_seconds())  # >0 表示晚于抓包
    diff = abs(delta)
    window_hit = "是" if diff <= min(window_sec, warn_sec) else "否"
    if delta > reject_sec:
        # 参考时间可能来自补抓包/旧包，差值大不等于提取时间错误；只标记参考不一致，不判不可用
        status = "参考不一致"
    elif delta > warn_sec:
        status = "待确认"
    elif -delta <= early_ok:
        status = "正常"
    elif -delta <= early_warn:
        status = "待确认"
    else:
        status = "参考不一致"
    return {"diff_sec": diff, "window_hit": window_hit, "status": status}


def _trigger_time_meta(trigger_time, source: str = "", ref_time: str = "",
                       precision: str = "", self_check: bool = True) -> dict:
    """构造扩展列字段值（写表用）；precision 为空时按秒位自动推断（H1）。

    self_check=False 用于批量写入：写入不拦截、不判定，只标记“未自检”；
    问题排查链路仍可显式调用 self_check_trigger_time() 做自检。
    """
    if not precision:
        precision = _infer_time_precision(trigger_time)
    if not self_check:
        return {
            "时间来源": (source or "")[:200],
            "参考时间": "",
            "时间差秒": "",
            "窗口命中": "未自检",
            "时间状态": "未自检",
            "时间精度": precision,
        }
    check = self_check_trigger_time(trigger_time, ref_time, precision=precision)
    return {
        "时间来源": (source or "")[:200],
        "参考时间": (str(ref_time) if ref_time else ""),
        "时间差秒": ("" if check.get("diff_sec") is None else str(check["diff_sec"])),
        "窗口命中": check.get("window_hit", "无参考"),
        "时间状态": check.get("status", "无参考"),
        "时间精度": precision,
    }


def _build_trigger_write_fields(trigger_time, source: str = "", ref_time: str = "",
                                precision: str = "") -> dict:
    """构造写云端的字段集合（含自检反馈回路 M11）：
    自检「不可用」的时间不写入触发时间字段，改为在备注列打待办标记，
    避免不可用时间被下游 AI 日志分析消费（月度失败 72.4% 为时间过滤后日志为空）。
    """
    # 写入路径不做自检，只标记未自检；问题排查在分析前单独自检。
    meta = _trigger_time_meta(trigger_time, source, ref_time, precision=precision, self_check=False)
    return {_TT_FIELD: trigger_time, **meta}


def ensure_trigger_time_fields(app_token: str = "", table_ids: list = None) -> dict:
    """给所有触发时间分表补齐扩展列（幂等，只补缺失列）"""
    from src.clients import feishu_client
    if app_token and not table_ids:
        try:
            app_token, table_ids = _get_trigger_time_table_cfg()
        except Exception:
            return {"created": [], "error": "读取触发时间表配置失败"}
    if not table_ids:
        app_token, table_ids = _get_trigger_time_table_cfg()
    created = []
    for tid in table_ids:
        try:
            existing = {f.get("field_name", "") for f in feishu_client.list_bitable_fields(app_token, tid)}
        except Exception as e:
            _msg = str(e)
            if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
                _drop_invalid_table(app_token, tid, _msg)
                continue
            logger.warning("读取触发时间表字段失败 %s: %s", tid, e)
            continue
        for name in _TRIGGER_TIME_EXTRA_FIELDS:
            if name in existing:
                continue
            try:
                ok = feishu_client.create_bitable_field(app_token, tid, name, 1)
                if ok:
                    created.append(f"{tid}/{name}")
                    logger.info("触发时间表已补充字段: %s/%s", tid, name)
            except Exception as e:
                logger.warning("补充字段失败 %s/%s: %s", tid, name, e)
    _TRIGGER_TIME_FIELDS_ENSURED["done"] = True
    if created:
        logger.info("触发时间扩展字段补齐完成: %d 个", len(created))
    return {"created": created}


def _ensure_fields_once():
    """进程内只执行一次字段补齐（失败不阻断写入）"""
    if _TRIGGER_TIME_FIELDS_ENSURED["done"]:
        return
    try:
        ensure_trigger_time_fields()
    except Exception as e:
        logger.warning("触发时间字段补齐失败（继续写入）: %s", e)
        _TRIGGER_TIME_FIELDS_ENSURED["done"] = True


def _resolve_ref_time(bugid: str, ref_time: str = "") -> str:
    """解析日志包参考时间：显式值 > 缓存 > 现场查 Jira 日志附件名（用于补全自检列）"""
    if ref_time:
        return str(ref_time)[:19]
    cached = _lookup_ref(bugid)
    if cached:
        return cached
    try:
        from src.clients import jira_client as _jc
        from src.services.server_legacy import _diag_gmlogger_times
        issue = _jc.fetch_issue(bugid)
        atts = (issue.get("fields") or {}).get("attachment") or []
        gm = _diag_gmlogger_times(atts) or []
        if gm:
            dt = gm[0][1]
            s = dt.strftime("%Y-%m-%d %H:%M:%S") if hasattr(dt, "strftime") else str(dt)[:19]
            remember_ref_time(bugid, s)
            return s
    except Exception as e:
        logger.warning("参考时间自动解析失败 %s: %s", bugid, e)
    return ""


def _save_trigger_time_to_cloud(bugid: str, trigger_time: str, source: str = "", ref_time: str = "",
                                auto_ref: bool = True, precision: str = ""):
    """将单条触发时间写入云端 bitable（有则更新，无则新建），云端成功后再写本地 CSV

    :param source: 触发时间来源（可选），如 "text:评论第3条(100%:评论/附件名)"
    :param ref_time: 日志包参考时间（可选），用于写入自检结果（时间差秒/窗口命中/时间状态）
    :param precision: 时间精度（可选，"minute"/"second"），缺省时按登记值/秒位自动解析
    """
    _ensure_fields_once()
    _invalidate_trigger_cloud_cache()
    if auto_ref:
        ref_time = _resolve_ref_time(bugid, ref_time)
    # H1/M11：精度解析 + 自检不可用时不写触发时间，改打待办标记
    _precision = precision or _resolve_time_precision(bugid, trigger_time)
    _wf = _build_trigger_write_fields(trigger_time, source or "未标注",
                                      _lookup_ref(bugid, {bugid: ref_time} if ref_time else None),
                                      precision=_precision)
    # 只写入命中的时间：未命中的不写入触发时间表（不新建、不更新）
    # VCS BUG 的清空只发生在「时间修改」功能里，提取未命中不动已有档案时间
    if not trigger_time:
        logger.info("跳过空值写入，bugid=%s（未命中不写入触发时间表）", bugid)
        return
    # 懒加载缓存：单条写入时优先用 filter 搜索，避免全量加载
    if not _trigger_time_bugid_cache:
        hit = _search_trigger_time_single(bugid)
        if hit:
            logger.info("单条写入: filter 搜索命中 %s", bugid)
        # 搜索未命中时再走全量缓存（由下面 _ensure 触发）
    _ensure_trigger_time_bugid_cache()
    # 单条更新：优先用缓存直接定位，避免全表扫描
    cached = _trigger_time_bugid_cache.get(bugid)
    cloud_ok = False
    if cached and isinstance(cached, tuple) and len(cached) >= 3:
        tid, rec_id, _ = cached
        try:
            app_token, _ = _get_trigger_time_table_cfg()
            from src.clients import feishu_client
            _safe_update_records(app_token, tid, [
                {"record_id": rec_id, "fields": dict(_wf)}
            ])
            # 更新缓存时间戳（以实际写入值为准：自检不可用时为空）
            _trigger_time_bugid_cache[bugid] = (tid, rec_id, _wf.get(_TT_FIELD, ""))
            logger.info("云端触发时间单条更新(缓存命中): %s -> %s", bugid, trigger_time)
            cloud_ok = True
        except Exception as e:
            logger.warning("缓存更新失败 %s，回退批量模式: %s", bugid, e)
            _trigger_time_bugid_cache.pop(bugid, None)
    if not cloud_ok:
        # 缓存未命中或更新失败：走批量模式
        src_dict = {bugid: source or "未标注"}
        ref_dict = {bugid: ref_time} if ref_time else {}
        cloud_ok = _batch_save_trigger_times_to_cloud({bugid: trigger_time}, src_dict, ref_dict)
    # 云端成功后才写本地 CSV，避免云端失败时本地多余
    # M11：自检不可用的时间未写入触发时间字段，本地 CSV 同样不落地
    if cloud_ok and _wf.get(_TT_FIELD):
        _save_trigger_time_to_csv(bugid, _wf[_TT_FIELD])
        # 清除云端触发时间批量缓存，确保后续步骤能读到最新数据
        _bitable_bulk_cache.pop("cloud_trigger_cache", None)
        _bitable_bulk_cache.pop("trigger_times_cloud", None)
    else:
        logger.warning("云端写入失败，跳过本地 CSV 保存: %s", bugid)


def _safe_update_records(app_token, table_id, recs, core_fields_only=lambda r: {"record_id": r["record_id"],
                                                                              "fields": {_TT_FIELD: r["fields"].get(_TT_FIELD, "")}}):
    """带扩展列的写入：失败时退回核心字段重试，避免字段未迁移导致整条写失败"""
    from src.clients import feishu_client
    try:
        feishu_client.update_bitable_records(app_token, table_id, recs)
        return True
    except Exception as e:
        _msg = str(e)
        if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
            # 子表已被删除：剔除该表并交由上层换表重试
            _drop_invalid_table(app_token, table_id, _msg)
            return False
        logger.warning("触发时间扩展列写入失败，检查并补列后重试: %s", e)
        try:
            ensure_trigger_time_fields(app_token, [table_id])
            feishu_client.update_bitable_records(app_token, table_id, recs)
            logger.info("触发时间补列后写入成功: %s", table_id)
            return True
        except Exception as e_retry:
            logger.warning("触发时间补列后仍失败，退回核心字段: %s", e_retry)
        try:
            feishu_client.update_bitable_records(app_token, table_id, [core_fields_only(r) for r in recs])
            return True
        except Exception as e2:
            logger.warning("触发时间写入仍然失败: %s", e2)
            return False


def _safe_create_records(app_token, table_id, recs, result_out=None):
    """带扩展列的批量新建：缺列时先补列再重试，最后才退回核心字段

    :param result_out: 可选列表；成功时把云端返回的 records 追加进去（用于回填缓存）
    """
    from src.clients import feishu_client

    def _collect(resp):
        if result_out is not None:
            result_out.extend((resp or {}).get("records") or [])

    try:
        _res = feishu_client.batch_create_records(app_token, table_id, recs)
        _collect(_res)
        return True
    except Exception as e:
        _msg = str(e)
        if 'TableIdNotFound' in _msg or 'WrongTableId' in _msg:
            # 子表已被删除：剔除该表并交由上层换表重试
            _drop_invalid_table(app_token, table_id, _msg)
            return False
        logger.warning("触发时间扩展列新建失败，检查并补列后重试: %s", e)
        try:
            ensure_trigger_time_fields(app_token, [table_id])
            _res = feishu_client.batch_create_records(app_token, table_id, recs)
            _collect(_res)
            logger.info("触发时间补列后新建成功: %s", table_id)
            return True
        except Exception as e_retry:
            logger.warning("触发时间补列后仍失败，退回核心字段: %s", e_retry)
        core = [{"fields": {k: v for k, v in r.get("fields", {}).items()
                            if k in ("jira号", _TT_FIELD, "提取时间", "备注")}} for r in recs]
        try:
            _res = feishu_client.batch_create_records(app_token, table_id, core)
            _collect(_res)
            return True
        except Exception as e2:
            logger.warning("触发时间新建仍然失败: %s", e2)
            return False


def _create_records_with_limit(app_token: str, table_ids: list, keyed_records: list) -> tuple:
    """触发时间新增记录统一入口：严格按每表 12000 行上限分配并写入。

    keyed_records: [(key, {"fields": {...}}), ...]
    - 写前实时统计每张表真实行数（不信任 5 分钟缓存），进程内加锁串行化；
    - 按剩余容量从大到小依次填满各表，每表不超过 12000 行；
    - 全部表满时循环创建新子表（新表按真实 total 计算余量，兼容默认空行）；
    - 写入失败不推进计数、不丢弃剩余记录，返回 (False, 已成功记录)。
    返回 (ok: bool, created: [{key, table_id, record_id, fields}])
    """
    created = []
    if not keyed_records:
        return True, created
    with _table_write_lock:
        tids = list(table_ids)
        counts = _count_tables_realtime(app_token, tids)
        pending = list(keyed_records)
        while pending:
            available = sorted(
                [(tid, _TRIGGER_TIME_TABLE_LIMIT - int(counts.get(tid, _TRIGGER_TIME_TABLE_LIMIT)))
                 for tid in tids if int(counts.get(tid, _TRIGGER_TIME_TABLE_LIMIT)) < _TRIGGER_TIME_TABLE_LIMIT],
                key=lambda x: x[1], reverse=True)
            if available:
                target_tid, space = available[0]
            else:
                from src.clients import feishu_client as _fc
                cloud_tables = _fc.list_bitable_tables(app_token)
                cloud_tids = {t["table_id"] for t in cloud_tables if t.get("table_id")}
                cloud_tids.update(tids)
                target_tid = _create_trigger_time_subtable(app_token, len(tids) + 1, cloud_tids)
                tids.append(target_tid)
                _trigger_time_table_cache["table_ids"] = list(tids)
                _update_config_table_ids(app_token, tids)
                try:
                    counts[target_tid] = _count_table_records(app_token, target_tid)
                except Exception as e:
                    logger.warning("新建触发时间子表行数统计失败 %s: %s", target_tid, e)
                    counts[target_tid] = _TRIGGER_TIME_TABLE_LIMIT
                _table_counts_cache[target_tid] = counts[target_tid]
                space = _TRIGGER_TIME_TABLE_LIMIT - int(counts[target_tid])
                if space <= 0:
                    continue
            batch = pending[:space]
            recs = [r for _, r in batch]
            results = []
            ok = _safe_create_records(app_token, target_tid, recs, result_out=results)
            if not ok:
                if target_tid in _invalid_trigger_tables:
                    # 子表已被云端删除：剔除后换表继续写
                    tids = [t for t in tids if t != target_tid]
                    counts.pop(target_tid, None)
                    continue
                logger.warning("触发时间新增写入失败(表 %s)，未写入 %d 条", target_tid, len(pending))
                return False, created
            counts[target_tid] = int(counts.get(target_tid, 0)) + len(batch)
            _table_counts_cache[target_tid] = counts[target_tid]
            _table_counts_ts[0] = time.time()
            for i, (key, rec) in enumerate(batch):
                cr = results[i] if i < len(results) else {}
                created.append({"key": key, "table_id": target_tid,
                                "record_id": (cr or {}).get("record_id", ""),
                                "fields": rec.get("fields", {})})
            logger.info("云端触发时间批量新建: %d 条 (表 %s, 当前 %d/%d)",
                        len(batch), target_tid, counts[target_tid], _TRIGGER_TIME_TABLE_LIMIT)
            pending = pending[space:]
        return True, created


def _write_vcs_bug_times(items: dict) -> int:
    """把问题发生时间同步写回 VCS BUG 表；失败不影响云端触发时间写入。"""
    if not items:
        return 0
    # 只同步命中的时间：空值不清空 VCS BUG 档案中已有的有效时间
    # （清空只允许由「时间修改」功能触发）
    valid_items = {k: v for k, v in items.items() if v}
    if not valid_items:
        return 0
    try:
        from src.clients import feishu_client as _fc
        app_token = "HOARbsrB0aSViFs5AjNchSQ0nAf"
        table_id = "tblr4oboVbKsV6y1"
        bugids = [str(k) for k in valid_items]
        records = _fc.search_bitable_records_by_field(
            app_token, table_id, "jira号", bugids, field_names=["jira号"], timeout=30)
        update_recs = []
        for rec in records:
            v = (rec.get("fields") or {}).get("jira号")
            if isinstance(v, dict):
                v = v.get("text") or v.get("value")
            if isinstance(v, list):
                v = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in v)
            jira = str(v or "").strip()
            if jira in valid_items:
                update_recs.append({"record_id": rec["record_id"],
                                    "fields": {"问题发生时间": valid_items[jira]}})
        updated = 0
        for i in range(0, len(update_recs), 200):
            batch = update_recs[i:i + 200]
            _fc.update_bitable_records(app_token, table_id, batch)
            updated += len(batch)
        logger.info("VCS BUG 问题发生时间同步完成: %d/%d", updated, len(valid_items))
        return updated
    except Exception as e:
        logger.warning("VCS BUG 问题发生时间同步失败: %s", e)
        return 0


def _batch_save_trigger_times_to_cloud(items: dict, sources: dict = None, ref_times: dict = None,
                                       precisions: dict = None) -> bool:
    """批量将触发时间写入云端 bitable，优先使用缓存，仅对未命中项加载表数据。
    items: {bugid: trigger_time}
    sources: {bugid: source_string} 可选，记录触发时间来源
    ref_times: {bugid: ref_time_string} 可选，日志包参考时间（用于自检列）
    precisions: {bugid: "minute"/"second"} 可选，时间精度（缺省时自动解析）

    :return: 云端写入是否成功
    """
    sources = sources or {}
    ref_times = ref_times or {}
    precisions = precisions or {}
    _ensure_fields_once()
    _invalidate_trigger_cloud_cache()
    from src.clients import feishu_client
    if not items:
        return True
    try:
        app_token, table_ids = _get_trigger_time_table_cfg()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # —— 第一步：用缓存快速分类（更新 vs 新建）——
        updates_by_table = {}  # {tid: [{"record_id":..., "fields":...}]}
        new_items = []  # [(bugid, trigger_time)] 需要新建的
        uncached = {}  # {bugid: trigger_time} 缓存未命中，需全表扫描
        for bugid, trigger_time in items.items():
            cached = _trigger_time_bugid_cache.get(bugid)
            if cached and isinstance(cached, tuple) and len(cached) >= 3:
                tid, rec_id, _existing_tt = cached
                # 只写入命中的时间：未命中的不落库（既不新建也不更新）
                if not trigger_time:
                    logger.info("跳过空值写入，bugid=%s（未命中不写入触发时间表）", bugid)
                    continue
                # H1/M11：按精度自检；不可用时不覆盖触发时间字段，仅写自检列+备注待办标记
                _meta = _trigger_time_meta(trigger_time, sources.get(bugid, ""),
                                           _lookup_ref(bugid, ref_times),
                                           precision=precisions.get(bugid) or _resolve_time_precision(bugid, trigger_time),
                                           self_check=False)
                upd_fields = {k: v for k, v in _meta.items() if k != _TT_FIELD}
                upd_fields[_TT_FIELD] = trigger_time
                updates_by_table.setdefault(tid, []).append({
                    "record_id": rec_id,
                    "fields": upd_fields
                })
            else:
                uncached[bugid] = trigger_time
        # —— 第二步：缓存未命中项只用 filter 增量搜索，不再全表加载 ——
        if uncached:
            logger.info("批量写入: %d 项缓存命中, %d 项需增量搜索", len(items) - len(uncached), len(uncached))
            try:
                _search_trigger_time_batch(list(uncached.keys()))
            except Exception as e:
                logger.warning("增量搜索触发时间失败，仅处理可确认记录: %s", e)
            # 写入前刷新各表真实行数：缓存为空时也要统计，否则会误选已满的表
            # （新增记录由 _create_records_with_limit 内部实时统计真实行数）
            for bugid, trigger_time in uncached.items():
                cached = _trigger_time_bugid_cache.get(bugid)
                if cached and isinstance(cached, tuple) and len(cached) >= 3:
                    tid, rec_id, _existing_tt = cached
                    # 只写入命中的时间：未命中的不落库
                    if not trigger_time:
                        logger.info("跳过空值写入，bugid=%s（未命中不写入触发时间表）", bugid)
                        continue
                    # H1/M11：同缓存命中分支，不可用时不覆盖触发时间字段
                    _meta = _trigger_time_meta(trigger_time, sources.get(bugid, ""),
                                               _lookup_ref(bugid, ref_times),
                                               precision=precisions.get(bugid) or _resolve_time_precision(bugid, trigger_time),
                                               self_check=False)
                    upd_fields = {k: v for k, v in _meta.items() if k != _TT_FIELD}
                    upd_fields[_TT_FIELD] = trigger_time
                    updates_by_table.setdefault(tid, []).append({
                        "record_id": rec_id,
                        "fields": upd_fields
                    })
                elif trigger_time:
                    new_items.append((bugid, trigger_time))
        # 批量更新
        for tid, recs in updates_by_table.items():
            _safe_update_records(app_token, tid, recs)
            logger.info("云端触发时间批量更新: %d 条 (表 %s)", len(recs), tid)
            # 更新本地缓存
            for item in recs:
                rec_id = item.get("record_id")
                if rec_id:
                    for b, (t, rid, _) in list(_trigger_time_bugid_cache.items()):
                        if rid == rec_id:
                            tt = item["fields"].get(_TT_FIELD, "")
                            _trigger_time_bugid_cache[b] = (t, rid, tt)
                            break
        # 批量新建：统一入口按每表 12000 上限分配（实时计数 + 加锁 + 全满循环建新表）
        if new_items:
            keyed = []
            for bid, tt in new_items:
                # M11：新建记录同样走自检反馈，不可用时触发时间置空并打待办标记
                fields = {"jira号": bid, "提取时间": now_str,
                          **_build_trigger_write_fields(
                              tt, sources.get(bid, ""), _lookup_ref(bid, ref_times),
                              precision=precisions.get(bid) or _resolve_time_precision(bid, tt))}
                keyed.append((bid, {"fields": fields}))
            ok_create, created = _create_records_with_limit(app_token, table_ids, keyed)
            # 更新本地缓存
            for bid, tt in new_items:
                _trigger_time_bugid_cache.pop(bid, None)
            if not ok_create:
                logger.warning("云端触发时间批量新建未全部成功（成功 %d/%d）", len(created), len(new_items))
                return False
    except Exception as e:
        logger.warning("云端触发时间批量写入失败: %s", e)
        # 云端写入失败时保留本地缓存，避免下次重复提取（本地与云端短暂不一致可接受）
        return False
    # 批量写入成功后清除云端触发时间批量缓存，确保后续步骤能读到最新数据
    _bitable_bulk_cache.pop("cloud_trigger_cache", None)
    _bitable_bulk_cache.pop("trigger_times_cloud", None)
    # 云端触发时间写成功后，同步写 VCS BUG；VCS 失败不回滚云端
    try:
        _write_vcs_bug_times(items)
    except Exception as _ve:
        logger.warning("VCS BUG 同步异常（云端已写入）: %s", _ve)
    return True


def _remove_local_trigger_entries(jira_keys: set):
    """从本地 CSV 中删除指定的 jira 号条目，保持与云端一致"""
    import csv as _csv
    if not jira_keys:
        return
    data_dir = os.path.join(PROJECT_ROOT, "data")
    removed = 0
    for root, _dirs, files in os.walk(data_dir):
        for filename in files:
            if not filename.startswith("trigger_times_") or not filename.endswith(".csv"):
                continue
            path = os.path.join(root, filename)
            try:
                rows = []
                with open(path, "r", encoding="utf-8-sig") as f:
                    for row in _csv.DictReader(f):
                        rows.append(row)
                keep = [r for r in rows if (r.get("jira号") or "").strip() not in jira_keys]
                if len(keep) < len(rows):
                    removed += len(rows) - len(keep)
                    with open(path, "w", encoding="utf-8-sig", newline="") as f:
                        writer = _csv.DictWriter(f, fieldnames=["jira号", "触发时间", "提取时间"])
                        writer.writeheader()
                        writer.writerows(keep)
            except Exception:
                pass
    if removed:
        logger.info("已从本地 CSV 清理 %d 条未同步到云端的记录", removed)


def _refresh_trigger_time_bugid_cache(app_token: str, table_ids: list):
    """刷新 bugid 缓存，从所有表中重建索引"""
    from src.clients import feishu_client
    _trigger_time_bugid_cache.clear()
    for tid in table_ids:
        try:
            records = feishu_client.list_bitable_records(app_token, tid)
            for rec in records:
                fields = rec.get("fields", {})
                jira_no = _bitable_text(fields.get("jira号", ""))
                trigger_time = _read_trigger_time(fields)
                if jira_no:
                    _trigger_time_bugid_cache[jira_no] = (tid, rec["record_id"], trigger_time)
        except Exception as e:
            logger.warning("刷新 bugid 缓存失败(表 %s): %s", tid, e)


def _create_trigger_time_subtable(app_token: str, index: int, existing_table_ids: set = None) -> str:
    """创建触发时间子表（触发时间_N），返回 table_id

    遇到重名则跳过，继续创建下一个编号，直到成功。
    """
    from src.clients import feishu_client
    fields = [
        {"field_name": "jira号", "type": 1},
        {"field_name": _TT_FIELD, "type": 1},
        {"field_name": "提取时间", "type": 1},
    ]
    # 新建表时直接带上扩展列，避免新表缺列导致 FieldNameNotFound
    for _name in _TRIGGER_TIME_EXTRA_FIELDS:
        fields.append({"field_name": _name, "type": 1})
    for i in range(10):  # 最多尝试10次避免死循环
        name = f"触发时间_{index + i}"
        try:
            table_id = feishu_client.create_bitable_table(app_token, name, fields)
            _delete_default_bitable_table(app_token, table_id, keep_table_ids=existing_table_ids)
            logger.info("触发时间子表已创建: %s -> %s", name, table_id)
            return table_id
        except ValueError as e:
            if "TableNameDuplicated" in str(e):
                logger.info("子表 %s 已存在，跳过尝试下一个...", name)
                continue
            raise
    raise RuntimeError(f"连续创建 10 个子表均重名，请检查云端多维表格")


def _update_config_table_ids(app_token: str, table_ids: list):
    """更新 config.yaml 中的 table_ids 列表"""
    import yaml
    from src.config import CONFIG_PATH
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        config.setdefault("feishu_bitable", {})["trigger_time_table_ids"] = list(table_ids)
        config["feishu_bitable"].pop("trigger_time_table_id", None)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
        import src.config as _cfg_module
        _cfg_module._CONFIG = None
    except Exception as e:
        logger.warning("更新 config table_ids 失败: %s", e)


def _load_cache_batch_progress() -> dict:
    """加载本地缓存批量提取进度，返回 {bugid: {time, source, status}}"""
    try:
        if os.path.exists(_CACHE_BATCH_PROGRESS_FILE):
            with open(_CACHE_BATCH_PROGRESS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            logger.info("加载本地缓存批量进度: %d 条记录", len(data))
            return data
    except Exception as e:
        logger.warning("加载本地缓存批量进度失败: %s", e)
    return {}


def _save_cache_batch_progress(progress: dict):
    """保存缓存批量提取进度到本地文件"""
    try:
        os.makedirs(os.path.dirname(_CACHE_BATCH_PROGRESS_FILE), exist_ok=True)
        with open(_CACHE_BATCH_PROGRESS_FILE, "w", encoding="utf-8") as f:
            json.dump(progress, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("保存本地缓存批量进度失败: %s", e)


def _invalidate_bitable_cache():
    """清除批量加载缓存，在数据写入时调用"""
    _bitable_bulk_cache.clear()


def rebalance_trigger_time_tables() -> dict:
    """再平衡触发时间表：把超过500的表中多余记录搬运到不足500的表中

    :return: {"moved": int, "details": [str]}
    """
    from src.clients import feishu_client
    app_token, table_ids = _get_trigger_time_table_cfg()
    if not app_token or not table_ids:
        return {"moved": 0, "details": ["无触发时间表配置"]}
    # 加载所有表的数据
    table_data = {}  # {tid: [records]}
    for tid in table_ids:
        try:
            records = feishu_client.list_bitable_records(app_token, tid)
            table_data[tid] = records
        except Exception as e:
            logger.warning("再平衡：加载表 %s 失败，已跳过: %s", tid, e)
    # 分组：超限表 vs 有余量表
    overflow_tables = []  # [(tid, excess_records)]
    available_tables = []  # [(tid, space)]
    for tid, records in table_data.items():
        count = len(records)
        if count > _TRIGGER_TIME_TABLE_LIMIT:
            excess = records[_TRIGGER_TIME_TABLE_LIMIT:]
            overflow_tables.append((tid, excess))
        elif count < _TRIGGER_TIME_TABLE_LIMIT:
            available_tables.append((tid, _TRIGGER_TIME_TABLE_LIMIT - count))
    if not overflow_tables:
        return {"moved": 0, "details": ["无超限表，无需再平衡"]}
    if not available_tables:
        return {"moved": 0, "details": ["无有余量表，无法再平衡"]}
    # 按余量从大到小排序
    available_tables.sort(key=lambda x: x[1], reverse=True)
    total_moved = 0
    details = []
    for src_tid, excess in overflow_tables:
        remaining = list(excess)
        # 从源表删除多余记录
        excess_ids = [r["record_id"] for r in excess]
        for i in range(0, len(excess_ids), 500):
            feishu_client.batch_delete_records(app_token, src_tid, excess_ids[i:i + 500])
        details.append(f"从表 {src_tid} 移除 {len(excess)} 条超限记录")
        # 分配到有空间的表
        while remaining:
            if not available_tables:
                details.append(f"警告：{len(remaining)} 条记录无有余量表可存放")
                break
            dst_tid, space = available_tables[0]
            batch = remaining[:space]
            remaining = remaining[space:]
            # 重建记录（只保留核心字段）
            create_records = []
            for rec in batch:
                fields = rec.get("fields", {})
                new_fields = {
                    "jira号": _bitable_text(fields.get("jira号", "")),
                    _TT_FIELD: _read_trigger_time(fields),
                    "提取时间": _bitable_text(fields.get("提取时间", "")),
                }
                # 再平衡时保留扩展列，避免搬表丢数据
                for _fn in _TRIGGER_TIME_EXTRA_FIELDS:
                    _v = _bitable_text(fields.get(_fn, ""))
                    if _v:
                        new_fields[_fn] = _v
                create_records.append({"fields": new_fields})
            feishu_client.batch_create_records(app_token, dst_tid, create_records)
            moved = len(create_records)
            total_moved += moved
            details.append(f"写入表 {dst_tid}: {moved} 条")
            # 更新剩余空间
            available_tables[0] = (dst_tid, space - moved)
            if available_tables[0][1] <= 0:
                available_tables.pop(0)
    # 清除缓存，下次重新加载
    _invalidate_bitable_cache()
    return {"moved": total_moved, "details": details}
