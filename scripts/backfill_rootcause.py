"""按 Jira REST API 补齐数据沉淀表的 rootcause 字段。

默认 dry-run：只统计空记录，不发写请求。
确认后执行：
    python scripts/backfill_rootcause.py --execute

常用参数：
    --limit 20         先小批量试跑
    --workers 3        Jira API 并发数
    --checkpoint ...   断点文件，默认 data/rootcause_backfill_checkpoint.json

安全约束：
    - 只读取 rootcause 为空的记录
    - 只写入 rootcause 一个字段
    - 不覆盖已有 rootcause
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.clients import feishu_client, jira_client  # noqa: E402
from src.config import load_config, setup_logger  # noqa: E402

logger = setup_logger("backfill_rootcause")
FIELD = "rootcause"


def text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, list):
        return "".join(text(x.get("text", x)) if isinstance(x, dict) else text(x) for x in v).strip()
    if isinstance(v, dict):
        return text(v.get("text", ""))
    return str(v).strip()


def load_checkpoint(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_checkpoint(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", help="实际写入；默认只统计")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个 Jira，0=全部")
    parser.add_argument("--workers", type=int, default=3, help="Jira API 并发数")
    parser.add_argument("--checkpoint", default="data/rootcause_backfill_checkpoint.json")
    parser.add_argument("--batch-size", type=int, default=100, help="每批写入条数")
    parser.add_argument("--batch", default="", help="只处理指定分析批次编号，如 20261124-007")
    parser.add_argument("--fetch-timeout", type=int, default=45, help="Bitable 单页超时秒数")
    parser.add_argument("--fetch-deadline", type=int, default=600, help="Bitable 全表查询总时限秒数")
    parser.add_argument("--fetch-retries", type=int, default=2, help="Bitable 网络重试次数")
    args = parser.parse_args()

    cfg = load_config().get("feishu_bitable", {})
    app_token, table_id = cfg.get("app_token", ""), cfg.get("table_id", "")
    if not app_token or not table_id:
        print("feishu_bitable app_token/table_id 未配置")
        return 2
    bugid_field = cfg.get("bugid_field", "jira号")

    logger.info("读取数据表全量记录...")
    records = feishu_client.list_bitable_records(
        app_token, table_id,
        timeout=args.fetch_timeout,
        max_network_retries=args.fetch_retries,
        deadline_seconds=args.fetch_deadline,
    )
    logger.info("数据表记录数: %d", len(records))

    empty_by_jira: dict[str, list[str]] = defaultdict(list)
    for rec in records:
        f = rec.get("fields") or {}
        jira = text(f.get(bugid_field))
        if not jira:
            continue
        if args.batch and text(f.get("分析批次编号")) != args.batch:
            continue
        if text(f.get(FIELD)):
            continue
        empty_by_jira[jira].append(rec["record_id"])

    checkpoint_path = Path(args.checkpoint)
    checkpoint = load_checkpoint(checkpoint_path)
    pending = [j for j in sorted(empty_by_jira) if j not in checkpoint]
    if args.limit:
        pending = pending[:args.limit]
    total_records = sum(len(empty_by_jira[j]) for j in pending)
    print(f"空 rootcause 记录: {sum(len(v) for v in empty_by_jira.values())}")
    print(f"空 rootcause Jira: {len(empty_by_jira)}，本次待查 Jira: {len(pending)}，涉及记录: {total_records}")
    print("示例 Jira:", ",".join(pending[:10]))
    if not args.execute:
        print("dry-run 完成；确认后加 --execute 实际写入")
        return 0

    lock = threading.Lock()
    done = 0
    failed = 0

    def fetch_one(jira: str) -> tuple[str, str | None, str]:
        try:
            issue = jira_client.fetch_issue(jira)
            value = jira_client.extract_rootcause(issue)
            return jira, (value or None), ""
        except Exception as e:
            return jira, None, f"{type(e).__name__}: {e}"

    values: dict[str, str] = {j: v for j, v in checkpoint.items() if isinstance(v, str) and v}
    with ThreadPoolExecutor(max_workers=max(1, args.workers), thread_name_prefix="rootcause") as pool:
        futures = [pool.submit(fetch_one, j) for j in pending]
        for fut in as_completed(futures):
            jira, value, err = fut.result()
            done += 1
            if value:
                values[jira] = value
                checkpoint[jira] = value
                logger.info("Jira 根因命中 %s (%d/%d): %s", jira, done, len(pending), value[:80])
            elif err:
                failed += 1
                logger.warning("Jira 根因查询失败 %s: %s", jira, err)
            else:
                logger.info("Jira 根因为空 %s", jira)
            with lock:
                if done % 20 == 0:
                    save_checkpoint(checkpoint_path, checkpoint)

    save_checkpoint(checkpoint_path, checkpoint)
    print(f"Jira 查询完成: {done}，失败 {failed}，命中根因 {len(values)}")

    updates = []
    for jira, value in values.items():
        for record_id in empty_by_jira.get(jira, []):
            updates.append({"record_id": record_id, "fields": {FIELD: value}})
    print(f"待写入记录: {len(updates)}")
    if not updates:
        return 0

    written = 0
    batch_size = max(1, min(args.batch_size, 500))
    for i in range(0, len(updates), batch_size):
        batch = updates[i:i + batch_size]
        try:
            feishu_client.update_bitable_records(app_token, table_id, batch)
            written += len(batch)
            print(f"写入进度: {written}/{len(updates)}")
        except Exception as e:
            logger.error("批量写入失败（%d~%d）: %s", i, i + len(batch) - 1, e)
            return 1
    print(f"完成: 写入 {written} 条记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
