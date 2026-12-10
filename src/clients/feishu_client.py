"""飞书客户端：支持文档获取与多维表格（Bitable）API 操作

功能：
1. 文档获取：HTTP GET 飞书公开链接并解析纯文本
2. 多维表格：获取 tenant_access_token、查询表格记录、按 bugid 轮询结果
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional

import httpx
from tenacity import (
    retry, stop_after_attempt, wait_exponential,
    retry_if_exception_type, before_sleep_log,
)

from src.clients.base import cancellable_sleep as _cancellable_sleep
from src.clients import base as _base  # noqa: F401  确保 urllib3 警告抑制生效
from src.config import load_config, setup_logger

logger = setup_logger("feishu")

# 默认重试次数与超时
DEFAULT_RETRIES = 2
DEFAULT_TIMEOUT = 30
# 飞书 API 基础地址
_FEISHU_API = "https://open.feishu.cn/open-apis"
# Bitable search 接口单次 filter 条件数上限（实测 60 个即报 field validation failed 99992402）
_BITABLE_FILTER_CONDITION_LIMIT = 50

# Token 缓存（有效期 2 小时，缓存到过期前 5 分钟刷新）
_token_cache = {"token": None, "expire_at": 0}
_token_lock = __import__('threading').Lock()  # 防止并发重复获取 tenant token
_refresh_lock = __import__('threading').Lock()
_refresh_fail_time = 0  # 上次刷新失败的时间戳，用于冷却避免反复刷屏
_refresh_success_time = 0  # 上次刷新成功的时间戳，防止并发线程重复刷新
# user_access_token 过期追踪（每次刷新后记录过期时间，提前 5 分钟主动刷新）
_user_token_expire_at = 0


@retry(
    stop=stop_after_attempt(DEFAULT_RETRIES),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.TransportError, httpx.TimeoutException)),
    before_sleep=before_sleep_log(logger, 20),
    reraise=True,
)
def fetch_feishu_doc(url: str, timeout: int = DEFAULT_TIMEOUT, headers: dict = None) -> str:
    """HTTP GET 飞书链接获取文档纯文本内容

    :param url: 飞书文档链接
    :param timeout: 请求超时秒数
    :param headers: 可选请求头（cookie/token 等认证信息）
    :return: 文档纯文本内容
    """
    logger.info("GET 飞书文档: %s", url)
    response = httpx.get(url, timeout=timeout, headers=headers or {}, follow_redirects=True, verify=False)
    response.raise_for_status()
    content = response.text
    return _extract_text_from_html(content)


def _extract_text_from_html(html: str) -> str:
    """从 HTML 内容中提取纯文本（去除标签，保留换行）"""
    import re
    text = re.sub(r"<(?:br\s*/?|/?(?:p|div|li|h[1-6]|tr))[^>]*>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " ")
    lines = [line.strip() for line in text.splitlines()]
    text = "\n".join(line for line in lines if line)
    return text


# ============ 飞书事件存储（接收机器人消息推送） ============
_feishu_events: dict = {}  # bugid -> {"link": str, "time": str, "chat_id": str, "title": str}
_feishu_card_events: list = []  # 按时间排序的所有卡片事件

# 事件持久化文件（防止服务重启丢失）
import os as _os
_EVENTS_FILE = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))), "data", "feishu_events.json")


def _load_persisted_events():
    """从文件加载持久化的事件数据"""
    global _feishu_events, _feishu_card_events
    try:
        if _os.path.exists(_EVENTS_FILE):
            import json as _json
            with open(_EVENTS_FILE, "r", encoding="utf-8") as f:
                data = _json.load(f)
            _feishu_events = data.get("events", {})
            _feishu_card_events = data.get("card_events", [])
    except Exception:
        pass


def _save_persisted_events():
    """将事件数据持久化到文件"""
    try:
        import json as _json
        _os.makedirs(_os.path.dirname(_EVENTS_FILE), exist_ok=True)
        with open(_EVENTS_FILE, "w", encoding="utf-8") as f:
            _json.dump({"events": _feishu_events, "card_events": _feishu_card_events[-50:]}, f, ensure_ascii=False)
    except Exception:
        pass


# 服务启动时加载持久化事件
_load_persisted_events()


def get_feishu_event(bugid: str) -> dict:
    """按 bugid 获取飞书事件推送的分析完成通知"""
    return _feishu_events.get(bugid, {})


def clear_feishu_event(bugid: str):
    """清除已处理的飞书事件"""
    _feishu_events.pop(bugid, None)
    _save_persisted_events()


def get_feishu_event_after_time(after_time: str) -> dict:
    """获取执行时间之后最近的一条卡片事件（按时间顺序匹配）

    :param after_time: API 调用时的 Unix 时间戳（秒字符串）
    :return: {"link": str, "time": str, "chat_id": str, "title": str} 或空 dict
    """
    try:
        after_ts = int(float(after_time)) if after_time else 0
    except (ValueError, TypeError):
        after_ts = 0
    for event in _feishu_card_events:
        try:
            event_ts = int(float(event.get("time", "0")) // 1000)  # 飞书时间戳为毫秒
        except (ValueError, TypeError):
            event_ts = 0
        if event_ts >= after_ts and event.get("link"):
            return event
    return {}


def remove_feishu_card_event(report_link: str):
    """移除已处理的卡片事件"""
    global _feishu_card_events
    _feishu_card_events = [e for e in _feishu_card_events if e.get("link") != report_link]
    _save_persisted_events()


# ============ 飞书机器人（长连接接收 + 主动发消息）============

def _get_bot_cfg() -> dict:
    """获取机器人配置：feishu_bot 优先，未配置时回退复用 feishu_bitable 的 app凭证"""
    cfg = load_config().get("feishu_bot", {})
    bitable_cfg = load_config().get("feishu_bitable", {})
    return {
        "enabled": cfg.get("enabled", True),
        "app_id": cfg.get("app_id") or bitable_cfg.get("app_id", ""),
        "app_secret": cfg.get("app_secret") or bitable_cfg.get("app_secret", ""),
    }


# 机器人 token 独立缓存（避免与 bitable 应用的全局 token 缓存串应用）
_bot_token_cache = {"token": None, "expire_at": 0}


def _get_bot_token() -> str:
    """获取机器人应用的 tenant_access_token（独立缓存，过期前 5 分钟刷新）"""
    bot_cfg = _get_bot_cfg()
    if not bot_cfg["app_id"] or not bot_cfg["app_secret"]:
        raise ValueError("feishu_bot 未配置 app_id/app_secret")
    now = time.time()
    if _bot_token_cache["token"] and now < _bot_token_cache["expire_at"] - 300:
        return _bot_token_cache["token"]
    url = f"{_FEISHU_API}/auth/v3/tenant_access_token/internal"
    resp = httpx.post(url, json={"app_id": bot_cfg["app_id"], "app_secret": bot_cfg["app_secret"]},
                      timeout=15, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"获取机器人 tenant_access_token 失败: {data.get('msg')}")
    _bot_token_cache["token"] = data["tenant_access_token"]
    _bot_token_cache["expire_at"] = now + data.get("expire", 7200)
    return _bot_token_cache["token"]


# 机器人消息静默标记（线程内生效）：链式命令的中间步骤只执行、不发消息
_BOT_SILENT = threading.local()


def set_bot_silent(on: bool) -> None:
    """设置当前线程的机器人静默状态

    用线程本地变量而非替换模块函数，避免多个群并发链式命令时互相串音。
    """
    _BOT_SILENT.on = bool(on)


def is_bot_silent() -> bool:
    """当前线程是否处于机器人静默状态"""
    return bool(getattr(_BOT_SILENT, "on", False))


def send_bot_message(chat_id: str, text: str) -> bool:
    """以机器人身份向指定会话发送文本消息（Open API: POST /im/v1/messages）"""
    import json as _json
    if is_bot_silent():
        logger.info("机器人静默模式，跳过发送: chat=%s, len=%d", chat_id[:12], len(text))
        return True
    try:
        token = _get_bot_token()
        url = f"{_FEISHU_API}/im/v1/messages?receive_id_type=chat_id"
        payload = {"receive_id": chat_id, "msg_type": "text",
                   "content": _json.dumps({"text": text}, ensure_ascii=False)}
        resp = httpx.post(url, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                          json=payload, timeout=15, verify=False)
        data = resp.json()
        if data.get("code") != 0:
            logger.warning("机器人发消息失败: code=%s, msg=%s", data.get("code"), data.get("msg"))
            return False
        logger.info("机器人发消息成功: chat=%s, len=%d", chat_id[:12], len(text))
        return True
    except Exception as e:
        logger.warning("机器人发消息异常: %s", e)
        return False


_WS_DEFAULT_DOMAIN = "https://open.feishu.cn"


def _ws_domain() -> str:
    """长连接使用的开放平台域名（可在 feishu_bot.ws_domain 覆盖）"""
    cfg = load_config().get("feishu_bot", {}) or {}
    return str(cfg.get("ws_domain") or _WS_DEFAULT_DOMAIN).rstrip("/")


def _ws_host(domain: str) -> str:
    from urllib.parse import urlparse
    return urlparse(domain).hostname or "open.feishu.cn"


def _dns_ok(host: str) -> bool:
    """DNS 是否能解析（临时 DNS 故障时返回 False，避免 SDK 打出连接错误）"""
    import socket
    try:
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        return True
    except Exception:
        return False


def _next_backoff(cur: int) -> int:
    """重连退避：5 → 10 → 20 → 40 → 60（封顶 60 秒）"""
    if not cur or cur < 5:
        return 5
    return min(60, cur * 2)


def _install_crypto_aes_fallback() -> bool:
    """Windows 应用程序控制策略可能拦截 pycryptodome 的 .pyd。

    此时 lark_oapi 导入 Crypto.Cipher.AES 会失败。注入一个纯 Python
    AES-CBC 兼容模块，保证飞书长连接仍可启动。
    """
    try:
        from Crypto.Cipher import AES as _native_aes
        # 仅 import 成功不代表原生模块可用；真正 new 一次才能发现被策略拦截的 .pyd
        _native_aes.new(b"\0" * 32, _native_aes.MODE_CBC, b"\0" * 16)
        return True
    except Exception as _e:
        # 应用程序控制策略拦截 .pyd 是环境限制，不是业务故障；
        # 纯 Python AES 已覆盖飞书事件解密需求，不用 warning 刷屏。
        logger.info("系统策略未放行 pycryptodome 原生模块，使用纯 Python AES")
        logger.debug("pycryptodome 不可用详情: %s", str(_e)[:160])
    try:
        import sys as _sys
        import types as _types
        from src.core import pure_aes as _pure_aes
        crypto_mod = _types.ModuleType("Crypto")
        crypto_mod.__path__ = []
        cipher_mod = _types.ModuleType("Crypto.Cipher")
        cipher_mod.__path__ = []
        aes_mod = _types.ModuleType("Crypto.Cipher.AES")
        aes_mod.new = _pure_aes.new
        aes_mod.block_size = _pure_aes.block_size
        aes_mod.MODE_CBC = _pure_aes.MODE_CBC
        cipher_mod.AES = aes_mod
        crypto_mod.Cipher = cipher_mod
        _sys.modules["Crypto"] = crypto_mod
        _sys.modules["Crypto.Cipher"] = cipher_mod
        _sys.modules["Crypto.Cipher.AES"] = aes_mod
        return True
    except Exception as _e:
        logger.error("纯 Python AES 兜底注入失败: %s", _e)
        return False


# 飞书长连接退出标志：进程关闭时置 True，避免守护线程在退出时打印 SDK 错误
_ws_shutdown = False


def start_feishu_ws_client(event_handler):
    """启动飞书长连接 WebSocket 客户端（官方 lark-oapi SDK 推荐模式，守护线程+断线自动重连）

    长连接由客户端主动连出，无需公网 IP/内网穿透，适合本机工具接收机器人消息。
    :param event_handler: 消息回调函数，参数为 lark P2ImMessageReceiveV1 事件对象
    """
    import threading
    import atexit
    bot_cfg = _get_bot_cfg()
    if not bot_cfg["enabled"]:
        logger.info("feishu_bot.enabled=false，跳过长连接客户端")
        return
    if not bot_cfg["app_id"] or not bot_cfg["app_secret"]:
        logger.info("feishu_bot 未配置 app凭证，跳过长连接客户端")
        return

    def _set_shutdown():
        global _ws_shutdown
        _ws_shutdown = True

    atexit.register(_set_shutdown)

    def _run():
        _install_crypto_aes_fallback()
        import lark_oapi as lark
        backoff = 5
        while not _ws_shutdown:
            domain = _ws_domain()
            host = _ws_host(domain)
            # DNS 预检：解析失败时不发起连接，避免 SDK 抛出大段 error，静默退避重试
            if not _dns_ok(host):
                if _ws_shutdown:
                    break
                logger.warning("飞书长连接：DNS 解析失败（%s），%d 秒后重试（不影响主服务）", host, backoff)
                time.sleep(backoff)
                backoff = _next_backoff(backoff)
                continue
            try:
                handler = (lark.EventDispatcherHandler.builder("", "")
                           .register_p2_im_message_receive_v1(event_handler)
                           .build())
                cli = lark.ws.Client(bot_cfg["app_id"], bot_cfg["app_secret"],
                                     event_handler=handler, domain=domain,
                                     log_level=lark.LogLevel.ERROR)
                logger.info("飞书长连接客户端启动 (app_id=%s..., domain=%s)",
                            bot_cfg["app_id"][:8], domain)
                cli.start()  # 阻塞，断开后返回进入重连循环
                if _ws_shutdown:
                    break
                logger.warning("飞书长连接断开，%d 秒后重连...", backoff)
            except Exception as e:
                if _ws_shutdown:
                    break
                logger.warning("飞书长连接客户端异常: %s，%d 秒后重连", str(e)[:150], backoff)
            if _ws_shutdown:
                break
            time.sleep(backoff)
            backoff = _next_backoff(backoff)

    threading.Thread(target=_run, name="feishu-ws", daemon=True).start()


# ============ 多维表格（Bitable）API ============


def _get_bitable_cfg() -> dict:
    """获取飞书多维表格配置（支持 Token 或 Cookie 两种模式）"""
    cfg = load_config().get("feishu_bitable", {})
    has_token = cfg.get("app_id") and cfg.get("app_secret")
    has_cookie = cfg.get("cookie")
    if not has_token and not has_cookie:
        raise ValueError("飞书 Bitable 未配置认证信息，请填写 app_id/app_secret 或 cookie")
    return cfg


def _is_cookie_mode() -> bool:
    """判断是否使用 Cookie 模式（无 app_id 但有 cookie）"""
    cfg = load_config().get("feishu_bitable", {})
    return bool(cfg.get("cookie")) and not (cfg.get("app_id") and cfg.get("app_secret"))


def get_tenant_access_token(app_id: str = None, app_secret: str = None) -> str:
    """获取飞书 tenant_access_token（自动缓存，过期前 5 分钟刷新，线程安全）"""
    global _token_cache
    now = time.time()
    # 缓存未过期，直接复用（快速路径，不加锁）
    if _token_cache["token"] and now < _token_cache["expire_at"] - 300:
        return _token_cache["token"]
    # 加锁防止多线程并发重复获取
    with _token_lock:
        # 双重检查：锁内再确认缓存
        now = time.time()
        if _token_cache["token"] and now < _token_cache["expire_at"] - 300:
            return _token_cache["token"]
        if not app_id or not app_secret:
            cfg = _get_bitable_cfg()
            app_id = app_id or cfg["app_id"]
            app_secret = app_secret or cfg["app_secret"]
        url = f"{_FEISHU_API}/auth/v3/tenant_access_token/internal"
        resp = httpx.post(url, json={"app_id": app_id, "app_secret": app_secret}, timeout=15, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise ValueError(f"获取 tenant_access_token 失败: {data.get('msg')}")
        _token_cache["token"] = data["tenant_access_token"]
        _token_cache["expire_at"] = now + data.get("expire", 7200)
        logger.info("飞书 tenant_access_token 获取成功，有效期 %ds", data.get("expire", 7200))
        return _token_cache["token"]


def _bitable_headers() -> dict:
    """构造 Bitable API 请求头（使用 tenant_access_token，自动刷新无需人工干预）"""
    token = get_tenant_access_token()
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _paginate_get(url: str, headers: dict, params: dict,
                   log_msg: str = "", retry_on_token_expire: bool = False,
                   timeout: int = 30, max_network_retries: int = 3,
                   deadline_seconds: int = 0) -> list:
    """飞书 API 分页拉取通用辅助：自动翻页直到 has_more=False

    :param url: API 地址
    :param headers: 请求头
    :param params: 查询参数（page_token 由内部自动管理）
    :param log_msg: 日志描述
    :param retry_on_token_expire: 遇到 token 过期错误码时自动刷新重试一次
    :param timeout: 单页请求超时秒数（默认 30，大表可调大）
    :param max_network_retries: 网络错误最多重试次数（默认 3）
    :param deadline_seconds: 整个分页过程的总时限，0 表示不限制
    :return: 所有页的 items 列表
    """
    all_items = []
    page_token = None
    retried = False
    server_retry_count = 0  # 服务端错误重试计数
    _data_not_ready_count = 0  # 1254607 专用重试计数（独立于其他错误）
    # 记录原始 token 类型，重试时保持一致
    _orig_auth = headers.get("Authorization", "")
    _is_tenant_token = False
    try:
        _tk = _orig_auth.split(" ", 1)[1] if " " in _orig_auth else ""
        _is_tenant_token = bool(_tk and _tk == _token_cache.get("token", ""))
    except Exception:
        pass
    _timeout_retry = 0  # 超时重试计数
    _deadline = time.time() + deadline_seconds if deadline_seconds else 0
    # 网络错误重试策略：渐进增大超时和等待间隔，给飞书 API 恢复时间
    _retry_wait = [3, 8, 15]  # 秒：3s, 8s, 15s
    _retry_timeout_scale = [1.0, 1.5, 2.0]  # 超时倍数
    while True:
        if page_token:
            params["page_token"] = page_token
        # 网络重试时使用递增超时，避免持续短超时反复失败
        _cur_timeout = int(timeout * _retry_timeout_scale[min(_timeout_retry, len(_retry_timeout_scale) - 1)])
        if _deadline:
            _remaining = _deadline - time.time()
            if _remaining <= 1:
                raise TimeoutError(f"{log_msg}: 超过总时限 {deadline_seconds}s")
            _cur_timeout = max(1, min(_cur_timeout, int(_remaining)))
        try:
            resp = httpx.get(url, headers=headers, params=params, timeout=_cur_timeout, verify=False)
        except httpx.TransportError as _te:
            _timeout_retry += 1
            if _timeout_retry <= max_network_retries:
                _wait = _retry_wait[min(_timeout_retry - 1, len(_retry_wait) - 1)]
                if _deadline and time.time() + _wait >= _deadline:
                    raise TimeoutError(f"{log_msg}: 超过总时限 {deadline_seconds}s") from _te
                logger.info("%s: 网络错误(%s)，第 %d 次重试（超时 %ds，等待 %ds）",
                            log_msg, type(_te).__name__, _timeout_retry, _cur_timeout, _wait)
                time.sleep(_wait)
                continue
            raise
        _timeout_retry = 0  # 成功后重置
        _data_not_ready_count = 0  # 成功拉取一页后重置 1254607 计数
        # HTTP 5xx 服务端错误：自动重试最多 2 次，间隔 1~2 秒
        if resp.status_code >= 500 and server_retry_count < 2:
            server_retry_count += 1
            time.sleep(server_retry_count)
            logger.info("%s: HTTP %d 服务端错误，第 %d 次重试", log_msg, resp.status_code, server_retry_count)
            continue
        # HTTP 401/400/403 时尝试自动刷新 token（仅针对认证错误，限流走单独逻辑）
        if retry_on_token_expire and resp.status_code in (401, 400, 403) and not retried:
            # 400 需要先判断是否为限流/数据未就绪，这些不是认证问题
            if resp.status_code == 400:
                try:
                    _err_code = resp.json().get("code", 0)
                except Exception:
                    _err_code = 0
                if _err_code in (99991400, 1254290) and server_retry_count < 3:
                    # 频率限制：等待后重试，不刷新 token
                    server_retry_count += 1
                    wait = 2 * server_retry_count
                    logger.info("%s: 触发频率限制(code=%s)，等待 %ds 后重试",
                                log_msg, _err_code, wait)
                    time.sleep(wait)
                    continue
                if _err_code == 1254607:
                    # 数据未就绪（多维表格索引中）：等待后重试，不刷新 token
                    _data_not_ready_count += 1
                    if _data_not_ready_count <= 5:
                        wait = 5 * _data_not_ready_count
                        # 前 2 次重试用 debug 减少日志噪音（大表索引重建是正常行为）
                        _log = logger.debug if _data_not_ready_count <= 2 else logger.info
                        _log("%s: 数据未就绪(code=1254607)，第 %d 次重试，等待 %ds", log_msg, _data_not_ready_count, wait)
                        time.sleep(wait)
                        continue
                    # 重试耗尽，抛出明确错误
                    raise ValueError(f"{log_msg}: 多维表格数据未就绪(1254607)，已重试{_data_not_ready_count}次仍失败，请稍后再试")
                # 其他 400 才是认证问题，继续走 token 刷新
            logger.info("收到 HTTP %d，尝试自动刷新 token...", resp.status_code)
            if resp.status_code == 403:
                if _refresh_user_token(force=True):
                    retried = True
                    headers = {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}
                    continue
            if _is_tenant_token:
                try:
                    new_tenant = get_tenant_access_token()
                    retried = True
                    headers = {"Authorization": f"Bearer {new_tenant}", "Content-Type": "application/json"}
                    continue
                except Exception:
                    pass
            if _refresh_user_token():
                retried = True
                headers = {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}
                continue
        # 解析响应体，提供更详细的错误信息
        if resp.status_code >= 400:
            try:
                err_body = resp.json()
                err_code = err_body.get('code', 0)
                err_msg = err_body.get('msg', resp.text[:200])
                err_detail = f"HTTP {resp.status_code}: {err_msg} (code={err_code})"
            except Exception:
                err_code = 0
                err_detail = f"HTTP {resp.status_code}: {resp.text[:300]}"
            # 频率限制(99991400/1254290)：自动等待重试
            if err_code in (99991400, 1254290) and server_retry_count < 3:
                server_retry_count += 1
                wait = 2 * server_retry_count  # 2s, 4s, 6s
                logger.info("%s: 触发频率限制(code=%s)，等待 %ds 后重试",
                            log_msg, err_code, wait)
                time.sleep(wait)
                continue
            # 真正的认证失败才提示重新授权（排除限流和数据未就绪）
            if resp.status_code in (401, 403) or (resp.status_code == 400 and err_code not in (99991400, 1254290, 1254607)):
                err_detail += "，请重新授权飞书应用（Web 页面点击「重新授权飞书」按钮）"
            raise ValueError(f"{log_msg}: {err_detail}")
        data = resp.json()
        # 业务层 token 过期/无效自动刷新重试一次（99991677=过期, 99991672=无效, 99991668=认证失败）
        if retry_on_token_expire and data.get("code") in (99991677, 99991672, 99991668) and not retried:
            logger.info("user_access_token 已过期，尝试自动刷新...")
            if _refresh_user_token():
                retried = True
                headers = {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}
                continue
        if data.get("code") != 0:
            raise ValueError(f"{log_msg}: {data.get('msg')} (code={data.get('code')})")
        items = data.get("data", {}).get("items", [])
        all_items.extend(items)
        if not data.get("data", {}).get("has_more", False):
            break
        page_token = data.get("data", {}).get("page_token")
    return all_items


def _paginate_post(url: str, headers: dict, body: dict,
                   log_msg: str = "", timeout: int = 30,
                   max_pages: int = 20, max_records: int = 0) -> list:
    """飞书 API POST 分页拉取通用辅助（search 接口用）

    :param url: API 地址
    :param headers: 请求头
    :param body: POST body（page_token 由内部自动管理）
    :param log_msg: 日志描述
    :param timeout: 单页请求超时秒数
    :param max_pages: 最大翻页数（防止飞书 API 翻页 bug 导致死循环）
    :param max_records: 最大返回条数，0=不限制；到达后停止翻页
    :return: 所有页的 items 列表
    """
    all_items = []
    page_token = None
    seen_tokens = set()
    page_count = 0
    _timeout_retry = 0
    _retry_wait = [3, 8, 15]
    _retry_timeout_scale = [1.0, 1.5, 2.0]
    while True:
        if page_token:
            body["page_token"] = page_token
        _cur_timeout = int(timeout * _retry_timeout_scale[min(_timeout_retry, len(_retry_timeout_scale) - 1)])
        try:
            resp = httpx.post(url, headers=headers, json=body, timeout=_cur_timeout, verify=False)
        except httpx.TransportError as _te:
            _timeout_retry += 1
            if _timeout_retry <= 3:
                _wait = _retry_wait[min(_timeout_retry - 1, len(_retry_wait) - 1)]
                logger.info("%s: 网络错误(%s)，第 %d 次重试（超时 %ds，等待 %ds）",
                            log_msg, type(_te).__name__, _timeout_retry, _cur_timeout, _wait)
                time.sleep(_wait)
                continue
            raise
        _timeout_retry = 0
        if resp.status_code >= 400:
            err_body = {}
            try:
                err_body = resp.json()
            except Exception:
                pass
            raise ValueError(f"{log_msg}: HTTP {resp.status_code}: {err_body.get('msg', resp.text[:200])} (code={err_body.get('code', 0)})")
        data = resp.json()
        if data.get("code") != 0:
            raise ValueError(f"{log_msg}: {data.get('msg')} (code={data.get('code')})")
        items = data.get("data", {}).get("items", [])
        all_items.extend(items)
        page_count += 1
        # 达到最大记录数，停止翻页
        if max_records and len(all_items) >= max_records:
            all_items = all_items[:max_records]
            break
        if not data.get("data", {}).get("has_more", False):
            break
        page_token = data.get("data", {}).get("page_token")
        # 安全防护：防止飞书翻页 bug 导致死循环
        if page_count >= max_pages:
            logger.warning("%s: 已达最大翻页数 %d，停止分页（已获取 %d 条）", log_msg, max_pages, len(all_items))
            break
        if page_token and page_token in seen_tokens:
            logger.warning("%s: 检测到重复 page_token，停止分页（已获取 %d 条）", log_msg, len(all_items))
            break
        if page_token:
            seen_tokens.add(page_token)
    return all_items


def search_bitable_records(app_token: str, table_id: str,
                           filter_obj: dict = None, field_names: list = None,
                           page_size: int = 500, timeout: int = 30,
                           max_records: int = 0) -> list:
    """多维表格 search API：支持结构化过滤（日期、数字等），比 list + filter 表达式更强大

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param filter_obj: 结构化过滤条件，如 {"conjunction":"and","conditions":[{"field_name":"创建日期","operator":"isGreater","value":["1730476800000"]}]}
    :param field_names: 指定返回字段列表（为空则返回全部）
    :param page_size: 每页记录数（最大 500）
    :param timeout: 单页请求超时秒数
    :param max_records: 最大返回条数，0=不限制；设为 500 可避免撞重复 page_token
    :return: 记录列表，每条为 {"record_id": str, "fields": dict}
    """
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/search"
    body = {"page_size": min(page_size, 500)}
    if filter_obj:
        body["filter"] = filter_obj
    if field_names:
        body["field_names"] = field_names
    records = _paginate_post(url, _bitable_headers(), body,
                             log_msg="Bitable search", timeout=timeout,
                             max_records=max_records)
    logger.info("Bitable search 完成: app=%s, table=%s, 共 %d 条",
                app_token, table_id, len(records))
    return records


def search_bitable_records_by_field(app_token: str, table_id: str, field_name: str,
                                    values: list, field_names: list = None,
                                    timeout: int = 30, max_workers: int = 4) -> list:
    """按单字段精确匹配批量查询多维表格记录（内部自动分批 + 并发）

    相比 GET + CurrentValue 文本表达式过滤，search 接口走字段索引，
    实测 VCS BUG 表查询 161 个 Jira 号：40.4s -> 2.0s。内部自动按 50 个条件
    分批（飞书 search 接口条件数上限 50）并并发执行，单批失败不影响其他批。

    :param field_name: 参与匹配的字段名（如 "jira号"）
    :param values: 待匹配取值列表（每个取值生成一条条件，value 必须是单元素数组）
    :param field_names: 指定返回字段列表，为空则返回全部字段
    :param timeout: 单页请求超时秒数
    :param max_workers: 并发批数，受飞书限流约束建议 <= 4
    :return: 记录列表，每条为 {"record_id": str, "fields": dict}
    """
    values = [str(v).strip() for v in values if str(v).strip()]
    if not values:
        return []
    chunks = [values[i:i + _BITABLE_FILTER_CONDITION_LIMIT]
              for i in range(0, len(values), _BITABLE_FILTER_CONDITION_LIMIT)]

    def _query(chunk):
        filter_obj = {
            "conjunction": "or",
            "conditions": [{"field_name": field_name, "operator": "is", "value": [v]}
                           for v in chunk],
        }
        try:
            return search_bitable_records(app_token, table_id, filter_obj=filter_obj,
                                          field_names=field_names, timeout=timeout)
        except Exception as e:
            logger.warning("Bitable 按字段批量查询失败(字段=%s, 本批 %d 条): %s",
                           field_name, len(chunk), e)
            return []

    if len(chunks) == 1:
        return _query(chunks[0])
    records = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(chunks))) as pool:
        for part in pool.map(_query, chunks):
            records.extend(part)
    logger.info("Bitable 按字段批量查询完成: app=%s, table=%s, 字段=%s, 请求 %d 条, 返回 %d 条",
                app_token, table_id, field_name, len(values), len(records))
    return records


def _get_doc_token() -> str:
    """获取文档 API 的认证 token：统一使用 tenant_access_token（稳定、自动刷新）

    注意：云盘操作请使用 get_user_access_token() 以支持个人空间文件夹
    """
    return get_tenant_access_token()


def get_user_access_token() -> str:
    """获取 user_access_token（云盘缓存操作用），过期自动刷新，带冷却保护"""
    global _user_token_expire_at
    cfg = _get_bitable_cfg()
    ut = cfg.get("user_access_token", "").strip()
    if not ut:
        # 无 token 但有 refresh_token：尝试刷新获取
        if cfg.get("user_refresh_token", "").strip():
            return _refresh_user_token(force=True)
        return ""
    import time as _t
    # 主动刷新：首次调用(expire_at=0)或过期前 5 分钟（受成功冷却保护）
    if not _user_token_expire_at or _t.time() > _user_token_expire_at - 300:
        new_token = _refresh_user_token(force=True)
        if new_token:
            return new_token
    return ut


def _clear_stale_user_token():
    """清除配置中已失效的 user_access_token，后续请求自动回退到 tenant_access_token"""
    try:
        import yaml
        from src.config import CONFIG_PATH
        import src.config as _cfg_module
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        fb = config.get("feishu_bitable", {})
        if fb.get("user_access_token"):
            fb["user_access_token"] = ""
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
            _cfg_module._CONFIG = None
            logger.info("已清除失效的 user_access_token，后续请求将回退使用 tenant_access_token")
    except Exception as e:
        logger.warning("清除失效 token 异常: %s", e)


def _refresh_user_token(force: bool = False) -> str:
    """使用 refresh_token 刷新 user_access_token 并保存到配置（线程安全）

    :param force: 为 True 时跳过冷却机制，强制尝试刷新
    :return: 新的 user_access_token，失败返回空串
    """
    global _refresh_fail_time, _refresh_success_time
    import time as _t
    # 成功冷却：60 秒内已成功刷新过，直接返回缓存 token（防止并发线程重复刷新）
    if _refresh_success_time and (_t.time() - _refresh_success_time) < 60:
        cfg = _get_bitable_cfg()
        ut = cfg.get("user_access_token", "").strip()
        if ut:
            return ut
    # 失败冷却：5 分钟内刷新失败过则跳过（force=True 时忽略）
    if not force and _refresh_fail_time and (_t.time() - _refresh_fail_time) < 300:
        return ""
    cfg = _get_bitable_cfg()
    refresh_token = cfg.get("user_refresh_token", "").strip()
    if not refresh_token:
        logger.warning("无 refresh_token，无法刷新 user_access_token")
        return ""
    with _refresh_lock:
        try:
            # 获取 app_access_token
            app_url = f"{_FEISHU_API}/auth/v3/app_access_token/internal"
            r1 = httpx.post(app_url, json={
                "app_id": cfg.get("app_id", ""),
                "app_secret": cfg.get("app_secret", ""),
            }, timeout=15, verify=False)
            app_token = r1.json().get("app_access_token", "")
            if not app_token:
                logger.warning("获取 app_access_token 失败")
                _refresh_fail_time = _t.time()
                return ""
            # 刷新 user_access_token
            refresh_url = f"{_FEISHU_API}/authen/v1/oidc/refresh_access_token"
            r2 = httpx.post(refresh_url, headers={"Authorization": f"Bearer {app_token}"},
                            json={"grant_type": "refresh_token", "refresh_token": refresh_token},
                            timeout=15, verify=False)
            d2 = r2.json()
            if d2.get("code") != 0:
                # OIDC 接口返回 message 而非 msg，兼容两种字段名
                err_msg = d2.get("msg") or d2.get("message") or ""
                logger.warning("刷新 user_access_token 失败 (code=%s): %s", d2.get("code"), err_msg)
                _refresh_fail_time = _t.time()
                # refresh_token 已失效（20038）：清除旧 token，回退使用 tenant_access_token
                if d2.get("code") == 20038:
                    _clear_stale_user_token()
                    logger.error("⚠️ user_refresh_token 已失效，请重新授权飞书应用："
                                 "访问 Web 页面点击「重新授权飞书」按钮，或调用 GET /api/auth/authorize")
                return ""
            new_token = d2.get("data", {}).get("access_token", "")
            new_refresh = d2.get("data", {}).get("refresh_token", "")
            # 记录过期时间（提前 5 分钟刷新）
            global _user_token_expire_at
            import time as _t2
            expires_in = d2.get("data", {}).get("expires_in", 7200)
            _user_token_expire_at = _t2.time() + expires_in
            # 保存到配置文件
            import yaml
            from src.config import CONFIG_PATH
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            if config is None:
                config = {}
            config.setdefault("feishu_bitable", {})["user_access_token"] = new_token
            if new_refresh:
                config["feishu_bitable"]["user_refresh_token"] = new_refresh
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                yaml.dump(config, f, allow_unicode=True, default_flow_style=False)
            # 清除配置缓存，确保后续读取到新 token
            import src.config as _cfg_module
            _cfg_module._CONFIG = None
            logger.info("user_access_token 已自动刷新，有效期 %ds, scope=%s",
                        d2.get("data", {}).get("expires_in", 0),
                        d2.get("data", {}).get("scope", "未返回"))
            _refresh_fail_time = 0  # 刷新成功，重置失败冷却
            _refresh_success_time = _t.time()  # 记录成功时间，防止并发线程重复刷新
            return new_token
        except Exception as e:
            logger.warning("刷新 user_access_token 异常: %s", e)
            _refresh_fail_time = _t.time()
            return ""


def get_wiki_node_app_token(wiki_token: str) -> str:
    """通过 Wiki token 获取内嵌多维表格的 app_token

    Wiki 页面中嵌入的多维表格需要通过此 API 获取实际的 obj_token（即 app_token），
    直接 Bitable app（/base/XXX）的 URL 可直接提取 app_token，无需此步骤。

    :param wiki_token: Wiki 页面 token（URL 中 /wiki/ 后的部分）
    :return: 多维表格的 app_token
    """
    url = f"{_FEISHU_API}/wiki/v2/spaces/get_node?token={wiki_token}"
    resp = httpx.get(url, headers=_bitable_headers(), timeout=15, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"获取 Wiki 节点信息失败: {data.get('msg')}")
    node = data.get("data", {}).get("node", {})
    obj_token = node.get("obj_token")
    obj_type = node.get("obj_type")
    logger.info("Wiki 节点: obj_type=%s, obj_token=%s", obj_type, obj_token)
    if obj_type != "bitable":
        logger.warning("Wiki 节点类型非 bitable（%s），obj_token 可能不可用", obj_type)
    return obj_token


def list_bitable_records(app_token: str, table_id: str,
                         view_id: str = None, page_size: int = 500,
                         filter_expr: str = None, timeout: int = 30,
                         max_network_retries: int = 3,
                         deadline_seconds: int = 0) -> list:
    """获取多维表格记录（自动分页，支持 Token/Cookie 两种模式）

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param view_id: 可选的视图 ID
    :param page_size: 每页记录数（最大 500）
    :param filter_expr: 可选的过滤表达式，如 'CurrentValue.[jira号] = "VCU-xxx"'
    :param timeout: 单页请求超时秒数（默认 30，大表可调大）
    :param max_network_retries: 单页网络错误最多重试次数（默认 3）
    :param deadline_seconds: 整个查询的总时限，0 表示不限制
    :return: 记录列表，每条为 {"record_id": str, "fields": dict}
    """
    # Cookie 模式：使用内部 API
    if _is_cookie_mode():
        return cookie_list_records(app_token, table_id, view_id)
    # Token 模式：使用 Open API
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    params = {"page_size": min(page_size, 500)}
    if view_id:
        params["view_id"] = view_id
    if filter_expr:
        params["filter"] = filter_expr
    log_msg = "Bitable 过滤查询" if filter_expr else "Bitable 记录查询"
    all_records = _paginate_get(url, _bitable_headers(), params, log_msg,
                                retry_on_token_expire=True, timeout=timeout,
                                max_network_retries=max_network_retries,
                                deadline_seconds=deadline_seconds)
    if filter_expr and not all_records:
        logger.debug("Bitable 过滤查询无记录: table=%s", table_id)
    else:
        logger.info("Bitable 记录获取完成: app=%s, table=%s, 共 %d 条%s",
                    app_token, table_id, len(all_records),
                    f" (filter)" if filter_expr else "")
    return all_records


def list_bitable_fields(app_token: str, table_id: str) -> list:
    """获取多维表格字段（列）定义，支持 token 过期自动刷新重试

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :return: 字段列表，每条为 {"field_id": str, "field_name": str, "type": int}
    """
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    headers = _bitable_headers()
    resp = httpx.get(url, headers=headers, timeout=15, verify=False)
    # HTTP 401：token 过期，刷新后重试一次
    if resp.status_code == 401:
        logger.info("Bitable 字段查询收到 HTTP 401，尝试刷新 token 重试")
        _token_cache["token"] = None
        if _refresh_user_token() or get_tenant_access_token():
            headers = _bitable_headers()
            resp = httpx.get(url, headers=headers, timeout=15, verify=False)
    # 业务层 token 过期/无效自动刷新重试（99991677=过期, 99991672=无效, 99991668=认证失败）
    if resp.status_code < 400:
        data = resp.json()
        if data.get("code") in (99991677, 99991672, 99991668):
            logger.info("Bitable 字段查询 token 过期(code=%s)，刷新后重试", data.get("code"))
            _token_cache["token"] = None
            if _refresh_user_token() or get_tenant_access_token():
                headers = _bitable_headers()
                resp = httpx.get(url, headers=headers, timeout=15, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"获取 Bitable 字段失败: {data.get('msg')}")
    return data.get("data", {}).get("items", [])


def update_bitable_records(app_token: str, table_id: str, records: list) -> dict:
    """批量更新多维表格记录（支持 Token/Cookie 两种模式，自动刷新过期 token）

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param records: 待更新记录列表，每条为 {"record_id": str, "fields": dict}
    :return: API 响应
    """
    if not records:
        return {"code": 0, "msg": "无待更新记录"}
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update"
    payload = {"records": [{"record_id": r["record_id"], "fields": r["fields"]} for r in records]}
    headers = _bitable_headers()
    # 飞书写入偶发 ReadTimeout：重试 3 次，避免单次网络抖动打断整个 SSE 作业
    resp = None
    _last_exc = None
    for _attempt in range(1, 4):
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=60, verify=False)
            _last_exc = None
            break
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.TransportError) as _e:
            _last_exc = _e
            try:
                import json as _js
                _plen = len(_js.dumps(payload, ensure_ascii=False).encode("utf-8"))
            except Exception:
                _plen = -1
            logger.warning("Bitable 批量更新网络超时(第 %d/3 次): %s, records=%d, payload_bytes=%d, ids=%s",
                           _attempt, _e, len(records), _plen,
                           [r.get("record_id", "") for r in records][:5])
            if _attempt < 3:
                import time as _t
                _t.sleep(_attempt * 2)
    if resp is None:
        raise _last_exc or RuntimeError("Bitable 批量更新网络异常")
    # HTTP 401/403：token 过期或无权限，尝试刷新 user token → 回退 tenant_access_token
    if resp.status_code in (401, 403):
        logger.info("Bitable 更新收到 HTTP %d，尝试刷新 token 或回退 tenant_access_token", resp.status_code)
        _token_cache["token"] = None
        _refreshed = _refresh_user_token(force=True)
        if not _refreshed:
            # user token 刷新失败，清除失效 token 并强制回退 tenant_access_token
            _clear_stale_user_token()
            _token_cache["token"] = None
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
    # HTTP 400：数据格式问题，提取飞书具体错误信息并抛出
    if resp.status_code == 400:
        try:
            err_body = resp.json()
            err_detail = f"{err_body.get('msg', '')} (code={err_body.get('code', '')})"
        except Exception:
            err_detail = resp.text[:300]
        logger.error("Bitable 400 Bad Request: %s", err_detail)
        import json as _json
        logger.error("发送的 payload: %s", _json.dumps(payload, ensure_ascii=False)[:1000])
        raise ValueError(f"多维表格写入失败(400): {err_detail}")
    resp.raise_for_status()
    data = resp.json()
    # 业务层 token 过期：自动刷新重试一次
    if data.get("code") in (99991677, 99991672, 99991668):
        logger.info("Bitable 更新 token 过期(code=%s)，刷新后重试", data.get("code"))
        _token_cache["token"] = None
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
        resp.raise_for_status()
        data = resp.json()
    if data.get("code") != 0:
        err_msg = data.get("msg", "未知错误")
        logger.error("Bitable 批量更新失败: code=%s, msg=%s, records=%d",
                     data.get("code"), err_msg, len(records))
        import json as _json
        logger.error("失败 payload: %s", _json.dumps(payload, ensure_ascii=False)[:1500])
        raise ValueError(f"Bitable 批量更新失败: {err_msg} (code={data.get('code')})")
    logger.info("Bitable 批量更新成功: app=%s, table=%s, 共 %d 条",
                app_token, table_id, len(records))
    return data


def create_bitable(name: str, folder_token: str) -> dict:
    """在指定文件夹创建多维表格，返回 {"app_token": str, "url": str}

    :param name: 多维表格名称
    :param folder_token: 目标文件夹 token
    """
    url = f"{_FEISHU_API}/bitable/v1/apps"
    body = {"name": name, "folder_token": folder_token}
    headers = _bitable_headers()
    resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    if resp.status_code in (401, 400, 403):
        err_data = resp.json()
        if err_data.get("code") in (99991677, 99991672, 99991668) and _refresh_user_token(force=True):
            headers = _bitable_headers()
            resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
        elif resp.status_code == 403:
            _refresh_user_token(force=True)
            headers = _bitable_headers()
            resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"创建多维表格失败: {data.get('msg')} (code={data.get('code')})")
    app = data.get("data", {}).get("app", {})
    logger.info("多维表格已创建: name=%s, app_token=%s", name, app.get("app_token"))
    return {"app_token": app.get("app_token", ""), "url": app.get("url", "")}


def create_bitable_table(app_token: str, name: str, fields: list) -> str:
    """在多维表格中创建数据表，返回 table_id

    :param app_token: 多维表格 app_token
    :param name: 数据表名称
    :param fields: 字段定义列表，如 [{"field_name": "jira号", "type": 1}]
    """
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables"
    body = {"table": {"name": name, "default_view_name": "默认视图", "fields": fields}}
    headers = _bitable_headers()
    resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    # HTTP 401/403：token 过期或无权限，尝试刷新 user token → 回退 tenant_access_token
    if resp.status_code in (401, 400, 403):
        err_data = resp.json()
        _refreshed = False
        if err_data.get("code") in (99991677, 99991672, 99991668):
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed and resp.status_code == 403:
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed:
            _clear_stale_user_token()
            _token_cache["token"] = None
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"创建数据表失败: {data.get('msg')} (code={data.get('code')})")
    table_id = data.get("data", {}).get("table_id", "")
    logger.info("数据表已创建: app=%s, table=%s, name=%s", app_token, table_id, name)
    return table_id


def update_bitable_field_name(app_token: str, table_id: str, field_id: str,
                              field_name: str, field_type: int = 1) -> bool:
    """修改多维表格字段名称（保留字段ID和所有数据）。"""
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields/{field_id}"
    headers = _bitable_headers()
    body = {"field_name": field_name, "type": field_type}
    try:
        resp = httpx.put(url, headers=headers, json=body, timeout=15, verify=False)
        if resp.status_code == 401:
            _token_cache["token"] = None
            if _refresh_user_token() or get_tenant_access_token():
                resp = httpx.put(url, headers=_bitable_headers(), json=body, timeout=15, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            logger.warning("修改字段名失败: %s.%s code=%s msg=%s",
                           table_id, field_id, data.get("code"), data.get("msg"))
            return False
        logger.info("字段已改名: %s.%s -> %s", table_id, field_id, field_name)
        return True
    except Exception as e:
        logger.warning("修改字段名异常 %s.%s: %s", table_id, field_id, e)
        return False


def create_bitable_field(app_token: str, table_id: str, field_name: str, field_type: int = 1) -> bool:
    """向多维表格数据表中添加字段

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param field_name: 字段名称
    :param field_type: 字段类型（1=文本，2=数字，...）
    :return: 是否成功
    """
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    body = {"field_name": field_name, "type": field_type}
    headers = _bitable_headers()
    resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    if resp.status_code in (401, 400, 403):
        err_data = resp.json()
        _refreshed = False
        if err_data.get("code") in (99991677, 99991672, 99991668):
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed and resp.status_code == 403:
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed:
            _clear_stale_user_token()
            _token_cache["token"] = None
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=body, timeout=30, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        logger.warning("添加字段失败: app=%s, table=%s, field=%s, msg=%s",
                      app_token, table_id, field_name, data.get("msg"))
        return False
    logger.info("字段已添加: app=%s, table=%s, field=%s", app_token, table_id, field_name)
    return True


def rename_bitable_field(app_token: str, table_id: str, field_id: str, new_name: str) -> bool:
    """重命名多维表格字段

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param field_id: 字段 ID
    :param new_name: 新字段名
    :return: 是否成功
    """
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields/{field_id}"
    body = {"field_name": new_name}
    headers = _bitable_headers()
    resp = httpx.put(url, headers=headers, json=body, timeout=30, verify=False)
    if resp.status_code in (401, 400, 403):
        err_data = resp.json()
        _refreshed = False
        if err_data.get("code") in (99991677, 99991672, 99991668):
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed and resp.status_code == 403:
            _refreshed = _refresh_user_token(force=True)
        if not _refreshed:
            _clear_stale_user_token()
            _token_cache["token"] = None
        headers = _bitable_headers()
        resp = httpx.put(url, headers=headers, json=body, timeout=30, verify=False)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        logger.warning("重命名字段失败: field_id=%s, new_name=%s, msg=%s",
                      field_id, new_name, data.get("msg"))
        return False
    logger.info("字段已重命名: table=%s, field_id=%s -> %s", table_id, field_id, new_name)
    return True


def list_bitable_tables(app_token: str) -> list:
    """获取多维表格中所有数据表，返回 [{"table_id": str, "name": str}]"""
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables"
    headers = _bitable_headers()
    items = _paginate_get(url, headers, {"page_size": 100}, "获取数据表列表失败",
                          retry_on_token_expire=True)
    return [{"table_id": t.get("table_id", ""), "name": t.get("name", "")} for t in items]


def batch_create_records(app_token: str, table_id: str, records: list) -> dict:
    """批量创建多维表格记录（单次上限 500 条）

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param records: 记录列表，每条为 {"fields": {"字段名": 值, ...}}
    :return: API 响应
    """
    if not records:
        return {"code": 0, "msg": "无待创建记录"}
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"
    # 分批处理，每批最多 500 条
    all_data = []
    for i in range(0, len(records), 500):
        batch = records[i:i + 500]
        payload = {"records": [{"fields": r["fields"]} for r in batch]}
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
        if resp.status_code in (401, 403):
            logger.info("批量创建收到 HTTP %d，尝试刷新 token 或回退 tenant_access_token", resp.status_code)
            _token_cache["token"] = None
            _refreshed = _refresh_user_token(force=True)
            if not _refreshed:
                _clear_stale_user_token()
                _token_cache["token"] = None
            headers = _bitable_headers()
            resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") in (99991677, 99991672, 99991668):
            logger.info("批量创建 token 过期(code=%s)，刷新后重试", data.get("code"))
            _token_cache["token"] = None
            headers = _bitable_headers()
            resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
            resp.raise_for_status()
            data = resp.json()
        if data.get("code") != 0:
            raise ValueError(f"批量创建记录失败: {data.get('msg')} (code={data.get('code')})")
        all_data.extend(data.get("data", {}).get("records", []))
    logger.info("Bitable 批量创建成功: app=%s, table=%s, 共 %d 条",
                app_token, table_id, len(all_data))
    return {"code": 0, "records": all_data}


def batch_delete_records(app_token: str, table_id: str, record_ids: list) -> dict:
    """批量删除多维表格记录（单次上限 500 条）

    :param app_token: 多维表格 app_token
    :param table_id: 数据表 ID
    :param record_ids: 待删除的 record_id 列表
    :return: API 响应
    """
    if not record_ids:
        return {"code": 0, "msg": "无待删除记录"}
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_delete"
    for i in range(0, len(record_ids), 500):
        batch = record_ids[i:i + 500]
        payload = {"records": batch}
        headers = _bitable_headers()
        resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
        if resp.status_code in (401, 403):
            logger.info("批量删除收到 HTTP %d，强制刷新 token 重试", resp.status_code)
            _token_cache["token"] = None
            _refresh_user_token(force=True)
            headers = _bitable_headers()
            resp = httpx.post(url, headers=headers, json=payload, timeout=30, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise ValueError(f"批量删除记录失败: {data.get('msg')} (code={data.get('code')})")
    logger.info("Bitable 批量删除成功: app=%s, table=%s, 共 %d 条", app_token, table_id, len(record_ids))
    return {"code": 0}


def find_record_by_bugid(bugid: str, app_token: str = None,
                         table_id: str = None, view_id: str = None) -> Optional[dict]:
    """在多维表格中查找指定 bugid 的记录（返回第一条匹配）

    :param bugid: Jira bug ID（如 VCU-501224）
    :param app_token: 多维表格 app_token（默认从配置读取）
    :param table_id: 数据表 ID（默认从配置读取）
    :param view_id: 视图 ID（默认从配置读取）
    :return: 匹配的记录 {"record_id": str, "fields": dict}，未找到返回 None
    """
    records = find_records_by_bugid(bugid, app_token, table_id, view_id)
    return records[0] if records else None


def find_records_by_bugid(bugid: str, app_token: str = None,
                          table_id: str = None, view_id: str = None) -> list:
    """在多维表格中查找指定 bugid 的所有匹配记录

    用于同一 bugid 存在多条记录时（如多次执行），按分析开始时间筛选最新记录。
    :return: 匹配的记录列表，未找到返回空列表
    """
    cfg = _get_bitable_cfg()
    app_token = app_token or cfg.get("app_token", "")
    table_id = table_id or cfg["table_id"]
    view_id = view_id or cfg.get("view_id", "")
    bugid_field = cfg.get("bugid_field", "issue_key")
    if not app_token and cfg.get("wiki_token"):
        if _is_cookie_mode():
            app_token = cookie_get_app_token_from_wiki(cfg["wiki_token"])
        else:
            app_token = get_wiki_node_app_token(cfg["wiki_token"])
    all_records = list_bitable_records(app_token, table_id, view_id)
    matched = []
    for record in all_records:
        fields = record.get("fields", {})
        field_value = fields.get(bugid_field, "")
        if isinstance(field_value, list):
            field_value = "".join(
                item.get("text", str(item)) if isinstance(item, dict) else str(item)
                for item in field_value
            )
        elif isinstance(field_value, dict):
            field_value = field_value.get("text", str(field_value))
        if str(field_value).strip() == bugid:
            matched.append(record)
    # 精确匹配无结果时尝试后缀模糊匹配
    if not matched:
        for record in all_records:
            fields = record.get("fields", {})
            field_value = str(fields.get(bugid_field, "")).strip()
            if field_value.endswith(bugid):
                matched.append(record)
    logger.info("查找 bugid=%s: 匹配 %d 条记录", bugid, len(matched))
    return matched


def poll_bitable_for_result(bugid: str, poll_interval: int = None,
                            max_wait: int = None, cancel_check=None) -> Optional[dict]:
    """轮询多维表格，等待指定 bugid 的分析结果出现

    :param bugid: Jira bug ID
    :param poll_interval: 轮询间隔秒数（默认从配置读取）
    :param max_wait: 最大等待秒数（默认使用 ai_log_api.timeout）
    :return: 匹配的记录（含 fields），超时返回 None
    """
    cfg = _get_bitable_cfg()
    poll_interval = poll_interval or int(cfg.get("poll_interval", 30))
    if max_wait is None:
        max_wait = int(load_config().get("ai_log_api", {}).get("timeout", 900))
    waited = 0
    logger.info("开始轮询飞书表格: bugid=%s, 间隔=%ds, 最大=%ds", bugid, poll_interval, max_wait)
    while waited < max_wait:
        if cancel_check and cancel_check():
            logger.info("飞书表格轮询收到取消信号，已等待 %ds", waited)
            return None
        try:
            record = find_record_by_bugid(bugid)
            if record:
                fields = record.get("fields", {})
                logger.info("飞书表格中找到 bugid=%s 的结果，已等待 %ds", bugid, waited)
                return fields
        except Exception as e:
            logger.warning("轮询飞书表格请求失败（%ds）: %s", waited, e)
        if _cancellable_sleep(poll_interval, cancel_check):
            logger.info("飞书表格轮询收到取消信号（sleep期间），已等待 %ds", waited)
            return None
        waited += poll_interval
        logger.info("轮询飞书表格: bugid=%s, 已等待 %ds/%ds", bugid, waited, max_wait)
    logger.warning("飞书表格轮询超时（%ds），bugid=%s 未找到结果", max_wait, bugid)
    return None


def extract_report_from_bitable(fields: dict) -> str:
    """从多维表格记录中提取分析报告内容

    自动识别 report_field 配置对应的字段，兼容富文本、纯文本和 URL 类型字段。
    URL 类型字段（type=15）返回链接地址，文本类型返回字段内容。

    :param fields: 记录中的 fields 字典
    :return: 报告文本内容或链接 URL
    """
    cfg = _get_bitable_cfg()
    report_field = cfg.get("report_field", "report")
    value = fields.get(report_field)
    if not value:
        # 尝试查找包含“报告”或“report”关键词的字段
        for key, val in fields.items():
            if any(kw in key.lower() for kw in ("报告", "分析", "report", "result", "content", "链接")):
                value = val
                report_field = key
                break
    if not value:
        available = list(fields.keys())
        raise ValueError(f"多维表格记录中未找到报告字段 '{report_field}'，可用字段: {available}")
    # 解析飞书字段值（URL 类型字段为 {"link": url, "text": text}）
    if isinstance(value, dict) and "link" in value:
        # URL 类型字段：提取链接地址
        text = value["link"]
    elif isinstance(value, list):
        text = "".join(
            item.get("text", str(item)) if isinstance(item, dict) else str(item)
            for item in value
        )
    elif isinstance(value, dict):
        text = value.get("text", str(value))
    else:
        text = str(value)
    logger.info("从飞书表格提取报告: 字段=%s, 长度=%d", report_field, len(text))
    return text


# ============ 飞书文档 API（docx/v1）============


def _extract_elements_text(elements: list) -> str:
    """从飞书文档 element 列表中提取文本，支持样式（加粗/斜体/代码/链接/行内图片）"""
    parts = []
    for elem in (elements or []):
        text_run = elem.get("text_run")
        if text_run:
            text = text_run.get("content", "")
            style = text_run.get("text_element_style", {})
            # 链接
            link = style.get("link", {})
            if link and link.get("url"):
                url = link["url"]
                text = f"[{text}]({url})"
            # 行内代码
            if style.get("inline_code"):
                text = f"`{text}`"
            # 加粗
            if style.get("bold"):
                text = f"**{text}**"
            # 斜体
            if style.get("italic"):
                text = f"*{text}*"
            # 删除线
            if style.get("strikethrough"):
                text = f"~~{text}~~"
            parts.append(text)
        mention = elem.get("mention_doc")
        if mention:
            parts.append(mention.get("title", ""))
        # 行内图片元素
        img = elem.get("image")
        if img:
            token = img.get("token", "")
            if token:
                parts.append(f"![图片]({token})")
    return "".join(parts)


def _download_feishu_image(file_token: str, bugid: str = "") -> str:
    """下载飞书文档中的图片到本地 assets 目录

    :param file_token: 图片文件 token
    :param bugid: 用于分目录存储
    :return: 前端可访问的 URL 路径，失败返回空串
    """
    import os as _os
    assets_dir = _os.path.join(_os.path.dirname(_os.path.dirname(
        _os.path.dirname(_os.path.abspath(__file__)))), "docs", "assets")
    if bugid:
        assets_dir = _os.path.join(assets_dir, bugid)
    _os.makedirs(assets_dir, exist_ok=True)

    url = f"{_FEISHU_API}/drive/v1/medias/{file_token}/download"
    headers = {"Authorization": f"Bearer {_get_doc_token()}"}
    try:
        resp = httpx.get(url, headers=headers, timeout=30, follow_redirects=True, verify=False)
        if resp.status_code != 200:
            logger.warning("图片下载失败: token=%s, status=%d", file_token, resp.status_code)
            return ""
        # 根据内容类型确定扩展名
        ct = resp.headers.get("content-type", "")
        ext = ".png"
        if "jpeg" in ct or "jpg" in ct:
            ext = ".jpg"
        elif "gif" in ct:
            ext = ".gif"
        elif "webp" in ct:
            ext = ".webp"
        elif "svg" in ct:
            ext = ".svg"
        filename = f"{file_token}{ext}"
        filepath = _os.path.join(assets_dir, filename)
        with open(filepath, "wb") as f:
            f.write(resp.content)
        logger.info("图片已下载: %s (%d bytes)", filepath, len(resp.content))
        return f"/api/doc-images/{bugid}/{filename}" if bugid else f"/api/doc-images/{filename}"
    except Exception as e:
        logger.warning("图片下载异常: token=%s, error=%s", file_token, e)
        return ""


def _fetch_sheet_content(spreadsheet_token: str) -> str:
    """通过 Sheets API 读取电子表格数据并转为 Markdown 表格

    :return: Markdown 表格文本，失败或无数据返回空串
    """
    headers = {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}
    # 获取子表列表
    meta_url = f"{_FEISHU_API}/sheets/v2/spreadsheets/{spreadsheet_token}/metainfo"
    try:
        r = httpx.get(meta_url, headers=headers, timeout=15, verify=False)
        d = r.json()
        if d.get("code") != 0:
            logger.debug("表格元数据获取失败: code=%s, msg=%s", d.get("code"), d.get("msg", ""))
            return ""
    except Exception as e:
        logger.debug("表格元数据请求异常: %s", e)
        return ""

    sheets_info = d.get("data", {}).get("sheets", [])
    if not sheets_info:
        return ""

    md_parts = []
    for sheet in sheets_info[:3]:  # 最多渲染 3 个子表
        sheet_id = sheet.get("sheetId", "")
        title = sheet.get("title", "Sheet1")
        # 读取单元格数据
        val_url = f"{_FEISHU_API}/sheets/v2/spreadsheets/{spreadsheet_token}/values"
        params = {"range": f"{sheet_id}", "valueRenderOption": "ToString"}
        try:
            r2 = httpx.get(val_url, headers=headers, params=params, timeout=15, verify=False)
            d2 = r2.json()
            if d2.get("code") != 0:
                continue
        except Exception:
            continue

        values = d2.get("data", {}).get("valueRange", {}).get("values", [])
        if not values:
            md_parts.append(f"> 📊 **{title}**（空表格）")
            continue

        # 转为 markdown 表格
        rows = []
        for row in values:
            cells = [str(c) if c is not None else "" for c in row]
            rows.append(cells)
        if not rows:
            md_parts.append(f"> 📊 **{title}**（空表格）")
            continue
        # 表头 + 分隔线 + 数据行
        header = "| " + " | ".join(rows[0]) + " |"
        sep = "| " + " | ".join("---" for _ in rows[0]) + " |"
        body = "\n".join("| " + " | ".join(row) + " |" for row in rows[1:])
        table_md = f"**{title}**\n\n{header}\n{sep}\n{body}" if body else f"**{title}**\n\n{header}\n{sep}"
        md_parts.append(table_md)

    return "\n\n".join(md_parts)


def _block_to_markdown(block: dict, bugid: str = "", feishu_domain: str = "feishu.cn") -> str:
    """将单个飞书文档 block 转为 Markdown 文本行

    :param bugid: 用于图片下载分目录存储
    :param feishu_domain: 飞书域名，用于电子表格等链接生成
    """
    bt = block.get("block_type", 0)
    # block_type=27 图片块：下载图片并返回 markdown 图片语法
    if bt == 27:
        img = block.get("image", {})
        token = img.get("token", "")
        if not token:
            return ""
        img_url = _download_feishu_image(token, bugid) if bugid else ""
        if img_url:
            return f"![图片]({img_url})"
        return f"![图片](https://open.feishu.cn/open-apis/drive/v1/medias/{token}/download)"
    # block_type=40 插件组件：不可通过 API 提取，跳过
    if bt == 40:
        return ""
    # block_type → 内容键名映射（与飞书 API 实际字段一致）
    type_keys = {
        1: "page", 2: "text", 3: "heading1", 4: "heading2", 5: "heading3",
        6: "heading4", 7: "heading5", 8: "heading6", 9: "heading7",
        10: "heading8", 11: "heading9",
        12: "bullet", 13: "ordered", 14: "code", 15: "quote",
        17: "callout", 30: "sheet",
    }
    key = type_keys.get(bt)
    if not key or key not in block:
        return ""
    content = block[key]
    text = _extract_elements_text(content.get("elements", []))
    # heading1 → #, heading2 → ##, ...
    if 3 <= bt <= 11:
        level = bt - 2
        return f"{'#' * level} {text}"
    if bt == 12:
        return f"- {text}"
    if bt == 13:
        return f"1. {text}"
    if bt == 14:
        lang = content.get("style", {}).get("language", "") or content.get("language", "")
        return f"```{lang}\n{text}\n```"
    if bt == 15:
        return f"> {text}"
    if bt == 17:
        # callout 块：带 emoji 前缀的引用
        emoji = content.get("emoji_id", "")
        prefix = f"{emoji} " if emoji else ""
        return f"> {prefix}{text}"
    if bt == 30:
        # 嵌入式电子表格：尝试读取数据并内联渲染为 Markdown 表格
        token = content.get("token", "")
        if token:
            sheet_md = _fetch_sheet_content(token)
            if sheet_md:
                return sheet_md
        # 回退：无权限或无数据时显示占位提示
        title = content.get("title", "电子表格")
        return f"> 📊 **{title}**（内嵌电子表格，内容为空或暂无权限读取）"
    if bt == 20:
        return "---"
    return text


def fetch_docx_as_markdown(document_id: str, bugid: str = "", feishu_domain: str = "") -> str:
    """通过飞书 Open API 获取 docx 文档内容并转为 Markdown

    需要应用权限: docx:document 或 docx:document:readonly
    :param document_id: 文档 ID（从 URL /docx/xxx 中提取）
    :param bugid: 用于图片分目录存储和去重标识
    :param feishu_domain: 飞书域名，用于电子表格链接生成；为空则从配置读取
    :return: Markdown 格式文档内容
    """
    # 确定飞书域名
    if not feishu_domain:
        cfg = _get_bitable_cfg()
        feishu_domain = cfg.get("domain", "feishu.cn")
    url = f"{_FEISHU_API}/docx/v1/documents/{document_id}/blocks"
    params = {"page_size": 500, "document_revision_id": -1}
    headers = {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}
    all_blocks = _paginate_get(url, headers, params, "获取飞书文档失败", retry_on_token_expire=True)
    # 跳过第一个 page 块（文档标题），其余转 Markdown；去除连续重复标题
    md_lines = []
    prev_line = ""
    for block in all_blocks:
        line = _block_to_markdown(block, bugid=bugid, feishu_domain=feishu_domain)
        if line:
            # 去重：连续完全相同的行只保留一条
            if line != prev_line:
                md_lines.append(line)
            prev_line = line
    md_text = "\n\n".join(md_lines)
    # 统计图片数量
    img_count = md_text.count("![图片]")
    logger.info("飞书文档获取成功: doc_id=%s, blocks=%d, 长度=%d, 图片=%d",
                document_id, len(all_blocks), len(md_text), img_count)
    return md_text


def extract_doc_id_from_url(url: str) -> str:
    """从飞书文档 URL 中提取 document_id

    支持格式: /docx/xxx, /wiki/xxx, /docs/xxx
    :return: document_id 字符串，无法提取返回空串
    """
    import re as _re
    match = _re.search(r"/(?:docx|wiki|docs)/([A-Za-z0-9]+)", url)
    return match.group(1) if match else ""


def extract_domain_from_url(url: str) -> str:
    """从飞书 URL 中提取域名

    :return: 域名字符串，无法提取返回默认域名
    """
    import re as _re
    match = _re.search(r"https?://([^/]+\.feishu\.cn)", url)
    if match:
        return match.group(1)
    # 回退：从配置中读取
    cfg = _get_bitable_cfg()
    return cfg.get("domain", "feishu.cn")


# ============ 飞书文档创建（docx/v1）============


def _parse_md_text_elements(text: str) -> list:
    """将文本中的 **bold** 标记解析为飞书 text_element 列表"""
    import re as _re
    elements = []
    pattern = _re.compile(r'\*\*(.+?)\*\*')
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            elements.append({"text_run": {"content": text[pos:m.start()], "text_element_style": {}}})
        elements.append({"text_run": {"content": m.group(1),
                                      "text_element_style": {"bold": True}}})
        pos = m.end()
    if pos < len(text):
        elements.append({"text_run": {"content": text[pos:], "text_element_style": {}}})
    return elements if elements else [{"text_run": {"content": text, "text_element_style": {}}}] 


def _md_to_feishu_blocks(md: str) -> list:
    """将 Markdown 内容转为飞书文档 block 列表（支持标题/加粗/列表/段落）"""
    import re as _re
    blocks = []
    lines = md.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        # 标题 (# ## ###)
        hm = _re.match(r'^(#{1,6})\s+(.+)', stripped)
        if hm:
            heading_level = len(hm.group(1))  # # → 1, ## → 2, ### → 3...
            block_type = heading_level + 2  # heading1 → 3, heading2 → 4, heading3 → 5...
            blocks.append({"block_type": block_type,
                           f"heading{heading_level}": {"elements": _parse_md_text_elements(hm.group(2)), "style": {}}})
            i += 1
            continue
        # 列表项 (- * •)
        lm = _re.match(r'^[-*•]\s+(.+)', stripped)
        if lm:
            bullets = []
            while i < len(lines):
                s = lines[i].strip()
                bm = _re.match(r'^[-*•]\s+(.+)', s)
                if not bm:
                    break
                bullets.append({"block_type": 12,
                                "bullet": {"elements": _parse_md_text_elements(bm.group(1)), "style": {}}})
                i += 1
            blocks.extend(bullets)
            continue
        # 分隔线
        if _re.match(r'^---+$', stripped):
            blocks.append({"block_type": 22, "divider": {}})
            i += 1
            continue
        # 跳过 Markdown 表格分隔行（如 |--------|----------|）
        if _re.match(r'^\|[-|:\s]+\|$', stripped):
            i += 1
            continue
        # 普通段落
        blocks.append({"block_type": 2, "text": {"elements": _parse_md_text_elements(stripped), "style": {}}})
        i += 1
    return blocks


def _transfer_owner_from_config(token: str, doc_type: str, doc_token: str) -> bool:
    """按配置把云文档/文件所有者转给指定用户。

    配置项（feishu_bitable）：
      owner_transfer_member_id: 目标用户邮箱/open_id/userid；为空则跳过
      owner_transfer_member_type: email/openid/userid，默认 email
      owner_transfer_remove_old_owner: 是否移除旧所有者，默认 false
    """
    cfg = _get_bitable_cfg()
    member_id = str(cfg.get("owner_transfer_member_id", "") or "").strip()
    if not member_id or not doc_token:
        return False
    member_type = str(cfg.get("owner_transfer_member_type", "email") or "email").strip()
    remove_old = bool(cfg.get("owner_transfer_remove_old_owner", False))
    url = f"{_FEISHU_API}/drive/v1/permissions/{doc_token}/members/transfer_owner"
    try:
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
        if resp.status_code == 200 and data.get("code") == 0:
            logger.info("云文档所有者转移成功: type=%s, token=%s..., member=%s",
                        doc_type, doc_token[:12], member_id)
            return True
        logger.warning("云文档所有者转移失败: type=%s, token=%s..., status=%s, code=%s, msg=%s",
                       doc_type, doc_token[:12], resp.status_code, data.get("code"), data.get("msg"))
    except Exception as e:
        logger.warning("云文档所有者转移异常: type=%s, token=%s..., %s",
                       doc_type, doc_token[:12], e)
    return False


def create_docx_document(title: str, md_content: str, folder_token: str = "") -> dict:
    """创建飞书在线文档并将 Markdown 内容写入

    需要应用权限: docx:document, drive:drive
    :param title: 文档标题
    :param md_content: Markdown 格式文档内容
    :param folder_token: 可选，指定文档所在的飞书文件夹 token
    :return: {"document_id": str, "url": str}，失败返回 {"document_id": "", "url": ""}
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 doc token，跳过在线文档创建")
        return {"document_id": "", "url": ""}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    # 1. 创建空文档（可指定文件夹，默认读取配置 drive_folder）
    url = f"{_FEISHU_API}/docx/v1/documents"
    body = {"title": title}
    cfg = _get_bitable_cfg()
    target_folder = folder_token or cfg.get("drive_folder", "") or ""
    if target_folder:
        body["folder_token"] = target_folder
    try:
        resp = httpx.post(url, headers=headers, json=body, timeout=15, verify=False)
        # token 过期时自动刷新重试一次
        if resp.status_code in (401, 400):
            try:
                err_data = resp.json()
                err_code = err_data.get("code", 0)
            except Exception:
                err_code = 0
            # 99991677 = token 过期，直接重试
            if err_code == 99991677 and _refresh_user_token():
                headers["Authorization"] = f"Bearer {_get_doc_token()}"
                resp = httpx.post(url, headers=headers, json=body, timeout=15, verify=False)
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        try:
            err_body = e.response.json()
            err_code = err_body.get("code")
            err_msg = err_body.get("msg", "")
            logger.error("创建飞书文档 HTTP 错误: status=%s, code=%s, msg=%s", e.response.status_code, err_code, err_msg)
            if err_code == 99991679:
                raise ValueError(f"创建飞书文档失败: token 缺少 docx:document 权限，请检查应用权限配置 (code=99991679)")
            raise ValueError(f"创建飞书文档失败: {err_msg} (code={err_code}, status={e.response.status_code})")
        except ValueError:
            raise
    data = resp.json()
    if data.get("code") != 0:
        raise ValueError(f"创建飞书文档失败: {data.get('msg')} (code={data.get('code')})")
    doc = data.get("data", {}).get("document", {})
    doc_id = doc.get("document_id", "")
    logger.info("飞书文档创建成功: doc_id=%s, title=%s", doc_id, title)
    # 2. 将 Markdown 转为飞书 blocks 并批量添加（每批最多50个）
    blocks = _md_to_feishu_blocks(md_content)
    if blocks:
        add_url = f"{_FEISHU_API}/docx/v1/documents/{doc_id}/blocks/{doc_id}/children"
        for start in range(0, len(blocks), 50):
            batch = blocks[start:start + 50]
            payload = {"children": batch, "index": -1}
            r = httpx.post(add_url, headers=headers, json=payload, timeout=30, verify=False)
            r.raise_for_status()
            rd = r.json()
            if rd.get("code") in (99991677, 99991672, 99991668):
                token = _get_doc_token()
                headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                r = httpx.post(add_url, headers=headers, json=payload, timeout=30, verify=False)
                r.raise_for_status()
                rd = r.json()
            if rd.get("code") != 0:
                logger.warning("添加文档块失败(批次%d): %s (code=%s)",
                               start // 50 + 1, rd.get("msg"), rd.get("code"))
    # 内容写完后转移所有者，避免转移后应用失去写权限
    _transfer_owner_from_config(_get_doc_token(), "docx", doc_id)
    # 3. 构建文档 URL
    cfg = _get_bitable_cfg()
    domain = cfg.get("domain", "feishu.cn")
    doc_url = f"https://{domain}/docx/{doc_id}"
    logger.info("在线文档 URL: %s", doc_url)
    return {"document_id": doc_id, "url": doc_url}


# user_access_token 失效/鉴权类错误码：命中后强制刷新 token 并重试一次
_DOC_AUTH_ERR_CODES = (99991661, 99991663, 99991668, 99991672, 99991677, 20001)


def _doc_auth_headers() -> dict:
    """重新获取 doc token 并构造请求头（token 刷新后使用）"""
    return {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}


def _doc_api_code(resp) -> int:
    """解析飞书 API 响应体中的错误码，解析失败返回 -1"""
    try:
        return resp.json().get("code", -1)
    except Exception:
        return -1


def _is_doc_auth_error(resp) -> bool:
    """判断响应是否为鉴权类错误（HTTP 401/403 或 token 失效类错误码）"""
    return resp.status_code in (401, 403) or _doc_api_code(resp) in _DOC_AUTH_ERR_CODES


def _count_doc_children(document_id: str, headers: dict, list_url: str) -> int:
    """分页统计文档现有子块数量，API 异常时返回 -1"""
    child_count = 0
    page_token = ""
    while True:
        params = {"page_size": 500, "document_revision_id": -1}
        if page_token:
            params["page_token"] = page_token
        resp = httpx.get(list_url, headers=headers, params=params, timeout=30, verify=False)
        # 鉴权类错误：强制刷新 token 后重试一次
        if _is_doc_auth_error(resp):
            logger.warning("获取文档子块遇鉴权错误(document_id=%s, status=%s, code=%s)，强制刷新 token 重试",
                           document_id, resp.status_code, _doc_api_code(resp))
            if _refresh_user_token(force=True):
                headers.update(_doc_auth_headers())
                resp = httpx.get(list_url, headers=headers, params=params, timeout=30, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            logger.error("获取文档子块失败: document_id=%s, %s (code=%s)",
                         document_id, data.get("msg"), data.get("code"))
            return -1
        items = data.get("data", {}).get("items", [])
        child_count += len(items)
        if not data.get("data", {}).get("has_more", False):
            return child_count
        page_token = data.get("data", {}).get("page_token", "")


def _delete_doc_children(document_id: str, headers: dict, child_count: int) -> bool:
    """分块清空文档所有子块：每轮删除区间 [0, min(剩余块数, 500))（end_index 排他），
    删除后索引前移，循环直到子块数为 0；最多10轮，轮间退避递增。
    只有确认剩余为 0 才返回 True，从根本上保证无旧内容残留。

    :return: 确认全部清除（剩余0）返回 True，10轮后仍有残留返回 False
    """
    import json as _json
    del_url = f"{_FEISHU_API}/docx/v1/documents/{document_id}/blocks/{document_id}/children/batch_delete"
    list_url = f"{_FEISHU_API}/docx/v1/documents/{document_id}/blocks/{document_id}/children"
    remaining = child_count
    backoff = 0.5
    for round_no in range(1, 11):
        # 已确认清空：无需再删除
        if remaining <= 0:
            logger.info("文档子块已清空: document_id=%s, 第%d轮前确认剩余0 (原 %d 块)", document_id, round_no, child_count)
            return True
        # 本轮删除前 min(剩余, 500) 个块（删除后索引前移，下轮仍从0开始）
        batch_size = min(remaining, 500)
        try:
            del_body = _json.dumps({"start_index": 0, "end_index": batch_size})
            resp = httpx.request("DELETE", del_url, headers=headers, content=del_body, timeout=30, verify=False)
            # 鉴权类错误：强制刷新 token 后重试一次
            if _is_doc_auth_error(resp):
                logger.warning("删除文档块遇鉴权错误(document_id=%s, 第%d轮, status=%s, code=%s)，强制刷新 token 重试",
                               document_id, round_no, resp.status_code, _doc_api_code(resp))
                if _refresh_user_token(force=True):
                    headers.update(_doc_auth_headers())
                    resp = httpx.request("DELETE", del_url, headers=headers, content=del_body, timeout=30, verify=False)
            resp.raise_for_status()
            rd = resp.json()
            if rd.get("code") != 0:
                logger.warning("删除旧文档块API返回异常: document_id=%s, 第%d轮, 本轮删除%d块, 剩余%d块, %s (code=%s)",
                               document_id, round_no, batch_size, remaining, rd.get("msg"), rd.get("code"))
        except Exception as e:
            logger.warning("删除旧文档块异常: document_id=%s, 第%d轮, 剩余%d块, %s",
                           document_id, round_no, remaining, e, exc_info=True)
        time.sleep(backoff)
        backoff = min(backoff * 1.5, 3.0)
        # 重新统计剩余块数（分页计数），统计失败时视为仍有残留继续重试
        try:
            check = _count_doc_children(document_id, headers, list_url)
            remaining = check if check >= 0 else remaining
        except Exception as e:
            logger.warning("复查文档剩余块数异常: document_id=%s, 第%d轮, %s", document_id, round_no, e)
        logger.info("分块清空文档: document_id=%s, 第%d轮, 原有 %d, 剩余 %d", document_id, round_no, child_count, remaining)
        if remaining == 0:
            return True
    logger.error("分块清空文档失败: document_id=%s, 10轮后仍剩余 %d 块 (原 %d 块)，不写入新内容避免新旧混合",
                 document_id, remaining, child_count)
    return False


def _write_doc_blocks(document_id: str, headers: dict, blocks: list) -> bool:
    """分批写入文档块（每批50个），全部批次成功返回 True"""
    add_url = f"{_FEISHU_API}/docx/v1/documents/{document_id}/blocks/{document_id}/children"
    total_batches = (len(blocks) + 49) // 50
    write_success = 0
    for start in range(0, len(blocks), 50):
        batch_no = start // 50 + 1
        batch = blocks[start:start + 50]
        payload = {"children": batch, "index": -1}
        try:
            r = httpx.post(add_url, headers=headers, json=payload, timeout=30, verify=False)
            # 鉴权类错误：强制刷新 token 后重试一次
            if _is_doc_auth_error(r):
                logger.warning("写入文档块遇鉴权错误(document_id=%s, 批次%d/%d, status=%s, code=%s)，强制刷新 token 重试",
                               document_id, batch_no, total_batches, r.status_code, _doc_api_code(r))
                if _refresh_user_token(force=True):
                    headers.update(_doc_auth_headers())
                    r = httpx.post(add_url, headers=headers, json=payload, timeout=30, verify=False)
            r.raise_for_status()
            rd = r.json()
            if rd.get("code") == 0:
                write_success += 1
            else:
                logger.warning("添加文档块失败(document_id=%s, 批次%d/%d): %s (code=%s)",
                               document_id, batch_no, total_batches, rd.get("msg"), rd.get("code"))
        except Exception as e:
            logger.warning("添加文档块异常(document_id=%s, 批次%d/%d): %s", document_id, batch_no, total_batches, e)
    if write_success < total_batches:
        logger.error("文档写入不完整: document_id=%s, %d/%d 批次成功", document_id, write_success, total_batches)
        return False
    return True


# 按 document_id 粒度的文档写锁：防止后台播报线程与 HTTP 接口并发写同一文档时，
# “统计→清空→写入→校验”流程交错导致内容翻倍/残留；dict 本身由 _doc_write_locks_guard 保护。
_doc_write_locks: Dict[str, threading.Lock] = {}
_doc_write_locks_guard = threading.Lock()


def _get_doc_write_lock(document_id: str) -> threading.Lock:
    """获取（或惰性创建）指定 document_id 的写锁，保证同一文档的覆盖操作串行化。"""
    with _doc_write_locks_guard:
        lock = _doc_write_locks.get(document_id)
        if lock is None:
            lock = threading.Lock()
            _doc_write_locks[document_id] = lock
        return lock


def update_docx_content(document_id: str, md_content: str) -> bool:
    """更新已有飞书文档的内容：清除旧内容并写入新内容（保持文档链接不变）

    :param document_id: 文档 ID
    :param md_content: 新的 Markdown 内容
    :return: 成功返回 True，失败返回 False
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 doc token，跳过文档更新: document_id=%s", document_id)
        return False
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    list_url = f"{_FEISHU_API}/docx/v1/documents/{document_id}/blocks/{document_id}/children"
    # 按 document_id 加写锁：保证“统计→清空→写入→校验”对同一文档串行执行，
    # 避免后台播报线程与 HTTP 接口并发写同一文档导致内容翻倍/残留
    with _get_doc_write_lock(document_id):
        # 1. 获取现有子块数量（API无 total 字段，需分页计数）
        try:
            child_count = _count_doc_children(document_id, headers, list_url)
        except Exception as e:
            logger.warning("获取文档子块异常: document_id=%s, %s", document_id, e)
            return False
        if child_count < 0:
            return False
        # 2. 分块清空所有现有子块（仅确认剩余0才继续；失败则不写入新内容，避免新旧混合）
        if child_count > 0 and not _delete_doc_children(document_id, headers, child_count):
            logger.error("无法清空旧文档内容，中止更新以避免内容叠加: document_id=%s, 原有 %d 块", document_id, child_count)
            return False
        # 3. 写入新内容
        blocks = _md_to_feishu_blocks(md_content)
        if not blocks:
            logger.warning("文档内容为空，跳过写入: document_id=%s", document_id)
            return True
        if not _write_doc_blocks(document_id, headers, blocks):
            return False
        # 4. 写入后校验：重新统计子块数，应与本次写入块数一致，不一致则视为残留/丢失
        try:
            final_count = _count_doc_children(document_id, headers, list_url)
        except Exception as e:
            logger.warning("写入后校验统计子块异常: document_id=%s, %s", document_id, e)
            final_count = -1
        if final_count != len(blocks):
            logger.error("文档写入校验不通过: document_id=%s, 期望 %d 块, 实际 %d 块", document_id, len(blocks), final_count)
            return False
        logger.info("文档内容更新完成并校验通过: doc_id=%s, %d 个块", document_id, len(blocks))
        return True


def create_folder(name: str, parent_folder_token: str) -> dict:
    """在飞书云端文件夹下创建子文件夹

    需要应用权限: drive:drive
    :param name: 文件夹名称
    :param parent_folder_token: 父文件夹 token
    :return: {"token": str, "url": str}，失败返回空值
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，无法创建文件夹")
        return {"token": "", "url": ""}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    url = f"{_FEISHU_API}/drive/v1/files/create_folder"
    body = {"name": name, "folder_token": parent_folder_token}
    try:
        resp = httpx.post(url, headers=headers, json=body, timeout=15, verify=False)
        # token 过期时自动刷新重试一次
        if resp.status_code in (401, 400):
            try:
                err_data = resp.json()
                err_code = err_data.get("code", 0)
            except Exception:
                err_code = 0
            if err_code == 99991677 and _refresh_user_token():
                headers["Authorization"] = f"Bearer {_get_doc_token()}"
                resp = httpx.post(url, headers=headers, json=body, timeout=15, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            logger.error("创建文件夹失败: %s (code=%s)", data.get("msg"), data.get("code"))
            return {"token": "", "url": ""}
        folder_token = data.get("data", {}).get("token", "")
        cfg = _get_bitable_cfg()
        domain = cfg.get("domain", "feishu.cn")
        folder_url = f"https://{domain}/drive/folder/{folder_token}"
        logger.info("文件夹创建成功: %s -> %s", name, folder_url)
        return {"token": folder_token, "url": folder_url}
    except Exception as e:
        logger.warning("创建文件夹异常: %s", e)
        return {"token": "", "url": ""}


def delete_drive_file(file_token: str, file_type: str = "docx") -> bool:
    """删除飞书云盘文件/文档

    :param file_token: 文件 token
    :param file_type: 文件类型（docx/file/folder）
    :return: 是否删除成功
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，无法删除云盘文件: %s", file_token)
        return False
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{_FEISHU_API}/drive/v1/files/{file_token}"
    try:
        resp = httpx.delete(url, headers=headers, params={"type": file_type}, timeout=15, verify=False)
        # 403 权限不足：切换到 user_access_token 重试
        if resp.status_code == 403:
            ut = get_user_access_token()
            if ut:
                resp = httpx.delete(url, headers={"Authorization": f"Bearer {ut}"}, params={"type": file_type}, timeout=15, verify=False)
        # token 过期/无效：刷新后重试
        if resp.status_code in (401, 400) and _is_doc_auth_error(resp):
            if _refresh_user_token(force=True):
                retry_token = get_user_access_token() or _get_doc_token()
                resp = httpx.delete(url, headers={"Authorization": f"Bearer {retry_token}"}, params={"type": file_type}, timeout=15, verify=False)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            logger.warning("删除文件失败: file_token=%s, type=%s, %s (code=%s)",
                           file_token, file_type, data.get("msg"), data.get("code"))
            return False
        logger.info("文件已删除: file_token=%s, type=%s", file_token, file_type)
        return True
    except Exception as e:
        logger.warning("删除文件异常: file_token=%s, type=%s, %s", file_token, file_type, e)
        return False


def list_folder_files(folder_token: str, recursive: bool = False,
                      deadline_seconds: int = 120) -> list:
    """列出飞书云端文件夹下的文件列表

    需要应用权限: drive:drive
    :param folder_token: 文件夹 token
    :param recursive: 是否递归扫描子文件夹
    :param deadline_seconds: 整个查询的总时限，防止分页异常时无限循环
    :return: [{"token": str, "name": str, "type": str, "created_time": str, "url": str, "folder": str}]
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，无法列出文件夹内容")
        return []
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{_FEISHU_API}/drive/v1/files"
    cfg = _get_bitable_cfg()
    domain = cfg.get("domain", "feishu.cn")
    files = []
    sub_folders = []
    page_token = ""
    import time as _t
    started = _t.time()
    # 各重试计数器：按页重置，避免分页过程中累加后提前耗尽重试额度
    auth_attempts = 0  # 认证重试次数，最多 2 次（403→user_token, 401→refresh）
    server_retry = 0  # 服务端 500 重试次数，最多 3 次
    timeout_retries = 0  # 超时重试次数
    page_count = 0  # 已请求页数
    max_pages = 100  # 分页上限，防止 page_token 异常导致死循环
    while True:
        if _t.time() - started > deadline_seconds:
            logger.warning("列出文件夹文件超时（超过 %ds 总时限）: folder=%s, 已取 %d 个",
                           deadline_seconds, folder_token[:12], len(files))
            break
        if page_count >= max_pages:
            logger.warning("列出文件夹文件达分页上限 %d: folder=%s, 已取 %d 个",
                           max_pages, folder_token[:12], len(files))
            break
        page_count += 1
        params = {"folder_token": folder_token, "page_size": 200}
        if page_token:
            params["page_token"] = page_token
        try:
            resp = httpx.get(url, headers=headers, params=params, timeout=30, verify=False)
            # 服务端 5xx 错误：等待后重试，最多 3 次
            if resp.status_code >= 500 and server_retry < 3:
                server_retry += 1
                _t.sleep(2 * server_retry)  # 递增等待：2s/4s/6s
                page_token = ""  # 重置分页
                continue
            # 403 权限不足：仅在确实拿到 user token 时才切换，否则直接放弃，
            # 避免反复调用 get_user_access_token() 触发阻塞式刷新
            if resp.status_code == 403:
                if auth_attempts >= 2:
                    logger.warning("列出文件夹文件权限不足（已重试）: folder=%s", folder_token[:12])
                    break
                auth_attempts += 1
                ut = get_user_access_token()
                if ut:
                    headers = {"Authorization": f"Bearer {ut}"}
                    page_token = ""  # 重置分页，重新开始
                    continue
                logger.warning("列出文件夹文件权限不足且无 user token: folder=%s", folder_token[:12])
                break
            # token 过期/无效：刷新后重试；刷新失败则直接放弃，不再落到底部抛异常
            if resp.status_code in (401, 400):
                if auth_attempts >= 2:
                    logger.warning("列出文件夹文件认证失败（已重试）: folder=%s", folder_token[:12])
                    break
                auth_attempts += 1
                if _refresh_user_token(force=True):
                    headers = {"Authorization": f"Bearer {get_user_access_token()}"}
                    page_token = ""  # 重置分页
                    continue
                # 刷新失败：改用 tenant token 重试一次，仍失败则放弃
                headers = {"Authorization": f"Bearer {_get_doc_token()}"}
                page_token = ""
                continue
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 0:
                logger.error("列出文件夹文件失败: %s (code=%s)", data.get("msg"), data.get("code"))
                break
            # 成功请求：重置各类重试计数，避免跨页累加
            server_retry = 0
            timeout_retries = 0
            items = data.get("data", {}).get("files", [])
            for item in items:
                f_token = item.get("token", "")
                f_type = item.get("type", "")
                f_name = item.get("name", "")
                created = item.get("created_time", "")
                if f_type == "docx":
                    f_url = f"https://{domain}/docx/{f_token}"
                elif f_type == "file":
                    f_url = f"https://{domain}/file/{f_token}"
                else:
                    f_url = f"https://{domain}/file/{f_token}"
                files.append({"token": f_token, "name": f_name, "type": f_type,
                              "created_time": created, "url": f_url, "folder": ""})
                if recursive and f_type == "folder":
                    sub_folders.append((f_token, f_name))
            if not data.get("data", {}).get("has_more", False):
                break
            next_token = (data.get("data", {}).get("next_page_token")
                          or data.get("data", {}).get("page_token")
                          or "")
            if not next_token or next_token == page_token:
                # page_token 缺失或未推进：视为分页结束，避免死循环
                logger.warning("列出文件夹文件分页标记异常，终止: folder=%s", folder_token[:12])
                break
            page_token = next_token
        except httpx.TimeoutException:
            timeout_retries += 1
            if timeout_retries <= 2:
                _t.sleep(2)
                continue
            logger.warning("列出文件夹文件超时（重试2次仍失败）: folder=%s", folder_token[:12])
            break
        except (httpx.ConnectError, OSError) as e:
            # 网络/DNS 瞬时故障重试
            timeout_retries += 1
            if timeout_retries <= 2:
                _t.sleep(3)
                continue
            logger.warning("列出文件夹文件网络异常（重试2次仍失败）: %s", e)
            break
        except Exception as e:
            logger.warning("列出文件夹文件异常: %s", e)
            break
    # 递归扫描子文件夹
    if recursive and sub_folders:
        for sub_token, sub_name in sub_folders:
            sub_files = list_folder_files(sub_token, recursive=True, deadline_seconds=deadline_seconds)
            for sf in sub_files:
                sf["folder"] = f"{sub_name}/{sf.get('folder', '')}".rstrip("/") if sf.get("folder") else sub_name
            files.extend(sub_files)
    return files


def upload_md_to_drive(file_path: str, title: str = "", folder_token: str = "") -> dict:
    """上传本地 Markdown 文件到飞书云盘，返回可访问链接

    需要应用权限: drive:drive
    :param file_path: 本地 md 文件绝对路径
    :param title: 文件名（不含扩展名），默认使用原文件名
    :param folder_token: 可选，指定上传到的飞书文件夹 token
    :return: {"file_token": str, "url": str}，失败返回空值
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，跳过云盘上传")
        return {"file_token": "", "url": ""}

    if not _os.path.isfile(file_path):
        logger.warning("文件不存在: %s", file_path)
        return {"file_token": "", "url": ""}

    file_size = _os.path.getsize(file_path)
    file_name = title or _os.path.basename(file_path)
    if not file_name.endswith(".md"):
        file_name += ".md"

    headers = {"Authorization": f"Bearer {token}"}
    upload_url = f"{_FEISHU_API}/drive/v1/files/upload_all"
    # 读取配置的上传目录（可选），优先使用传入的 folder_token
    cfg = _get_bitable_cfg()
    parent_node = folder_token or cfg.get("drive_folder", "") or ""

    try:
        with open(file_path, "rb") as f:
            files = {"file": (file_name, f, "text/markdown")}
            data = {"file_name": file_name, "size": str(file_size),
                    "parent_type": "explorer", "parent_node": parent_node}
            resp = httpx.post(upload_url, headers=headers, data=data, files=files, timeout=60, verify=False)
            resp.raise_for_status()
            result = resp.json()
            if result.get("code") != 0:
                logger.error("上传文件失败: %s (code=%s)", result.get("msg"), result.get("code"))
                return {"file_token": "", "url": ""}

            file_token = result.get("data", {}).get("file_token", "")
            # 构建文件链接（复用已加载的 cfg）
            domain = cfg.get("domain", "feishu.cn")
            file_url = f"https://{domain}/file/{file_token}"
            logger.info("文件上传成功: %s -> %s", file_name, file_url)
            return {"file_token": file_token, "url": file_url}
    except Exception as e:
        logger.warning("上传文件到云盘失败: %s", e)
        return {"file_token": "", "url": ""}


def upload_file_to_drive(file_path: str, folder_token: str = "", content_type: str = "") -> dict:
    """上传本地文件到飞书云盘，支持任意文件类型

    :param file_path: 本地文件绝对路径
    :param folder_token: 指定上传到的飞书文件夹 token
    :param content_type: MIME 类型，默认根据扩展名推断
    :return: {"file_token": str, "url": str}
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，跳过云盘上传")
        return {"file_token": "", "url": ""}
    if not _os.path.isfile(file_path):
        logger.warning("文件不存在: %s", file_path)
        return {"file_token": "", "url": ""}
    file_size = _os.path.getsize(file_path)
    file_name = _os.path.basename(file_path)
    ext = _os.path.splitext(file_name)[1].lower()
    mime_map = {".csv": "text/csv", ".md": "text/markdown", ".txt": "text/plain",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
    if not content_type:
        content_type = mime_map.get(ext, "application/octet-stream")
    parent_node = folder_token or ""
    headers = {"Authorization": f"Bearer {token}"}
    upload_url = f"{_FEISHU_API}/drive/v1/files/upload_all"
    try:
        with open(file_path, "rb") as f:
            files = {"file": (file_name, f, content_type)}
            data = {"file_name": file_name, "size": str(file_size),
                    "parent_type": "explorer", "parent_node": parent_node}
            resp = httpx.post(upload_url, headers=headers, data=data, files=files, timeout=60, verify=False)
        # 403 权限不足：切换到 user_access_token 重试
        if resp.status_code == 403:
            ut = get_user_access_token()
            if ut:
                with open(file_path, "rb") as f:
                    files = {"file": (file_name, f, content_type)}
                    resp = httpx.post(upload_url, headers={"Authorization": f"Bearer {ut}"}, data=data, files=files, timeout=60, verify=False)
        # token 过期/无效：刷新后重试
        if resp.status_code in (401, 400):
            try:
                err_code = resp.json().get("code", 0)
            except Exception:
                err_code = 0
            if err_code in (99991677, 99991668, 1061004):
                _refresh_user_token(force=True)
                retry_token = get_user_access_token() or _get_doc_token()
                with open(file_path, "rb") as f2:
                    files2 = {"file": (file_name, f2, content_type)}
                    resp = httpx.post(upload_url, headers={"Authorization": f"Bearer {retry_token}"}, data=data, files=files2, timeout=60, verify=False)
        resp.raise_for_status()
        result = resp.json()
        if result.get("code") != 0:
            logger.error("上传文件失败: %s (code=%s)", result.get("msg"), result.get("code"))
            return {"file_token": "", "url": ""}
        file_token = result.get("data", {}).get("file_token", "")
        # 文件上传完成后按配置转移所有者
        _transfer_owner_from_config(token, "file", file_token)
        cfg = _get_bitable_cfg()
        domain = cfg.get("domain", "feishu.cn")
        file_url = f"https://{domain}/file/{file_token}"
        logger.info("文件上传成功: %s -> %s", file_name, file_url)
        return {"file_token": file_token, "url": file_url}
    except Exception as e:
        logger.warning("上传文件到云盘失败: %s", e)
        return {"file_token": "", "url": ""}


def upload_bitable_attachment(app_token: str, file_path: str, content_type: str = "") -> str:
    """上传文件到多维表格附件字段，返回 file_token

    :param app_token: 多维表格 app_token
    :param file_path: 本地文件绝对路径
    :param content_type: MIME 类型，默认根据扩展名推断
    :return: file_token，失败返回空串
    """
    token = _get_doc_token()
    if not token:
        logger.warning("无可用 token，跳过多维表格附件上传")
        return ""
    if not _os.path.isfile(file_path):
        logger.warning("附件文件不存在: %s", file_path)
        return ""
    file_size = _os.path.getsize(file_path)
    file_name = _os.path.basename(file_path)
    ext = _os.path.splitext(file_name)[1].lower()
    if not content_type:
        mime_map = {".html": "text/html", ".csv": "text/csv", ".txt": "text/plain",
                    ".pdf": "application/pdf", ".zip": "application/zip"}
        content_type = mime_map.get(ext, "application/octet-stream")
    # 使用 Drive media upload API（parent_type=bitable_file）
    url = f"{_FEISHU_API}/drive/v1/medias/upload_all"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with open(file_path, "rb") as f:
            files = {"file": (file_name, f, content_type)}
            data = {"file_name": file_name, "parent_type": "bitable_file",
                    "parent_node": app_token, "size": str(file_size)}
            resp = httpx.post(url, headers=headers, data=data, files=files, timeout=60, verify=False)
        resp.raise_for_status()
        result = resp.json()
        if result.get("code") != 0:
            logger.warning("多维表格附件上传失败: %s (code=%s)", result.get("msg"), result.get("code"))
            return ""
        file_token = result.get("data", {}).get("file_token", "")
        logger.info("多维表格附件上传成功: %s -> %s", file_name, file_token)
        return file_token
    except Exception as e:
        logger.warning("多维表格附件上传异常: %s", e)
        return ""


def upload_json_to_drive(json_data: dict, file_name: str, folder_token: str) -> dict:
    """上传 JSON 数据到飞书云盘文件夹

    :param json_data: 要序列化的字典
    :param file_name: 文件名（不含扩展名）
    :param folder_token: 目标文件夹 token
    :return: {"file_token": str, "url": str}
    """
    import json as _json, tempfile as _tf
    if not folder_token:
        return {"file_token": "", "url": ""}
    full_name = f"{file_name}.json" if not file_name.endswith(".json") else file_name
    tmp_path = _os.path.join(_tf.gettempdir(), full_name)
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            _json.dump(json_data, f, ensure_ascii=False, indent=2)
        result = upload_file_to_drive(tmp_path, folder_token, "application/json")
        return result
    except Exception as e:
        logger.warning("上传 JSON 到云盘失败: %s", e)
        return {"file_token": "", "url": ""}
    finally:
        try:
            _os.remove(tmp_path)
        except Exception:
            pass


def download_drive_file(file_token: str) -> bytes:
    """下载飞书云盘文件内容

    需要应用权限: drive:drive
    :param file_token: 文件 token
    :return: 文件二进制内容，失败返回 None
    """
    token = _get_doc_token()
    if not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{_FEISHU_API}/drive/v1/files/{file_token}/download"
    try:
        resp = httpx.get(url, headers=headers, timeout=30, verify=False)
        # 403 或认证错误：尝试 user_access_token
        if resp.status_code in (403, 401, 400):
            ut = get_user_access_token()
            if ut:
                resp = httpx.get(url, headers={"Authorization": f"Bearer {ut}"}, timeout=30, verify=False)
                # 仍失败：刷新后重试
                if resp.status_code in (401, 400) and _refresh_user_token(force=True):
                    resp = httpx.get(url, headers={"Authorization": f"Bearer {get_user_access_token()}"}, timeout=30, verify=False)
        resp.raise_for_status()
        return resp.content
    except Exception as e:
        logger.warning("下载云盘文件失败 (token=%s): %s", file_token, e)
        return None


# ============ Cookie 模式（无需创建飞书应用）============


def _cookie_headers() -> dict:
    """构造 Cookie 模式的请求头"""
    import re as _re
    cfg = _get_bitable_cfg()
    cookie = cfg.get("cookie", "")
    domain = cfg.get("domain", "saic-gm.feishu.cn")
    headers = {
        "Cookie": cookie,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": f"https://{domain}/",
    }
    # 从 cookie 中提取 CSRF token
    csrf_match = _re.search(r"(?:passport_csrf_token|tt_csrf_token|x_csrf_token)=([^;]+)", cookie)
    if csrf_match:
        headers["x-csrf-token"] = csrf_match.group(1)
    return headers


def _get_domain() -> str:
    """获取飞书域名"""
    cfg = _get_bitable_cfg()
    return cfg.get("domain", "saic-gm.feishu.cn")


def cookie_get_app_token_from_wiki(wiki_token: str) -> str:
    """Cookie 模式：从 Wiki 页面 HTML 中提取多维表格的 app_token

    访问 Wiki 页面，从内嵌的 bitable 组件中提取 app_token。
    优先从配置中读取 app_token，避免依赖 HTML 解析。
    """
    import re as _re
    cfg = _get_bitable_cfg()
    # 优先使用配置中的 app_token（最可靠）
    if cfg.get("app_token"):
        logger.info("使用配置中的 app_token: %s", cfg["app_token"])
        return cfg["app_token"]
    domain = _get_domain()
    url = f"https://{domain}/wiki/{wiki_token}"
    logger.info("Cookie 模式: 访问 Wiki 页面提取 app_token: %s", url)
    resp = httpx.get(url, headers=_cookie_headers(), timeout=30, follow_redirects=True, verify=False)
    resp.raise_for_status()
    html = resp.text
    # 提取 app_token：仅匹配 20+ 位字母数字（排除 "marketplace" 等短词）
    patterns = [
        r'"app_token"\s*:\s*"([A-Za-z0-9]{20,})"',
        r'/base/([A-Za-z0-9]{20,})[?"\']',
        r'"obj_token"\s*:\s*"([A-Za-z0-9]{20,})"',
    ]
    # 排除词列表（导航路径中的非 token 字符串）
    exclude = {"marketplace", "template", "explore", "discover"}
    for pattern in patterns:
        for match in _re.finditer(pattern, html):
            token = match.group(1)
            if token.lower() not in exclude:
                logger.info("从 Wiki 页面提取 app_token: %s", token)
                return token
    raise ValueError("无法从 Wiki 页面提取 app_token，请在 config 中配置 app_token 字段")


def cookie_list_records(app_token: str, table_id: str, view_id: str = None) -> list:
    """Cookie 模式：获取多维表格所有记录

    企业域名会将 API 请求重定向到 my.feishu.cn，Cookie 跨域失效。
    因此改用 Open API（open.feishu.cn），通过 user_access_token 或 tenant_access_token 认证。
    若未配置 token，则报错引导用户配置。
    """
    cfg = _get_bitable_cfg()
    # 优先使用 user_access_token（用户从开发者后台获取）
    user_token = cfg.get("user_access_token", "")
    if not user_token:
        raise ValueError(
            "企业域名 API 重定向导致 Cookie 模式不可用。"
            "请在 config.yaml 中配置以下任一项：\n"
            "  1. app_id + app_secret（推荐，使用 tenant_access_token）\n"
            "  2. user_access_token（从飞书开发者后台获取）\n"
            "参考: https://open.feishu.cn/app -> 创建应用 -> 凭证与基础信息"
        )
    url = f"{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    headers = {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}
    params = {"page_size": 500}
    if view_id:
        params["view_id"] = view_id
    all_records = _paginate_get(url, headers, params, "Cookie 模式: Bitable 记录查询",
                                retry_on_token_expire=True)
    logger.info("Cookie 模式: 获取到 %d 条记录", len(all_records))
    return all_records


# ============ IM 消息监控（Open API，用于监听分析完成通知） ============


def _im_headers() -> dict:
    """构造 IM API 请求头：优先 tenant_access_token（Bot 应用级），回退 user_access_token"""
    cfg = _get_bitable_cfg()
    has_app_cred = cfg.get("app_id") and cfg.get("app_secret")
    if has_app_cred:
        # Bot 应用级 token，权限取决于应用后台配置
        token = get_tenant_access_token()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    # 无应用凭证时回退 user_access_token
    return {"Authorization": f"Bearer {_get_doc_token()}", "Content-Type": "application/json"}


def list_chats(page_size: int = 20, chat_type: str = None) -> list:
    """列出机器人所在的聊天列表（Open API: GET /im/v1/chats）

    先用 tenant_access_token 查群聊，再用 user_access_token 补充单聊。
    :param page_size: 每页数量
    :param chat_type: 可选过滤: 'group'(群聊) / 'p2p'(单聊)，默认返回全部
    :return: [{"chat_id": str, "name": str, "chat_type": str, ...}, ...]
    """
    url = f"{_FEISHU_API}/im/v1/chats"
    base_params = {"page_size": min(page_size, 100)}
    if chat_type:
        base_params["chat_type"] = chat_type
    all_chats = []
    seen_ids = set()
    # 第一步：tenant_access_token 查群聊（稳定，不依赖用户授权）
    try:
        tenant_headers = _im_headers()
        chats = _paginate_get(url, tenant_headers, dict(base_params), "获取群聊列表失败",
                              retry_on_token_expire=True)
        for c in chats:
            cid = c.get("chat_id", "")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                all_chats.append(c)
        logger.info("tenant_access_token 获取到 %d 个聊天", len(chats))
    except Exception as e:
        logger.warning("tenant_access_token 获取聊天失败: %s", e)
    # 第二步：user_access_token 补充单聊（P2P）
    cfg = _get_bitable_cfg()
    user_token = cfg.get("user_access_token", "").strip()
    if user_token:
        try:
            user_headers = {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}
            user_chats = _paginate_get(url, user_headers, dict(base_params),
                                       "获取单聊列表失败", retry_on_token_expire=True)
            added = 0
            for c in user_chats:
                cid = c.get("chat_id", "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    all_chats.append(c)
                    added += 1
            if added:
                logger.info("user_access_token 补充了 %d 个单聊", added)
        except Exception as e:
            logger.warning("user_access_token 获取单聊失败（可能未授权 IM 权限）: %s", e)
    logger.info("共获取到 %d 个聊天", len(all_chats))
    return all_chats


def find_chat_by_name(name_keyword: str) -> str:
    """在群聊列表中按名称关键词查找群聊 ID

    :param name_keyword: 群聊名称关键词（如「数据沉淀」）
    :return: chat_id 字符串，未找到返回空字符串
    """
    chats = list_chats()
    for chat in chats:
        chat_name = chat.get("name", "")
        if name_keyword in chat_name:
            logger.info("找到群聊: name=%s, chat_id=%s", chat_name, chat.get("chat_id"))
            return chat.get("chat_id", "")
    logger.warning("未找到名称包含 '%s' 的群聊，可用群聊: %s",
                   name_keyword, [c.get("name") for c in chats[:10]])
    return ""


def list_messages(chat_id: str, start_time: str = None, page_size: int = 50) -> list:
    """获取聊天消息列表（Open API: GET /im/v1/messages）

    先尝试 tenant_access_token，失败后用 user_access_token。
    :param chat_id: 聊天 ID
    :param start_time: 起始时间戳（秒级 Unix 时间戳字符串），仅返回此时间之后的消息
    :param page_size: 每页消息数
    :return: 消息列表
    """
    url = f"{_FEISHU_API}/im/v1/messages"
    base_params = {
        "container_id_type": "chat",
        "container_id": chat_id,
        "page_size": min(page_size, 50),
        "sort_type": "ByCreateTimeDesc",
    }
    if start_time:
        base_params["start_time"] = start_time
    # 先尝试 tenant_access_token
    try:
        tenant_h = _im_headers()
        logger.info("list_messages: 尝试 tenant_access_token, chat_id=%s", chat_id)
        all_msgs = _paginate_get(url, tenant_h, dict(base_params),
                                 "获取消息列表失败(tenant)", retry_on_token_expire=True)
        logger.info("tenant_access_token 获取到 %d 条消息 (chat=%s)", len(all_msgs), chat_id)
        return all_msgs
    except ValueError as e:
        err_str = str(e)
        logger.warning("tenant_access_token 失败: %s", err_str[:200])
        # 230027=缺少必要权限, 99991679=未授权, Unauthorized=未认证
        is_perm_error = any(kw in err_str for kw in ["99991679", "Unauthorized", "230027", "Lack of necessary"])
        if not is_perm_error:
            raise
    # 回退 user_access_token
    cfg = _get_bitable_cfg()
    user_token = cfg.get("user_access_token", "").strip()
    if not user_token:
        raise ValueError("tenant_access_token 无 IM 消息权限，且无 user_access_token 可用。"
                         "请在飞书开放平台后台开通 im:message:readonly 权限，或重新授权用户")
    logger.info("list_messages: 尝试 user_access_token, chat_id=%s", chat_id)
    user_headers = {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}
    all_msgs = _paginate_get(url, user_headers, dict(base_params),
                             "获取消息列表失败(user)", retry_on_token_expire=True)
    logger.info("user_access_token 获取到 %d 条消息 (chat=%s)", len(all_msgs), chat_id)
    return all_msgs


def extract_report_link_from_card(message: dict) -> str:
    """从飞书消息卡片中提取「分析完成通知」的报告链接

    解析 interactive card JSON，查找标题包含「分析完成」的卡片，
    提取「查看分析报告」按钮或链接对应的 URL。
    :return: 报告链接 URL，非目标消息返回空字符串
    """
    import json as _json
    msg_type = message.get("msg_type", "")
    if msg_type != "interactive":
        return ""
    body = message.get("body", {})
    content_str = body.get("content", "")
    if not content_str:
        return ""
    try:
        card = _json.loads(content_str) if isinstance(content_str, str) else content_str
    except (ValueError, TypeError):
        return ""
    # 飞书卡片结构：{"elements": [...], "header": {"title": ...}}
    header = card.get("header", {})
    title = ""
    if isinstance(header, dict):
        title_obj = header.get("title", {})
        title = title_obj.get("content", "") if isinstance(title_obj, dict) else str(title_obj)
    # 标题不包含「分析完成」则跳过
    if "分析完成" not in title:
        return ""
    # 遍历 elements 查找报告链接
    for element in card.get("elements", []):
        # 类型1: 文本元素中的链接（markdown / text + href）
        tag = element.get("tag", "")
        if tag == "div":
            text_obj = element.get("text", {})
            content = text_obj.get("content", "") if isinstance(text_obj, dict) else ""
            # 匹配 markdown 链接: [查看分析报告](url)
            import re as _re
            link_match = _re.search(r'\[([^\]]*报告[^\]]*)\]\(([^)]+)\)', content)
            if link_match:
                return link_match.group(2)
            # 匹配裸 URL
            url_match = _re.search(r'https?://[^\s<>"\']+', content)
            if url_match and "报告" in content:
                return url_match.group(0)
        # 类型2: action 按钮元素
        if tag == "action":
            for action in element.get("actions", []):
                action_text = action.get("text", {})
                text_content = action_text.get("content", "") if isinstance(action_text, dict) else str(action_text)
                if "报告" in text_content or "查看" in text_content:
                    # 按钮的 URL 在 value 或 multi_url 中
                    multi_url = action.get("multi_url", {})
                    if multi_url:
                        urls = multi_url.get("urls", {})
                        return urls.get("default_url") or urls.get("pc_url") or next(iter(urls.values()), "")
                    value = action.get("value", {})
                    if isinstance(value, dict) and value.get("url"):
                        return value["url"]
        # 类型3: note 元素中的链接
        if tag == "note":
            for elem in element.get("elements", []):
                content = elem.get("content", "") if isinstance(elem, dict) else ""
                import re as _re
                url_match = _re.search(r'https?://[^\s<>"\']+', content)
                if url_match:
                    return url_match.group(0)
    logger.warning("卡片标题匹配但未能提取报告链接: title=%s", title)
    return ""


def poll_message_for_report(chat_id: str, after_time: str,
                            poll_interval: int = 15, max_wait: int = 600,
                            cancel_check=None) -> str:
    """轮询飞书消息，等待「分析完成通知」卡片出现并提取报告链接

    :param chat_id: 群聊 ID
    :param after_time: 触发分析时的 Unix 时间戳（秒），仅检查此时间之后的消息
    :param poll_interval: 轮询间隔秒数
    :param max_wait: 最大等待秒数
    :return: 报告链接 URL，超时返回空字符串
    """
    waited = 0
    logger.info("开始轮询飞书消息: chat=%s, after=%s, 间隔=%ds, 最大=%ds",
                chat_id, after_time, poll_interval, max_wait)
    while waited < max_wait:
        if cancel_check and cancel_check():
            logger.info("飞书消息轮询收到取消信号")
            return ""
        try:
            messages = list_messages(chat_id, start_time=after_time, page_size=20)
            for msg in messages:
                link = extract_report_link_from_card(msg)
                if link:
                    create_time = msg.get("create_time", "")
                    logger.info("找到分析完成通知: create_time=%s, link=%s", create_time, link)
                    return link
        except Exception as e:
            logger.warning("轮询飞书消息失败（%ds）: %s", waited, e)
        if _cancellable_sleep(poll_interval, cancel_check):
            logger.info("飞书消息轮询收到取消信号（sleep期间）")
            return ""
        waited += poll_interval
        logger.info("轮询飞书消息: 已等待 %ds/%ds", waited, max_wait)
    logger.warning("飞书消息轮询超时（%ds），未收到分析完成通知", max_wait)
    return ""
