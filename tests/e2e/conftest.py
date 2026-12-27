"""真实模型 smoke 的凭据闸门。

`tests/e2e` 里的每个测试都会真实调用 DeepSeek API 并消耗 token。它只在环境里
**已经**有 `DEEPSEEK_API_KEY` 时才运行；没有凭据时整目录跳过。

它不向用户要密钥，不写 `.env`，也不改用别的模型。缺凭据不是失败，也不是
"确定性闭环跑通了"的证据 —— 它只是"这次没有真实模型证据"。

确定性闭环（`executor="deterministic"`、`acceptance="not_run"`）与这条真实模型
路径是两件事，报告时不要混在一起：见 `docs/real-model-smoke.md`。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import has_model_credential

E2E_DIR = Path(__file__).resolve().parent
SKIP_REASON = "real-model smoke not run: no DEEPSEEK_API_KEY is present"
OPT_IN_REASON = "Paid tests require an explicit -m real_model selection. Use python scripts/run_live_smoke.py"


def smoke_skip_reason() -> str | None:
    """`None` when the smoke may run, otherwise the reason it must not."""
    if has_model_credential():
        return None
    return SKIP_REASON


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Ordinary pytest runs stay free even in a configured working copy."""
    reason = smoke_skip_reason()
    if reason is None and config.getoption("markexpr").strip() != "real_model":
        reason = OPT_IN_REASON
    if reason is None:
        return
    skip = pytest.mark.skip(reason=reason)
    # pytest passes the entire session to this hook, including unit tests
    # collected outside this conftest's directory. Keep the gate fail-closed
    # for every file here, even if a new smoke test forgot its marker.
    for item in items:
        if item.path.resolve().is_relative_to(E2E_DIR) or item.get_closest_marker("real_model") is not None:
            item.add_marker(skip)
