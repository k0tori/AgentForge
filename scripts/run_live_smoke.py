"""Run the paid DeepSeek smoke in a disposable Compose project.

    python scripts/run_live_smoke.py --check-only
    python scripts/run_live_smoke.py --check-only --ablation-out .agentforge/baseline
    python scripts/run_live_smoke.py --ablation-out .agentforge/experiment --runs 1 --max-total-tokens 1500000
    python scripts/run_live_smoke.py --verify-archive result.zip
    python scripts/run_live_smoke.py

The launcher needs Docker Compose and pydantic-settings. Only the smoke or
experiment process in the trusted API container receives a key via standard input.
The generated project and held-out checks execute in networkless sandboxes.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.codebase_archive import MAX_GZIP  # noqa: E402
from src.config import has_model_credential, settings  # noqa: E402
from src.harness.ablation.profiles import PROFILES  # noqa: E402
from src.llm.redact import sanitize_delivery  # noqa: E402

_MODEL_DIR = "models--sentence-transformers--all-MiniLM-L6-v2"
_ENDPOINT = "https://api.deepseek.com"

# Keep pytest and its imports out of the launcher environment. A skip or an
# escalation is not positive evidence that the generated code is correct.
_PREFLIGHT = """
import json, os, sys
from src.config import settings, has_model_credential
from src.harness.sandbox import runtime

if (has_model_credential() or settings.SANDBOX_MODE != "docker"
        or settings.DEEPSEEK_BASE_URL != "https://api.deepseek.com"
        or os.path.exists("/var/run/docker.sock") or os.getuid() == 0
        or not runtime.docker_ready() or not runtime.image_present(settings.SANDBOX_IMAGE)):
    sys.exit("Unsafe or unavailable live-model environment")

check = sys.argv.pop(1) == "check"
if not check:
    settings.DEEPSEEK_API_KEY = json.loads(sys.stdin.readline())
    if not has_model_credential():
        sys.exit("Missing model credential")
"""

_RUN = _PREFLIGHT + """
import pytest
args = ["tests/e2e", "-m", "real_model", "-s", "-q", "--timeout=600", "--tb=short", "-p", "no:cacheprovider"]
if check:
    args.append("--collect-only")
sys.exit(pytest.main(args))
"""

_BATCH = _PREFLIGHT + """
from scripts.run_ablation import main
if check:
    sys.argv.append("--check-only")
