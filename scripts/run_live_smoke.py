"""Run the paid DeepSeek smoke in a disposable Compose project.

    python scripts/run_live_smoke.py --check-only
    python scripts/run_live_smoke.py

The launcher needs Docker Compose and pydantic-settings. Only the pytest
process in the trusted API container receives the key, via standard input.
The generated project and held-out checks execute in networkless sandboxes.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import has_model_credential, settings  # noqa: E402
from src.llm.redact import sanitize_delivery  # noqa: E402

_MODEL_DIR = "models--sentence-transformers--all-MiniLM-L6-v2"
_ENDPOINT = "https://api.deepseek.com"

# Keep pytest and its imports out of the launcher environment. A skip or an
# escalation is not positive evidence that the generated code is correct.
_RUN = """
import json, os, sys
import pytest
from src.config import settings, has_model_credential
from src.harness.sandbox import runtime

if (has_model_credential() or settings.SANDBOX_MODE != "docker"
        or settings.DEEPSEEK_BASE_URL != "https://api.deepseek.com"
        or os.path.exists("/var/run/docker.sock") or os.getuid() == 0
        or not runtime.docker_ready() or not runtime.image_present(settings.SANDBOX_IMAGE)):
    sys.exit("Unsafe or unavailable live-model environment")

check = sys.argv[1] == "check"
if not check:
    settings.DEEPSEEK_API_KEY = json.loads(sys.stdin.readline())
    if not has_model_credential():
        sys.exit("Missing model credential")
args = ["tests/e2e", "-m", "real_model", "-s", "-q", "--timeout=600", "--tb=short", "-p", "no:cacheprovider"]
if check:
    args.append("--collect-only")
sys.exit(pytest.main(args))
"""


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


def run(*, check_only: bool, model_cache: Path | None = None) -> int:
    if not check_only and not has_model_credential():
        print("Real-model smoke not run. DEEPSEEK_API_KEY is missing.", file=sys.stderr)
        return 2
    if not check_only and settings.DEEPSEEK_BASE_URL.rstrip("/") != _ENDPOINT:
        print("This smoke requires the official DeepSeek endpoint.", file=sys.stderr)
        return 2

    mounts = ["--volume", f"{ROOT / 'tests/e2e'}:/app/tests/e2e:ro"]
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
        _docker(*compose, "run", "-d", "--name", api, "--entrypoint", "sleep", *mounts, "api", "1800", timeout=360)
        started = True
        if model_cache:
            evidence = _docker("exec", api, "python", "/app/tests/e2e/prepare_retrieval.py", timeout=240)
            if "REAL_RETRIEVAL_READY" not in evidence:
                raise RuntimeError("No local retrieval evidence. The paid test was not started.")
            print(evidence.rstrip(), flush=True)
        else:
            print("Running without a local retrieval model. Use --model-cache for full retrieval coverage.", flush=True)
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
    parser.add_argument("--check-only", action="store_true", help="Validate isolation and collect tests without a key")
    parser.add_argument("--model-cache", type=Path, help="Hugging Face hub directory for offline MiniLM retrieval")
    args = parser.parse_args()
    try:
        return run(check_only=args.check_only, model_cache=args.model_cache)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(sanitize_delivery(str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
