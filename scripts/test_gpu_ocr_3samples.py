"""测试 GPU OCR 效果：抽 3 条样本验证"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import pipeline

# 3 个样本
SAMPLES = [
    {"jira号": "VCU-563921", "触发时间": "2026-11-03 13:23:21"},
    {"jira号": "VCU-564056", "触发时间": "2026-11-03 14:41:00"},
    {"jira号": "VCU-564288", "触发时间": "2026-11-03 12:59:00"},
]

def main():
    print("=" * 60)
    print("GPU OCR 效果测试 - 3 条样本")
    print("=" * 60)
    
    rows = []
    for s in SAMPLES:
        rows.append({
            "jira号": s["jira号"],
            "分析问题时间": s["触发时间"],
            "AI分析结果(飞书链接)": "",
            "AI评论总结": "",
            "rootcause": "",
            "结果置信度": "",
        })
    
    print(f"\n开始处理 {len(rows)} 条记录...\n")
    
    try:
        result = pipeline.run_pipeline(rows)
        
        print("\n" + "=" * 60)
        print("测试结果")
        print("=" * 60)
        
        for row in result["rows"]:
            jira = row.get("jira号", "")
            trigger = row.get("分析问题时间", "")
            status = row.get("补充状态", "")
            conf = row.get("结果置信度", "")
            print(f"\n{jira}:")
            print(f"  触发时间: {trigger}")
            print(f"  状态: {status}")
            print(f"  置信度: {conf}")
        
        print("\n" + "=" * 60)
        print(f"统计: {result['stats']}")
        print("=" * 60)
        
    except Exception as e:
        print(f"\n错误: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    main()
