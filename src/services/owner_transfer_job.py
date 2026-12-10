"""每天 09:00 增量转移机器人创建文档的所有者。

多设备去重：使用飞书「播报状态」表的 claim（与每日播报同一套机制）。
增量：先查文件 owner_id，已经是目标用户的直接跳过。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime

import httpx

from src.clients import feishu_client
from src.config import load_config
from src.services import broadcast_state

logger = logging.getLogger(__name__)
JOB_KEY = "__owner_transfer__"
JOB_TIME = "09:00"
SUPPORTED = {"docx", "file", "bitable", "sheet"}


def _cfg() -> dict:
    return load_config().get("feishu_bitable", {}) or {}


def _target() -> tuple[str, str]:
    cfg = _cfg()
    return (
        str(cfg.get("owner_transfer_member_id", "") or "").strip(),
        str(cfg.get("owner_transfer_member_type", "openid") or "openid").strip(),
    )


def _folders() -> list[str]:
    cfg = _cfg()
    configured = cfg.get("owner_transfer_folders") or []
    if isinstance(configured, str):
        configured = [configured]
    if configured:
        return [str(x).strip() for x in configured if str(x).strip()]
    keys = ("report_folder", "batch_report_folder", "trace_report_folder", "batch_folder_token")
    return [str(cfg.get(k, "")).strip() for k in keys if str(cfg.get(k, "")).strip()]


def _owner_id(doc_token: str, doc_type: str) -> str:
    cfg = _cfg()
    domain = cfg.get("domain", "feishu.cn")
    token = feishu_client.get_tenant_access_token()
    url = "https://open.feishu.cn/open-apis/drive/v1/metas/batch_query"
    resp = httpx.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"request_docs": [{"doc_token": doc_token, "doc_type": doc_type}], "with_url": False},
        timeout=30,
        verify=False,
    )
    data = resp.json() if resp.content else {}
    metas = (data.get("data") or {}).get("metas") or []
    return str((metas[0] or {}).get("owner_id") or "") if metas else ""


def _transfer(doc_token: str, doc_type: str, member_id: str, member_type: str) -> bool:
    token = feishu_client.get_tenant_access_token()
    cfg = _cfg()
    remove_old = bool(cfg.get("owner_transfer_remove_old_owner", False))
    url = f"https://open.feishu.cn/open-apis/drive/v1/permissions/{doc_token}/members/transfer_owner"
    resp = httpx.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        params={
            "type": doc_type,
            "need_notification": "true",
            "remove_old_owner": "true" if remove_old else "false",
        },
        json={"member_type": member_type, "member_id": member_id},
        timeout=30,
        verify=False,
    )
    data = resp.json() if resp.content else {}
    ok = resp.status_code == 200 and data.get("code") == 0
    if ok:
        logger.info("所有者转移成功: %s %s -> %s", doc_type, doc_token[:12], member_id)
    else:
        logger.warning("所有者转移失败: %s %s status=%s code=%s msg=%s",
                       doc_type, doc_token[:12], resp.status_code, data.get("code"), data.get("msg"))
    return ok


def run_once(dry_run: bool = False) -> dict:
    member_id, member_type = _target()
    if not member_id:
        return {"ok": False, "message": "owner_transfer_member_id 未配置"}
    cfg = _cfg()
    from_owners = cfg.get("owner_transfer_from_owner_ids") or []
    if isinstance(from_owners, str):
        from_owners = [from_owners]
    from_owners = {str(x).strip() for x in from_owners if str(x).strip()}
    today = datetime.now().strftime("%Y-%m-%d")
    record_id = ""
    if not dry_run:
        try:
            state, record_id = broadcast_state.claim(JOB_KEY, today, JOB_TIME)
            if state == "exists":
                return {"ok": True, "skipped": True, "message": "其他设备已处理今天的转移"}
            if state == "unavailable":
                logger.warning("所有者转移：云端状态不可用，继续执行（无跨设备去重保证）")
        except Exception as e:
            logger.warning("所有者转移：claim 异常，继续执行: %s", e)

    seen = set()
    scanned = transferred = skipped_owner = failed = 0
    errors = []
    for folder in _folders():
        try:
            items = feishu_client.list_folder_files(folder, recursive=True, deadline_seconds=180)
        except Exception as e:
            errors.append(f"{folder[:12]}: {e}")
            continue
        for item in items:
            token = item.get("token", "")
            typ = item.get("type", "")
            if not token or typ not in SUPPORTED or token in seen:
                continue
            seen.add(token)
            scanned += 1
            try:
                owner = _owner_id(token, typ)
                if owner == member_id:
                    skipped_owner += 1
                    continue
                if from_owners and owner not in from_owners and not owner.startswith("cli_"):
                    skipped_owner += 1
                    logger.info("跳过非机器人来源文件: %s %s owner=%s", typ, item.get("name", ""), owner)
                    continue
                if dry_run:
                    logger.info("[dry-run] 待转移: %s %s owner=%s", typ, item.get("name", ""), owner)
                    continue
                if _transfer(token, typ, member_id, member_type):
                    transferred += 1
                else:
                    failed += 1
            except Exception as e:
                failed += 1
                errors.append(f"{token[:12]}: {e}")
                logger.warning("处理文件失败: %s %s %s", typ, token[:12], e)

    ok = failed == 0 and not errors
    detail = f"scanned={scanned}, transferred={transferred}, skipped={skipped_owner}, failed={failed}"
    if record_id:
        broadcast_state.finish(record_id, ok, detail)
    logger.info("所有者转移完成: %s", detail)
    return {"ok": ok, "scanned": scanned, "transferred": transferred,
            "skipped": skipped_owner, "failed": failed, "errors": errors}


_scheduler_started = False


def _loop():
    last_date = ""
    while True:
        try:
            now = datetime.now()
            if now.hour * 60 + now.minute >= 9 * 60 and last_date != now.strftime("%Y-%m-%d"):
                run_once()
                last_date = now.strftime("%Y-%m-%d")
        except Exception as e:
            logger.warning("所有者转移调度异常: %s", e)
        time.sleep(30)


def start_scheduler():
    global _scheduler_started
    if not bool(_cfg().get("owner_transfer_schedule_enabled", False)):
        logger.info("所有者转移定时调度未启用（owner_transfer_schedule_enabled=false）")
        return
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_loop, name="owner-transfer-scheduler", daemon=True).start()
    logger.info("所有者转移调度器已启动（每天 09:00）")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_once(dry_run=args.dry_run), ensure_ascii=False, indent=2))
