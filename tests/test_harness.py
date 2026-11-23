import pytest
from pydantic import BaseModel

from conftest import Scripted, call, final
from lepenseur import graph
from lepenseur.harness.loop import Role, extract_json, run_agent
from lepenseur.harness.tools import Tool, ToolRegistry
from lepenseur.config import load_config
from lepenseur.llm.client import CachingClient, FallbackClient, ProviderError, Response
from lepenseur.tools.python_sandbox import run_python
from lepenseur.trace import Tracer


class Out(BaseModel):
    answer: int


class EchoArgs(BaseModel):
    text: str


def registry():
    reg = ToolRegistry()
    reg.register(Tool("echo", "echo text", EchoArgs, lambda a, ctx: a.text.upper()))
    return reg


ROLE = Role("tester", "test role", Out, tools=["echo"])


def run(conn, handler, **kw):
    tracer = Tracer.start(conn, "build", None, "t")
    return run_agent(ROLE, "go", client=Scripted(handler), model="m", registry=registry(),
                     tracer=tracer, **kw)


def test_extract_json_tolerates_wrapping():
    assert extract_json('<think>hmm {"x": 1}</think>Here:\n```json\n{"answer": 4}\n```') == {"answer": 4}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_tool_call_then_answer(conn):
    def handler(messages, tools):
        if messages[-1]["role"] == "tool":
            assert messages[-1]["content"] == "HI"
            return final({"answer": 4})
        return call("echo", {"text": "hi"})

    res = run(conn, handler)
    assert res.stop_reason == "done" and res.output.answer == 4 and res.steps == 2
    assert conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 2
    assert conn.execute("SELECT result FROM tool_calls").fetchone()[0] == "HI"


def test_schema_failure_gets_one_retry(conn):
    replies = iter([Response(content="not json"), final({"answer": 1})])
    assert run(conn, lambda m, t: next(replies)).stop_reason == "done"
    assert run(conn, lambda m, t: Response(content="still not json")).stop_reason == "schema_fail"


def test_repeated_call_stops_the_run(conn):
    res = run(conn, lambda m, t: call("echo", {"text": "again"}))
    assert res.stop_reason == "repeated_call" and res.steps == 2


def test_max_steps(conn):
    n = iter(range(100))
    res = run(conn, lambda m, t: call("echo", {"text": str(next(n))}), max_steps=3)
    assert res.stop_reason == "max_steps" and res.steps == 3


def test_invalid_tool_args_are_returned_to_the_model_and_logged(conn):
    def handler(messages, tools):
        if messages[-1]["role"] == "tool":
            assert messages[-1]["content"].startswith("ERROR: invalid_tool_args")
            return final({"answer": 0})
        return call("echo", {"wrong": 1})

    assert run(conn, handler).stop_reason == "done"
    assert conn.execute("SELECT category FROM failures").fetchone()[0] == "invalid_tool_args"


def test_replay_cache(conn):
    inner = Scripted(lambda m, t: final({"answer": 7}))
    msgs = [{"role": "system", "content": "ROLE: x"}, {"role": "user", "content": "q"}]
    first = CachingClient(inner, conn, "record").complete(msgs, model="m")
    again = CachingClient(None, conn, "replay").complete(msgs, model="m")
    assert not first.cached and again.cached and again.content == first.content
    assert len(inner.calls) == 1
    with pytest.raises(ProviderError):
        CachingClient(None, conn, "replay").complete(msgs, model="other")


def test_fallback_moves_to_the_next_provider_and_cools_down():
    def down(messages, tools):
        raise ProviderError("429")

    a, b = Scripted(down), Scripted(lambda m, t: final({"answer": 1}))
    client = FallbackClient([("a", a, {"big": "a/big"}), ("b", b, {"big": "b/big"})])
    msgs = [{"role": "system", "content": "ROLE: x"}]
    assert client.complete(msgs, model="big").provider == "b"
    assert client.complete(msgs, model="big").provider == "b"
    assert len(a.calls) == 1                     # second call skipped the provider that just failed
    with pytest.raises(ProviderError, match="no configured provider"):
        client.complete(msgs, model="unknown")
    with pytest.raises(ProviderError, match="all providers failed"):
        FallbackClient([("a", Scripted(down), {"big": "x"})]).complete(msgs, model="big")


def test_default_config_loads():
    cfg = load_config()
    assert [p.name for p in cfg.providers] == ["nvidia", "openrouter"]
    assert all(cfg.model_for(r) in p.models for p in cfg.providers for r in ("deriver", "critic"))


def test_graph_rejects_cycles_and_bad_transitions(conn):
    conn.execute("INSERT INTO topics(title) VALUES ('t')")
    a = graph.add_node(conn, 1, "a", "claim", 0)
    b = graph.add_node(conn, 1, "b", "claim", 1)
    c = graph.add_node(conn, 1, "c", "definition", 2)
    graph.add_edge(conn, a, b)
    graph.add_edge(conn, b, c)
    assert graph.ancestors(conn, a) == {b, c}
    with pytest.raises(graph.CycleError):
        graph.add_edge(conn, c, a)
    with pytest.raises(graph.TransitionError):
        graph.set_status(conn, a, "verified")
    assert graph.get_node(conn, c)["status"] == "root"
    assert graph.find_node(conn, 1, "  A ") == a


def test_sandbox_pass_fail_and_refusals():
    assert run_python("import sympy as sp\nassert sp.simplify(sp.sin(0)) == 0").ok
    bad = run_python("assert 1 == 2")
    assert not bad.ok and bad.exit_code == 1
    for code in ("import os", "import socket", "open('x')", "__import__('os')", "().__class__"):
        r = run_python(code)
        assert r.blocked and not r.ok, code


def test_numpy_runs_under_the_default_memory_cap():
    r = run_python("import numpy as np\na = np.random.rand(50, 50)\nassert np.allclose(a @ np.linalg.inv(a), np.eye(50))")
    assert r.ok, r.output


def test_sandbox_timeout_and_memory_cap():
    slow = run_python("while True:\n    pass", timeout_s=2)
    assert slow.timed_out and not slow.ok
    big = run_python("x = bytearray(700 * 1024 * 1024)\nprint('allocated')", memory_mb=256)
    assert not big.ok and "allocated" not in big.output
