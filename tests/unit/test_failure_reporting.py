"""Fault injection for PGE failures. These tests do not call a paid model or start a container."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import HumanMessage

from src.config import settings
from src.llm.client import LLMClient
from src.llm.errors import MESSAGES, ModelCallError
from src.llm.redact import sanitize
from src.retrieval.context import retrieval_enabled
from src.tools.retrieval_ops import retrieval_search
from src.workflow.failures import classify_text, outcome_failed
from src.workflow.graph import run_task
from src.workflow.preflight import assess_retrieval, require_pge_ready


def test_sanitize_removes_key_bearer_and_url_password():
    raw = "bad sk-injected-secret-value Bearer abcdefghijklmn postgres://postgres:super-secret-pass@localhost/db"
    cleaned = sanitize(raw)
    assert "sk-injected" not in cleaned
    assert "abcdefghijklmn" not in cleaned
    assert "super-secret-pass" not in cleaned
    assert "[redacted]" in cleaned


def test_missing_key_and_missing_docker_are_distinct(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")
    with pytest.raises(Exception) as missing:
        require_pge_ready()
    assert missing.value.code == "missing_model_config"
    assert "sk-" not in str(missing.value)

    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    monkeypatch.setattr("src.harness.sandbox.runtime.docker_ready", lambda: False)
    with pytest.raises(Exception) as docker:
        require_pge_ready()
    assert docker.value.code == "sandbox_unavailable"
    assert "sk-injected" not in str(docker.value)


def test_missing_image_does_not_ask_docker_to_pull(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    monkeypatch.setattr("src.harness.sandbox.runtime.docker_ready", lambda: True)
    monkeypatch.setattr("src.harness.sandbox.runtime.image_present", lambda _image: False)
    with pytest.raises(Exception) as missing:
        require_pge_ready()
    assert missing.value.code == "sandbox_image_missing"
    assert "docker compose build sandbox" in str(missing.value)
    assert "Nothing was pulled" in str(missing.value)
    assert "sk-injected" not in str(missing.value)


@pytest.mark.asyncio
async def test_retrieval_outage_is_a_degradation(monkeypatch):
    async def down() -> bool:
        return False

    monkeypatch.setattr("src.retrieval.indexer.storage_available", down)
    notes = await assess_retrieval("toy-repo")
    assert notes[0]["code"] == "retrieval_unavailable"
    assert "://" not in notes[0]["message"]


@pytest.mark.asyncio
async def test_retrieval_degradation_still_allows_pass(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    monkeypatch.setattr(settings, "SANDBOX_MODE", "host")

    async def down() -> bool:
        return False

    class _Graph:
        async def ainvoke(self, state):
            assert not retrieval_enabled.get()
            assert await retrieval_search("do not query a previous index") == []
            return {**state, "final_verdict": "PASS", "error": None}

    monkeypatch.setattr("src.retrieval.indexer.storage_available", down)
    monkeypatch.setattr("src.workflow.graph.get_compiled_graph", lambda: _Graph())
    state = await run_task("say hello", "toy-repo", "retrieval-task")
    assert retrieval_enabled.get()
    assert state["final_verdict"] == "PASS"
    assert not state.get("error")
    assert state["degradations"][0]["code"] == "retrieval_unavailable"
    assert "sk-injected" not in str(state["degradations"])


@pytest.mark.asyncio
async def test_model_timeout_and_failure_hide_the_key(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    monkeypatch.setattr(settings, "LLM_TIMEOUT_SECONDS", 0.05)
    client = LLMClient()

    async def hang(_self, _func, *_args, **_kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(LLMClient, "_retry_with_backoff", hang)
    with pytest.raises(ModelCallError) as timed:
        await client.chat([HumanMessage(content="hello")])
    assert timed.value.code == "model_timeout"
    assert "sk-injected" not in str(timed.value)

    async def explode(_self, _func, *_args, **_kwargs):
        raise RuntimeError(f"rejected {settings.DEEPSEEK_API_KEY}")

    monkeypatch.setattr(LLMClient, "_retry_with_backoff", explode)
    with pytest.raises(ModelCallError) as failed:
        await client.chat([HumanMessage(content="hello")])
    assert failed.value.code == "model_failed"
    assert str(failed.value) == MESSAGES["model_failed"]
    assert "sk-injected" not in str(failed.value)


class _ProviderStatusError(RuntimeError):
    """Shaped like openai.APIStatusError: a numeric status plus a body."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"Error code: {status_code} - {body}")
        self.status_code = status_code
        self.body = body


