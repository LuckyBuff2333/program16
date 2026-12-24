# -*- coding: utf-8 -*-
import json
import time

from src.api.routes import data as data_routes
from src.clients import feishu_client


def test_history_batches_parallel_scan(monkeypatch):
    """刷新批次列表：根目录一次查询，日期子文件夹并发扫描并正确拼接 folder"""
    calls = []
    child_times = []

    def _list_folder_files(folder_token, recursive=False, deadline_seconds=120):
        calls.append((folder_token, recursive))
        if folder_token == "root":
            assert recursive is False
            return [
                {"token": f"dir{i}", "name": f"2026-12-{i:02d}", "type": "folder", "created_time": ""}
                for i in range(1, 13)
            ]
        if folder_token.startswith("dir"):
            t0 = time.time()
            time.sleep(0.05)
            child_times.append((t0, time.time()))
            return [{
                "token": f"doc-{folder_token}",
                "name": f"线上批量执行 2026122{(folder_token[3:] or '0')[-1]} (1/1)",
                "type": "docx",
                "created_time": f"2026-12-{int(folder_token[3:]):02d} 10:00:00",
                "url": f"https://example.com/doc/{folder_token}",
                "folder": "",
            }]
        return []

    monkeypatch.setattr(data_routes, "_get_batch_folder_token", lambda: "root")
    monkeypatch.setattr(feishu_client, "list_folder_files", _list_folder_files)

    resp = data_routes.data_history_batches()
    body = json.loads(resp.body)
    batches = body["data"]["batches"]
    assert len(batches) == 12
    assert all(b["folder"] and b["token"].startswith("doc-dir") for b in batches)
    assert calls[0] == ("root", False)
    assert len(calls) == 13
    # 12 个子目录每次 0.05s：串行至少 0.6s，6 并发约 2 波（约 0.1s）
    span = max(end for _, end in child_times) - min(start for start, _ in child_times)
    assert span < 0.45
