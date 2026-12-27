"""Run inside the API container. Script model replies, use real Git, Docker and PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from sqlalchemy import text

from src.agents.planner import MANDATORY_CRITERIA
from src.api.task_manager import task_manager
from src.codebase_archive import pack_repository
from src.config import settings
from src.harness.ablation.fixture import checkout_result, copy_fixture
from src.harness.ablation.measure import measure_codebase, measure_tag_api
from src.harness.evaluation.rubric import EVAL_DIMENSIONS
from src.llm.client import LLMClient
from src.main import app
from src.result_branch import install_bundle
from src.retrieval.embeddings import embedding_generator
from src.storage.database import async_session_factory, engine
from src.storage.repositories import list_agent_eval_scores
from src.storage.vector import ALLOWED_EMBEDDING_TABLES, project_revision


def _embed(value: str) -> list[float]:
    # Select the project's first conventions section without a model download.
    head = [1.0, 0.0] if value.startswith("# Toy-Repo") or value == "project rules" else [0.0, 1.0]
    return head + [0.0] * (settings.EMBEDDING_DIM - 2)


def _replies():
    names = ["helper", "regression"]
    yield AIMessage(content=json.dumps({"plan": [
        {"id": i, "description": name, "criteria": [{"id": name, "description": name}]}
        for i, name in enumerate(names, 1)
    ]}))
    changes = [
        ("src/labels.py", "def label_count(labels: list[str]) -> int:\n    return len(set(labels))\n"),
        ("tests/test_labels.py", "from src.labels import label_count\n\n\n"
         "def test_count() -> None:\n    assert label_count(['one', 'two', 'one']) == 2\n"),
    ]
    for name, (path, content) in zip(names, changes, strict=True):
        if name == "helper":
            yield AIMessage(content="", tool_calls=[{
                "id": "rules", "name": "retrieval_search", "args": {"query": "project rules", "top_k": 1}
            }])
        yield AIMessage(content="", tool_calls=[{
            "id": name, "name": "write_file", "args": {"path": path, "content": content}
        }])
        yield AIMessage(content="ready for review")
        checks = [name]
        if name == names[-1]:
            checks.extend(item["id"] for item in MANDATORY_CRITERIA)
        yield AIMessage(content=json.dumps({
            "criteria_results": [{"id": cid, "status": "PASS", "evidence": "fixture"} for cid in checks],
            "dimension_scores": {d.name: 95 for d in EVAL_DIMENSIONS},
        }))


async def verify(root: Path) -> None:
    assert settings.SANDBOX_MODE == "docker" and settings.ENABLE_PERSISTENCE
    repo = copy_fixture(Path("toy-repo"), root / "source")
    # The serving process owns the real task DB. This process owns only its
    # scratch SQLite journal, and deletes its own UUID from the shared PG.
    task_manager.bind(str(root / "verify.sqlite"))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/",
        headers={"X-API-Key": settings.API_KEY},
    ) as api:
        upload = await api.post("codebases", content=pack_repository(repo))
        upload.raise_for_status()
        intake = upload.json()["codebase_path"]
        with (
            patch("src.workflow.preflight.has_model_credential", return_value=True),
            patch.object(embedding_generator, "generate_embeddings", side_effect=lambda ts: [_embed(t) for t in ts]),
            patch.object(embedding_generator, "generate_embedding", side_effect=_embed),
            patch.object(LLMClient, "chat", AsyncMock(side_effect=_replies())) as model,
        ):
            created = await api.post("tasks/", json={"intent": "count labels", "codebase": {"path": intake}})
            created.raise_for_status()
            tid = created.json()["task_id"]
            path = f"tasks/{tid}"
            async with asyncio.timeout(180):
                while True:
                    current = (await api.get(path)).raise_for_status().json()
                    if current["status"] not in {"pending", "running"}:
                        break
                    await asyncio.sleep(0.2)
            assert current["status"] == "completed", current
            assert model.await_count == 8
        assert not Path(intake).exists()
        result = current["result"]
        assert not result["degradations"], result["degradations"]
        assert result["final_verdict"] == "PASS" and not result["demo_completed"]
        records = (await api.get(f"{path}/eval")).raise_for_status().json()["evaluations"]
        assert [row["sprint_number"] for row in records] == [1, 2], records
        trace = (await api.get(f"{path}/trace")).raise_for_status().json()["trace"]
        assert len(trace) >= 5
        hits = [t["result"] for s in trace for t in s["tool_calls"] if t["tool"] == "retrieval_search"]
        assert hits and "Toy-Repo" in hits[0], hits
        async with async_session_factory() as session:
            scores = await list_agent_eval_scores(session, UUID(tid))
            assert scores, "retrieval contexts did not reach the metrics recorder"
            assert await project_revision(session, intake) is None
            for table in ALLOWED_EMBEDDING_TABLES:
                assert not await session.scalar(
                    text(f"SELECT count(*) FROM {table} WHERE project_path = :path"), {"path": intake}
                )
        branch = result["result_branch"]
        bundle = (await api.get(f"{path}/bundle")).raise_for_status().content
        install_bundle(repo, branch, bundle)
        assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
        checkout = checkout_result(repo, root / "result", tid, branch)
        assert (checkout / "src/labels.py").is_file() and (checkout / "tests/test_labels.py").is_file()
        measured = measure_codebase(str(checkout))
        assert measured["suite_passes"] and measured["lint_clean"] and measured["mappers_ok"], measured
        assert measured["suite"]["passed"] >= 26
        crud = measure_tag_api(str(checkout), relationships=False)
        assert crud["ok"], crud
        links = measure_tag_api(str(checkout))
        assert not links["ok"] and links["passed"] == 2 and links["failed"] == 3, links
        assert not list(checkout.glob("checks_*"))
        assert (await api.delete(path)).status_code == 204
        assert (await api.get(f"{path}/trace")).status_code == 404
        assert not list((root / "results").glob("*.bundle"))
        print("SCRIPTED_PGE_VERIFIED", json.dumps({
            "suite": measured["suite"], "sprints": len(records), "retrieval_scores": len(scores),
            "tag_crud": crud["passed"], "missing_relationships": links["failed"],
        }))


async def main():
    with tempfile.TemporaryDirectory() as root:
        try:
            await verify(Path(root))
        finally:
            task_manager.use_memory()
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
