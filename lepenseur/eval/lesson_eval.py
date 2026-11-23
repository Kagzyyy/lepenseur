"""Numbers on the written lessons. Reads what is stored; makes no model calls."""
from __future__ import annotations

import json
import re
import sqlite3

from ..tutor import _PLAIN_MATHS

WRITERS = ("teacher_foundations", "teacher_derivation", "teacher_practice")


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def lesson_metrics(conn: sqlite3.Connection, topic_id: int) -> dict | None:
    parts = {r["part"]: json.loads(r["content"]) for r in conn.execute(
        "SELECT part, content FROM lessons WHERE topic_id=?", (topic_id,))}
    if not all(p in parts for p in ("foundations", "derivation", "practice")):
        return None
    texts = [s for p in ("foundations", "derivation", "practice") for s in _strings(parts[p])]
    plain = sum(bool(_PLAIN_MATHS.search(re.sub(r"\$[^$]*\$", "", t))) for t in texts)
    spans = conn.execute(
        """SELECT s.name, s.started_at, s.ended_at FROM spans s JOIN runs r ON r.id = s.run_id
           WHERE r.topic_id=? AND s.type='agent_run' AND s.status='done' AND s.ended_at IS NOT NULL
           ORDER BY s.id""", (topic_id,)).fetchall()
    last = {r["name"]: r["ended_at"] - r["started_at"] for r in spans}       # the run that produced what is stored
    steps = {s["id"] for s in parts["derivation"]["steps"]}
    claims = conn.execute("SELECT COUNT(*) FROM nodes WHERE topic_id=?", (topic_id,)).fetchone()[0]
    return {
        "lesson.strings": len(texts),
        "lesson.plain_maths_strings": plain,
        "lesson.typeset_rate": 1 - plain / len(texts) if texts else None,
        "lesson.steps_explained": len(steps) / claims if claims else None,
        "lesson.slowest_writer_s": max((last[w] for w in WRITERS if w in last), default=None),
        "lesson.reviewed": int("review" in parts),
        "lesson.review_issues": len(parts["review"]["issues"]) if "review" in parts else None,
        "lesson.review_fixed": (sum(bool(i.get("applied")) for i in parts["review"]["issues"])
                                if "review" in parts else None),
        "lesson.review_s": last.get("reviewer"),
    }


def format_report(conn: sqlite3.Connection) -> str:
    rows = []
    for t in conn.execute("SELECT id, title FROM topics WHERE id IN (SELECT DISTINCT topic_id FROM lessons) ORDER BY id"):
        m = lesson_metrics(conn, t["id"])
        if m:
            rows.append((t, m))
    if not rows:
        return "no complete lessons stored"
    out = [f"{'topic':<44}{'typeset':>8}{'steps':>7}{'slowest':>9}{'issues':>8}{'fixed':>7}"]
    for t, m in rows:
        issues = "-" if m["lesson.review_issues"] is None else str(m["lesson.review_issues"])
        slow = "-" if m["lesson.slowest_writer_s"] is None else f"{m['lesson.slowest_writer_s']:.0f}s"
        out.append(f"{t['title'][:42]:<44}{m['lesson.typeset_rate']:>8.2f}{m['lesson.steps_explained']:>7.2f}{slow:>9}{issues:>8}{m['lesson.review_fixed'] if m['lesson.review_fixed'] is not None else '-':>7}")
    reviewed = [m for _, m in rows if m["lesson.reviewed"]]
    n = len(rows)
    out.append("")
    out.append(f"lessons: {n}   mean typeset rate: {sum(m['lesson.typeset_rate'] for _, m in rows) / n:.3f}   "
               f"reviewed: {len(reviewed)}   with at least one flagged error: "
               f"{sum(1 for m in reviewed if m['lesson.review_issues'])}   "
               f"issues per reviewed lesson: {sum(m['lesson.review_issues'] for m in reviewed) / len(reviewed) if reviewed else 0:.2f}   "
               f"corrected: {sum(m['lesson.review_fixed'] for m in reviewed)} of {sum(m['lesson.review_issues'] for m in reviewed)}")
    return "\n".join(out)
