#!/bin/bash
# lint.sh - AgentForge 的 lint 门禁
#
# 为什么要固化成脚本（见 docs/implementation-audit-2026-10-04.md 缺陷 10）：
#   仓库曾有 39 个 ruff 错误长期无人察觉，而 `run_lint` 恰恰是 Evaluator 的 Sensor 之一。
#   一个以「Harness 严谨性」为核心卖点的项目，自己的 lint 门禁必须是绿的。
#   把门禁写进脚本，是为了让它不依赖"有人记得跑"。
#
# 用法：
#   bash scripts/lint.sh          # 只检查，非零退出即门禁失败
#   bash scripts/lint.sh --fix    # 先自动修复可修复项，再检查

set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

MODE="${1:-check}"

case "$MODE" in
  --fix) ;;
  check|"") ;;
  *)
    echo "Usage: $0 [--fix]" >&2
    exit 1
    ;;
esac

if [ "$MODE" = "--fix" ]; then
  echo "== ruff check --fix =="
  ruff check --fix .
fi

echo "== ruff check . =="
ruff check .
rc=$?

if [ $rc -ne 0 ]; then
  echo ""
  echo "LINT GATE FAILED (exit $rc)." >&2
  exit $rc
fi

echo ""
echo "LINT GATE PASSED."
