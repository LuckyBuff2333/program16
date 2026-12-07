#!/bin/bash
# 运行33条验证脚本
export PYTHONUNBUFFERED=1
cd "$(dirname "$0")/.."
source .venv/bin/activate
python scripts/verify_33_extract.py
