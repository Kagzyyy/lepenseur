"""Tool registry: schema-validated dispatch. Errors go back to the model as text."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from pydantic import BaseModel, ValidationError


@dataclass
class ToolContext:
    """Per-agent-run scratch state shared by tools."""
    fetched: dict[str, str] = field(default_factory=dict)  # url -> text retrieved in this run


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[BaseModel, ToolContext], str]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def specs(self, names: list[str]) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.args_model.model_json_schema(),
                },
            }
            for t in (self._tools[n] for n in names)
        ]

    def dispatch(self, name: str, arguments: dict | None, ctx: ToolContext,
                 allowed: list[str]) -> tuple[str, str | None]:
        """Returns (result, error). `error` starts with a failure-catalogue category."""
        if name not in self._tools or name not in allowed:
            return "", f"invalid_tool_args: unknown tool {name!r}; available: {', '.join(allowed)}"
        if arguments is None:
            return "", "invalid_tool_args: arguments were not a valid JSON object"
        tool = self._tools[name]
        try:
            args = tool.args_model.model_validate(arguments)
        except ValidationError as e:
            return "", f"invalid_tool_args: {e.errors(include_url=False)}"
        try:
            return tool.fn(args, ctx), None
        except Exception as e:  # a tool crash must not take the agent run down with it
            return "", f"tool_error: {type(e).__name__}: {e}"
