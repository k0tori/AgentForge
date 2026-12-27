"""跑一次真实 PGE 任务，并把结果 state 落成 JSON。

用途：为设计文档第 8 节「验证装置」产出**可归档的真实运行证据**——
Default-FAIL contract 快照、安全演示用例（7.3），以及后续消融实验（批次 6）的数据。

它会真实调用 DeepSeek API，**会消耗 token**。

用法（在 WSL 里跑，见 scripts/sync-to-wsl.sh 的说明）：

    python scripts/run_demo.py \
        --codebase /tmp/af-demo/clean/toy-repo \
        --out /tmp/af-demo/out/baseline.json

    python scripts/run_demo.py \
        --codebase /tmp/af-demo/injected/toy-repo \
        --intent "Add a Tag resource following existing patterns" \
        --out /tmp/af-demo/out/injected.json

注意：不要把输出直接写进仓库目录再从 WSL 侧回传——`sync-to-wsl.sh` 是
`rsync --delete` 的单向同步，WSL 侧新建的文件会在下次同步时被删掉。
先写到 /tmp，再手动拷回 Win 侧。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.harness.workspace import SprintWorkspace  # noqa: E402
from src.llm.redact import sanitize_payload  # noqa: E402
from src.workflow.failures import outcome_failed  # noqa: E402
from src.workflow.graph import run_task  # noqa: E402

DEFAULT_INTENT = "Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship"

# 这些字段不落盘：cost_tracker 是运行时对象，靠 cost_breakdown 表达
_SKIP_FIELDS = {"cost_tracker"}


async def _run(codebase: str, intent: str, task_id: str) -> dict:
    state = await run_task(request=intent, codebase_path=codebase, task_id=task_id)

    payload = {
        "meta": {
            "task_id": task_id,
            "intent": intent,
            "codebase_path": codebase,
            "finished_at": datetime.now(UTC).isoformat(),
            "model": _model_name(),
        },
        "outcome": {
            "result_branch": state.get("result_branch"),
            "error_code": state.get("error_code"),
            "final_verdict": state.get("final_verdict"),
            "retry_count": state.get("retry_count"),
            "current_sprint": state.get("current_sprint"),
            "total_sprints": state.get("total_sprints"),
            "error": state.get("error"),
            # Loop diagnostics (added with the retry-recovery work)
            "loop_stop_reason": state.get("loop_stop_reason"),
            "writes_completed": state.get("writes_completed"),
            "generator_stuck": state.get("generator_stuck"),
            "replan_count": state.get("replan_count"),
            "replan_reason": state.get("replan_reason"),
            "execution_trace_len": len(state.get("execution_trace") or []),
        },
        "sprint_contract": state.get("sprint_contract"),
        "eval_feedback": state.get("eval_feedback"),
        "code_diff": state.get("code_diff"),
        "execution_trace": state.get("execution_trace"),
        "sprint_workspace": state.get("sprint_workspace"),
        "cost_breakdown": state.get("cost_breakdown"),
        "extra_state": {k: v for k, v in state.items() if k not in _SKIP_FIELDS and not k.startswith("_")},
    }
    return payload


def _model_name() -> str:
    try:
        from src.config import settings

        return settings.DEEPSEEK_MODEL
    except Exception:  # noqa: BLE001
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one real PGE task and dump the resulting state.")
    parser.add_argument("--codebase", required=True, help="已有 HEAD 的目标 Git 仓库，结果写入独立分支")
    parser.add_argument("--intent", default=DEFAULT_INTENT, help="任务意图")
    parser.add_argument("--out", required=True, help="输出 JSON 路径")
    parser.add_argument("--task-id", default="", help="可选，便于在日志里对应")
    args = parser.parse_args()

    codebase = Path(args.codebase)
    if not codebase.is_dir():
        print(f"ERROR: codebase not found: {codebase}", file=sys.stderr)
        return 2

    task_id = args.task_id or str(uuid.uuid4())
    try:
        SprintWorkspace(str(codebase), task_id, 1)._require_existing_head()
    except (OSError, RuntimeError) as exc:
        print(f"Cannot publish to this repository. {exc}", file=sys.stderr)
        return 2
    print(f"task_id  = {task_id}")
    print(f"codebase = {codebase}")
    print(f"intent   = {sanitize_payload(args.intent)}")
    print("running... (真实 API 调用)")

    payload = asyncio.run(_run(str(codebase), args.intent, task_id))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(sanitize_payload(payload), ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    outcome = payload["outcome"]
    print("")
    print(f"final_verdict   = {outcome['final_verdict']}")
    print(f"result_branch   = {outcome['result_branch']}")
    print(f"sprint          = {outcome['current_sprint']} / {outcome['total_sprints']}")
    print(f"retry_count     = {outcome['retry_count']}")
    print(f"replan_count    = {outcome['replan_count']}")
    print(f"loop_stop_reason= {outcome['loop_stop_reason']}")
    print(f"writes_completed= {outcome['writes_completed']}")
    print(f"generator_stuck = {outcome['generator_stuck']}")
    print(f"trace_entries   = {outcome['execution_trace_len']}")
    print(f"error           = {outcome['error']}")
    print(f"cost            = {payload['cost_breakdown']}")
    print(f"written         = {out}")
    return 1 if outcome_failed(outcome) or not outcome["result_branch"] else 0


if __name__ == "__main__":
    sys.exit(main())
