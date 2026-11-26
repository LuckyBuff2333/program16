"""分析指定 Jira 号在日志中的执行状态"""
import sys

vcus_str = 'VCU-561797,VCU-568688,VCU-568791,VCU-568792,VCU-568810,VCU-568885,VCU-568887,VCU-568889,VCU-568890,VCU-568891,VCU-568893,VCU-568894,VCU-568897,VCU-568898,VCU-568899,VCU-568900,VCU-568901,VCU-568903,VCU-568904,VCU-568906,VCU-568907,VCU-568908,VCU-568910,VCU-568912,VCU-568913,VCU-568914,VCU-568915,VCU-568916,VCU-568917,VCU-568918,VCU-568920,VCU-568921,VCU-568922,VCU-568923,VCU-568924,VCU-568925,VCU-568926,VCU-568927,VCU-568928,VCU-568929,VCU-568930,VCU-568931,VCU-568933,VCU-568934,VCU-568935,VCU-568937,VCU-568938,VCU-568939,VCU-568940,VCU-568941,VCU-568943,VCU-568944,VCU-568945,VCU-568946,VCU-568947,VCU-568949,VCU-568950,VCU-568951,VCU-568952,VCU-568953,VCU-568957,VCU-568958,VCU-568959,VCU-568962,VCU-568963,VCU-568964,VCU-568965,VCU-568966,VCU-568968,VCU-568969,VCU-568971,VCU-568972,VCU-568974,VCU-568975,VCU-568978,VCU-568979,VCU-568980,VCU-568981,VCU-568982,VCU-568984,VCU-568985,VCU-568987,VCU-568988,VCU-568989,VCU-568990,VCU-568991,VCU-568992,VCU-568993,VCU-568994,VCU-568995,VCU-568996,VCU-568997,VCU-568998,VCU-568999,VCU-569001,VCU-569002,VCU-569003,VCU-569006,VCU-569007,VCU-569008,VCU-569009,VCU-569010,VCU-569012,VCU-569015,VCU-569016,VCU-569017,VCU-569018,VCU-569019,VCU-569021,VCU-569022,VCU-569023,VCU-569024,VCU-569025,VCU-569026,VCU-569027,VCU-569028,VCU-569029,VCU-569031,VCU-569032,VCU-569033,VCU-569035,VCU-569036,VCU-569037,VCU-569040,VCU-569043,VCU-569045,VCU-569046,VCU-569050,VCU-569051,VCU-569053,VCU-569054,VCU-569056,VCU-569057,VCU-569059,VCU-569061,VCU-569062,VCU-569063,VCU-569065,VCU-569066,VCU-569067,VCU-569068,VCU-569069,VCU-569072,VCU-569073,VCU-569075,VCU-569076,VCU-569077,VCU-569078,VCU-569079,VCU-569080,VCU-569081,VCU-569082,VCU-569084,VCU-569086,VCU-569088,VCU-569090,VCU-569093,VCU-569094,VCU-569097,VCU-569098,VCU-569099,VCU-569102,VCU-569103,VCU-569108'
vcus = set(vcus_str.strip().split(','))

# 逐行扫描，收集每个 VCU 的关键事件
events = {v: [] for v in vcus}

log_path = 'logs/app_online.log'
with open(log_path, 'r') as f:
    for line in f:
        for v in vcus:
            if v in line:
                # 只关注 11-25 和 11-26 的日志
                if '2026-11-25' in line or '2026-11-26' in line:
                    if 'HTTP 504' in line:
                        events[v].append(('504', line.strip()[:150]))
                    elif '跳过去重' in line:
                        events[v].append(('dedup_skip', line.strip()[:150]))
                    elif '回填成功' in line:
                        events[v].append(('success', line.strip()[:150]))
                    elif '分析流程完成' in line:
                        events[v].append(('done', line.strip()[:150]))
                    elif '分析失败' in line:
                        events[v].append(('fail', line.strip()[:150]))
                    elif 'success=False' in line:
                        events[v].append(('task_fail', line.strip()[:150]))
                    elif '已入队' in line and 'ARQ' in line:
                        events[v].append(('enqueued', line.strip()[:150]))
                    elif '时间过滤后日志为空' in line:
                        events[v].append(('empty_filter', line.strip()[:150]))

# 统计
stats = {'504_fail': [], 'dedup_skip': [], 'success': [], 'other_fail': [], 'enqueued_unknown': [], 'no_events': []}

for v in sorted(vcus):
    evts = events[v]
    if not evts:
        stats['no_events'].append(v)
        continue
    
    has_504 = any(e[0] == '504' for e in evts)
    has_dedup = any(e[0] == 'dedup_skip' for e in evts)
    has_success = any(e[0] == 'success' for e in evts)
    has_done = any(e[0] == 'done' for e in evts)
    has_fail = any(e[0] in ('fail', 'task_fail') for e in evts)
    has_empty = any(e[0] == 'empty_filter' for e in evts)
    
    if has_success or has_done:
        stats['success'].append(v)
    elif has_504:
        stats['504_fail'].append(v)
    elif has_dedup:
        stats['dedup_skip'].append(v)
    elif has_fail or has_empty:
        stats['other_fail'].append(v)
    else:
        stats['enqueued_unknown'].append(v)

print(f"总计 {len(vcus)} 个 Jira 号（11月25日-26日日志）:")
print(f"  HTTP 504 网关超时: {len(stats['504_fail'])} 个")
print(f"  延迟重试去重跳过: {len(stats['dedup_skip'])} 个")
print(f"  分析成功: {len(stats['success'])} 个")
print(f"  其他失败(含时间过滤为空): {len(stats['other_fail'])} 个")
print(f"  仅入队无后续: {len(stats['enqueued_unknown'])} 个")
print(f"  日志中无记录: {len(stats['no_events'])} 个")
print()

if stats['504_fail']:
    print(f"--- HTTP 504 失败 ({len(stats['504_fail'])} 个) ---")
    for v in stats['504_fail'][:5]:
        print(f"  {v}")
        for e in events[v][:3]:
            print(f"    [{e[0]}] {e[1][:120]}")
    if len(stats['504_fail']) > 5:
        print(f"  ... 等共 {len(stats['504_fail'])} 个")
print()

if stats['other_fail']:
    print(f"--- 其他失败 ({len(stats['other_fail'])} 个) ---")
    for v in stats['other_fail'][:5]:
        print(f"  {v}")
        for e in events[v][:3]:
            print(f"    [{e[0]}] {e[1][:120]}")
print()

if stats['enqueued_unknown']:
    print(f"--- 仅入队无后续 ({len(stats['enqueued_unknown'])} 个) ---")
    for v in stats['enqueued_unknown'][:10]:
        print(f"  {v}")
print()

if stats['no_events']:
    print(f"--- 无日志记录 ({len(stats['no_events'])} 个) ---")
    for v in stats['no_events'][:10]:
        print(f"  {v}")
