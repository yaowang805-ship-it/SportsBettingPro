#!/bin/bash
# 宽样本校准库每日任务: 先 build 落盘新 BB∩Pin 比赛, 再 settle 回填已结束赛果。
# launchd com.sportsbettingpro.calibration_wide 每天 03:40 调用。
# 2026-11-29 加锁: 与每小时 settle(calibration_wide_settle_hourly.sh) 共享同一 mkdir 锁, 防并发写 CSV。
cd /Users/wangyao/SportsBettingPro || exit 1
LOCK=data/storage/.calibration_wide.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -mmin +10 2>/dev/null)" ]; then
    rm -rf "$LOCK" && mkdir "$LOCK" 2>/dev/null || exit 0
  else
    exit 0
  fi
fi
trap 'rm -rf "$LOCK" 2>/dev/null' EXIT
LOG=data/logs/calibration_wide.log
{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') build ====="
  .venv312/bin/python scripts/build_calibration_wide.py
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') settle ====="
  .venv312/bin/python scripts/build_calibration_wide.py --settle
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') orchestrate ====="
  .venv312/bin/python scripts/calibration_orchestrate.py
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') live-cal settle+fit ====="
  .venv312/bin/python scripts/build_live_calibration.py --save
} >> "$LOG" 2>&1
