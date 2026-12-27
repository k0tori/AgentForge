"""Protected HTTP routes fail closed when API_KEY is missing or blank."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.main import app

ROOT = Path(__file__).resolve().parents[2]
_TASK = {"intent": "Add a tag", "codebase": {"type": "local_path", "path": "./toy-repo"}}


def _client() -> TestClient:
    return TestClient(app)


def test_code_default_is_blank_and_the_image_does_not_carry_a_key():
    assert Settings.model_fields["API_KEY"].default == ""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "API_KEY" not in dockerfile
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "API_KEY: ${API_KEY:-agentforge-local-dev-key}" in compose


@pytest.mark.skipif(not shutil.which("docker"), reason="Compose configuration rendering requires the Docker CLI")
def test_compose_passes_model_and_retention_settings_to_api_only():
    options = {
        "DEEPSEEK_API_KEY": "only-for-the-render-test",
        "DEEPSEEK_BASE_URL": "https://test.invalid",
        "DEEPSEEK_MODEL": "test-configuration",
        "DEEPSEEK_REASONING_EFFORT": "low",
        "TIMEOUT_SECONDS": "620",
        "LLM_TIMEOUT_SECONDS": "60",
        "MAX_ITERATIONS": "15",
        "TOKEN_BUDGET": "200000",
        "TASK_TOKEN_BUDGET": "850000",
        "EMBEDDING_MODEL": "test-embedding",
        "EMBEDDING_DIM": "384",
        "EMBEDDING_USE_SYMBOLS": "true",
        "RETRIEVAL_TIMEOUT_SECONDS": "25",
        "HF_HUB_OFFLINE": "1",
        "ENABLE_PERSISTENCE": "false",
        "PERSISTENCE_RETENTION_DAYS": "9",
        "RESULT_BUNDLE_RETENTION_DAYS": "3",
        "RESULT_BUNDLE_MAX_TOTAL_BYTES": "2000",
        "RESULT_BUNDLE_MAX_FILE_BYTES": "500",
    }
    completed = subprocess.run(
        ["docker", "compose", "config", "--format", "json"], cwd=ROOT, check=True, capture_output=True,
        text=True, timeout=30, env={**os.environ, **options, "API_KEY": "fixture", "COMPOSE_DISABLE_ENV_FILE": "1"},
    )
    services = json.loads(completed.stdout)["services"]
    assert services["api"]["environment"]["HF_HOME"] == "/var/lib/agentforge/huggingface"
    assert {name: services["api"]["environment"][name] for name in options} == options
    for name, service in services.items():
        if name != "api":
            assert not set(options).intersection(service.get("environment", {}))
            assert options["DEEPSEEK_API_KEY"] not in json.dumps(service)


@pytest.mark.parametrize("configured", ["", "   ", "\n"])
def test_missing_or_blank_key_rejects_protected_routes(monkeypatch: pytest.MonkeyPatch, configured: str):
    monkeypatch.setattr("src.config.settings.API_KEY", configured)
    client = _client()
    denied = client.post("/api/v1/tasks/", json=_TASK, headers={"X-API-Key": "agentforge-local-dev-key"})
    assert denied.status_code == 401
    assert "agentforge-local-dev-key" not in denied.text
    missing = client.get("/api/v1/tasks/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 401
    assert client.get("/openapi.json").status_code == 401
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert "API_KEY" not in health.text
    assert set(health.json()) == {"status", "postgres", "redis", "retrieval"}


def test_configured_key_rejects_a_missing_or_wrong_header(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    client = _client()
    missing = client.post("/api/v1/tasks/", json=_TASK)
    wrong = client.post("/api/v1/tasks/", json=_TASK, headers={"X-API-Key": "other-key"})
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert "test-api-key" not in missing.text
    assert "other-key" not in wrong.text
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert "test-api-key" not in health.text


def test_configured_key_opens_the_existing_task_route(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    client = _client()
    created = client.post("/api/v1/tasks/", json=_TASK, headers={"X-API-Key": "test-api-key"})
    assert created.status_code == 202
    task_id = created.json()["task_id"]
    fetched = client.get(f"/api/v1/tasks/{task_id}", headers={"X-API-Key": "test-api-key"})
    assert fetched.status_code == 200
    assert fetched.json()["task_id"] == task_id
