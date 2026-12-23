"""ADP Jira REST 附件兜底：本地缓存、1 小时签名 URL 与过期清理。

仅在 dpportal 连续异常时由 adp_ops 调用；默认附件链路不经过本模块。
"""
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import threading
import time
import uuid

from src.config import PROJECT_ROOT, load_config, setup_logger

logger = setup_logger("adp_attachment_fallback")
_LOCK = threading.RLock()
_FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-一-鿿]+")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def get_config() -> dict:
    """读取兜底配置；密钥优先取环境变量，避免写入公共配置。"""
    adp = load_config().get("adp") or {}
    return {
        "enabled": str(_env("ADP_FALLBACK_ENABLED", adp.get("rest_fallback_enabled", False))).lower()
        in ("1", "true", "yes", "on"),
        "public_base_url": _env("ADP_FALLBACK_PUBLIC_BASE_URL",
                                str(adp.get("rest_fallback_public_base_url", "") or "")).strip(),
        "sign_secret": _env("ADP_FALLBACK_SIGN_SECRET",
                            str(adp.get("rest_fallback_sign_secret", "") or "")),
        "cache_dir": _env("ADP_FALLBACK_CACHE_DIR",
                          str(adp.get("rest_fallback_cache_dir", "data/adp_attachment_cache") or "")),
        "url_ttl_seconds": int(_env("ADP_FALLBACK_URL_TTL_SECONDS",
                                     adp.get("rest_fallback_url_ttl_seconds", 3600)) or 3600),
        "download_timeout_seconds": int(_env("ADP_FALLBACK_DOWNLOAD_TIMEOUT_SECONDS",
                                              adp.get("rest_fallback_download_timeout_seconds", 1800)) or 1800),
        "max_file_bytes": int(_env("ADP_FALLBACK_MAX_FILE_BYTES",
                                   adp.get("rest_fallback_max_file_bytes", 500 * 1024 * 1024)) or 0),
        "max_total_bytes": int(_env("ADP_FALLBACK_MAX_TOTAL_BYTES",
                                    adp.get("rest_fallback_max_total_bytes", 3 * 1024 * 1024 * 1024)) or 0),
    }


def is_ready(cfg: dict = None) -> bool:
    """判断兜底是否具备启用条件（开关、公网地址、签名密钥）。"""
    cfg = cfg or get_config()
    return bool(cfg.get("enabled") and cfg.get("public_base_url") and cfg.get("sign_secret"))


def cache_root(cfg: dict = None) -> str:
    cfg = cfg or get_config()
    root = cfg.get("cache_dir") or "data/adp_attachment_cache"
    return root if os.path.isabs(root) else os.path.join(PROJECT_ROOT, root)


def _safe_name(name: str) -> str:
    name = os.path.basename(str(name or "attachment")).replace("\\", "/").split("/")[-1]
    name = _SAFE_NAME_RE.sub("_", name).strip("._") or "attachment"
    return name[:180]


def cache_path(jira_key: str, attachment: dict) -> str:
    """为附件生成稳定本地路径，避免同名文件互相覆盖。"""
    att_id = str(attachment.get("id") or "")
    url = str(attachment.get("content") or attachment.get("url") or "")
    digest = hashlib.sha1(f"{att_id}|{url}".encode("utf-8")).hexdigest()[:16]
    return os.path.join(cache_root(), str(jira_key or "unknown"), f"{att_id or 'att'}_{digest}_{_safe_name(attachment.get('filename'))}")


def jira_auth_headers() -> dict:
    """构造 Jira 附件下载认证头，不在日志或 URL 中暴露凭证。"""
    jcfg = load_config().get("jira_api", {}) or {}
    token = str(jcfg.get("token", "") or "")
    headers = {}
    if not token:
        return headers
    if str(jcfg.get("auth_type", "bearer")).lower() == "bearer":
        headers["Authorization"] = f"Bearer {token}"
    elif jcfg.get("username"):
        raw = f"{jcfg['username']}:{token}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    return headers


def content_type(filename: str, mime_type: str = "") -> str:
    return mime_type or mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


