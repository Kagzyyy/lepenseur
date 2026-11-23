"""Metrics computed from the store, plus the two that need model calls (coverage, false-pass)."""
from __future__ import annotations

import sqlite3

from .. import graph
from ..agents.roles import JUDGE, MUTATOR
from ..orchestrator import Env, verify_claim


def _ratio(a: int, b: int) -> float | None:
    return a / b if b else None


def topic_metrics(conn: sqlite3.Connection, topic_id: int) -> dict[str, float | None]:
    ns = graph.nodes(conn, topic_id)
    status = {n["id"]: n["status"] for n in ns}
    claims = [n for n in ns if n["kind"] == "claim"]
    latest = {
        r["node_id"]: r for r in conn.execute(
            """SELECT * FROM verifications WHERE id IN (SELECT MAX(id) FROM verifications GROUP BY node_id)
               AND node_id IN (SELECT id FROM nodes WHERE topic_id=?)""", (topic_id,))
    }
    verified = [n for n in claims if n["status"] == "verified"]
    tier1 = [n for n in verified if latest.get(n["id"]) and latest[n["id"]]["tier"] == 1]
    closed = [n for n in claims if latest.get(n["id"]) and latest[n["id"]]["uses_only_parents"] == 1]
    grounded = [n for n in verified
                if all(status[a] in ("root", "verified") for a in graph.ancestors(conn, n["id"]))]
    target = graph.target(conn, topic_id)

    m: dict[str, float | None] = {
        "nodes": len(ns),
        "claims": len(claims),
        "max_depth": max((n["depth"] for n in ns), default=0),
        # Share of the graph that is derived and checked. Roots are taken on trust, so a
        # Decomposer that over-tags things as known/axiom pushes this down.
        "claim_fraction": _ratio(len(claims), len(ns)),
        "known_roots": sum(n["kind"] == "known" for n in ns),
        "axiom_roots": sum(n["kind"] == "axiom" for n in ns),
        "verified_rate": _ratio(len(verified), len(claims)),
        "tier1_rate": _ratio(len(tier1), len(claims)),
        "parent_closure_rate": _ratio(len(closed), len(claims)),
        "grounded_rate": _ratio(len(grounded), len(claims)),   # verified, and so is everything beneath
        "build_completion": 1.0 if target["status"] == "verified" else 0.0,
    }

    runs = "SELECT id FROM runs WHERE topic_id=? AND kind='build'"
    row = conn.execute(
        f"""SELECT COUNT(*) AS n, COALESCE(SUM(m.tokens_in + m.tokens_out), 0) AS total,
                   COALESCE(SUM(CASE WHEN m.cached=0 THEN m.tokens_in + m.tokens_out ELSE 0 END), 0) AS paid
            FROM model_calls m JOIN spans s ON s.id = m.span_id WHERE s.run_id IN ({runs})""",
        (topic_id,)).fetchone()
    m["model_calls"], m["tokens_total"], m["tokens_paid"] = row["n"], row["total"], row["paid"]
    row = conn.execute(
        f"""SELECT COUNT(*) AS n, COALESCE(SUM(t.error IS NOT NULL), 0) AS errors
            FROM tool_calls t JOIN spans s ON s.id = t.span_id WHERE s.run_id IN ({runs})""",
        (topic_id,)).fetchone()
    m["tool_calls"] = row["n"]
    m["tool_error_rate"] = _ratio(row["errors"], row["n"])
    # Summed from agent runs, not build runs, so a build killed mid-way still counts.
    m["wall_seconds"] = conn.execute(
        f"""SELECT COALESCE(SUM(ended_at - started_at), 0) AS w FROM spans
            WHERE type='agent_run' AND ended_at IS NOT NULL AND run_id IN ({runs})""",
        (topic_id,)).fetchone()["w"]
    m["failures_total"] = 0
    for r in conn.execute(
            f"SELECT category, COUNT(*) AS n FROM failures WHERE run_id IN ({runs}) GROUP BY category",
            (topic_id,)):
        m[f"failures.{r['category']}"] = r["n"]
        m["failures_total"] += r["n"]
    return m


def key_claim_coverage(env: Env, topic_id: int, key_claims: list[str]) -> float | None:
    """Fraction of hand-written key claims that some node states (LLM judge)."""
    if not key_claims:
        return None
    ns = graph.nodes(env.conn, topic_id)
    base = ns[0]["id"]
    prompt = ("Key claims:\n" + "\n".join(f"{i}. {c}" for i, c in enumerate(key_claims)) +
              "\n\nDerivation nodes:\n" + "\n".join(f"[{n['id'] - base}] {n['statement']}" for n in ns))
    res = env.run(JUDGE, prompt)
    if res.stop_reason != "done":
        env.tracer.failure("schema_violation", f"judge stopped: {res.stop_reason}")
        return None
    valid = {n["id"] - base for n in ns}
    hit = {m.claim_index for m in res.output.matches
           if m.node_id in valid and 0 <= m.claim_index < len(key_claims)}
    return len(hit) / len(key_claims)


def false_pass_rate(env: Env, topic_id: int, limit: int) -> tuple[float | None, int]:
    """Mutation test: corrupt verified claims and count how many still pass verification.

    Returns (rate, number tested). Lower is better. The Mutator can occasionally produce a
    statement that is still true, so read a small nonzero rate with that in mind.
    """
    if limit <= 0:
        return None, 0
    base = graph.target(env.conn, topic_id)["id"]
    verified = env.conn.execute(
        "SELECT * FROM nodes WHERE topic_id=? AND kind='claim' AND status='verified' ORDER BY id LIMIT ?",
        (topic_id, limit)).fetchall()
    tested = passed = 0
    for node in verified:
        mres = env.run(MUTATOR, f"Claim:\n{node['statement']}", node_id=node["id"])
        if mres.stop_reason != "done":
            continue
        mutated = mres.output.statement
        if graph.normalize(mutated) == graph.normalize(node["statement"]):
            continue
        verdict = verify_claim(env, mutated, node["justification"] or "", graph.parents(env.conn, node["id"]),
                               node_id=node["id"], base=base)
        tested += 1
        passed += verdict.status == "verified"
        env.conn.execute(                # kept so that every false pass can be read afterwards
            """INSERT INTO mutations(run_id, node_id, original, mutated, status, check_kind, script, output,
                   critic_reason, note) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (env.tracer.run_id, node["id"], node["statement"], mutated, verdict.status, verdict.kind,
             verdict.artefact, verdict.output, verdict.critic_reason, verdict.note))
        env.conn.commit()
    return _ratio(passed, tested), tested
