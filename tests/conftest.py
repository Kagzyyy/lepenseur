"""Scripted model client: tests run the real harness and orchestrator with no network."""
from __future__ import annotations

import json

import pytest

from lepenseur.config import Config
from lepenseur.db import connect
from lepenseur.llm.client import ProviderError, Response, ToolCall


def role_of(messages) -> str:
    return messages[0]["content"].split("\n", 1)[0].removeprefix("ROLE: ")


def final(obj) -> Response:
    return Response(content=json.dumps(obj), tokens_in=10, tokens_out=5)


def call(name, args, id_="c1") -> Response:
    return Response(tool_calls=[ToolCall(id_, name, args, json.dumps(args))], tokens_in=10, tokens_out=5)


class Scripted:
    """handler(messages, tools) -> Response. `fail_after` simulates the provider going down."""

    def __init__(self, handler, fail_after: int | None = None):
        self.handler, self.fail_after, self.calls = handler, fail_after, []

    def complete(self, messages, tools=None, *, model, temperature=0.0):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise ProviderError("simulated outage")
        self.calls.append(role_of(messages))
        return self.handler(messages, tools)


GOOD_SCRIPT = "import sympy as sp\nx = sp.symbols('x')\nassert sp.diff(x**2, x) == 2*x\n"
TARGET = "d/dx x^2 = 2x"
POWER = "power rule: d/dx x^n = n x^(n-1)"
LIMIT = "the derivative is defined as a limit of difference quotients"


def happy_handler(messages, tools):
    """A tiny derivation: TARGET <- POWER (claim) <- LIMIT (definition), TARGET <- LIMIT."""
    role, user = role_of(messages), messages[1]["content"]
    if role == "decomposer":
        if f"Claim to break down:\n{TARGET}" in user:
            return final({"prerequisites": [{"statement": POWER, "kind": "claim"},
                                            {"statement": LIMIT, "kind": "definition"}]})
        return final({"prerequisites": [{"statement": LIMIT.upper(), "kind": "definition"}]})
    if role == "deriver":
        return final({"justification": "apply the parents"})
    if role == "verifier":
        if messages[-1]["role"] == "tool":
            return final({"kind": "symbolic", "explanation": "sympy identity"})
        return call("run_python", {"code": GOOD_SCRIPT})
    if role == "critic":
        return final({"uses_only_parents": True, "check_tests_claim": True, "reason": "ok"})
    raise AssertionError(f"unexpected role {role}")


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    yield c
    c.close()


@pytest.fixture
def cfg():
    return Config(max_depth=3, max_nodes=12, max_repairs=1, sandbox_timeout_s=30)


def _in_process(code, timeout_s=20.0, memory_mb=512):
    """The sandbox's contract (refuse, run, report) without a subprocess per script.

    A real subprocess imports sympy afresh each time, about a second a script, and the build tests
    run hundreds of them. test_sandbox.py and test_harness.py exercise the real sandbox."""
    import contextlib
    import io

    from lepenseur.tools.python_sandbox import SandboxResult, static_check
    reason = static_check(code)
    if reason:
        return SandboxResult(False, None, f"refused: {reason}", blocked=True)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(code, "check.py", "exec"), {"__name__": "__main__"})
        return SandboxResult(True, 0, out.getvalue())
    except BaseException as e:                     # a failed assertion is the script saying "no"
        return SandboxResult(False, 1, out.getvalue() + f"{type(e).__name__}: {e}")


@pytest.fixture(autouse=True)
def fast_sandbox(request, monkeypatch):
    if request.module.__name__ in ("test_sandbox", "test_harness"):
        return
    monkeypatch.setattr("lepenseur.orchestrator.run_python", _in_process)
    monkeypatch.setattr("lepenseur.tools.run_python", _in_process)
