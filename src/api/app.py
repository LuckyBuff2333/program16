"""FastAPI 应用工厂：唯一的应用装配点

职责：
1. 创建 FastAPI 实例
2. 配置中间件（CORS）
3. 注册所有路由模块
4. 挂载前端构建产物
5. 注册 startup/shutdown 生命周期事件

server.py 只保留业务逻辑函数，不再创建 FastAPI 实例。
新增路由只需在此处 include_router 即可。
"""
import logging
import os
import signal
import tempfile
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.api.routes import system as system_router
from src.api.routes import flow as flow_router
from src.api.routes import audit as audit_router
from src.api.routes import timestudy as timestudy_router
from src.api.routes import tuning as tuning_router
from src.api.routes import report as report_router
from src.api.routes import data as data_router
from src.api.routes import trigger as trigger_router
from src.api.routes import docs as docs_router
from src.api.routes import bitable as bitable_router
from src.api.routes import feishu as feishu_router
from src.api.routes import troubleshoot as troubleshoot_router
from src.api.routes import misc as misc_router
from src.api.routes import testing as testing_router
from src.api.routes import observability as observability_router
from src.api.routes import adp_files as adp_files_router
from src.config import setup_logger

_logger = setup_logger("app")


@asynccontextmanager
async def _lifespan(application: FastAPI):
    """应用生命周期管理：startup → yield → shutdown"""
    await _on_startup()
    yield
    await _on_shutdown()


def create_app() -> FastAPI:
    """创建并配置 FastAPI 应用实例（含生命周期事件）"""
    application = FastAPI(
        title="AI应用测评平台",
        docs_url="/api/docs",
        lifespan=_lifespan,
    )

    # ── CORS（开发模式下允许前端 Vite dev server 跨域） ──
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── 注册路由模块 ──
    _ROUTERS = [
        system_router, flow_router, audit_router, timestudy_router,
        tuning_router, report_router, data_router, trigger_router,
        docs_router, bitable_router, feishu_router,
        troubleshoot_router, misc_router, testing_router,
        observability_router, adp_files_router,
    ]
    for r in _ROUTERS:
        application.include_router(r.router)
    # 作业注册表（可选模块，缺失时不影响主流程）
    try:
        from src.api.routes import jobs as _jobs_module
        application.include_router(_jobs_module.router)
    except Exception as _e:  # noqa: BLE001
        _logger.warning("作业状态路由注册失败: %s", _e)

    # ── 挂载前端构建产物 ──
    misc_router.mount_frontend_assets(application)

    return application


