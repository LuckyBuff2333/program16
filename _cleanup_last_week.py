"""清理上周线上数据：同一Jira有成功+失败的，删除人工审核含'时间添加为'的失败行"""
import httpx
from src.clients.feishu_client import _FEISHU_API, _bitable_headers
from datetime import datetime
from collections import defaultdict

app_token = 'HOARbsrB0aSViFs5AjNchSQ0nAf'
table_id = 'tblM5keGYh2y0aSX'

# 上周: 10/26 (周一) ~ 11/1 (周日)
week_start = datetime(2026, 10, 26)
week_end = datetime(2026, 11, 2)

print(f"查询上周线上数据: {week_start.strftime('%Y-%m-%d')} ~ {week_end.strftime('%Y-%m-%d')}")

# 用 search API 分页获取所有线上记录
headers = _bitable_headers()
url = f'{_FEISHU_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records'
all_items = []
page_token = ''
while True:
    params = {'page_size': 500}
    if page_token:
        params['page_token'] = page_token
    resp = httpx.get(url, headers=headers, params=params, timeout=120, verify=False)
    if resp.status_code in (401, 403):
        from src.clients import feishu_client
        feishu_client._token_cache['token'] = None
        headers = _bitable_headers()
        resp = httpx.get(url, headers=headers, params=params, timeout=120, verify=False)
    data = resp.json()
    items = data.get('data', {}).get('items', [])
    all_items.extend(items)
    has_more = data.get('data', {}).get('has_more', False)
    page_token = data.get('data', {}).get('page_token', '')
    print(f"  已获取 {len(all_items)}/{data.get('data',{}).get('total','?')} 条")
    if not has_more or not items:
        break

print(f"总记录: {len(all_items)}")

# 筛选上周 + 线上(parseFullTicket)
last_week_online = []
for rec in all_items:
    fields = rec.get('fields', {})
    source = str(fields.get('触发来源', '') or '')
    done_time = str(fields.get('分析完成时间', '') or '')
    if 'parseFullTicket' not in source or not done_time:
        continue
    try:
        dt = datetime.strptime(done_time[:10], '%Y-%m-%d')
        if week_start <= dt < week_end:
            last_week_online.append(rec)
    except Exception:
        continue

print(f"上周+线上 记录数: {len(last_week_online)}")

# 按 jira号 分组
jira_groups = defaultdict(list)
for rec in last_week_online:
    fields = rec.get('fields', {})
    jira = str(fields.get('jira号', '') or '').strip()
    result = str(fields.get('分析结果', '') or '').strip()
    review = str(fields.get('人工审核结果', '') or '').strip()
    done_time = str(fields.get('分析完成时间', '') or '')[:19]
    jira_groups[jira].append({
        'record_id': rec['record_id'],
        'result': result,
        'review': review,
        'done_time': done_time,
    })

# 找同时有成功和失败的 jira，且失败的审核结果含"时间添加为"
print("\n=== 需要清理的 Jira ===")
to_delete = []
for jira, items in sorted(jira_groups.items()):
    results = set(i['result'] for i in items)
    has_success = '成功' in results
    has_fail = '失败' in results

    if not (has_success and has_fail):
        continue

    # 找失败且人工审核含"时间添加为"的
    fail_items = [i for i in items if i['result'] == '失败' and '时间添加为' in i['review']]
    if not fail_items:
        continue

    print(f"\n{jira}: 共{len(items)}条 (成功{sum(1 for i in items if i['result']=='成功')}, 失败{sum(1 for i in items if i['result']=='失败')})")
    for i in items:
        marker = '!!' if i['result'] == '失败' and '时间添加为' in i['review'] else '  '
        print(f"  {marker} [{i['result']}] {i['done_time']} review={i['review'][:80]}")

    # 多个失败含"时间添加为"的，只保留最新的失败，删除旧的
    fail_with_review = sorted(fail_items, key=lambda x: x['done_time'], reverse=True)
    if len(fail_with_review) > 1:
        for old in fail_with_review[1:]:
            to_delete.append(old['record_id'])
            print(f"  -> 删除旧失败: {old['done_time']} ({old['record_id']})")
        # 有成功兜底，最新的失败也删
        to_delete.append(fail_with_review[0]['record_id'])
        print(f"  -> 删除失败(有成功兜底): {fail_with_review[0]['done_time']} ({fail_with_review[0]['record_id']})")
    elif has_success:
        for f in fail_items:
            to_delete.append(f['record_id'])
            print(f"  -> 删除失败(有成功兜底): {f['done_time']} ({f['record_id']})")

print(f"\n\n共需删除 {len(to_delete)} 条记录")

# 执行删除
if to_delete:
    print("\n开始删除...")
    from src.clients import feishu_client
    for i in range(0, len(to_delete), 100):
        batch = to_delete[i:i+100]
        try:
            feishu_client.batch_delete_records(app_token, table_id, batch)
            print(f"  已删除 {len(batch)} 条 ({i+1}-{i+len(batch)})")
        except Exception as e:
            print(f"  删除失败: {e}")
    print("清理完成!")
else:
    print("无需清理")
