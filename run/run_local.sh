#!/bin/bash

set -e

# -----------------------------
# 切换到项目根目录（脚本所在目录的上一级）
# -----------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

echo "=== IPTV 本地构建开始 ==="

# -----------------------------
# 0. 自动创建虚拟环境（如果不存在）
# -----------------------------
if [ ! -d "venv" ]; then
    echo "=== 创建虚拟环境 venv ==="
    python3 -m venv venv
fi

echo "=== 激活虚拟环境 ==="
source venv/bin/activate

# -----------------------------
# 1. 安装依赖（仅安装到 venv，不污染系统）
# -----------------------------
echo "=== 安装依赖（虚拟环境） ==="
pip install --upgrade pip
pip install pillow numpy opencv-python-headless requests

# -----------------------------
# 2. 排序方式
# -----------------------------
SORT_MODE="高质量 → 本地源"
echo "使用排序方式：$SORT_MODE"

# -----------------------------
# 3. 构建 CCTV
# -----------------------------
echo "=== 构建 CCTV ==="
python3 scripts/build_job.py cctv "$SORT_MODE"

# -----------------------------
# 4. 构建 卫视
# -----------------------------
echo "=== 构建 卫视 ==="
python3 scripts/build_job.py satellite "$SORT_MODE"

# -----------------------------
# 5. 合并 cache.json（本地没有 merged/ 时保留现有缓存）
# -----------------------------
echo "=== 合并 cache.json ==="
python3 scripts/merge_cache.py

# -----------------------------
# 6. 合并最终输出（M3U / TXT / README / 状态文件统一由脚本生成）
# -----------------------------
echo "=== 合并最终输出 ==="
python3 scripts/merge_state_files.py

echo "=== IPTV 本地构建完成 ==="
echo "输出文件位于：output/"
