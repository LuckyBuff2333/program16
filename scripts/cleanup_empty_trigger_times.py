"""清理飞书触发时间表中「问题发生时间」为空的行

背景：触发时间一旦提取成功即永久有效（只会被纠错更新，不会过期），
因此「问题发生时间」为空的行属于从未提取成功的脏数据，可安全清理；
清理后这些 jira 会重新进入提取流程。

用法：
  # 只统计不删除（默认行为）
  python scripts/cleanup_empty_trigger_times.py --table-id tblfArFelZlhuGt5

  # 执行删除（删除前会把明细归档到 data/ 目录）
  python scripts/cleanup_empty_trigger_times.py --table-id tblfArFelZlhuGt5 --apply

  # 处理配置里全部触发时间表
  python scripts/cleanup_empty_trigger_times.py --all --apply
"""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.clients import feishu_client  # noqa: E402
from src.api.routes.shared import bitable_text  # noqa: E402

TT_FIELD = "问题发生时间"
ARCHIVE_DIR = os.path.join(ROOT, "data")


def _norm(v):
    """字段值归一化：富文本数组等结构统一转成去空白的字符串"""
    return bitable_text(v).strip()


def find_empty_rows(app_token, table_id):
    """返回 (总行数, 空时间行列表)"""
    records = feishu_client.list_bitable_records(app_token, table_id)
    empty = []
    for rec in records:
        fields = rec.get("fields") or {}
        if not _norm(fields.get(TT_FIELD, "")):
            empty.append({
                "record_id": rec.get("record_id", ""),
                "jira号": _norm(fields.get("jira号", "")),
                "提取时间": _norm(fields.get("提取时间", "")),
                "其它字段": {k: _norm(v) for k, v in fields.items() if _norm(v)},
            })
    return len(records), empty


def archive(app_token, table_id, table_name, total, empty):
    """删除前归档待删行明细，便于回溯"""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    path = os.path.join(ARCHIVE_DIR, f"trigger_time_cleanup_{time.strftime('%Y%m%d_%H%M%S')}.json")
    payload = {
        "app_token": app_token,
        "table_id": table_id,
        "table_name": table_name,
        "total_rows_before": total,
        "empty_rows": empty,
        "count": len(empty),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return path


def resolve_targets(args):
    """确定要处理的 (table_id, table_name) 列表"""
    from src.config import load_config
    cfg = load_config().get("feishu_bitable", {})
    app_token = cfg.get("trigger_time_app_token", "")
    if not app_token:
        raise SystemExit("未配置 feishu_bitable.trigger_time_app_token")
    if args.all:
        ids = list(cfg.get("trigger_time_table_ids", []) or [])
        names = {t.get("table_id", ""): t.get("name", "")
                 for t in feishu_client.list_bitable_tables(app_token)}
        return app_token, [(tid, names.get(tid, "")) for tid in ids]
    if not args.table_id:
        raise SystemExit("请指定 --table-id 或 --all")
    return app_token, [(tid, "") for tid in args.table_id]


def main():
    parser = argparse.ArgumentParser(description="清理触发时间表中问题发生时间为空的行")
    parser.add_argument("--table-id", action="append", help="目标表 table_id，可多次指定")
    parser.add_argument("--all", action="store_true", help="处理配置里的全部触发时间表")
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认仅统计）")
    args = parser.parse_args()

    app_token, targets = resolve_targets(args)
    grand_total = grand_empty = 0
    for tid, tname in targets:
        total, empty = find_empty_rows(app_token, tid)
        grand_total += total
        grand_empty += len(empty)
        label = f"{tname or tid} ({tid})"
        print(f"{label}: 总行数={total}  空时间行={len(empty)}")
        for item in empty[:5]:
            print(f"    {item['record_id']}  jira号={item['jira号'] or '(空)'}  其它字段={item['其它字段']}")
        if len(empty) > 5:
            print(f"    ... 其余 {len(empty) - 5} 条")
        if empty and args.apply:
            arch = archive(app_token, tid, tname, total, empty)
            feishu_client.batch_delete_records(app_token, tid, [e["record_id"] for e in empty])
            print(f"    已删除 {len(empty)} 条，明细归档: {os.path.relpath(arch, ROOT)}")

    print(f"\n合计: 总行数={grand_total}  空时间行={grand_empty}"
          f"{'（已执行删除）' if args.apply else '（仅统计，未删除，加 --apply 执行）'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())