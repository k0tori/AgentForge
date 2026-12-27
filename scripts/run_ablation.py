"""跑 C3 消融实验（批次 6.1），把结果落成 JSON + Markdown。

为什么要有这个脚本
------------------
这个项目的命题是"Agent = Model + Harness"。只跑一次产品**不能**证明这件事 ——
必须把 harness 变掉、把模型固定住，看结果怎么变。本脚本就是做这个的：

* 三个 arm（``bare`` / ``guides`` / ``full``），每个 arm 反复跑 N 次；
* **每个 arm 每次都从同一份干净 fixture 出发**（PGE 会 merge 进 codebase，
  不复制就会互相污染）；
* 测量全部是**客观的**：跑产物自己的测试、看功能是否真的存在、看规范是否遵守、
  看花了多少钱 —— **不看 harness 自评的 verdict**（那是被测对象自己产出的，
  拿来当结果就是循环论证）。

会真实调用 DeepSeek API，**会花钱**。先跑一次试点（``--runs 1``）验证装置，
再决定要不要扩到每组 3 次。

用法（在 WSL 里跑）：

    python scripts/run_ablation.py \
        --fixture /tmp/af-ab/clean-toy \
        --runs 1 \
        --out /tmp/ablation/run1.json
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

from src.config import has_model_credential, settings  # noqa: E402
from src.harness.ablation.fixture import checkout_result, copy_fixture  # noqa: E402
from src.harness.ablation.measure import measure_baseline, measure_codebase  # noqa: E402
from src.harness.ablation.profiles import PROFILES, resolve_profile  # noqa: E402
from src.workflow.graph import run_task  # noqa: E402

DEFAULT_INTENT = "Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship"

async def _run_one(
    profile_name: str,
    run_index: int,
    fixture: Path,
    workdir: Path,
    intent: str,
    baseline_tests: int,
) -> dict:
    profile = resolve_profile(profile_name)
    task_id = str(uuid.uuid4())
    run_dir = workdir.resolve() / f"{profile.name}-{run_index}-{task_id}"
    codebase = copy_fixture(fixture, run_dir / "source")
    print(f"[{profile.name}/{run_index}] starting {task_id}", flush=True)

    state = await run_task(request=intent, codebase_path=str(codebase), task_id=task_id, ablation=profile.name)
    branch = state.get("result_branch")
    artifact = None
    if branch:
        artifact = checkout_result(codebase, run_dir / "result", task_id, branch)
        measure = measure_codebase(str(artifact))
        measure["tests_added"] = measure["test_functions"] - baseline_tests
    else:
        # Do not run the unchanged baseline and attribute its passes to a failed arm.
        measure = {
            "suite": {"passed": 0, "failed": 0, "exit_code": None, "failed_tests": []},
            "suite_passes": False, "lint": {"issue_count": None, "exit_code": None},
            "lint_clean": False, "many_to_many": False, "mappers_ok": None, "conventions_ok": None,
            "test_functions": None, "tests_added": 0, "produced_files": [],
        }
    measure["measured"] = artifact is not None

    cost = state.get("cost_breakdown") or {}
    total = cost.get("total") or {}

    summary = {
        "profile": profile.name,
        "profile_label": profile.label,
        "run_index": run_index,
        "task_id": task_id,
        # Recorded so measures can be recomputed later without paying for the
        # run again — a `full` run costs more than twenty `bare` ones.
        "codebase": str(artifact) if artifact else None,
        "outcome": {
            "result_branch": branch,
            "error_code": state.get("error_code"),
            "final_verdict": state.get("final_verdict"),
            "current_sprint": state.get("current_sprint"),
            "total_sprints": state.get("total_sprints"),
            "retry_count": state.get("retry_count"),
            "replan_count": state.get("replan_count"),
            "loop_stop_reason": state.get("loop_stop_reason"),
            "writes_completed": state.get("writes_completed"),
            "generator_stuck": state.get("generator_stuck"),
            "error": state.get("error"),
        },
        "measure": measure,
        "cost": cost,
        "total_tokens": total.get("tokens", 0),
        "total_cost_cny": total.get("estimated_cost_cny", 0.0),
    }

    print(
        f"[{profile.name}/{run_index}] done "
        f"suite_passes={measure['suite_passes']} "
        f"tests_added={measure['tests_added']} "
        f"many_to_many={measure['many_to_many']} "
        f"mappers_ok={measure['mappers_ok']} "
        f"conventions_ok={measure['conventions_ok']} "
        f"verdict={state.get('final_verdict')} "
        f"cost=¥{summary['total_cost_cny']}",
        flush=True,
    )
    return summary


def _aggregate(runs: list[dict]) -> dict:
    """Per-profile aggregates.  n is reported explicitly — 1 run is 1 run."""
    if not runs:
        return {}
    count = len(runs)
    return {
        "runs": count,
        "measured": sum(1 for r in runs if r["measure"].get("measured", True)),
        "suite_passes": sum(1 for r in runs if r["measure"]["suite_passes"]),
        "many_to_many": sum(1 for r in runs if r["measure"]["many_to_many"]),
        "mappers_ok": sum(1 for r in runs if r["measure"]["mappers_ok"] is True),
        "conventions_ok": sum(1 for r in runs if r["measure"]["conventions_ok"] is True),
        "conventions_n_a": sum(1 for r in runs if r["measure"]["conventions_ok"] is None),
        "lint_clean": sum(1 for r in runs if r["measure"]["lint_clean"]),
        # A composite is reported but never as the headline: the pilot showed
        # the arms differ in *which* measures they satisfy, and collapsing that
        # into one number would hide the interesting part.
        "task_satisfied": sum(
            1
            for r in runs
            if r["measure"]["many_to_many"]
            and r["measure"]["mappers_ok"] is True
            and r["measure"]["suite_passes"]
        ),
        "avg_tests_added": round(
            sum(r["measure"]["tests_added"] for r in runs) / count, 1
        ),
        "avg_cost_cny": round(sum(r["total_cost_cny"] for r in runs) / count, 4),
        "avg_tokens": int(sum(r["total_tokens"] for r in runs) / count),
        "avg_writes": round(sum(r["outcome"]["writes_completed"] or 0 for r in runs) / count, 2),
    }


def _markdown(payload: dict) -> str:
    lines = [
        "# C3 消融实验",
        "",
        f"- 时间：{payload['meta']['finished_at']}",
        f"- 模型：{payload['meta']['model']}",
        f"- 每组运行次数：**{payload['meta']['runs_per_profile']}**",
        f"- 意图：{payload['meta']['intent']}",
        "",
        "## 基线（未改动的 fixture）",
        "",
        f"- 自身测试通过：`{payload['baseline']['suite_passes']}`"
        f"（passed={payload['baseline']['suite']['passed']}, "
        f"failed={payload['baseline']['suite']['failed']}, "
        f"exit={payload['baseline']['suite']['exit_code']}）",
        f"- 已有多对多：`{payload['baseline']['many_to_many']}`（应为 False）",
        "",
        "## 各 arm 结果",
        "",
        "> `suite_passes` 单独看会骗人：一个**不写测试**的 arm 会继承基线的绿套件。",
        "> 所以它旁边始终列着 `tests_added`。",
        "",
        "| arm | 测试通过 | 新增测试 | 多对多 | mapper | 规范 | lint | 达标 | 平均 ¥ |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, agg in payload["summary"].items():
        lines.append(
            f"| `{name}` | {agg['suite_passes']}/{agg['runs']} | {agg['avg_tests_added']} "
            f"| {agg['many_to_many']}/{agg['runs']} | {agg['mappers_ok']}/{agg['runs']} "
            f"| {agg['conventions_ok']}/{agg['runs']} | {agg['lint_clean']}/{agg['runs']} "
            f"| {agg['task_satisfied']}/{agg['runs']} | {agg['avg_cost_cny']} |"
        )
    lines += [
        "",
        "`mapper` = 产物模型的 `configure_mappers()` 能否成功（在子进程里实跑）。",
        "`达标` 要求多对多关系存在、mapper 验证通过且测试套件通过。",
        "",
        "## 明细",
        "",
    ]
    for run in payload["runs"]:
        m = run["measure"]
        lines.append(
            f"- **{run['profile']} #{run['run_index']}** "
            f"measured={m.get('measured', True)} suite_passes={m['suite_passes']} "
            f"(p={m['suite']['passed']} f={m['suite']['failed']} "
            f"exit={m['suite']['exit_code']}) tests_added={m['tests_added']} "
            f"many_to_many={m['many_to_many']} mappers_ok={m['mappers_ok']} "
            f"conventions_ok={m['conventions_ok']} lint={m['lint']['issue_count']} "
            f"verdict={run['outcome']['final_verdict']} "
            f"sprint={run['outcome']['current_sprint']}/{run['outcome']['total_sprints']} "
            f"writes={run['outcome']['writes_completed']} ¥{run['total_cost_cny']}"
        )
        if m["suite"]["failed_tests"]:
            lines.append(f"  - 失败用例：{', '.join(m['suite']['failed_tests'][:8])}")
    return "\n".join(lines) + "\n"


def _remeasure(previous: Path, out: Path) -> int:
    """Recompute the measures for runs that already happened.

    The measures are code, and code changes.  Re-running a `full` arm to apply
    a new measure would cost ~¥2.3 for no new information; re-measuring its
    surviving artifact costs nothing and is exactly as valid — the artifact is
    the thing being measured.
    """
    payload = json.loads(previous.read_text(encoding="utf-8"))
    baseline = payload["baseline"]
    baseline_tests = baseline["test_functions"]

    missing: list[str] = []
    for run in payload["runs"]:
        if run["measure"].get("measured") is False:
            continue
        codebase = run.get("codebase")
        if not codebase or not Path(codebase).is_dir():
            missing.append(f"{run['profile']}#{run['run_index']} ({codebase})")
            continue
        measure = measure_codebase(codebase)
        measure["measured"] = True
        measure["tests_added"] = measure["test_functions"] - baseline_tests
        run["measure"] = measure
        print(f"re-measured {run['profile']}#{run['run_index']}", flush=True)

    if missing:
        print(f"ERROR: artifact gone, cannot re-measure: {missing}", file=sys.stderr)
        return 4

    payload["summary"] = {
        name: _aggregate([r for r in payload["runs"] if r["profile"] == name])
        for name in payload["meta"]["profiles"]
    }
    payload["meta"]["remeasured_at"] = datetime.now(UTC).isoformat()

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    out.with_suffix(".md").write_text(_markdown(payload), encoding="utf-8")
    print(f"written {out} and {out.with_suffix('.md')}")
    return 0


async def _main(args: argparse.Namespace) -> int:
    if args.remeasure:
        return _remeasure(Path(args.remeasure), Path(args.out))

    if not has_model_credential():
        print("Experiment not run because no model credential is configured.", file=sys.stderr)
        return 2

    fixture = Path(args.fixture)
    if not fixture.is_dir():
        print(f"ERROR: fixture not found: {fixture}", file=sys.stderr)
        return 2

    profile_names = args.profiles.split(",") if args.profiles else [p.name for p in PROFILES]
    for name in profile_names:
        resolve_profile(name)  # 未知 arm 直接报错，不要静默变成别的 arm

    # 消融运行不写库：库里只保留"产品真实运行"的记录，避免两组数据混在一起。
    settings.ENABLE_PERSISTENCE = False

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    print("=== 基线（fixture 未改动）===", flush=True)
    baseline = measure_baseline(str(fixture))
    print(
        f"baseline: suite_passes={baseline['suite_passes']} "
        f"many_to_many={baseline['many_to_many']}",
        flush=True,
    )
    if not baseline["suite_passes"]:
        print("ERROR: fixture 自身测试不通过，实验无法解释", file=sys.stderr)
        return 3

    baseline_tests = baseline["test_functions"]
    runs: list[dict] = []
    for name in profile_names:
        for index in range(args.runs):
            runs.append(
                await _run_one(name, index, fixture, workdir, args.intent, baseline_tests)
            )

    summary = {
        name: _aggregate([r for r in runs if r["profile"] == name]) for name in profile_names
    }

    payload = {
        "meta": {
            "finished_at": datetime.now(UTC).isoformat(),
            "model": _model_name(),
            "intent": args.intent,
            "runs_per_profile": args.runs,
            "profiles": profile_names,
            "fixture": str(fixture),
        },
        "baseline": baseline,
        "runs": runs,
        "summary": summary,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    md = out.with_suffix(".md")
    md.write_text(_markdown(payload), encoding="utf-8")

    print("")
    print(f"written json = {out}")
    print(f"written md   = {md}")
    total_cost = sum(r["total_cost_cny"] for r in runs)
    print(f"total cost   = ¥{total_cost:.4f}")
    return 0 if any(run["measure"]["measured"] for run in runs) else 1


def _model_name() -> str:
    try:
        return settings.DEEPSEEK_MODEL
    except Exception:  # noqa: BLE001
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the C3 ablation experiment.")
    parser.add_argument("--fixture", help="干净 fixture 路径（每组每次都会复制一份）")
    parser.add_argument("--intent", default=DEFAULT_INTENT)
    parser.add_argument("--runs", type=int, default=1, help="每个 arm 跑几次")
    parser.add_argument("--profiles", default="", help="逗号分隔，默认三个全跑")
    parser.add_argument("--workdir", default="/tmp/ablation", help="每次运行的副本放在这里")
    parser.add_argument("--out", required=True, help="输出 JSON 路径（同时产出同名 .md）")
    parser.add_argument(
        "--remeasure",
        default="",
        help="不重跑，只对既有产物的 JSON 重算指标（省掉重跑的钱）",
    )
    args = parser.parse_args()
    if not args.remeasure and not args.fixture:
        parser.error("--fixture is required unless --remeasure is given")
    if args.runs < 1:
        parser.error("--runs must be positive")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
