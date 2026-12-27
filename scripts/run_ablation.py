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
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.codebase_archive import MAX_GZIP  # noqa: E402
from src.config import has_model_credential, settings  # noqa: E402
from src.harness.ablation.archive import save_snapshot, unpack_snapshot  # noqa: E402
from src.harness.ablation.fixture import checkout_result, copy_fixture  # noqa: E402
from src.harness.ablation.measure import measure_baseline, measure_codebase, measure_tag_api  # noqa: E402
from src.harness.ablation.measure import task_satisfied as _satisfied  # noqa: E402
from src.harness.ablation.profiles import PROFILES, resolve_profile  # noqa: E402
from src.llm.redact import sanitize_payload  # noqa: E402
from src.workflow.graph import run_task  # noqa: E402

DEFAULT_INTENT = "Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship"
TAG_SCENARIO = (
    "Add a Tag resource following the existing Note patterns and project conventions. "
    "Implement POST and GET on /api/v1/tags/ and GET, PUT and DELETE on /api/v1/tags/{tag_id}, "
    "with unique non-empty names, duplicate rejection (409) and missing tag handling (404). "
    "Add a real SQLModel link table and bidirectional many-to-many relationship between notes and tags. "
    "Use POST and DELETE on /api/v1/notes/{note_id}/tags/{tag_id} to attach and detach, "
    "and GET /api/v1/notes/{note_id}/tags/ to list a note's tags. "
    "Mutating one note must not alter another note's associations. "
    "Add regression tests for CRUD and link behavior. Keep existing tests passing and leave Ruff clean."
)


def _successful_writes(state: dict) -> int:
    """The state counter resets every attempt. The trace covers every sprint."""
    timeline = (state.get("structured_trace") or {}).get("timeline")
    if timeline is None:
        return int(state.get("writes_completed") or 0)
    return sum(
        call.get("tool") == "write_file" and str(call.get("result") or "").startswith("Written ")
        for step in timeline for call in step.get("tool_calls", [])
    )


async def _run_one(
    profile_name: str,
    run_index: int,
    fixture: Path,
    workdir: Path,
    intent: str,
    baseline_tests: int,
    max_total_tokens: int | None = None,
) -> dict:
    profile = resolve_profile(profile_name)
    task_id = str(uuid.uuid4())
    run_dir = workdir.resolve() / f"{profile.name}-{run_index}-{task_id}"
    codebase = copy_fixture(fixture, run_dir / "source")
    print(f"[{profile.name}/{run_index}] starting {task_id}", flush=True)

    start = time.monotonic()
    state = await run_task(
        request=intent, codebase_path=str(codebase), task_id=task_id, ablation=profile.name,
        max_total_tokens=max_total_tokens,
    )
    elapsed = time.monotonic() - start
    branch = state.get("result_branch")
    artifact = None
    archive = None
    digest = None
    # A late commit may still be inspectable. An execution error cannot be
    # scored as a delivered artifact even if a residual ref is present.
    if branch and not state.get("residual_branch") and (
        not state.get("error_code") or (not profile.loop and state["error_code"] == "evaluation_failed")
    ):
        artifact = checkout_result(codebase, run_dir / "result", task_id, branch)
        measure = measure_codebase(str(artifact))
        measure["tests_added"] = measure["test_functions"] - baseline_tests
        if intent == TAG_SCENARIO:
            measure["tag_api"] = measure_tag_api(str(artifact))
            archive = run_dir / "result.zip"
            digest = save_snapshot(artifact, archive)
    else:
        # Do not run the unchanged baseline and attribute its passes to a failed arm.
        measure = {
            "suite": {"passed": 0, "failed": 0, "exit_code": None, "failed_tests": []},
            "suite_passes": False, "lint": {"issue_count": None, "exit_code": None},
            "lint_clean": False, "many_to_many": False, "mappers_ok": None, "conventions_ok": None,
            "test_functions": None, "tests_added": 0, "produced_files": [],
        }
    measure["measured"] = artifact is not None
    if intent == TAG_SCENARIO:
        measure.setdefault("tag_api", None)

    cost = state.get("cost_breakdown") or {}
    total = cost.get("total") or {}

    summary = {
        "profile": profile.name,
        "profile_label": profile.label,
        "run_index": run_index,
        "task_id": task_id,
        # Keep the result checkout so the measures can be recomputed for free.
        "codebase": str(artifact) if artifact else None,
        "archive": str(archive) if archive else None,
        "sha256": digest,
        "duration_seconds": round(elapsed, 3),
        "outcome": {
            "result_branch": branch,
            "error_code": state.get("error_code"),
            "final_verdict": state.get("final_verdict"),
            "current_sprint": state.get("current_sprint"),
            "total_sprints": state.get("total_sprints"),
            "retry_count": state.get("retry_count"),
            "replan_count": state.get("replan_count"),
            "loop_stop_reason": state.get("loop_stop_reason"),
            "writes_completed": _successful_writes(state),
            "degradations": [d["code"] for d in state.get("degradations") or []],
            "generator_stuck": state.get("generator_stuck"),
            "error": state.get("error"),
        },
        "measure": measure,
        "cost": cost,
        "total_tokens": total.get("tokens", 0),
        "total_cost_cny": total.get("estimated_cost_cny"),
    }

    print(
        f"[{profile.name}/{run_index}] done "
        f"suite_passes={measure['suite_passes']} "
        f"tests_added={measure['tests_added']} "
        f"many_to_many={measure['many_to_many']} "
        f"mappers_ok={measure['mappers_ok']} "
        f"conventions_ok={measure['conventions_ok']} "
        f"verdict={state.get('final_verdict')} "
        f"estimated_cost_cny={summary['total_cost_cny']}",
        flush=True,
    )
    return summary


