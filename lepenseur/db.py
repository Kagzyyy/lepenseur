"""SQLite store: derivation graph, traces, eval results, failure catalogue, replay cache."""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics(
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    learner_knowledge TEXT NOT NULL DEFAULT '',
    config_hash TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'building',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS mutations(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL,
    node_id INTEGER NOT NULL,
    original TEXT NOT NULL,
    mutated TEXT NOT NULL,
    status TEXT NOT NULL,            -- verified means the corrupted claim slipped through
    check_kind TEXT,
    script TEXT,
    output TEXT,
    critic_reason TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS lessons(
    topic_id INTEGER NOT NULL,
    part TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (topic_id, part)
);
CREATE TABLE IF NOT EXISTS topic_requests(
    topic_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS nodes(
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id),
    statement TEXT NOT NULL,
    kind TEXT NOT NULL,              -- claim | definition | axiom | known
    status TEXT NOT NULL,            -- proposed | root | expanded | derived | verified | unverified | failed
    depth INTEGER NOT NULL DEFAULT 0,
    justification TEXT,
    feedback TEXT,                   -- why the previous attempt was rejected
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS edges(
    child_id INTEGER NOT NULL REFERENCES nodes(id),
    parent_id INTEGER NOT NULL REFERENCES nodes(id),
    PRIMARY KEY (child_id, parent_id)
);
CREATE TABLE IF NOT EXISTS verifications(
    id INTEGER PRIMARY KEY,
    node_id INTEGER NOT NULL REFERENCES nodes(id),
    kind TEXT NOT NULL,              -- symbolic | numeric | citation | none
    tier INTEGER NOT NULL,           -- 1 executed check, 2 citation, 3 none
    artefact TEXT,
    passed INTEGER NOT NULL,
    output TEXT,
    uses_only_parents INTEGER,
    check_tests_claim INTEGER,
    critic_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sources(
    id INTEGER PRIMARY KEY,
    node_id INTEGER NOT NULL REFERENCES nodes(id),
    url TEXT NOT NULL,
    passage TEXT NOT NULL,
    retrieved_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- build | eval
    topic_id INTEGER,
    config_hash TEXT,
    git_sha TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS spans(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    parent_span_id INTEGER,
    type TEXT NOT NULL,              -- agent_run | model_call | tool_call
    name TEXT NOT NULL,
    node_id INTEGER,
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT
);
CREATE TABLE IF NOT EXISTS model_calls(
    span_id INTEGER PRIMARY KEY REFERENCES spans(id),
    model TEXT, request_hash TEXT, request TEXT, response TEXT,
    tokens_in INTEGER, tokens_out INTEGER, latency_ms INTEGER,
    cached INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS tool_calls(
    span_id INTEGER PRIMARY KEY REFERENCES spans(id),
    tool TEXT, args TEXT, result TEXT, latency_ms INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS eval_results(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    suite TEXT NOT NULL,
    topic_id INTEGER,
    metric TEXT NOT NULL,
    value REAL
);
CREATE TABLE IF NOT EXISTS failures(
    id INTEGER PRIMARY KEY,
    run_id INTEGER,
    span_id INTEGER,
    node_id INTEGER,
    category TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS llm_cache(
    request_hash TEXT PRIMARY KEY,
    response TEXT NOT NULL
);

-- Stage B: accounts, tutoring sessions, learner memory
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    pw_hash BLOB NOT NULL,
    pw_salt BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS auth_sessions(
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lesson_plans(
    topic_id INTEGER PRIMARY KEY REFERENCES topics(id),
    plan TEXT NOT NULL               -- JSON: per-claim question and hint ladder, plus quiz
);
CREATE TABLE IF NOT EXISTS tutor_sessions(
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    topic_id INTEGER NOT NULL REFERENCES topics(id),
    phase TEXT NOT NULL,             -- pre_quiz | learning | post_quiz | done
    done TEXT NOT NULL DEFAULT '[]', -- JSON list of node ids finished in this session
    hint_level INTEGER NOT NULL DEFAULT 0,
    pre_score REAL,
    post_score REAL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, topic_id)
);
CREATE TABLE IF NOT EXISTS tutor_messages(
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES tutor_sessions(id),
    role TEXT NOT NULL,              -- tutor | learner
    node_id INTEGER,
    action TEXT,                     -- ask | hint | review | reveal | confirm | resume | info
    verdict TEXT,
    traced_parent INTEGER,
    leak_blocked INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Learner model. Keyed by the normalised statement, so mastery carries across topics.
CREATE TABLE IF NOT EXISTS learner_concepts(
    user_id INTEGER NOT NULL REFERENCES users(id),
    concept_key TEXT NOT NULL,
    statement TEXT NOT NULL,
    mastered INTEGER NOT NULL DEFAULT 0,
    hints_used INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    misconception TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, concept_key)
);
CREATE TABLE IF NOT EXISTS usage(
    day TEXT NOT NULL,
    user_id INTEGER NOT NULL,        -- 0 = everyone
    calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, user_id)
);

-- Knowledge graph. A concept is one node: a topic in AI or mathematics. Concepts and the edges
-- between them are shared by everyone (a lesson is written once), and each user's graph is the
-- set of concepts they have asked for plus their neighbours.
CREATE TABLE IF NOT EXISTS concepts(
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,       -- normalised title; two requests for the same thing meet here
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    area TEXT NOT NULL,              -- key into taxonomy.AREAS
    status TEXT NOT NULL DEFAULT 'stub',   -- stub | building | failed (ready is derived from the lesson)
    topic_id INTEGER REFERENCES topics(id),
    focus TEXT NOT NULL DEFAULT '',  -- the precise question the lesson answers
    created_by INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS concept_edges(
    src INTEGER NOT NULL REFERENCES concepts(id),
    dst INTEGER NOT NULL REFERENCES concepts(id),
    kind TEXT NOT NULL,              -- prerequisite (src needs dst) | related (stored with src < dst)
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'scoper',   -- scoper | linker
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (src, dst, kind)
);
CREATE TABLE IF NOT EXISTS user_concepts(
    user_id INTEGER NOT NULL REFERENCES users(id),
    concept_id INTEGER NOT NULL REFERENCES concepts(id),
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, concept_id)
);
CREATE TABLE IF NOT EXISTS asks(
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'scoping',   -- scoping | done | refused | failed
    note TEXT NOT NULL DEFAULT '',           -- why it was refused, or what failed
    concept_id INTEGER,
    dismissed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_nodes_topic ON nodes(topic_id);
CREATE INDEX IF NOT EXISTS ix_edges_parent ON edges(parent_id);
CREATE INDEX IF NOT EXISTS ix_verifications_node ON verifications(node_id);
CREATE INDEX IF NOT EXISTS ix_spans_run ON spans(run_id);
CREATE INDEX IF NOT EXISTS ix_runs_topic ON runs(topic_id);
CREATE INDEX IF NOT EXISTS ix_failures_node ON failures(node_id);
CREATE INDEX IF NOT EXISTS ix_eval_run ON eval_results(run_id);
CREATE INDEX IF NOT EXISTS ix_messages_session ON tutor_messages(session_id);
CREATE INDEX IF NOT EXISTS ix_concepts_area ON concepts(area);
CREATE INDEX IF NOT EXISTS ix_concepts_topic ON concepts(topic_id);
CREATE INDEX IF NOT EXISTS ix_concept_edges_dst ON concept_edges(dst);
CREATE INDEX IF NOT EXISTS ix_user_concepts_concept ON user_concepts(concept_id);
CREATE INDEX IF NOT EXISTS ix_asks_user ON asks(user_id, created_at);
"""

# Bumped when a change cannot be written as CREATE ... IF NOT EXISTS. Each entry runs once, in
# order, on a database older than that version.
SCHEMA_VERSION = 2
MIGRATIONS: dict[int, list[str]] = {
    2: [],        # version 2 only added tables and indexes, which SCHEMA already creates
}


def _migrate(conn: sqlite3.Connection) -> None:
    have = conn.execute("PRAGMA user_version").fetchone()[0]
    if have > SCHEMA_VERSION:
        raise RuntimeError(f"database is at schema version {have}, newer than this code ({SCHEMA_VERSION})")
    for version in range(have + 1, SCHEMA_VERSION + 1):
        for statement in MIGRATIONS.get(version, []):
            conn.execute(statement)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def connect(path: str = "lepenseur.db", init: bool = True) -> sqlite3.Connection:
    """`init=False` skips schema creation, for per-request connections in the web app."""
    # timeout: wait, do not fail, when another process is writing.
    # check_same_thread off: the web framework may resolve a request's dependencies and run its
    # handler on different pool threads. Each connection still serves one request at a time.
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")          # safe with WAL; a crash may lose the last commit only
    if init:
        # WAL lets readers and the one writer work at the same time, which a web app with
        # background build threads needs. It is a property of the file, so it is set once here.
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    return conn