async def _on_startup():
    """服务启动初始化：信号处理 + 飞书长连接 + 每日播报 + 打开浏览器"""
    from src.api.routes import shared as _shared

    # 重置中断标志
    _shared.interrupted = False
    # 重置所有停止事件（Ctrl+C 会设置它们，重启后需清除以免影响新任务）
    _shared.prod_batch_stop_event.clear()
    _shared.batch_extract_stop_event.clear()
    _shared.cache_batch_stop_event.clear()
    _shared.adp_lookup_stop_event.clear()
    _shared.regression_stop_event.clear()
    _shared.form_exec_stop_event.clear()
    try:
        signal.signal(signal.SIGINT, _shared.handle_sigint)
    except (ValueError, OSError):
        pass  # 非主线程时忽略

    # 过滤 favicon access log
    class _AccessFilter(logging.Filter):
        def filter(self, record):
            return "favicon.ico" not in record.getMessage()

    logging.getLogger("uvicorn.access").addFilter(_AccessFilter())

    # 启动飞书机器人长连接客户端
    try:
        from src.clients import feishu_client
        from src.services.server_legacy import _feishu_ws_event_handler
        feishu_client.start_feishu_ws_client(_feishu_ws_event_handler)
    except Exception as e:
        _logger.warning("飞书长连接客户端启动失败（不影响主服务）: %s", e)

    # 主表后台预热：避免用户首次打开任务总览/按批次排查时冷启动等全表分页
    def _prewarm_main_table():
        try:
            from datetime import datetime, timedelta
            from src.api.routes.report import _get_main_table_records_for_range
            today = datetime.now().strftime("%Y-%m-%d")
            tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
            _get_main_table_records_for_range(today, tomorrow)
        except Exception as e:
            _logger.warning("主表后台预热失败（不影响主服务）: %s", e)

    import threading as _threading
    _threading.Thread(target=_prewarm_main_table, daemon=True, name="main-table-prewarm").start()

    # 初始化昨日播报调度器
    try:
        from src.services.server_legacy import _init_daily_scheduler
        _init_daily_scheduler()
    except Exception as e:
        _logger.warning("每日播报调度器初始化失败（不影响主服务）: %s", e)

    # 初始化每日待执行播报调度器（工作日9:00）
    try:
        from src.services.server_legacy import _init_morning_briefing_scheduler
        _init_morning_briefing_scheduler()
    except Exception as e:
        _logger.warning("待执行播报调度器初始化失败（不影响主服务）: %s", e)

    # 初始化附件清理调度器（每周三 10:00 / 周日 18:00）
    try:
        from src.core import attachment_guard as _attachment_guard
        _attachment_guard.start_cleanup_scheduler()
    except Exception as e:
        _logger.warning("附件清理调度器初始化失败（不影响主服务）: %s", e)

    # 初始化每日全量回归调度器（每天 18:00）
    try:
        from src.services import daily_regression_job as _daily_regression
        _daily_regression.start_scheduler()
    except Exception as e:
        _logger.warning("每日全量回归调度器初始化失败（不影响主服务）: %s", e)

    # 初始化所有者转移调度器（每天 09:00，多设备共享 claim）
    try:
        from src.services.owner_transfer_job import start_scheduler as _start_owner_transfer
        _start_owner_transfer()
    except Exception as e:
        _logger.warning("所有者转移调度器初始化失败（不影响主服务）: %s", e)

    # 初始化数据看板刷新调度器（每天 00:05 / 12:05，跨机器去重）
    try:
        # 数据更新自动化已暂停：数据看板刷新调度器不再启动
        pass
    except Exception as e:
        _logger.warning("数据看板刷新调度器初始化失败（不影响主服务）: %s", e)

    # 初始化回归数据更新调度器（每天 16:30，跨机器去重）
    try:
        # 数据更新自动化已暂停：回归数据更新调度器不再启动
        pass
    except Exception as e:
        _logger.warning("回归数据更新调度器初始化失败（不影响主服务）: %s", e)

    # 服务就绪后打开浏览器（仅首次，reload 时不重复打开）
    _open_url = os.environ.pop("_WEB_OPEN_URL", None)
    if _open_url:
        from src.config import PROJECT_ROOT as _PROJECT_ROOT
        _flag = os.path.join(_PROJECT_ROOT, "data", ".web_browser_opened")
        if not os.path.exists(_flag):
            import subprocess
            import sys

            def _cfg_browser() -> str:
                """config.web.browser：auto(默认)/chrome/edge/firefox/system"""
                try:
                    from src.config import load_config
                    return str((load_config().get("web") or {}).get("browser", "auto")).strip().lower()
                except Exception:
                    return "auto"

            def _user_choice_progid() -> str:
                """读取系统默认浏览器的 ProgId（http 协议）"""
                try:
                    import winreg
                    with winreg.OpenKey(
                        winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
                    ) as k:
                        return str(winreg.QueryValueEx(k, "ProgId")[0] or "")
                except Exception:
                    return ""

            def _progid_exe(prog_id: str) -> str:
                r"""从 ProgId 的 shell\open\command 解析出浏览器可执行文件路径"""
                try:
                    import winreg
                except Exception:
                    return ""
                for root, sub in (
                    (winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command"),
                    (winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}\shell\open\command"),
                    (winreg.HKEY_LOCAL_MACHINE, rf"Software\Classes\{prog_id}\shell\open\command"),
                ):
                    try:
                        with winreg.OpenKey(root, sub) as k:
                            cmd = str(winreg.QueryValueEx(k, "")[0] or "")
                    except Exception:
                        continue
                    exe = cmd[1:cmd.find('"', 1)] if cmd.startswith('"') else cmd.split(" ")[0]
                    if exe and os.path.isfile(exe):
                        return exe
                return ""

            def _known_exe(name: str) -> str:
                rels = {
                    "chrome": r"Google\Chrome\Application\chrome.exe",
                    "edge": r"Microsoft\Edge\Application\msedge.exe",
                    "msedge": r"Microsoft\Edge\Application\msedge.exe",
                    "firefox": r"Mozilla Firefox\firefox.exe",
                }
                rel = rels.get(name, "")
                if not rel:
                    return ""
                for root in (
                    os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                    os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                    os.environ.get("LOCALAPPDATA", ""),
                ):
                    if root:
                        path = os.path.join(root, rel)
                        if os.path.isfile(path):
                            return path
                return ""

            def _pick_browser():
                """返回 (exe, 说明)；("","") 表示交给系统关联"""
                mode = _cfg_browser()
                if mode == "system":
                    return "", ""
                if mode in ("chrome", "edge", "msedge", "firefox"):
                    exe = _known_exe(mode)
                    return (exe, f"配置={mode}") if exe else ("", "")
                prog_id = _user_choice_progid()
                if prog_id:
                    exe = _progid_exe(prog_id)
                    if exe:
                        return exe, f"系统默认={prog_id}"
                for name in ("chrome", "edge", "firefox"):
                    exe = _known_exe(name)
                    if exe:
                        return exe, f"默认不可用，回退={name}"
                return "", ""

            def _launch_args(exe: str, url: str):
                name = os.path.basename(exe).lower()
                if "firefox" in name:
                    return [exe, "-new-tab", url]
                if any(k in name for k in ("chrome", "msedge", "chromium", "brave", "opera")):
                    return [exe, "--new-tab", url]
                return [exe, url]

            def _is_elevated() -> bool:
                """当前进程是否以管理员（High 完整性）运行"""
                try:
                    import ctypes
                    return bool(ctypes.windll.shell32.IsUserAnAdmin())
                except Exception:
                    return False

            def _open_browser(url: str):
                """打开浏览器：优先在已有窗口中新开标签页，失败逐级回退"""
                if sys.platform != "win32":
                    try:
                        subprocess.Popen(["xdg-open", url],
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                        _logger.info("已通过 xdg-open 请求打开页面: %s", url)
                    except Exception as e:
                        _logger.warning("打开浏览器失败: %s，请手动访问 %s", e, url)
                    return
                if _is_elevated():
                    # 管理员进程直接起 chrome/edge 时，会和桌面普通权限的浏览器实例冲突（静默无窗口），
                    # 交给 explorer（桌面 shell，中等权限）打开更可靠
                    try:
                        subprocess.Popen(["explorer.exe", url])
                        _logger.info("当前为管理员权限，已通过桌面 shell 打开默认浏览器: %s", url)
                        return
                    except Exception as e:
                        _logger.warning("explorer 打开失败: %s，尝试直接启动浏览器", e)
                exe, why = _pick_browser()
                if exe:
                    try:
                        subprocess.Popen(_launch_args(exe, url), close_fds=True)
                        _logger.info("已用浏览器打开页面: %s (%s, %s)", url, os.path.basename(exe), why)
                        return
                    except Exception as e:
                        _logger.warning("直接启动浏览器失败(%s)，改用系统关联", e)
                try:
                    os.startfile(url)  # noqa: S606  ShellExecute
                    _logger.info("已通过系统关联打开页面: %s", url)
                    return
                except Exception as e:
                    _logger.warning("系统关联打开失败: %s，尝试 cmd start", e)
                try:
                    subprocess.Popen(["cmd", "/c", "start", "", url])
                    _logger.info("已通过 cmd start 请求打开页面: %s", url)
                except Exception as e2:
                    _logger.warning("打开浏览器失败: %s，请手动访问 %s", e2, url)

            threading.Timer(0.5, lambda: _open_browser(_open_url)).start()
            try:
                with open(_flag, "w") as f:
                    f.write("1")
            except Exception:
                pass

async def _on_shutdown():
    """服务关闭时：设置所有取消标志，让轮询线程快速退出"""
    from src.api.routes import shared as _shared

    for bugid in list(_shared.flow_cancel):
        _shared.flow_cancel[bugid] = True

    # 服务退出时通知所有后台批处理停止，避免进程退出前继续下载/OCR
    for _ev_name in ("batch_extract_stop_event", "cache_batch_stop_event",
                     "adp_lookup_stop_event", "regression_stop_event",
                     "form_exec_stop_event", "prod_batch_stop_event"):
        _ev = getattr(_shared, _ev_name, None)
        if _ev is not None:
            _ev.set()
    try:
        from src.core.job_registry import JOBS as _JOBS
        for _job in _JOBS.list(100):
            if isinstance(_job, dict) and _job.get("status") == "running":
                _JOBS.cancel(_job.get("id", ""))
    except Exception as _e:
        _logger.warning("服务关闭时取消作业失败: %s", _e)

    if _shared._DIAG_EXECUTOR is not None:
        _shared._DIAG_EXECUTOR.shutdown(wait=False)
        _shared._DIAG_EXECUTOR = None
        _logger.info("诊断线程池已关闭")

    # 停止附件清理调度器
    try:
        from src.core import attachment_guard as _attachment_guard
        _attachment_guard.stop_cleanup_scheduler()
    except Exception as e:
        _logger.warning("附件清理调度器停止失败: %s", e)

    # 停止每日全量回归调度器
    try:
        from src.services import daily_regression_job as _daily_regression
        _daily_regression.stop_scheduler()
    except Exception as e:
        _logger.warning("每日全量回归调度器停止失败: %s", e)

    _logger.info("服务关闭，已设置所有流程取消标志")


# ── uvicorn 入口：src.api.app:app ──
app = create_app()