sys.exit(main())
"""


@dataclass(frozen=True)
class Experiment:
    output: Path
    runs: int = 1
    profiles: tuple[str, ...] = tuple(profile.name for profile in PROFILES)
    max_total_tokens: int | None = None

    def validate(self) -> None:
        if self.output.exists() or self.output.is_symlink():
            raise ValueError("Choose a new experiment directory to keep existing reports intact.")
        if self.runs < 1 or (self.max_total_tokens is not None and self.max_total_tokens < 1):
            raise ValueError("Runs and token limits must be positive.")
        names = {profile.name for profile in PROFILES}
        if not self.profiles or len(set(self.profiles)) != len(self.profiles) or set(self.profiles) - names:
            raise ValueError("Specify unique profiles from bare, guides and full.")

    def timeout(self, check_only: bool) -> int:
        # Each live invocation can spend 900s in the graph and then run several isolated checks.
        return 900 if check_only else 900 + 1600 * self.runs * len(self.profiles)


def _environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "API_KEY", "COMPOSE_ENV_FILES", "COMPOSE_PROFILES"):
        env.pop(key, None)
    env.update({
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_BASE_URL": _ENDPOINT,
        "DEEPSEEK_MODEL": settings.DEEPSEEK_MODEL,
        "DEEPSEEK_REASONING_EFFORT": settings.DEEPSEEK_REASONING_EFFORT or "low",
        "TIMEOUT_SECONDS": "510", "LLM_TIMEOUT_SECONDS": "65",
        "MAX_ITERATIONS": "12", "TOKEN_BUDGET": "180000",
        "TASK_TOKEN_BUDGET": str(settings.TASK_TOKEN_BUDGET),
        "ENABLE_PERSISTENCE": "false", "DETERMINISTIC_EXECUTOR": "false",
        "HF_HUB_OFFLINE": "1", "EMBEDDING_MODEL": "all-MiniLM-L6-v2",
        "EMBEDDING_DIM": "384", "EMBEDDING_USE_SYMBOLS": "false",
        "RETRIEVAL_TIMEOUT_SECONDS": "60",
        "AGENTFORGE_POSTGRES_PORT": "0", "AGENTFORGE_REDIS_PORT": "0", "AGENTFORGE_API_PORT": "0",
    })
    return env


def _docker(*args: str, timeout: int = 180, stdin: str = "", check: bool = True) -> str:
    result = subprocess.run(
        ["docker", *args], input=stdin, text=True, encoding="utf-8", errors="replace",
        cwd=ROOT, env=_environment(), timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    output = sanitize_delivery(result.stdout)
    if check and result.returncode:
        raise RuntimeError(f"Docker {args[0]} exited {result.returncode}\n{output[-3000:]}")
    return output


def _replay(api: str, archives: list[Path]) -> int:
    accepted = True
    for path in archives:
        with path.open("rb") as file:
            data = file.read(MAX_GZIP + 1)
        if len(data) > MAX_GZIP:
            raise RuntimeError("Result archive is too large")
        output = _docker("exec", "-i", api, "python", "-m", "src.harness.ablation.archive",
                         stdin=base64.b64encode(data).decode("ascii"), timeout=450)
        evidence = [line.removeprefix("ARCHIVE_CHECK ") for line in output.splitlines()
                    if line.startswith("ARCHIVE_CHECK ")]
        if len(evidence) != 1:
            raise RuntimeError("Missing archive verification result")
        result = json.loads(evidence[0])
        if result.get("sha256") != hashlib.sha256(data).hexdigest():
            raise RuntimeError("Archive changed during verification")
        print(path.name, evidence[0], flush=True)
        accepted &= result.get("accepted") is True
    return 0 if accepted else 1


def _run_experiment(api: str, experiment: Experiment, check_only: bool) -> int:
    output = experiment.output.resolve()
    output.mkdir(parents=True)
    args = [
        "--fixture", "/app/toy-repo", "--pre-tag", "--portable",
        "--out", "/tmp/af-export/report.json", "--workdir", "/tmp/af-experiment",
        "--runs", str(experiment.runs), "--profiles", ",".join(experiment.profiles),
    ]
    if experiment.max_total_tokens is not None:
        args.extend(["--max-total-tokens", str(experiment.max_total_tokens)])
    mode = "check" if check_only else "live"
    print(f"Running {mode} experiment. Saving reports to {output}", flush=True)
    try:
        log = _docker(
            "exec", "-i", "-w", "/app", "-e", "TIMEOUT_SECONDS=900", api,
            "python", "-u", "-c", _BATCH, mode, *args, timeout=experiment.timeout(check_only),
            stdin="" if check_only else json.dumps(settings.DEEPSEEK_API_KEY.strip()) + "\n",
        )
        print(log.rstrip())
    finally:
        # Only the trusted, sanitized report directory crosses back to the
        # host. Keep finished runs even on budget exhaustion or cancellation.
        _docker("cp", f"{api}:/tmp/af-export/.", str(output), check=False)
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    if not report.get("controls", {}).get("ok"):
        raise RuntimeError("Missing baseline and positive control evidence")
    if check_only:
        return 0 if report["meta"].get("check_only") and report["runs"] == [] else 1
    expected = {(p, i) for p in experiment.profiles for i in range(1, experiment.runs + 1)}
    actual = {(row["profile"], row["run_index"]) for row in report["runs"]}
    if not report["meta"].get("complete") or actual != expected or len(report["runs"]) != len(expected):
        raise RuntimeError("Experiment report is incomplete")
    for row in report["runs"]:
        if not row["measure"]["measured"]:
            continue
        file = (output / row["archive"]).resolve()
        if file.parent != output / "candidates" or file.suffix != ".zip":
            raise RuntimeError("Unexpected result location")
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                raise RuntimeError("Exported candidate does not match the experiment report")
    return 0


def run(
    *, check_only: bool, model_cache: Path | None = None, archives: list[Path] | None = None,
    experiment: Experiment | None = None,
) -> int:
    if experiment:
        if archives is not None:
            raise ValueError("Archive verification and a new experiment are separate operations.")
        experiment.validate()
    live = not check_only and archives is None
    if archives is not None and (not archives or any(
        p.is_symlink() or not p.is_file() or p.suffix.lower() != ".zip" or not 0 < p.stat().st_size <= MAX_GZIP
        for p in archives
    )):
        print("Specify a non-empty Note–Tag result ZIP (up to 8 MiB).", file=sys.stderr)
        return 2
    if live and not has_model_credential():
        print("Real-model smoke not run. DEEPSEEK_API_KEY is missing.", file=sys.stderr)
        return 2
    if live and settings.DEEPSEEK_BASE_URL.rstrip("/") != _ENDPOINT:
        print("This smoke requires the official DeepSeek endpoint.", file=sys.stderr)
        return 2

    mounts = ["--volume", f"{ROOT / 'tests/e2e'}:/app/tests/e2e:ro"]
    if experiment:
        mounts.extend(["--volume", f"{ROOT / 'scripts/run_ablation.py'}:/app/scripts/run_ablation.py:ro"])
    if model_cache:
        model = model_cache.resolve() / _MODEL_DIR
        if not model.is_dir() or model.is_symlink() or not (model / "snapshots").is_dir():
            print(f"Expected a local Hugging Face cache containing {_MODEL_DIR}", file=sys.stderr)
            return 2
        mounts.extend(["--volume", f"{model}:/tmp/hub/{_MODEL_DIR}:ro",
                       "-e", "HF_HUB_CACHE=/tmp/hub", "-e", "REQUIRE_SMOKE_RETRIEVAL=1"])

    project = f"afsmoke{uuid.uuid4().hex[:12]}"
    api = f"{project}-check"
    compose = ("compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"))
    started = False
    print(f"Building isolated smoke environment {project}", flush=True)
    try:
        _docker(*compose, "build", "api", "executor", "sandbox", timeout=2400)
        lifetime = experiment.timeout(check_only) + 600 if experiment else 1800
        _docker(*compose, "run", "-d", "--name", api, "--entrypoint", "sleep", *mounts,
                "api", str(lifetime), timeout=360)
        started = True
        if archives is not None:
            return _replay(api, archives)
        if model_cache:
            evidence = _docker("exec", api, "python", "/app/tests/e2e/prepare_retrieval.py", timeout=240)
            if "REAL_RETRIEVAL_READY" not in evidence:
                raise RuntimeError("No local retrieval evidence. The paid test was not started.")
            print(evidence.rstrip(), flush=True)
        else:
            print("Running without a local retrieval model. Use --model-cache for full retrieval coverage.", flush=True)
        if experiment:
            return _run_experiment(api, experiment, check_only)
        _docker("exec", api, "python", "-m", "pip", "install", "--target", "/tmp/smoke-deps",
                "pytest>=8", "pytest-asyncio>=0.24", "pytest-timeout>=2.3", timeout=240)
        mode = "check" if check_only else "live"
        print(f"Running {mode} with {settings.DEEPSEEK_MODEL} in Docker", flush=True)
        output = _docker(
            "exec", "-i", "-w", "/app", "-e", "PYTHONPATH=/app:/tmp/smoke-deps", api,
            "python", "-u", "-c", _RUN, mode, timeout=840,
            stdin="" if check_only else json.dumps(settings.DEEPSEEK_API_KEY.strip()) + "\n",
        )
        print(output.rstrip())
        if not check_only and ("REAL_PGE_VERIFIED" not in output or "REAL_PLANNER_VERIFIED" not in output):
            print("No independently verified artifact. See the escalation or skip above.", file=sys.stderr)
            return 1
        return 0
    finally:
        if started:
            _docker("rm", "-f", api, check=False)
        _docker(*compose, "down", "--volumes", "--remove-orphans")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the isolated DeepSeek smoke. Live mode consumes tokens.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-only", action="store_true", help="Validate isolation and collect tests without a key")
    mode.add_argument("--verify-archive", nargs="+", type=Path, help="Recheck pre-Tag experiment ZIPs without a key")
    parser.add_argument("--model-cache", type=Path, help="Hugging Face hub directory for offline MiniLM retrieval")
    parser.add_argument("--ablation-out", type=Path, help="New directory for a pre-Tag experiment or keyless preflight")
    parser.add_argument("--profiles", nargs="+", choices=[p.name for p in PROFILES], help="Default: all profiles")
    parser.add_argument("--runs", type=int, help="Runs per profile in an ablation (default 1)")
    parser.add_argument("--max-total-tokens", type=int, help="Stop new calls after this much reported batch usage")
    args = parser.parse_args()
    if not args.ablation_out and any(v is not None for v in (args.runs, args.profiles, args.max_total_tokens)):
        parser.error("--runs, --profiles and --max-total-tokens require --ablation-out")
    experiment = None
    if args.ablation_out:
        experiment = Experiment(
            args.ablation_out, runs=args.runs if args.runs is not None else 1,
            profiles=tuple(args.profiles or [p.name for p in PROFILES]), max_total_tokens=args.max_total_tokens,
        )
    try:
        return run(check_only=args.check_only, model_cache=args.model_cache, archives=args.verify_archive,
                   experiment=experiment)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(sanitize_delivery(str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