@pytest.mark.asyncio
async def test_insufficient_balance_is_not_reported_as_a_generic_model_failure(monkeypatch):
    """A 402 is an account problem, not "the model request failed".

    Collapsing it into `model_failed` hid the only actionable fact: the account
    cannot pay, so retrying or blaming the model is pointless.
    """
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    client = LLMClient()
    body = (
        '{"error":{"message":"Insufficient Balance (request_id: abc)",'
        '"type":"insufficient_balance_error","code":"insufficient_balance_error"}}'
    )

    async def rejected(_self, _func, *_args, **_kwargs):
        raise _ProviderStatusError(402, body)

    monkeypatch.setattr(LLMClient, "_retry_with_backoff", rejected)
    with pytest.raises(ModelCallError) as balance:
        await client.chat([HumanMessage(content="hello")])

    assert balance.value.code == "model_insufficient_balance"
    assert str(balance.value) == MESSAGES["model_insufficient_balance"]
    assert "sk-injected" not in str(balance.value)
    assert "request_id" not in str(balance.value)


@pytest.mark.asyncio
async def test_other_provider_statuses_still_fail_generically(monkeypatch):
    """Only 402 is split out. 401, 429 and 500 keep the existing stable code."""
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    client = LLMClient()

    for status in (400, 401, 429, 500, 503):
        async def rejected(_self, _func, *_args, _status=status, **_kwargs):
            raise _ProviderStatusError(_status, '{"error":{"message":"nope"}}')

        monkeypatch.setattr(LLMClient, "_retry_with_backoff", rejected)
        with pytest.raises(ModelCallError) as failed:
            await client.chat([HumanMessage(content="hello")])
        assert failed.value.code == "model_failed", status
        assert str(failed.value) == MESSAGES["model_failed"]


@pytest.mark.asyncio
async def test_status_carried_on_a_response_object_is_still_recognised(monkeypatch):
    """Some clients expose the status on `.response` instead of the exception."""
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "sk-injected-secret-value")
    client = LLMClient()

    class _Response:
        status_code = 402

    class _WrappedError(RuntimeError):
        response = _Response()

    async def rejected(_self, _func, *_args, **_kwargs):
        raise _WrappedError("wrapped by a client that keeps the status on .response")

    monkeypatch.setattr(LLMClient, "_retry_with_backoff", rejected)
    with pytest.raises(ModelCallError) as balance:
        await client.chat([HumanMessage(content="hello")])
    assert balance.value.code == "model_insufficient_balance"


def test_insufficient_balance_text_classifies_to_the_new_code():
    """A failure caught as plain text must not fall through to `task_failed`."""
    code, message = classify_text("Error code: 402 - Insufficient Balance")
    assert code == "model_insufficient_balance"
    assert message == MESSAGES["model_insufficient_balance"]


def test_insufficient_balance_message_is_safe_and_not_a_missing_key():
    """It must not read like "no key", and must not leak a credential."""
    message = MESSAGES["model_insufficient_balance"]
    assert "api key" not in message.lower()
    assert "not sent to a model" not in message.lower()
    assert "sk-" not in message


def test_fail_verdict_is_not_success():
    assert outcome_failed({"final_verdict": "FAIL"}) is True
    assert outcome_failed({"final_verdict": "PASS"}) is False
    assert outcome_failed({"executor": "deterministic", "demo_completed": True, "final_verdict": None}) is False


def test_cli_blank_api_key_does_not_run_in_process(monkeypatch, capsys):
    from src.cli import main

    called = {"run": False}

    def boom(*_args, **_kwargs):
        called["run"] = True
        raise AssertionError("in-process run_task")

    monkeypatch.setattr("src.workflow.graph.run_task", boom)
    with pytest.raises(SystemExit) as exc:
        main(["add a helper", "--codebase", "toy-repo", "--api-key", ""])
    assert exc.value.code == 1
    assert called["run"] is False
    output = capsys.readouterr().out
    assert "unauthorized" in output
    assert '"status": "failed"' in output
    assert "add a helper" not in output