def _signature(file_id: str, expires: int, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), f"{file_id}:{expires}".encode("utf-8"), hashlib.sha256).hexdigest()


def register_file(path: str, filename: str, jira_key: str, mime_type: str = "", cfg: dict = None) -> dict:
    """登记本地文件并返回 1 小时有效的公网签名 URL。"""
    cfg = cfg or get_config()
    if not is_ready(cfg):
        raise RuntimeError("ADP REST 兜底未配置公网地址或签名密钥")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    root = cache_root(cfg)
    os.makedirs(root, exist_ok=True)
    file_id = uuid.uuid4().hex
    expires = int(time.time()) + max(1, int(cfg.get("url_ttl_seconds") or 3600))
    meta = {
        "file_id": file_id,
        "path": os.path.abspath(path),
        "filename": _safe_name(filename),
        "content_type": content_type(filename, mime_type),
        "jira_key": str(jira_key or ""),
        "created_at": int(time.time()),
        "expires_at": expires,
    }
    meta_path = os.path.join(root, f"{file_id}.json")
    with _LOCK:
        with open(meta_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(meta_path + ".tmp", meta_path)
    sig = _signature(file_id, expires, cfg["sign_secret"])
    url = f"{cfg['public_base_url'].rstrip('/')}/adp-fallback/{file_id}?expires={expires}&sig={sig}"
    return {"file_id": file_id, "url": url, "expires": expires, "path": os.path.abspath(path)}


def resolve_file(file_id: str, expires: int, sig: str, cfg: dict = None) -> tuple:
    """校验签名与有效期，返回 (本地路径, 元数据)。"""
    cfg = cfg or get_config()
    if not _FILE_ID_RE.match(str(file_id or "")):
        raise PermissionError("非法文件编号")
    try:
        expires = int(expires)
    except (TypeError, ValueError):
        raise PermissionError("非法过期时间")
    if expires < int(time.time()):
        raise TimeoutError("签名链接已过期")
    expected = _signature(file_id, expires, cfg.get("sign_secret", ""))
    if not cfg.get("sign_secret") or not hmac.compare_digest(expected, str(sig or "")):
        raise PermissionError("签名校验失败")
    root = os.path.realpath(cache_root(cfg))
    meta_path = os.path.join(root, f"{file_id}.json")
    if not os.path.isfile(meta_path):
        raise FileNotFoundError("文件登记不存在")
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    path = os.path.realpath(meta.get("path", ""))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        raise FileNotFoundError("文件不存在")
    return path, meta


def remove_jira_files(jira_key: str, cfg: dict = None) -> int:
    """删除某个 Jira 已登记的兜底附件，避免失败任务长期占用磁盘。"""
    cfg = cfg or get_config()
    root = cache_root(cfg)
    if not os.path.isdir(root):
        return 0
    removed = 0
    with _LOCK:
        for name in os.listdir(root):
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(root, name)
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if str(meta.get("jira_key") or "") != str(jira_key or ""):
                    continue
                path = meta.get("path", "")
                if path and os.path.isfile(path):
                    os.remove(path)
                    removed += 1
                os.remove(meta_path)
                removed += 1
            except (OSError, ValueError, TypeError) as e:
                logger.warning("删除 ADP 兜底附件失败 %s: %s", meta_path, e)
    return removed


def cleanup_expired(grace_seconds: int = 600, cfg: dict = None) -> int:
    """清理已过期且超过宽限期的登记与文件，返回删除数量。"""
    cfg = cfg or get_config()
    root = cache_root(cfg)
    if not os.path.isdir(root):
        return 0
    removed = 0
    now = time.time()
    with _LOCK:
        for name in os.listdir(root):
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(root, name)
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if float(meta.get("expires_at", 0)) + grace_seconds > now:
                    continue
                path = meta.get("path", "")
                if path and os.path.isfile(path):
                    os.remove(path)
                    removed += 1
                os.remove(meta_path)
                removed += 1
            except (OSError, ValueError, TypeError) as e:
                logger.warning("清理 ADP 兜底附件失败 %s: %s", meta_path, e)
    return removed
