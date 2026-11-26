"""简单测试 GPU OCR 效果：直接调用 OCR 引擎，不经过完整流程"""
import sys
import os
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np
from src.services import server_legacy

def test_ocr_on_sample():
    """测试 OCR 引擎性能"""
    print("=" * 60)
    print("GPU OCR 直接测试")
    print("=" * 60)
    
    # 创建一个测试图像（模拟车机屏幕时间显示）
    img = np.ones((200, 400, 3), dtype=np.uint8) * 255
    
    # 添加时间文本
    cv2.putText(img, "2026-11-03 14:30:25", (50, 100), 
                cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 2)
    cv2.putText(img, "System Ready", (50, 150), 
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 100, 0), 2)
    
    # 测试 OCR
    print("\n1. 初始化 OCR 引擎...")
    start = time.time()
    engine = server_legacy._get_rapid_ocr()
    init_time = time.time() - start
    print(f"   初始化耗时: {init_time:.2f}s")
    
    if engine is None:
        print("   ❌ OCR 引擎初始化失败")
        return
    
    print("\n2. 执行 OCR 识别...")
    start = time.time()
    results = server_legacy._rapid_ocr_readtext(img)
    ocr_time = time.time() - start
    
    print(f"   OCR 耗时: {ocr_time*1000:.0f}ms")
    print(f"   识别结果: {len(results)} 条")
    
    for i, (bbox, text, conf) in enumerate(results):
        print(f"   [{i+1}] {text} (conf={conf:.3f})")
    
    # GPU 状态
    print("\n3. GPU 状态:")
    try:
        import subprocess
        r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", 
                          "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            parts = r.stdout.strip().split(',')
            if len(parts) >= 2:
                print(f"   GPU 利用率: {parts[0].strip()}%")
                print(f"   显存使用: {parts[1].strip()} MiB")
    except Exception as e:
        print(f"   无法获取 GPU 状态: {e}")
    
    # 多次测试取平均
    print("\n4. 性能测试 (5次)...")
    times = []
    for i in range(5):
        start = time.time()
        server_legacy._rapid_ocr_readtext(img)
        times.append(time.time() - start)
    
    avg_time = sum(times) / len(times)
    print(f"   平均耗时: {avg_time*1000:.0f}ms")
    print(f"   最快: {min(times)*1000:.0f}ms")
    print(f"   最慢: {max(times)*1000:.0f}ms")
    
    print("\n" + "=" * 60)
    print("测试完成")
    print("=" * 60)

if __name__ == "__main__":
    test_ocr_on_sample()
