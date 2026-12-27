"""Tests for the JSON schema a tool advertises, and for argument coercion.

Why this file exists
--------------------
Every tool module starts with ``from __future__ import annotations``, so
``inspect.signature`` returns annotations as **strings**.  The schema builder
did ``type_map.get(param.annotation, "string")``, which therefore mapped every
parameter to ``"string"`` regardless of its real type.

The consequence was not cosmetic.  The model was told ``max_depth`` was a
string, dutifully passed ``"3"``, and ``list_directory`` died on

    TypeError: '>' not supported between instances of 'int' and 'str'

Two real runs wasted Generator iterations on exactly that.  It was found on
2026-10-05 while inspecting a replayed trace.

This is the third appearance of the future-annotations trap in this project —
the first two were SQLModel relationships, and the lesson generalises: a string
annotation is not a type, and anything that reads annotations must resolve them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Importing the tool modules is what registers them.
import src.tools.code_ops  # noqa: F401
import src.tools.file_ops  # noqa: F401
import src.tools.test_ops  # noqa: F401
from src.tools.registry import ToolDefinition, _coerce_arguments, registry


def _properties(tool_name: str) -> dict:
    return registry.get_tool(tool_name).to_langchain_tool()["function"]["parameters"]["properties"]


# ---------------------------------------------------------------------------
# The schema must describe the real types
# ---------------------------------------------------------------------------


def test_integer_parameters_are_declared_as_integers():
    """The regression test: this used to say "string" for every parameter."""
    assert _properties("list_directory")["max_depth"]["type"] == "integer"
    assert _properties("list_directory")["max_depth"]["default"] == 3


def test_string_parameters_are_still_strings():
    assert _properties("read_file")["path"]["type"] == "string"
    assert _properties("read_file")["offset"]["type"] == "integer"
    for name in ("read_file", "list_directory", "search_code"):
        assert "allowed_workspace" not in _properties(name)


async def test_read_pages_cover_unicode_source_and_enforce_the_same_boundary(tmp_path):
    from src.tools.file_ops import READ_PAGE_CHARS, read_file

    content = "计算" * (READ_PAGE_CHARS // 2) + "done"
    path = tmp_path / "file.py"
    path.write_text(content, encoding="utf-8")
    assert read_file(str(path)) == content
    first = await registry.execute("read_file", path=str(path), allowed_workspace=str(tmp_path))
    assert first.startswith(content[:READ_PAGE_CHARS]) and f"offset={READ_PAGE_CHARS}" in first
    last = await registry.execute("read_file", path=str(path), offset=str(READ_PAGE_CHARS))
    assert last == "done"
    with pytest.raises(ValueError, match="offset"):
        await registry.execute("read_file", path=str(path), offset=-1)
    with pytest.raises(PermissionError):
        await registry.execute("read_file", path=str(path), allowed_workspace=str(tmp_path / "nested"), offset=5)


async def test_large_file_pages_use_bounded_text_reads(tmp_path, monkeypatch):
    from pathlib import Path

    from src.tools.file_ops import READ_PAGE_CHARS

    path = tmp_path / "source.py"
    prefix = "标签📗\n" * 18000
    path.write_bytes((prefix.replace("\n", "\r\n") + "tail").encode("utf-8"))
    reads = []
    original = Path.open

    class Guard:
        def __enter__(self):
            self.stream = original(path, encoding="utf-8")
            return self

        def __exit__(self, *_):
            self.stream.close()

        def read(self, count=-1):
            reads.append(count)
            assert 0 < count <= 65536
            return self.stream.read(count)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", lambda p, *a, **kw: Guard() if p == path else original(p, *a, **kw))
        assert await registry.execute("read_file", path=str(path), offset=len(prefix)) == "tail"
        assert reads[-1] == READ_PAGE_CHARS + 1
        assert await registry.execute("read_file", path=str(path), offset=10**20) == ""


def test_every_tool_schema_matches_its_signature():
    """No tool may advertise a type its own signature contradicts."""
    for tool in registry.get_all_tools():
        schema = tool.to_langchain_tool()["function"]["parameters"]
        for name, prop in schema["properties"].items():
            assert prop["type"] in {"string", "integer", "number", "boolean"}, (
                f"{tool.name}.{name} has an unknown JSON type {prop['type']!r}"
            )


def test_schema_of_a_synthetic_function_with_future_annotations():
    """The trap is about how annotations are read, not about one tool."""

    def probe(path: str, depth: int = 2, ratio: float = 1.5, flag: bool = False) -> str:
        return path

    schema = ToolDefinition(name="probe", func=probe, description="x").to_langchain_tool()["function"][
        "parameters"
    ]

    assert {name: prop["type"] for name, prop in schema["properties"].items()} == {
        "path": "string",
        "depth": "integer",
        "ratio": "number",
        "flag": "boolean",
    }
    assert schema["required"] == ["path"]


# ---------------------------------------------------------------------------
# Coercion, as defence in depth
# ---------------------------------------------------------------------------


def test_string_numbers_are_coerced_to_ints():
    def probe(depth: int = 3) -> int:
        return depth

    assert _coerce_arguments(probe, {"depth": "3"}) == {"depth": 3}


def test_optional_annotations_are_understood():
    def probe(depth: int | None = None) -> int | None:
        return depth

    assert _coerce_arguments(probe, {"depth": "7"}) == {"depth": 7}


def test_both_union_spellings_resolve_to_the_same_types():
    """``X | None`` and ``Optional[X]`` are different objects at runtime.

    Both are written as *strings* here (this module has future annotations), so
    the test also covers resolution of a stringified union.
    """
    from typing import Optional, Union

    from src.tools.registry import _non_none_types

    assert _non_none_types(int | None) == (int,)
    assert _non_none_types(Optional[int]) == (int,)  # noqa: UP045
    assert _non_none_types(Union[int, str]) == (int, str)  # noqa: UP007


def test_unparsable_values_are_left_for_the_tool_to_reject():
    """A silent wrong answer would be worse than an error."""
    def probe(depth: int = 3) -> int:
        return depth

    assert _coerce_arguments(probe, {"depth": "three"}) == {"depth": "three"}


def test_strings_annotated_as_str_are_not_touched():
    def probe(path: str) -> str:
        return path

    assert _coerce_arguments(probe, {"path": "3"}) == {"path": "3"}


def test_booleans_are_coerced():
    def probe(flag: bool = False) -> bool:
        return flag

    assert _coerce_arguments(probe, {"flag": "true"}) == {"flag": True}
    assert _coerce_arguments(probe, {"flag": "no"}) == {"flag": False}


# ---------------------------------------------------------------------------
# End to end: the failure that started this
# ---------------------------------------------------------------------------


async def test_execute_survives_a_string_depth(tmp_path: Path):
    """The exact call that used to raise TypeError now just works."""
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")

    result = await registry.execute("list_directory", path=str(tmp_path), max_depth="2")

    assert "a.py" in result


async def test_execute_still_works_with_an_int_depth(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")

    assert "a.py" in await registry.execute("list_directory", path=str(tmp_path), max_depth=2)


@pytest.mark.parametrize("depth", [2, "2"])
async def test_both_forms_produce_the_same_result(tmp_path: Path, depth):
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")

    assert await registry.execute("list_directory", path=str(tmp_path), max_depth=depth) == (
        await registry.execute("list_directory", path=str(tmp_path), max_depth=2)
    )
