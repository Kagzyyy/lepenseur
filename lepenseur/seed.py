"""Export what the public site needs into a small seed database.

Copies built derivations, their lessons, the knowledge graph (concepts and the connections
between them), build traces (roles and timings only), eval results and the failure catalogue.
Leaves out accounts, every user's graph and requests, tutoring transcripts, the model-response
cache and the bodies of model and tool calls.

The result is a cache: it starts every user with an empty graph, and a request for something it
already holds is answered without writing a lesson.
"""
from __future__ import annotations

import os
import sqlite3

from .db import connect

TOPIC_TABLES = {
    "nodes": "topic_id IN (SELECT id FROM seed.topics)",
    "edges": "child_id IN (SELECT id FROM seed.nodes)",
    "verifications": "node_id IN (SELECT id FROM seed.nodes)",
    "sources": "node_id IN (SELECT id FROM seed.nodes)",
    "lesson_plans": "topic_id IN (SELECT id FROM seed.topics)",
    "lessons": "topic_id IN (SELECT id FROM seed.topics)",
    "runs": "kind='eval' OR topic_id IN (SELECT id FROM seed.topics)",
    "spans": "type IN ('agent_run','tool_call') AND run_id IN (SELECT id FROM seed.runs)",
    "eval_results": "run_id IN (SELECT id FROM seed.runs)",
    "failures": "1=1",
}
GRAPH_TABLES = {                      # the shared knowledge graph; never anything that names a user
    "concepts": "topic_id IS NULL OR topic_id IN (SELECT id FROM seed.topics)",
    "concept_edges": "src IN (SELECT id FROM seed.concepts) AND dst IN (SELECT id FROM seed.concepts)",
}


def export_seed(src: sqlite3.Connection, dest_path: str) -> dict[str, int]:
    """Returns rows copied per table. Topics without a lesson plan are skipped."""
    if os.path.exists(dest_path):
        os.remove(dest_path)
    connect(dest_path).close()                      # create the schema
    src.commit()
    src.execute("ATTACH DATABASE ? AS seed", (dest_path,))
    counts = {}
    try:
        src.execute(
            """INSERT INTO seed.topics SELECT * FROM topics t WHERE t.status IN ('built', 'building')
               AND t.title NOT LIKE '%[langgraph]'
               AND t.id IN (SELECT topic_id FROM lesson_plans)
               AND t.id = (SELECT MAX(id) FROM topics WHERE title = t.title AND status IN ('built', 'building')
                           AND id IN (SELECT topic_id FROM lesson_plans))""")
        counts["topics"] = src.execute("SELECT COUNT(*) FROM seed.topics").fetchone()[0]
        for table, where in {**TOPIC_TABLES, **GRAPH_TABLES}.items():
            src.execute(f"INSERT INTO seed.{table} SELECT * FROM {table} WHERE {where}")
            counts[table] = src.execute(f"SELECT COUNT(*) FROM seed.{table}").fetchone()[0]
        src.execute("UPDATE seed.concepts SET created_by=0")       # no user id leaves the building
        src.commit()
    finally:
        src.execute("DETACH DATABASE seed")
    done = sqlite3.connect(dest_path)                    # a seed is one file: no write-ahead log beside it
    try:
        done.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        done.execute("PRAGMA journal_mode = DELETE")
        done.execute("VACUUM")
    finally:
        done.close()
    return counts
