"""Keep the optional symbol view and the bilingual fixture reproducible without model downloads."""
from __future__ import annotations

import math
from unittest.mock import Mock

import pytest

from scripts.measure_retrieval import BEHAVIOR_CASES, CASES, corpus
from src.config import settings
from src.retrieval.embeddings import EmbeddingGenerator


def test_benchmark_targets_are_unique_and_still_exist():
    targets = [(path, symbol) for path, symbol, _ in corpus()]
    seen = set()
    for path, symbol, english, chinese in CASES + BEHAVIOR_CASES:
        assert targets.count((path, symbol)) == 1
        assert symbol not in seen
        seen.add(symbol)
        assert english.strip() and chinese.strip()


def test_default_index_embeds_just_the_original_bodies(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_USE_SYMBOLS", False)
    generate = Mock(return_value=[[0.0, 1.0]])
    model = EmbeddingGenerator()
    monkeypatch.setattr(model, "generate_embeddings", generate)
    assert model.generate_index_embeddings([("m.py", "f", "def f(): pass")]) == [[0.0, 1.0]]
    generate.assert_called_once_with(["def f(): pass"])


def test_symbol_index_blends_normalized_body_and_name_vectors(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_USE_SYMBOLS", True)
    model = EmbeddingGenerator()
    generate = Mock(return_value=[[1.0, 0.0], [0.0, 1.0], [0.0, 1.0], [0.0, -1.0]])
    monkeypatch.setattr(model, "generate_embeddings", generate)
    vectors = model.generate_index_embeddings([
        (r"src\models.py", "BlogEntry.read_tag", "def read_tag(): pass"),
        ("CONVENTIONS.md", "Style", "# Style"),
    ])
    generate.assert_called_once_with([
        "def read_tag(): pass", "# Style", "blog entry read tag (src/models.py)", "Style",
    ])
    assert vectors[0] == pytest.approx([1 / math.sqrt(2)] * 2)
    # An exactly cancelling pair must not create a zero-length cosine vector.
    assert vectors[1] == [0.0, 1.0]
    generate.return_value = []
    with pytest.raises(ValueError, match="every document"):
        model.generate_index_embeddings([("m.py", "f", "def f(): pass")])
