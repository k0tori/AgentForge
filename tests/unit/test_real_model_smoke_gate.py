"""真实模型 smoke 的闸门本身必须有测试。

smoke 的全部价值在于"只在已有凭据时跑，并且不冒充确定性闭环的证据"。这两条
如果只靠约定，就会有一次忘记加闸门、把真实 API 调用混进默认测试套件，或者反过来
把"没跑"报告成"通过"。这里用不需要真实 API 的方式把闸门钉住。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from src.config import has_model_credential, settings
from src.workflow.failures import TaskFailureError
from src.workflow.preflight import require_pge_ready
from tests.e2e.conftest import SKIP_REASON, pytest_collection_modifyitems, smoke_skip_reason

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_credential_is_reported_absent_when_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "   ")
    assert has_model_credential() is False
    assert smoke_skip_reason() == SKIP_REASON


def test_credential_is_reported_present_when_already_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "already-present")
    assert has_model_credential() is True
    assert smoke_skip_reason() is None


def test_absent_credential_still_fails_a_pge_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate skips the smoke; it does not turn a keyless PGE run into a pass."""
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")
    with pytest.raises(TaskFailureError) as excinfo:
        require_pge_ready()
    assert excinfo.value.code == "missing_model_config"


def test_real_model_marker_is_registered() -> None:
    """An unregistered marker makes the smoke job's `-m real_model` selection a lie."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    registered = pyproject["tool"]["pytest"]["ini_options"]["markers"]
    assert any(entry.startswith("real_model:") for entry in registered), registered


def test_real_model_smoke_stays_out_of_the_default_suite() -> None:
    """`pytest -m "not integration"` must not collect a paid API call."""
    source = (REPO_ROOT / "tests" / "e2e" / "test_real_deepseek.py").read_text(encoding="utf-8")
    pytestmark_line = next(line for line in source.splitlines() if line.startswith("pytestmark"))
    assert "pytest.mark.integration" in pytestmark_line
    assert "pytest.mark.real_model" in pytestmark_line


class _FakeItem:
    def __init__(self) -> None:
        self.markers: list[pytest.Mark] = []

    def add_marker(self, marker: pytest.Mark) -> None:
        self.markers.append(marker)


def test_hook_skips_every_collected_item_without_a_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gate that only skips some items still bills the rest."""
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")
    items = [_FakeItem(), _FakeItem()]
    pytest_collection_modifyitems(config=None, items=items)  # type: ignore[arg-type]

    for item in items:
        assert len(item.markers) == 1
        assert item.markers[0].name == "skip"
        assert item.markers[0].kwargs["reason"] == SKIP_REASON


def test_hook_leaves_items_untouched_when_a_credential_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "already-present")
    items = [_FakeItem()]
    pytest_collection_modifyitems(config=None, items=items)  # type: ignore[arg-type]
    assert items[0].markers == []
