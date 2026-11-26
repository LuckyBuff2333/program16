"""删除全部失败的线上批量执行记录（本地+云端）"""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clients import feishu_client
from src.config import load_config

cfg = load_config().get("feishu_bitable", {})
folder_token = cfg.get("batch_folder_token", "")

# 1. 列出云端文档
print("1. 列出云端批次文档...")
all_files = feishu_client.list_folder_files(folder_token, recursive=True)

cloud_to_delete = []
for f in sorted(all_files, key=lambda x: x.get("name", "")):
    folder = f.get("folder", "")
    name = f.get("name", "")
    token = f.get("token", "")
    ftype = f.get("type", "")
    if folder in ("2026-11-03", "2026-11-04") and ftype == "docx":
        if "(0/" in name:
            cloud_to_delete.append({"folder": folder, "name": name, "token": token})
            print(f"   [删除] {folder}/{name}")
        else:
            print(f"   [保留] {folder}/{name}")

print(f"\n云端需删除: {len(cloud_to_delete)} 个文档")

# 2. 删除云端文档
print("\n2. 删除云端文档...")
deleted = 0
for doc in cloud_to_delete:
    try:
        result = feishu_client.delete_drive_file(doc["token"], "docx")
        if result:
            deleted += 1
            print(f"   ✅ {doc['folder']}/{doc['name']}")
        else:
            print(f"   ❌ {doc['folder']}/{doc['name']} (删除失败)")
    except Exception as e:
        print(f"   ❌ {doc['folder']}/{doc['name']}: {e}")

print(f"\n云端删除完成: {deleted}/{len(cloud_to_delete)}")

# 3. 删除本地文件
print("\n3. 删除本地全部失败的 prod_batch 文件...")
unanalyzed_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "data", "unanalyzed")
local_deleted = 0
for fname in sorted(os.listdir(unanalyzed_dir)):
    if not fname.startswith("prod_batch_") or not fname.endswith(".csv"):
        continue
    # 检查日期范围
    parts = fname.replace("prod_batch_", "").replace(".csv", "").split("_")
    if len(parts) < 2:
        continue
    date_str = parts[0]
    if date_str not in ("2026-11-03", "2026-11-04"):
        continue
    # 检查是否全部失败
    fpath = os.path.join(unanalyzed_dir, fname)
    import csv
    try:
        with open(fpath, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        if not rows:
            continue
        all_failed = all(r.get("执行结果", "") == "失败" for r in rows)
        if all_failed:
            os.remove(fpath)
            local_deleted += 1
            print(f"   ✅ {fname} ({len(rows)} 条)")
    except Exception as e:
        print(f"   ❌ {fname}: {e}")

print(f"\n本地删除完成: {local_deleted} 个文件")
print(f"\n=== 总计: 云端 {deleted} 个 + 本地 {local_deleted} 个 ===")

