"""The build scheduler re-implemented as a LangGraph state graph.

Only the orchestration is swapped: the agents, tools, store, tracing and the three step
functions (expand, derive, verify) are the hand-written ones. That isolates what the
framework changes: how "what runs next" is expressed.

    START -> schedule -+-> expand -+
                       +-> derive -+-> schedule ...
                       +-> verify -+
                       +-> END
"""
from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .orchestrator import BuildAborted, Builder, Env
from .trace import Tracer


class BuildState(TypedDict):
    topic_id: int
    action: str          # expand | derive | verify | done | token_budget
    node_id: int | None
    steps: int


class LangGraphBuilder(Builder):
    """Same interface as Builder; build() runs a compiled LangGraph instead of a while loop."""

    def _graph(self):
        def schedule(state: BuildState) -> dict:
            if self.cfg.max_build_tokens and self.env.tracer.tokens_spent() >= self.cfg.max_build_tokens:
                return {"action": "token_budget", "node_id": None}
            step = self._next(state["topic_id"])
            if step is None:
                return {"action": "done", "node_id": None}
            fn, node = step
            return {"action": fn.__name__.lstrip("_"), "node_id": node["id"]}

        def run(method):
            def step(state: BuildState) -> dict:
                node = self.conn.execute("SELECT * FROM nodes WHERE id=?", (state["node_id"],)).fetchone()
                method(node)
                return {"steps": state["steps"] + 1}
            return step

        g = StateGraph(BuildState)
        g.add_node("schedule", schedule)
        for name, method in (("expand", self._expand), ("derive", self._derive), ("verify", self._verify)):
            g.add_node(name, run(method))
            g.add_edge(name, "schedule")
        g.add_edge(START, "schedule")
        g.add_conditional_edges("schedule", lambda s: s["action"], {
            "expand": "expand", "derive": "derive", "verify": "verify", "done": END, "token_budget": END})
        return g.compile()

    def build(self, topic_id: int) -> str:
        tracer = Tracer.start(self.conn, "build", topic_id, self.cfg.hash)
        self.env = Env(self.conn, self.client, self.cfg, self.registry, tracer)
        stop = "done"
        try:
            # Each node visit is one "superstep"; the default limit of 25 is far too low for a build.
            limit = 20 * self.cfg.max_nodes * (self.cfg.max_repairs + 2)
            final = self._graph().invoke({"topic_id": topic_id, "action": "", "node_id": None, "steps": 0},
                                         config={"recursion_limit": limit})
            stop = "token_budget" if final["action"] == "token_budget" else "done"
        except BuildAborted as e:
            self.conn.rollback()
            stop = "provider_error"
            tracer.failure("provider_error", str(e))
        finally:
            if stop == "done":
                self.conn.execute("UPDATE topics SET status='built' WHERE id=?", (topic_id,))
            tracer.end(stop)
        return stop


def compare_engines(conn, client, cfg, topic_id: int) -> dict:
    """Rebuild a finished topic with LangGraph and compare it with the hand-written build."""
    from . import graph
    from .eval.metrics import topic_metrics

    src = conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
    title = f"{src['title']} [langgraph]"
    row = conn.execute("SELECT id FROM topics WHERE title=? AND config_hash=?", (title, cfg.hash)).fetchone()
    builder = LangGraphBuilder(conn, client, cfg)
    new_id = row["id"] if row else builder.create_topic(title, src["learner_knowledge"],
                                                        graph.target(conn, topic_id)["statement"])
    stop = builder.build(new_id)

    def shape(tid):
        return sorted((graph.normalize(n["statement"]), n["kind"], n["status"]) for n in graph.nodes(conn, tid))

    def calls(tid):
        r = conn.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(m.cached), 0) AS cached FROM model_calls m
               JOIN spans s ON s.id = m.span_id JOIN runs r ON r.id = s.run_id
               WHERE r.topic_id=? AND r.kind='build'""", (tid,)).fetchone()
        return {"model_calls": r["n"], "served_from_cache": r["cached"]}

    keys = ("nodes", "claims", "verified_rate", "tier1_rate", "build_completion", "failures_total")
    a, b = topic_metrics(conn, topic_id), topic_metrics(conn, new_id)
    return {"stop": stop, "langgraph_topic_id": new_id, "identical_graph": shape(topic_id) == shape(new_id),
            "handwritten": {**{k: a[k] for k in keys}, **calls(topic_id)},
            "langgraph": {**{k: b[k] for k in keys}, **calls(new_id)}}
