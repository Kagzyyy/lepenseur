"""Append-only tracing: every run, agent run, model call and tool call is a row."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from contextlib import contextmanager


def _git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class Tracer:
    def __init__(self, conn: sqlite3.Connection, run_id: int):
        self.conn = conn
        self.run_id = run_id
        self._stack: list[int] = []

    @classmethod
    def start(cls, conn: sqlite3.Connection, kind: str, topic_id: int | None, config_hash: str) -> "Tracer":
        cur = conn.execute(
            "INSERT INTO runs(kind, topic_id, config_hash, git_sha, started_at) VALUES (?,?,?,?,?)",
            (kind, topic_id, config_hash, _git_sha(), time.time()),
        )
        conn.commit()
        return cls(conn, cur.lastrowid)

    def end(self, stop_reason: str) -> None:
        self.conn.execute(
            "UPDATE runs SET ended_at=?, stop_reason=? WHERE id=?", (time.time(), stop_reason, self.run_id)
        )
        self.conn.commit()

    @contextmanager
    def span(self, type_: str, name: str, node_id: int | None = None):
        """Yields a dict; set `status` on it before the block ends."""
        parent = self._stack[-1] if self._stack else None
        cur = self.conn.execute(
            "INSERT INTO spans(run_id, parent_span_id, type, name, node_id, started_at) VALUES (?,?,?,?,?,?)",
            (self.run_id, parent, type_, name, node_id, time.time()),
        )
        self.conn.commit()
        span = {"id": cur.lastrowid, "status": "ok"}
        self._stack.append(span["id"])
        try:
            yield span
        except BaseException:
            span["status"] = "error"
            raise
        finally:
            self._stack.pop()
            self.conn.execute(
                "UPDATE spans SET ended_at=?, status=? WHERE id=?", (time.time(), span["status"], span["id"])
            )
            self.conn.commit()

    def model_call(self, span_id, *, model, request_hash, request, response, tokens_in=0,
                   tokens_out=0, latency_ms=0, cached=False, error=None) -> None:
        self.conn.execute(
            "INSERT INTO model_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
            (span_id, model, request_hash, json.dumps(request), json.dumps(response),
             tokens_in, tokens_out, latency_ms, int(cached), error),
        )
        self.conn.commit()

    def tool_call(self, span_id, *, tool, args, result, latency_ms=0, error=None) -> None:
        self.conn.execute(
            "INSERT INTO tool_calls VALUES (?,?,?,?,?,?)",
            (span_id, tool, json.dumps(args), result, latency_ms, error),
        )
        self.conn.commit()

    def failure(self, category: str, note: str = "", node_id: int | None = None) -> None:
        span_id = self._stack[-1] if self._stack else None
        self.conn.execute(
            "INSERT INTO failures(run_id, span_id, node_id, category, note) VALUES (?,?,?,?,?)",
            (self.run_id, span_id, node_id, category, note[:2000]),
        )
        self.conn.commit()

    def tokens_spent(self) -> int:
        """Tokens actually paid for in this run (cache hits excluded)."""
        row = self.conn.execute(
            """SELECT COALESCE(SUM(m.tokens_in + m.tokens_out), 0) AS t
               FROM model_calls m JOIN spans s ON s.id = m.span_id
               WHERE s.run_id=? AND m.cached=0""",
            (self.run_id,),
        ).fetchone()
        return row["t"]
