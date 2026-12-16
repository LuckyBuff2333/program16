"""本机白名单：仅在指定电脑上启用本地自动化任务

背景：附件缓存清理、每日全量回归等任务会大量占用本机磁盘与 CPU，
不应在其它部署环境自动执行，因此统一用主机白名单统一收口。

- 白名单主机：执行本地清理与本地测试任务
- 其它主机：不执行（附件缓存不清理、不启动回归测试调度器）
"""
from __future__ import annotations

import socket

# 仅这些主机启用本地自动化任务
ENABLED_HOSTS = {"aiagentladt-HP-Z8-G5-Workstation-Desktop-PC"}


def is_enabled_host() -> bool:
    """当前主机是否在白名单内；拿不到主机名时保守返回 False"""
    try:
        return socket.gethostname() in ENABLED_HOSTS
    except Exception:
        return False