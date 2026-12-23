"""ADP Jira REST 兜底附件的公网签名下载路由。"""
from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from src.services.adp_attachment_fallback import cleanup_expired, resolve_file

router = APIRouter()


@router.get("/adp-fallback/{file_id}")
def download_adp_fallback(file_id: str, expires: int, sig: str):
    """校验 1 小时签名后流式返回本地缓存附件。"""
    try:
        path, meta = resolve_file(file_id, expires, sig)
    except TimeoutError as e:
        return JSONResponse(status_code=410, content={"ok": False, "message": str(e)})
    except PermissionError as e:
        return JSONResponse(status_code=403, content={"ok": False, "message": str(e)})
    except FileNotFoundError as e:
        return JSONResponse(status_code=404, content={"ok": False, "message": str(e)})
    # 每次访问顺带清理过期登记，避免大附件长期占盘
    cleanup_expired()
    return FileResponse(
        path,
        media_type=meta.get("content_type") or "application/octet-stream",
        filename=meta.get("filename") or "attachment",
        headers={"Cache-Control": "no-store"},
    )
