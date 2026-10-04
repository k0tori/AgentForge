#!/bin/bash
# sync-to-wsl.sh - 单向同步 Windows 侧源码到 WSL 运行/测试环境
#
# 约定（见 AGENTS.md / 项目记忆）：
#   - 主工作区 = Windows 侧 G:\AgentForge（开发、编辑、提交都在这里）
#   - WSL 侧 ~/projects/AgentForge 只是运行与测试环境（原生 ext4，pytest 约 30s，
#     而直接在 /mnt/g 上跑要 410s）。不要在 WSL 侧改代码，同步会把它覆盖回 Win 侧状态。
#
# 用法（在 WSL 里执行）：
#   bash /mnt/g/AgentForge/scripts/sync-to-wsl.sh           # 只同步
#   bash /mnt/g/AgentForge/scripts/sync-to-wsl.sh --test    # 同步后跑测试
#   bash /mnt/g/AgentForge/scripts/sync-to-wsl.sh --dry     # 干跑，只看差异不改动

set -uo pipefail

SRC="/mnt/g/AgentForge/"
DST="$HOME/projects/AgentForge/"

# venv 与各类缓存保持两侧独立：WSL 侧的 .venv 是原生 ext4 上的，重建成本极低但不该被覆盖
EXCLUDES=(
  --exclude '.venv/'
  --exclude '__pycache__/'
  --exclude '*.pyc'
  --exclude '.pytest_cache/'
  --exclude '.ruff_cache/'
  --exclude '.mypy_cache/'
  --exclude '.codegraph/'
)

if [ ! -d "$SRC" ]; then
  echo "Error: source not found: $SRC" >&2
  echo "       Windows drive may be unmounted, or path moved." >&2
  exit 1
fi

if ! command -v rsync >/dev/null 2>&1; then
  echo "Error: rsync not installed. Run: sudo apt install -y rsync" >&2
  exit 1
fi

mkdir -p "$DST"

MODE="${1:-sync}"

case "$MODE" in
  --dry)
    echo "== DRY RUN (no changes will be made) =="
    rsync -a --delete --itemize-changes --dry-run "${EXCLUDES[@]}" "$SRC" "$DST"
    echo ""
    echo "Dry run done. Re-run without --dry to apply."
    exit 0
    ;;
  --test)
    ;;
  sync|"")
    ;;
  *)
    echo "Usage: $0 [--dry|--test]" >&2
    exit 1
    ;;
esac

echo "== Syncing =="
echo "   src: $SRC"
echo "   dst: $DST"
echo ""

rsync -a --delete --itemize-changes "${EXCLUDES[@]}" "$SRC" "$DST"
rc=$?

if [ $rc -ne 0 ]; then
  echo "Error: rsync failed with code $rc" >&2
  exit $rc
fi

count=$(find "$DST" -type f -not -path '*/.venv/*' -not -path '*/.git/*' -not -path '*__pycache__*' 2>/dev/null | wc -l)
echo ""
echo "Sync complete. $count files in WSL workspace."

if [ "$MODE" = "--test" ]; then
  echo ""
  echo "== Running tests (WSL native ext4) =="
  cd "$DST" || exit 1
  if [ ! -d .venv ]; then
    echo "Error: no .venv in $DST" >&2
    echo "       Rebuild with: uv venv --python 3.12 && uv pip install -e '.[dev]'" >&2
    exit 1
  fi
  # shellcheck disable=SC1091
  source .venv/bin/activate
  pytest -m "not integration" -q
fi
