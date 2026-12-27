"""Fast tests opt into host execution on purpose.

Production defaults to SANDBOX_MODE=docker and refuses to run generated code
without a container. This file does not apply when the variable is already set,
so `SANDBOX_MODE=docker pytest -m sandbox` still exercises real containers.
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("SANDBOX_MODE", "host")


@pytest.fixture(autouse=True)
def _offline_model_config(request, monkeypatch):
    """Never spend an operator's model quota in an offline test."""
    if request.node.get_closest_marker("real_model") is not None:
        return
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    if request.node.get_closest_marker("stack") is not None or request.node.get_closest_marker("sandbox") is not None:
        # Host-side Compose tests install pytest only, without the app.
        return
    from src.config import settings

    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "")
