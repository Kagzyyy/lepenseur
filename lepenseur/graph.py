"""Derivation graph: nodes are claims, an edge child->parent means "depends on".

Functions here never commit; the orchestrator commits once per step so that a
step's graph changes land together.
"""
from __future__ import annotations

import re
import sqlite3

ROOT_KINDS = ("known", "definition", "axiom")
TERMINAL = ("root", "verified", "unverified", "failed")
TRANSITIONS = {
    "proposed": {"expanded"},
    "expanded": {"derived", "failed"},
    "derived": {"verified", "unverified", "failed", "expanded"},  # -> expanded is a repair
}


class CycleError(ValueError):
    pass


class TransitionError(ValueError):
    pass


def normalize(statement: str) -> str:
    return re.sub(r"\s+", " ", statement).strip().lower()


def add_node(conn: sqlite3.Connection, topic_id: int, statement: str, kind: str, depth: int) -> int:
    status = "root" if kind in ROOT_KINDS else "proposed"
    cur = conn.execute(
        "INSERT INTO nodes(topic_id, statement, kind, status, depth) VALUES (?,?,?,?,?)",
        (topic_id, statement.strip(), kind, status, depth),
    )
    return cur.lastrowid


def get_node(conn: sqlite3.Connection, node_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()


def nodes(conn: sqlite3.Connection, topic_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM nodes WHERE topic_id=? ORDER BY id", (topic_id,)).fetchall()


def find_node(conn: sqlite3.Connection, topic_id: int, statement: str) -> int | None:
    wanted = normalize(statement)
    for row in nodes(conn, topic_id):
        if normalize(row["statement"]) == wanted:
            return row["id"]
    return None


def parents(conn: sqlite3.Connection, node_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT n.* FROM nodes n JOIN edges e ON e.parent_id = n.id WHERE e.child_id=? ORDER BY n.id",
        (node_id,),
    ).fetchall()


def ancestors(conn: sqlite3.Connection, node_id: int) -> set[int]:
    rows = conn.execute(
        """WITH RECURSIVE a(id) AS (
               SELECT parent_id FROM edges WHERE child_id=?
               UNION
               SELECT e.parent_id FROM edges e JOIN a ON e.child_id = a.id)
           SELECT id FROM a""",
        (node_id,),
    ).fetchall()
    return {r["id"] for r in rows}


def add_edge(conn: sqlite3.Connection, child_id: int, parent_id: int) -> None:
    """Record that `child_id` depends on `parent_id`; refuse edges that close a cycle."""
    if child_id == parent_id or child_id in ancestors(conn, parent_id):
        raise CycleError(f"node {parent_id} already depends on node {child_id}")
    conn.execute("INSERT OR IGNORE INTO edges(child_id, parent_id) VALUES (?,?)", (child_id, parent_id))


def set_status(conn: sqlite3.Connection, node_id: int, status: str, **fields) -> None:
    current = get_node(conn, node_id)["status"]
    if status != current and status not in TRANSITIONS.get(current, ()):
        raise TransitionError(f"node {node_id}: {current} -> {status} is not allowed")
    cols = ["status=?"] + [f"{k}=?" for k in fields]
    conn.execute(f"UPDATE nodes SET {', '.join(cols)} WHERE id=?", (status, *fields.values(), node_id))


def target(conn: sqlite3.Connection, topic_id: int) -> sqlite3.Row:
    return conn.execute(
        "SELECT * FROM nodes WHERE topic_id=? AND depth=0 ORDER BY id LIMIT 1", (topic_id,)
    ).fetchone()
