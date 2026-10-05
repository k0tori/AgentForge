from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from src.harness.safety.annotations import get_annotation
from src.harness.safety.rule_of_two import (
    RuleOfTwoError,
    audit_tool_names,
    validate_tool_set,
)

logger = logging.getLogger(__name__)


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
        """Infer JSON schema from function signature."""
        import inspect

        sig = inspect.signature(self.func)
        properties = {}
        required = []

        for param_name, param in sig.parameters.items():
            if param_name in ("self", "cls"):
                continue
            param_type = "string"  # default
            if param.annotation != inspect.Parameter.empty:
                type_map = {str: "string", int: "integer", float: "number", bool: "boolean"}
                param_type = type_map.get(param.annotation, "string")

            prop: dict[str, Any] = {"type": param_type}
            if param.default != inspect.Parameter.empty:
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
        if inspect.iscoroutinefunction(tool.func):
            return await tool.func(**kwargs)
        return tool.func(**kwargs)


# Global registry instance
registry = ToolRegistry()
