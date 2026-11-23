"""Tools available to agents in milestone 1."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..config import Config
from ..harness.tools import Tool, ToolContext, ToolRegistry
from . import sources
from .python_sandbox import ALLOWED_IMPORTS, run_python


class RunPythonArgs(BaseModel):
    code: str = Field(description="A complete Python script. It must raise or fail an assert if the check fails.")


class SearchArgs(BaseModel):
    query: str = Field(description="Search terms.")


class FetchArgs(BaseModel):
    title: str = Field(description="Exact article title from search_sources.")


def build_registry(cfg: Config) -> ToolRegistry:
    reg = ToolRegistry()

    def _run(args: RunPythonArgs, ctx: ToolContext) -> str:
        r = run_python(args.code, timeout_s=cfg.sandbox_timeout_s, memory_mb=cfg.sandbox_memory_mb)
        return f"{'PASSED' if r.ok else 'FAILED'} (exit code {r.exit_code})\n{r.output}"

    def _search(args: SearchArgs, ctx: ToolContext) -> str:
        hits = sources.search(args.query)
        return "\n".join(f"- {h['title']}: {h['snippet']}" for h in hits) or "no results"

    def _fetch(args: FetchArgs, ctx: ToolContext) -> str:
        url, text = sources.fetch(args.title)
        ctx.fetched[url] = text
        return f"URL: {url}\n\n{text}"

    reg.register(Tool(
        "run_python",
        "Run a Python script in a sandbox and report whether it exited cleanly. "
        f"Only these imports are allowed: {', '.join(sorted(ALLOWED_IMPORTS))}.",
        RunPythonArgs, _run))
    reg.register(Tool("search_sources", "Search Wikipedia for reference articles.", SearchArgs, _search))
    reg.register(Tool("fetch_source", "Fetch the plain text of a Wikipedia article by title.", FetchArgs, _fetch))
    return reg
