from __future__ import annotations

import inspect
import logging
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Union, get_args, get_type_hints

from src.harness.safety.annotations import get_annotation
from src.harness.safety.rule_of_two import (
    RuleOfTwoError,
    audit_tool_names,
    validate_tool_set,
)

logger = logging.getLogger(__name__)

#: JSON schema type for each Python type we know how to describe.
_JSON_TYPES: dict[type, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _resolved_annotations(func: Callable) -> dict[str, Any]:
    """Parameter annotations of ``func``, with string annotations resolved.

    Every tool module starts with ``from __future__ import annotations``, so
    ``inspect.signature`` hands back annotations as **strings**.  A naive
    ``type_map.get(param.annotation, "string")`` therefore maps *everything* to
    ``"string"`` — the schema told the model that ``max_depth`` was a string, the
    model passed ``"3"``, and the tool died on
    ``'>' not supported between instances of 'int' and 'str'``.

    That is the third appearance of the future-annotations trap in this project;
    the first two were SQLModel relationships.  ``get_type_hints`` resolves the
    strings, and anything it cannot resolve falls back to the raw annotation.
    """
    try:
        return get_type_hints(func)
    except Exception:  # pragma: no cover - defensive; a broken hint must not break registration
        logger.debug("Could not resolve type hints for %r", getattr(func, "__name__", func))
        return {}


def _non_none_types(annotation: Any) -> tuple[type, ...]:
    """The concrete types in an annotation, ignoring ``None``.

    Handles both ``X | None`` (``types.UnionType``) and ``Optional[X]``.
    """
    if isinstance(annotation, type):
        return (annotation,)
    if getattr(annotation, "__origin__", None) is Union or isinstance(annotation, types.UnionType):
        return tuple(arg for arg in get_args(annotation) if arg is not type(None))
    return ()


def _coerce_arguments(func: Callable, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Coerce arguments to the types ``func`` declares.

    Defence in depth for the schema fix above: even with a correct schema, a
    model occasionally emits ``"3"`` where an integer is expected.  Without this
    the tool raises a ``TypeError`` from deep inside and the Generator burns an
    iteration on an error it cannot act on.

    Only string → number/bool conversions are attempted, and a value that does
    not parse is passed through untouched so the tool can produce its own error
    rather than a silent wrong answer.
    """
    hints = _resolved_annotations(func)
    coerced = dict(kwargs)

    for name, value in kwargs.items():
        if not isinstance(value, str):
            continue
        for target in _non_none_types(hints.get(name)):
            if target is bool:
                lowered = value.strip().lower()
                if lowered in ("true", "yes"):
                    coerced[name] = True
                elif lowered in ("false", "no"):
                    coerced[name] = False
            elif target is int:
                try:
                    coerced[name] = int(value)
                except ValueError:
                    pass
            elif target is float:
                try:
                    coerced[name] = float(value)
                except ValueError:
                    pass
            break

    return coerced


@dataclass
class ToolDefinition:
    """A registered tool with its metadata and annotations."""

    name: str
    description: str
    func: Callable[..., Any]
    annotations: dict[str, bool] = field(default_factory=dict)

    def to_langchain_tool(self) -> dict:
        """Convert to LangChain tool format for function calling."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self._infer_parameters(),
            },
        }

    def _infer_parameters(self) -> dict:
        """Infer a JSON schema from the function signature."""
        sig = inspect.signature(self.func)
        hints = _resolved_annotations(self.func)
        properties: dict[str, Any] = {}
        required: list[str] = []

        for param_name, param in sig.parameters.items():
            if param_name in ("self", "cls", "allowed_workspace"):
                continue

            annotation = hints.get(param_name, param.annotation)
            param_type = "string"
            for candidate in _non_none_types(annotation):
                if candidate in _JSON_TYPES:
                    param_type = _JSON_TYPES[candidate]
                    break

            prop: dict[str, Any] = {"type": param_type}
            if param.default is not inspect.Parameter.empty:
                prop["default"] = param.default
            else:
                required.append(param_name)

            properties[param_name] = prop

        return {"type": "object", "properties": properties, "required": required}


class ToolRegistry:
    """Central registry for all tools available to agents."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(
        self,
        name: str,
        func: Callable,
        description: str,
    ) -> None:
        """Register a tool, taking its annotations from the single source of truth.

        Annotations are deliberately **not** a parameter.  They used to be passed
        in by each tool module while ``TOOL_ANNOTATIONS`` kept a second copy, and
        Rule of Two validated against the copy — two sources of truth for a
        safety input.  The registry now reads the same table the validator does.

        Registration **fails loudly** in two cases (缺陷 8):

        * the tool has no entry in ``TOOL_ANNOTATIONS`` — an unannotated tool
          cannot be evaluated, and silence would look identical to safety;
        * the tool is ``openWorld`` and not ``readOnly`` — a Rule of Two violation.

        Advisory name heuristics are logged, never raised: a guess about a name
        must not be able to block a safe tool.
        """
        if get_annotation(name) is None:
            raise RuleOfTwoError(
                f"Tool '{name}' has no entry in TOOL_ANNOTATIONS. "
                "Add one in src/harness/safety/annotations.py before registering it."
            )

        violations = validate_tool_set([name])
        if violations:
            raise RuleOfTwoError("; ".join(violations))

        for warning in audit_tool_names([name]):
            logger.warning("%s", warning)

        annotation = get_annotation(name) or {}
        self._tools[name] = ToolDefinition(
            name=name,
            func=func,
            description=description,
            annotations=dict(annotation),
        )

    def get_tool(self, name: str) -> ToolDefinition | None:
        """Get a tool by name."""
        return self._tools.get(name)

    def get_all_tools(self) -> list[ToolDefinition]:
        """Get all registered tools."""
        return list(self._tools.values())

    def get_tool_names(self) -> list[str]:
        """Get all registered tool names."""
        return list(self._tools.keys())

    def get_tools_by_annotation(self, key: str, value: bool) -> list[ToolDefinition]:
        """Get tools filtered by annotation value."""
        return [t for t in self._tools.values() if t.annotations.get(key) == value]

    def to_langchain_tools(self) -> list[dict]:
        """Export all tools in LangChain format."""
        return [t.to_langchain_tool() for t in self._tools.values()]

    async def execute(self, name: str, **kwargs: Any) -> Any:
        """Execute a tool by name (supports both sync and async functions)."""
        tool = self.get_tool(name)
        if tool is None:
            raise ValueError(f"Tool '{name}' not found")
        arguments = _coerce_arguments(tool.func, kwargs)
        if inspect.iscoroutinefunction(tool.func):
            return await tool.func(**arguments)
        if name in {"run_tests", "run_lint"}:
            from src.harness.sandbox.commands import run_sensor

            return await run_sensor(tool.func, **arguments)
        return tool.func(**arguments)


# Global registry instance
registry = ToolRegistry()
