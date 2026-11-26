"""预热脚本：下载 33 条验证用例的全部压缩包附件到本地缓存

用法：
    .venv/bin/python scripts/verify_33_preload.py

功能：
    - 遍历 33 条 Jira，找到所有压缩包附件（zip/7z/rar/tar/gz）
    - 使用 stream_download + use_cache=True 下载到本地缓存
    - 支持断点续传：下载中断后再次运行会从断点继续
    - 已缓存的文件自动跳过，不重复下载
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.config import setup_logger
logger = setup_logger("preload_33")

# 33条验证数据
CASES = [
    "VCU-562169", "VCU-562147", "VCU-561958", "VCU-561880", "VCU-561871",
    "VCU-561865", "VCU-561855", "VCU-561854", "VCU-561843", "VCU-561836",
    "VCU-561799", "VCU-561788", "VCU-561757", "VCU-561756", "VCU-561755",
    "VCU-561752", "VCU-561746", "VCU-561744", "VCU-561743", "VCU-561737",
    "VCU-561735", "VCU-561734", "VCU-561720", "VCU-561713", "VCU-561700",
    "VCU-561682", "VCU-561680", "VCU-561679", "VCU-561666", "VCU-561653",
    "VCU-561623", "VCU-561592", "VCU-561576",
]

import re
_ARCHIVE_RE = re.compile(r'\.(zip|7z|rar|tar|gz|bz2|xz|tgz)(\.\d{2,3})?$', re.I)


def main():
    from src.clients import jira_client as jc
    from src.services.server_legacy import _jira_att_auth
    from src.core.attachment_guard import stream_download, _cache_key, CACHE_DIR
    import tempfile

    headers, timeout = _jira_att_auth()
    tmp_dir = tempfile.mkdtemp(prefix="preload_")

    total_files = 0
    total_cached = 0
    total_downloaded = 0
    total_failed = 0

    for bugid in CASES:
        print(f"\n{'='*60}")
        print(f"处理 {bugid} ...")
        try:
            issue = jc.fetch_issue(bugid)
        except Exception as e:
            print(f"  获取 issue 失败: {e}")
            continue

        atts = (issue.get("fields") or {}).get("attachment") or []
        archives = [a for a in atts if _ARCHIVE_RE.search(a.get("filename", ""))]

        if not archives:
            print(f"  无压缩包附件")
            continue

        print(f"  找到 {len(archives)} 个压缩包：")
        for att in archives:
            fn = att.get("filename", "")
            sz = att.get("size", 0)
            url = att.get("content", "")
            total_files += 1

            # 检查是否已缓存
            cache_path = os.path.join(CACHE_DIR, _cache_key(url, fn))
            if os.path.isfile(cache_path):
                cached_mb = os.path.getsize(cache_path) / 1024 / 1024
                print(f"  ✓ {fn} ({cached_mb:.0f}MB) 已缓存，跳过")
                total_cached += 1
                continue

            # 检查 partial 缓存
            partial_path = cache_path + ".partial"
            if os.path.isfile(partial_path):
                partial_mb = os.path.getsize(partial_path) / 1024 / 1024
                print(f"  ↻ {fn} ({sz//1024//1024}MB) 有 partial 缓存 {partial_mb:.0f}MB，将断点续传")
            else:
                print(f"  ↓ {fn} ({sz//1024//1024}MB) 开始下载...")

            # 下载到临时路径（stream_download 会自动存入缓存）
            safe_name = re.sub(r'[/\\]', '_', fn)
            dest = os.path.join(tmp_dir, f"{bugid}_{safe_name}")
            try:
                written = stream_download(
                    url, headers, dest, timeout=120, bugid=bugid,
                    filename=fn, use_cache=True,
                    max_bytes=2 * 1024 * 1024 * 1024,  # 2GB 上限
                    deadline_seconds=600,  # 10 分钟超时
                )
                print(f"  ✓ 下载完成: {written / 1024 / 1024:.0f}MB")
                total_downloaded += 1
            except Exception as e:
                print(f"  ✗ 下载失败: {e}")
                total_failed += 1

    # 清理临时目录
    import shutil
    try:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass

    print(f"\n{'='*60}")
    print(f"预热完成！")
    print(f"  总文件数: {total_files}")
    print(f"  已缓存跳过: {total_cached}")
    print(f"  本次下载成功: {total_downloaded}")
    print(f"  下载失败: {total_failed}")


if __name__ == "__main__":
    main()
