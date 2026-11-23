"""Eval runner: build every topic in a suite, compute metrics, store them under a run id."""
from __future__ import annotations

import sqlite3
import tomllib
from pathlib import Path

from ..config import Config
from ..llm.client import ModelClient
from ..orchestrator import BuildAborted, Builder, Env
from ..trace import Tracer
from .metrics import false_pass_rate, key_claim_coverage, topic_metrics

TOPICS_DIR = Path(__file__).resolve().parent.parent.parent / "evals" / "topics"
HEADLINE = ["build_completion", "verified_rate", "tier1_rate", "grounded_rate", "parent_closure_rate",
            "claim_fraction", "key_claim_coverage", "false_pass_rate", "tool_error_rate", "model_calls",
            "tokens_paid", "wall_seconds", "failures_total"]


def load_topics(suite: str, topics_dir: Path | None = None) -> list[dict]:
    out = []
    for path in sorted((topics_dir or TOPICS_DIR).glob("*.toml")):
        t = tomllib.loads(path.read_text(encoding="utf-8"))
        if t.get("suite") == suite:
            out.append(t)
    return out


def run_suite(conn: sqlite3.Connection, client: ModelClient, cfg: Config, suite: str, *,
              topics_dir: Path | None = None, mutations: int = 0, log=print,
              shard: tuple[int, int] | None = None) -> int:
    """Returns the eval run id. Stops early, keeping partial results, if the provider fails.

    `shard=(k, n)` builds only every n-th topic starting at k, so n processes can share a
    suite. Run once more without a shard afterwards to score everything under one run id.
    """
    topics = load_topics(suite, topics_dir)
    if shard:
        topics = [t for i, t in enumerate(topics) if i % shard[1] == shard[0]]
    if not topics:
        raise ValueError(f"no topics found for suite {suite!r}")
    builder = Builder(conn, client, cfg)
    tracer = Tracer.start(conn, "eval", None, cfg.hash)
    env = Env(conn, client, cfg, builder.registry, tracer)
    stop = "done"
    for t in topics:
        knowledge = t.get("knowledge", "")
        row = conn.execute(
            "SELECT id FROM topics WHERE title=? AND learner_knowledge=? AND config_hash=?",
            (t["title"], knowledge, cfg.hash)).fetchone()
        topic_id = row["id"] if row else builder.create_topic(t["title"], knowledge, t.get("target"))
        log(f"[{suite}] building: {t['title']}")
        if builder.build(topic_id) == "provider_error":
            log("provider unavailable; stopping. Run the same command again to resume.")
            stop = "provider_error"
            break
        metrics = topic_metrics(conn, topic_id)
        try:
            metrics["key_claim_coverage"] = key_claim_coverage(env, topic_id, t.get("key_claims", []))
            rate, tested = false_pass_rate(env, topic_id, mutations)
            metrics["false_pass_rate"], metrics["mutations_tested"] = rate, tested
        except BuildAborted:
            stop = "provider_error"
        conn.execute("DELETE FROM eval_results WHERE run_id=? AND topic_id=?", (tracer.run_id, topic_id))
        conn.executemany(
            "INSERT INTO eval_results(run_id, suite, topic_id, metric, value) VALUES (?,?,?,?,?)",
            [(tracer.run_id, suite, topic_id, k, v) for k, v in metrics.items() if v is not None])
        conn.commit()
        if stop != "done":
            log("provider unavailable during scoring; stopping.")
            break
    tracer.end(stop)
    return tracer.run_id


def summarize(conn: sqlite3.Connection, run_id: int) -> dict[str, tuple[float, int]]:
    """metric -> (mean over topics that have it, number of topics)."""
    return {
        r["metric"]: (r["mean"], r["n"]) for r in conn.execute(
            "SELECT metric, AVG(value) AS mean, COUNT(*) AS n FROM eval_results WHERE run_id=? GROUP BY metric",
            (run_id,))
    }


def _order(keys) -> list[str]:
    keys = set(keys)
    return [k for k in HEADLINE if k in keys] + sorted(keys - set(HEADLINE))


def format_summary(conn: sqlite3.Connection, run_id: int) -> str:
    run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if run is None:
        return f"no run {run_id}"
    s = summarize(conn, run_id)
    lines = [f"eval run {run_id}  config {run['config_hash']}  commit {run['git_sha'] or '-'}  "
             f"stop: {run['stop_reason']}", f"{'metric':<32}{'mean':>12}{'topics':>8}"]
    lines += [f"{k:<32}{s[k][0]:>12.3f}{s[k][1]:>8}" for k in _order(s)]
    return "\n".join(lines)


def format_diff(conn: sqlite3.Connection, run_a: int, run_b: int) -> str:
    a, b = summarize(conn, run_a), summarize(conn, run_b)
    lines = [f"{'metric':<32}{f'run {run_a}':>12}{f'run {run_b}':>12}{'change':>12}"]
    for k in _order(set(a) | set(b)):
        va, vb = a.get(k, (None,))[0], b.get(k, (None,))[0]
        fa = f"{va:.3f}" if va is not None else "-"
        fb = f"{vb:.3f}" if vb is not None else "-"
        fd = f"{vb - va:+.3f}" if va is not None and vb is not None else "-"
        lines.append(f"{k:<32}{fa:>12}{fb:>12}{fd:>12}")
    return "\n".join(lines)
