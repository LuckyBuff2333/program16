#!/bin/bash
# 从日志中分析33条Jira的失败原因
LOG="/home/ai-agent-ladt/文档/program16/logs/app_2026-11-25.log"
CASES=(
"VCU-562169" "VCU-562147" "VCU-561958" "VCU-561880" "VCU-561871"
"VCU-561865" "VCU-561855" "VCU-561854" "VCU-561843" "VCU-561836"
"VCU-561799" "VCU-561788" "VCU-561757" "VCU-561756" "VCU-561755"
"VCU-561752" "VCU-561746" "VCU-561744" "VCU-561743" "VCU-561737"
"VCU-561735" "VCU-561734" "VCU-561720" "VCU-561713" "VCU-561700"
"VCU-561682" "VCU-561680" "VCU-561679" "VCU-561666" "VCU-561653"
"VCU-561623" "VCU-561592" "VCU-561576"
)

echo "===== 各案例关键诊断信息 ====="
for c in "${CASES[@]}"; do
    echo ""
    echo "━━━ $c ━━━"
    # 权威时间探测
    grep "$c" "$LOG" | grep -E "(main 文件|提取时间|无权威|无日志|校验|未通过|校验通过)" | head -3
    # 视频提取结果
    grep "$c" "$LOG" | grep -E "(视频帧提取.*候选|视频帧提取.*通过|视频帧提取.*缓存命中)" | head -3
    # 文本提取
    grep "$c" "$LOG" | grep -E "(提取到时间|不可信|跳过)" | head -3
    # 图片OCR
    grep "$c" "$LOG" | grep -E "(图片 OCR|OCR 质量)" | head -2
done
