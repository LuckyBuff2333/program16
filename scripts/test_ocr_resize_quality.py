"""测试大图预缩放对OCR识别质量的影响"""
import sys, os, time, cv2, numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.services import server_legacy as sl

TESTS = [
    ("1080p (2.07MP)", 1080, 1920, [
        ("2026-11-04 13:25:30", 200, 100, 2.0, (255,255,255)),
        ("System Normal", 200, 200, 1.2, (0,255,0)),
        ("Speed 60kmh", 200, 300, 1.5, (0,200,255)),
    ]),
    ("4K (8.3MP)", 2160, 3840, [
        ("2026-11-04 13:25:30", 400, 200, 4.0, (255,255,255)),
        ("System Normal", 400, 400, 2.4, (0,255,0)),
        ("Speed 60kmh", 400, 600, 3.0, (0,200,255)),
    ]),
    ("12MP (4000x3000)", 3000, 4000, [
        ("2026-11-03 14:30:25", 500, 300, 5.0, (255,255,255)),
        ("Power Mode Run", 500, 600, 3.0, (0,255,0)),
        ("Battery 85", 500, 900, 3.5, (0,200,255)),
    ]),
    ("480p (0.3MP)", 480, 640, [
        ("2026-11-04 09:15:42", 50, 80, 1.0, (255,255,255)),
        ("Status OK", 50, 160, 0.8, (0,255,0)),
    ]),
]

results = []
for name, h, w, texts in TESTS:
    img = np.ones((h, w, 3), dtype=np.uint8) * 40
    for txt, x, y, sz, clr in texts:
        cv2.putText(img, txt, (x, y), cv2.FONT_HERSHEY_SIMPLEX, sz, clr, max(1, int(sz)))
    t0 = time.time()
    r = sl._rapid_ocr_readtext(img)
    ms = (time.time() - t0) * 1000
    avg_c = sum(c for _,_,c in r) / max(len(r), 1)
    
    results.append({
        'name': name, 'h': h, 'w': w, 'mp': h*w/1e6,
        'count': len(r), 'avg_conf': avg_c, 'ms': ms,
        'orig': [t[0] for t in texts],
        'recognized': [(tx, c) for _,tx,c in r]
    })

# 输出到文件
out_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 
                        "data", "cache", "ocr_resize_test_result.txt")
with open(out_path, 'w') as f:
    for r in results:
        f.write(f"\n{'='*60}\n")
        f.write(f"  {r['name']}  ({r['mp']:.1f}MP)\n")
        f.write(f"  识别: {r['count']} 条 | avg_conf={r['avg_conf']:.3f} | {r['ms']:.0f}ms\n")
        f.write(f"  原文: {r['orig']}\n")
        for tx, c in r['recognized']:
            f.write(f"    [{c:.3f}] {tx}\n")
    
    f.write(f"\n{'='*60}\n")
    f.write(f"  汇总\n")
    for r in results:
        f.write(f"  {r['name']:20s}: {r['count']}条 conf={r['avg_conf']:.3f} {r['ms']:.0f}ms\n")
    f.write(f"  OOM冷却: {sl._ocr_oom_cooldown_until}\n")

print(f"结果已写入: {out_path}")
