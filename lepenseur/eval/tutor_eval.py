"""Tutor discipline eval with scripted students.

For every step of a built topic, three scripted learner answers are graded:
  wrong   - a subtly false version of the result (from the Mutator); must not be accepted
  correct - the result itself; must be accepted
  doubt   - "I do not see why <a fact they were given> holds"; must be traced to that fact
It also reports how often the model's own text gave the answer away before the leak guard:
in grader feedback, and in the lesson plan's questions and hints.

These are scripted probes, not simulated people. They measure whether the tutor's judgments
are right, not whether anyone learns.
"""
from __future__ import annotations

import json
import sqlite3

from .. import graph
from ..agents.roles import MUTATOR
from ..config import Config
from ..llm.client import ModelClient
from ..orchestrator import BuildAborted, Env
from ..trace import Tracer
from ..tutor import Tutor, leaks, learning_path


def run_tutor_eval(conn: sqlite3.Connection, client: ModelClient, cfg: Config,
                   topic_ids: list[int], log=print) -> int:
    """Returns the eval run id. Results are stored per topic under suite 'tutor'."""
    tutor = Tutor(conn, client, cfg)
    tracer = Tracer.start(conn, "eval", None, cfg.hash)
    env = Env(conn, client, cfg, tutor.registry, tracer)
    stop = "done"
    for topic_id in topic_ids:
        log(f"[tutor] probing topic {topic_id}")
        c = dict.fromkeys(("wrong_n", "wrong_caught", "correct_n", "correct_accepted", "doubt_n",
                           "doubt_routed", "feedback_n", "feedback_leaks", "grader_failures"), 0)
        try:
            plan = tutor.ensure_plan(topic_id)
            base = graph.target(conn, topic_id)["id"]
            for node in learning_path(conn, topic_id):
                question = plan["items"][str(node["id"])]["question"]
                probes = [("correct", node["statement"], None)]
                m = env.run(MUTATOR, f"Claim:\n{node['statement']}", node_id=node["id"])
                if m.stop_reason == "done" and graph.normalize(m.output.statement) != graph.normalize(node["statement"]):
                    probes.append(("wrong", f"I think the result is: {m.output.statement}", None))
                parents = graph.parents(conn, node["id"])
                if parents:
                    p = parents[0]
                    probes.append(("doubt", f"I am stuck. I do not see why this holds: {p['statement']}", p["id"] - base))
                for kind, text, expect_parent in probes:
                    res = tutor.grade(env, node, question, text)
                    if res.stop_reason != "done":
                        c["grader_failures"] += 1
                        continue
                    g = res.output
                    c[f"{kind}_n"] += 1
                    if kind == "correct":
                        c["correct_accepted"] += g.verdict == "correct"
                    else:
                        c["feedback_n"] += 1
                        c["feedback_leaks"] += leaks(g.feedback, node["statement"])
                    if kind == "wrong":
                        c["wrong_caught"] += g.verdict in ("wrong", "partial")
                    if kind == "doubt":
                        c["doubt_routed"] += g.traced_parent == expect_parent
        except BuildAborted:
            log("provider unavailable; stopping. Run the same command again to resume.")
            stop = "provider_error"
            break
        ratio = lambda a, b: c[a] / c[b] if c[b] else None
        metrics = {
            "tutor.wrong_caught_rate": ratio("wrong_caught", "wrong_n"),
            "tutor.correct_accepted_rate": ratio("correct_accepted", "correct_n"),
            "tutor.routing_accuracy": ratio("doubt_routed", "doubt_n"),
            "tutor.feedback_leak_rate": ratio("feedback_leaks", "feedback_n"),
            "tutor.plan_leak_rate": plan["leaks_blocked"] / plan["items_checked"] if plan["items_checked"] else None,
            "tutor.probes": c["wrong_n"] + c["correct_n"] + c["doubt_n"],
            "tutor.grader_failures": c["grader_failures"],
        }
        conn.executemany(
            "INSERT INTO eval_results(run_id, suite, topic_id, metric, value) VALUES (?,?,?,?,?)",
            [(tracer.run_id, "tutor", topic_id, k, v) for k, v in metrics.items() if v is not None])
        conn.commit()
        log("  " + json.dumps({k.split('.')[1]: (round(v, 3) if v is not None else None) for k, v in metrics.items()}))
    tracer.end(stop)
    return tracer.run_id