def _cost_total(runs: list[dict]) -> float | None:
    costs = [row.get("total_cost_cny") for row in runs]
    return None if any(c is None for c in costs) else sum(costs)


def _aggregate(runs: list[dict]) -> dict:
    """Per-profile aggregates.  n is reported explicitly — 1 run is 1 run."""
    if not runs:
        return {}
    count = len(runs)
    total_cost = _cost_total(runs)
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
        "task_satisfied": sum(_satisfied(r["measure"]) for r in runs),
        "tag_api_passed": sum(bool((r["measure"].get("tag_api") or {}).get("ok")) for r in runs),
        "avg_tests_added": round(
            sum(r["measure"]["tests_added"] for r in runs) / count, 1
        ),
        "avg_cost_cny": round(total_cost / count, 6) if total_cost is not None else None,
        "avg_tokens": int(sum(r["total_tokens"] for r in runs) / count),
        "avg_seconds": (
            round(sum(r["duration_seconds"] for r in runs) / count, 2)
            if all("duration_seconds" in r for r in runs) else None
        ),
        "avg_writes": round(sum(r["outcome"]["writes_completed"] or 0 for r in runs) / count, 2),
    }


def _markdown(payload: dict) -> str:
    if payload["meta"].get("check_only"):
        controls = payload["controls"]
        return (
            "# Note 与 Tag 实验预检\n\n"
            "本次没有发起模型请求。\n\n"
            f"- 基线测试通过 {payload['baseline']['suite']['passed']} 项\n"
            f"- 未实现 Tag 的基线通过 {controls['before']['passed']}/2 项接口检查\n"
            f"- 自带 Tag 的示例通过 {controls['after']['passed']}/2 项接口检查\n"
            f"- 预检结果为{'通过' if controls['ok'] else '未通过'}\n"
        )
    lines = [
        "# C3 消融实验",
        "",
        f"- 时间：{payload['meta']['finished_at']}",
        f"- 模型：{payload['meta']['model']}",
        f"- 每组计划运行 **{payload['meta']['runs_per_profile']}** 次，已记录 {len(payload['runs'])} 次运行",
        "- 已完成全部运行" if payload["meta"].get("complete", True) else "- 实验尚未完成，以下为中间结果",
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
        "| 组别 | 产物 | 测试通过 | 新增测试 | 多对多 | 映射 | 规范 | Ruff | 独立验证 | 达标 | 平均费用（元） |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, agg in payload["summary"].items():
        cost = agg["avg_cost_cny"] if agg["avg_cost_cny"] is not None else "未知"
        checks = f"{agg['tag_api_passed']}/{agg['runs']}" if payload["meta"]["intent"] == TAG_SCENARIO else "—"
        lines.append(
            f"| `{name}` | {agg['measured']}/{agg['runs']} | {agg['suite_passes']}/{agg['runs']} "
            f"| {agg['avg_tests_added']} "
            f"| {agg['many_to_many']}/{agg['runs']} | {agg['mappers_ok']}/{agg['runs']} "
            f"| {agg['conventions_ok']}/{agg['runs']} | {agg['lint_clean']}/{agg['runs']} "
            f"| {checks} | {agg['task_satisfied']}/{agg['runs']} | {cost} |"
        )
    lines += [
        "",
        "映射检查会实际调用产物模型的 `configure_mappers()`。平均费用按返回的 token 用量估算。",
        "`达标` 要求多对多关系存在、mapper 验证通过且测试套件通过。"
        "内置 Tag 场景还要求新增测试、规范检查、Ruff 和五项独立接口与关联验证全部通过。",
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
            f"writes={run['outcome']['writes_completed']} estimated_cost_cny={run['total_cost_cny']}"
        )
        if m["suite"]["failed_tests"]:
            lines.append(f"  - 失败用例：{', '.join(m['suite']['failed_tests'][:8])}")
        if "tag_api" in m:
            api = m["tag_api"]
            lines.append(f"  - 独立验证通过 {api['passed']}/{api['expected']} 项" if api else "  - 无可验证产物")
            if api and api["failed_tests"]:
                lines.append("  - 独立验证未通过 " + "、".join(api["failed_tests"]))
    return "\n".join(lines) + "\n"


def _write_results(payload: dict, out: Path) -> None:
    """Keep the most recent completed run on disk even if a later run stops."""
    payload["summary"] = {
        name: _aggregate(group)
        for name in payload["meta"]["profiles"]
        if (group := [r for r in payload["runs"] if r["profile"] == name])
    }
    payload = sanitize_payload(payload)
    out.parent.mkdir(parents=True, exist_ok=True)
    for target, content in (
        (out, json.dumps(payload, ensure_ascii=False, indent=2, default=str)),
        (out.with_suffix(".md"), _markdown(payload)),
    ):
        with tempfile.NamedTemporaryFile(dir=out.parent, delete=False, mode="w", encoding="utf-8") as handle:
            tmp = Path(handle.name)
            handle.write(content)
        try:
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def _restore_snapshot(report: Path, run: dict, scratch: Path) -> Path | None:
    """Portable reports may reference only their own verified candidate files."""
    if not run.get("archive") or settings.SANDBOX_MODE.strip().lower() != "docker":
        return None
    root = report.resolve().parent
    path = root / run["archive"]
    if path.is_symlink() or path.resolve().parent != root / "candidates" or path.suffix != ".zip" or not path.is_file():
        return None
    with path.open("rb") as stream:
        data = stream.read(MAX_GZIP + 1)
    if len(data) > MAX_GZIP or hashlib.sha256(data).hexdigest() != run.get("sha256"):
        return None
    return unpack_snapshot(data, scratch)


def _remeasure(previous: Path, out: Path) -> int:
    """Recompute the measures for runs that already happened.

    The surviving result checkout lets us apply new checks without another
    model call. Missing artifacts are reported before replacing a report.
    """
    payload = json.loads(previous.read_text(encoding="utf-8"))
    baseline = payload["baseline"]
    baseline_tests = baseline["test_functions"]

    missing: list[str] = []
    for run in payload["runs"]:
        if run["measure"].get("measured") is False:
            continue
        with tempfile.TemporaryDirectory() as temporary:
            codebase = run.get("codebase")
            if not codebase or not Path(codebase).is_dir():
                restored = _restore_snapshot(previous, run, Path(temporary))
                if restored is None:
                    missing.append(f"{run['profile']}#{run['run_index']} (missing or unverified)")
                    continue
                codebase = str(restored)
                if out.resolve().parent != previous.resolve().parent:
                    archive = previous.resolve().parent / run["archive"]
                    run["archive"] = _copy_candidate(archive, out.parent, archive.name)
            measure = measure_codebase(codebase)
            measure["measured"] = True
            if payload["meta"].get("intent") == TAG_SCENARIO:
                measure["tag_api"] = measure_tag_api(codebase)
        measure["tests_added"] = measure["test_functions"] - baseline_tests
        run["measure"] = measure
        print(f"re-measured {run['profile']}#{run['run_index']}", flush=True)

    if missing:
        print(f"ERROR: artifact gone, cannot re-measure: {missing}", file=sys.stderr)
        return 4

    payload["meta"]["remeasured_at"] = datetime.now(UTC).isoformat()
    _write_results(payload, out)
    print(f"written {out} and {out.with_suffix('.md')}")
    return 0


def _copy_candidate(source: Path, output: Path, name: str) -> str:
    folder = output / "candidates"
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.zip", name) or folder.is_symlink():
        raise ValueError("Invalid candidate output path")
    folder.mkdir(exist_ok=True, parents=True)
    if folder.resolve().parent != output.resolve():
        raise ValueError("Archive folder is outside the report directory")
    target = folder / name
    with source.open("rb") as src, target.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    return f"candidates/{name}"


def _export_run(run: dict, output: Path) -> None:
    """A portable report should never point back into a disposable container."""
    run["codebase"] = None
    if not run.get("archive"):
        return
    name = f"{run['profile']}-{run['run_index']}-{run['task_id']}.zip"
    run["archive"] = _copy_candidate(Path(run["archive"]), output, name)


async def _main(args: argparse.Namespace) -> int:
    if Path(args.out).suffix.lower() != ".json":
        print("Use a .json output path so the summary cannot overwrite the data.", file=sys.stderr)
        return 2
    if args.remeasure:
        return _remeasure(Path(args.remeasure), Path(args.out))

    if not args.check_only and not has_model_credential():
        print("Experiment not run because no model credential is configured.", file=sys.stderr)
        return 2
    if args.max_total_tokens is not None and args.max_total_tokens <= 0:
        print("--max-total-tokens must be positive", file=sys.stderr)
        return 2

    fixture = Path(args.fixture)
    if not fixture.is_dir():
        print(f"ERROR: fixture not found: {fixture}", file=sys.stderr)
        return 2

    profile_names = [p.strip() for p in args.profiles.split(",")] if args.profiles else [p.name for p in PROFILES]
    if len(set(profile_names)) != len(profile_names):
        print("Duplicate experiment profile. Use --runs for repetitions.", file=sys.stderr)
        return 2
    for name in profile_names:
        resolve_profile(name)  # 未知 arm 直接报错，不要静默变成别的 arm

    # 消融运行不写库：库里只保留"产品真实运行"的记录，避免两组数据混在一起。
    settings.ENABLE_PERSISTENCE = False

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if args.pre_tag:
        fixture = copy_fixture(fixture, workdir.resolve() / f"baseline-{uuid.uuid4().hex}", pre_tag=True)
        if args.intent == DEFAULT_INTENT:
            args.intent = TAG_SCENARIO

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
    payload = {
        "meta": {
            "started_at": datetime.now(UTC).isoformat(),
            "model": _model_name(),
            "reasoning_effort": settings.DEEPSEEK_REASONING_EFFORT or "provider_default",
            "max_iterations": settings.MAX_ITERATIONS,
            "token_budget": settings.TOKEN_BUDGET,
            "task_token_budget": settings.TASK_TOKEN_BUDGET,
            "max_total_tokens": args.max_total_tokens,
            "timeout_seconds": settings.TIMEOUT_SECONDS,
            "intent": args.intent,
            "runs_per_profile": args.runs,
            "profiles": profile_names,
            "fixture": str(fixture),
        },
        "baseline": baseline,
        "runs": runs,
    }

    out = Path(args.out)
    if args.portable:
        payload["meta"]["fixture"] = "toy-repo (pre-Tag)"
    if args.check_only or args.portable:
        before = measure_tag_api(str(fixture), relationships=False)
        after = measure_tag_api(str(Path(args.fixture)), relationships=False)
        ok = (
            baseline["lint_clean"] and baseline["mappers_ok"] is True and not baseline["many_to_many"]
            and before["failed"] == 2 and before["exit_code"] == 1 and after["ok"]
        )
        payload["controls"] = {"before": before, "after": after, "ok": ok}
        if args.check_only or not ok:
            payload["meta"].update(check_only=True, complete=False, finished_at=datetime.now(UTC).isoformat())
            _write_results(payload, out)
            print(f"Preflight only. Controls passed={ok}. No model calls were made.", flush=True)
            return 0 if ok else 3
    remaining = args.max_total_tokens
    for index in range(args.runs):
        # Rotate the starting profile so one model does not always see a cold cache.
        offset = index % len(profile_names)
        for name in profile_names[offset:] + profile_names[:offset]:
            run = await _run_one(name, index + 1, fixture, workdir, args.intent, baseline_tests, remaining)
            if args.portable:
                _export_run(run, out.parent)
            runs.append(run)
            payload["meta"]["finished_at"] = datetime.now(UTC).isoformat()
            payload["meta"]["complete"] = len(runs) == len(profile_names) * args.runs
            code = run["outcome"]["error_code"]
            if remaining is not None:
                remaining = max(0, remaining - run["total_tokens"])
                payload["meta"]["remaining_tokens"] = remaining
            if code in {"model_insufficient_balance", "missing_model_config", "model_usage_missing"}:
                payload["meta"]["stop_reason"] = code
            elif os.getenv("REQUIRE_SMOKE_RETRIEVAL") == "1" and run["outcome"]["degradations"]:
                payload["meta"]["stop_reason"] = "retrieval_unavailable"
            elif remaining == 0 and not payload["meta"]["complete"]:
                payload["meta"]["stop_reason"] = "experiment_budget_exhausted"
            _write_results(payload, out)
            if reason := payload["meta"].get("stop_reason"):
                print(f"Stopping the experiment ({reason}). Partial results are in {out}.", file=sys.stderr)
                return 2
    md = out.with_suffix(".md")

    print("")
    print(f"written json = {out}")
    print(f"written md   = {md}")
    total_cost = _cost_total(runs)
    print(f"estimated cost = ¥{total_cost:.6f}" if total_cost is not None else "estimated cost unavailable")
    return 0 if any(run["measure"]["measured"] for run in runs) else 1


def _model_name() -> str:
    try:
        return settings.DEEPSEEK_MODEL
    except Exception:  # noqa: BLE001
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the C3 ablation experiment.")
    parser.add_argument("--fixture", help="干净 fixture 路径（每组每次都会复制一份）")
    parser.add_argument("--pre-tag", action="store_true", help="从示例仓库副本中移除已有 Tag 功能，再跑实验")
    parser.add_argument("--portable", action="store_true", help="把每轮 ZIP 存到报告旁的 candidates 目录")
    parser.add_argument("--check-only", action="store_true", help="只运行基线与正反例检查，不调用模型")
    parser.add_argument("--intent", default=DEFAULT_INTENT)
    parser.add_argument("--runs", type=int, default=1, help="每个 arm 跑几次")
    parser.add_argument(
        "--max-total-tokens", type=int,
        help="累计用量达到此值后停止发起新请求。最后一次响应可能超过阈值。",
    )
    parser.add_argument("--profiles", default="", help="逗号分隔，默认三个全跑")
    parser.add_argument("--workdir", default="/tmp/ablation", help="每次运行的副本放在这里")
    parser.add_argument("--out", required=True, help="输出 JSON 路径（同时产出同名 .md）")
    parser.add_argument(
        "--remeasure",
        default="",
        help="不重跑，只对既有产物的 JSON 重算指标（省掉重跑的钱）",
    )
    args = parser.parse_args()
    if (args.check_only or args.portable) and (not args.pre_tag or args.remeasure or args.intent != DEFAULT_INTENT):
        parser.error("--check-only and --portable are for the built-in --pre-tag scenario")
    if not args.remeasure and not args.fixture:
        parser.error("--fixture is required unless --remeasure is given")
    if args.runs < 1:
        parser.error("--runs must be positive")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
