#!/bin/bash
# 校准库每小时 settle(回填已开赛比分)。修复 type=6 窗口窄 + 每天只跑一次导致的结算积压
# (11-29 实测: 每天 03:40 settle 只回填 0-158 行, 566 场已开赛只结 27 场)。
# launchd com.sportsbettingpro.calibration_wide_settle 每小时 :17 调用。
cd /Users/wangyao/SportsBettingPro || exit 1
LOCK=data/storage/.calibration_wide.lock
# mkdir 原子锁: 防与每日 build/settle(03:40) 并发写 CSV。超 10min 陈旧锁强制清除(防进程崩溃残留)。
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -mmin +10 2>/dev/null)" ]; then
    rm -rf "$LOCK" && mkdir "$LOCK" 2>/dev/null || exit 0
  else
    exit 0
  fi
fi
trap 'rm -rf "$LOCK" 2>/dev/null' EXIT
exec >> data/logs/calibration_wide_settle.log 2>&1
echo "===== $(date '+%Y-%m-%d %H:%M:%S') settle ====="
.venv312/bin/python scripts/build_calibration_wide.py --settle
# 2026-12-01 滚球全量校准样本 settle(回填滚球赛果, bsc 基准滚球口径)。量少, 限流 break 保护。
echo "===== $(date '+%Y-%m-%d %H:%M:%S') live-cal settle ====="
.venv312/bin/python scripts/build_live_calibration.py --settle-only
