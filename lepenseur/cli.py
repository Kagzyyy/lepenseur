"""Command line: build, show, eval, eval-diff, trace, failures."""
from __future__ import annotations

import argparse
import os
import sys

from . import graph
from .config import load_config
from .db import connect
from .eval import runner
from .llm.client import CachingClient
from .providers import fallback_from_config, load_dotenv
from .orchestrator import Builder


def make_client(cfg, conn, replay: str) -> CachingClient:
    return CachingClient(fallback_from_config(cfg), conn, replay)


def show(conn, topic_id: int) -> str:
    topic = conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
    if topic is None:
        return f"no topic {topic_id}"
    lines = [f"topic {topic_id}: {topic['title']}  [{topic['status']}]"]
    base = graph.target(conn, topic_id)["id"]  # same numbering the agents see in their prompts
    for n in graph.nodes(conn, topic_id):
        deps = ", ".join(str(p["id"] - base) for p in graph.parents(conn, n["id"])) or "-"
        lines.append(f"  {'  ' * n['depth']}[{n['id'] - base}] {n['status']:<10} {n['kind']:<10} "
                     f"deps: {deps}\n  {'  ' * n['depth']}    {n['statement']}")
    return "\n".join(lines)


def trace(conn, run_id: int) -> str:
    lines = []
    for s in conn.execute("SELECT * FROM spans WHERE run_id=? ORDER BY id", (run_id,)):
        dur = (s["ended_at"] or s["started_at"]) - s["started_at"]
        indent = {"agent_run": 0, "model_call": 1, "tool_call": 1}.get(s["type"], 0)
        node = f" node {s['node_id']}" if s["node_id"] else ""
        lines.append(f"{'  ' * indent}{s['type']:<11} {s['name']:<28} {s['status'] or '':<16}{dur:7.2f}s{node}")
    return "\n".join(lines) or f"no spans for run {run_id}"


def failures(conn) -> str:
    rows = conn.execute("SELECT category, COUNT(*) AS n FROM failures GROUP BY category ORDER BY n DESC").fetchall()
    return "\n".join(f"{r['n']:>5}  {r['category']}" for r in rows) or "no failures recorded"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="lepenseur")
    ap.add_argument("--db", default="lepenseur.db")
    ap.add_argument("--config", default=None)
    ap.add_argument("--replay", choices=["record", "replay", "off"], default="record",
                    help="record: cache model responses (default); replay: cache only, no provider calls")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="build a derivation, or resume one with --topic-id")
    b.add_argument("target", nargs="?", help="the precise claim to derive")
    b.add_argument("--title", default=None)
    b.add_argument("--knows", default="", help="what the learner already knows")
    b.add_argument("--topic-id", type=int, default=None)

    s = sub.add_parser("show", help="print a derivation graph")
    s.add_argument("topic_id", type=int)

    e = sub.add_parser("eval", help="build and score every topic in a suite")
    e.add_argument("--suite", default="dev", choices=["dev", "heldout"])
    e.add_argument("--mutations", type=int, default=0, help="corrupted claims to test per topic")
    e.add_argument("--shard", default=None, help="k/n: build only every n-th topic starting at k")

    d = sub.add_parser("eval-diff", help="compare two eval runs")
    d.add_argument("run_a", type=int)
    d.add_argument("run_b", type=int)

    r = sub.add_parser("eval-show", help="print one eval run")
    r.add_argument("run_id", type=int)

    t = sub.add_parser("trace", help="list the spans of a run")
    t.add_argument("run_id", type=int)

    sub.add_parser("failures", help="failure catalogue counts")

    te = sub.add_parser("tutor-eval", help="probe the tutor's grading on built topics")
    te.add_argument("topic_ids", type=int, nargs="+")

    ce = sub.add_parser("compare-engines", help="rebuild a finished topic with LangGraph and compare")
    ce.add_argument("topic_id", type=int)

    pl = sub.add_parser("plan", help="write the lesson plan for built topics (needed before export-seed)")
    pl.add_argument("topic_ids", type=int, nargs="+")

    le = sub.add_parser("lessons", help="write the lesson, its review and typeset tutor text for built topics")
    le.add_argument("topic_ids", type=int, nargs="*", help="default: every topic that has a lesson plan")

    sub.add_parser("lesson-eval", help="numbers on the written lessons: time, reviewer findings, plain-text maths")

    ex = sub.add_parser("export-seed", help="write the database the public site ships with")
    ex.add_argument("path", nargs="?", default="seed.db")

    sub.add_parser("concepts-backfill", help="give every finished lesson a place in the knowledge graph, then link them")
    sub.add_parser("link-all", help="ask the linker to connect every concept that has a lesson to the others")
    se = sub.add_parser("scope-eval", help="score the scoper on labelled in-scope and out-of-scope requests")
    se.add_argument("--file", default="evals/scope_prompts.toml")
    sub.add_parser("maintain", help="housekeeping: expired sessions, old model-call bodies")
    bk = sub.add_parser("backup", help="write a snapshot to LEPENSEUR_BACKUP (or --to a folder)")
    bk.add_argument("--to", default=None)

    sv = sub.add_parser("serve", help="run the web app")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)

    args = ap.parse_args(argv)
    load_dotenv()
    conn = connect(args.db)
    cfg = load_config(args.config)

    if args.cmd == "build":
        builder = Builder(conn, make_client(cfg, conn, args.replay), cfg)
        topic_id = args.topic_id
        if topic_id is None:
            if not args.target:
                ap.error("build needs a target claim or --topic-id")
            topic_id = builder.create_topic(args.title or args.target, args.knows, args.target)
        stop = builder.build(topic_id)
        print(show(conn, topic_id))
        print(f"\nstopped: {stop}")
        if stop == "provider_error":
            row = conn.execute("SELECT note FROM failures WHERE category='provider_error' ORDER BY id DESC LIMIT 1").fetchone()
            print(f"provider: {row['note'] if row else ''}\nresume with: lepenseur build --topic-id {topic_id}")
            return 1
    elif args.cmd == "show":
        print(show(conn, args.topic_id))
    elif args.cmd == "eval":
        shard = tuple(int(x) for x in args.shard.split("/")) if args.shard else None
        run_id = runner.run_suite(conn, make_client(cfg, conn, args.replay), cfg, args.suite,
                                  mutations=args.mutations, shard=shard)
        print(runner.format_summary(conn, run_id))
    elif args.cmd == "eval-show":
        print(runner.format_summary(conn, args.run_id))
    elif args.cmd == "eval-diff":
        print(runner.format_diff(conn, args.run_a, args.run_b))
    elif args.cmd == "trace":
        print(trace(conn, args.run_id))
    elif args.cmd == "failures":
        print(failures(conn))
    elif args.cmd == "tutor-eval":
        from .eval.tutor_eval import run_tutor_eval
        run_id = run_tutor_eval(conn, make_client(cfg, conn, args.replay), cfg, args.topic_ids)
        print(runner.format_summary(conn, run_id))
    elif args.cmd == "compare-engines":
        import json
        from .lg_orchestrator import compare_engines
        print(json.dumps(compare_engines(conn, make_client(cfg, conn, args.replay), cfg, args.topic_id), indent=2))
    elif args.cmd == "plan":
        from .tutor import Tutor
        tutor = Tutor(conn, make_client(cfg, conn, args.replay), cfg)
        for tid in args.topic_ids:
            plan = tutor.ensure_plan(tid)
            print(f"topic {tid}: {len(plan['items'])} steps, {len(plan['quiz'])} quiz questions, "
                  f"{plan['leaks_blocked']} of {plan['items_checked']} texts replaced for giving the answer away")
    elif args.cmd == "lessons":
        from .tutor import Tutor
        tutor = Tutor(conn, make_client(cfg, conn, args.replay), cfg)
        ids = args.topic_ids or [r["topic_id"] for r in conn.execute(
            """SELECT p.topic_id FROM lesson_plans p JOIN topics t ON t.id = p.topic_id WHERE t.status='built'
               AND t.title NOT LIKE '%[langgraph]'
               AND t.id = (SELECT MAX(id) FROM topics WHERE title = t.title AND status='built') ORDER BY 1""")]
        for tid in ids:
            done = [part for part in ("notation", "foundations", "derivation", "practice", "review", "plan")
                    if tutor.write_lesson_part(tid, part)]
            fixed = tutor.apply_review(tid)                 # reviews stored before corrections existed
            print(f"topic {tid}: {', '.join(done) or 'nothing written'}"
                  + (f"; corrected {fixed} flagged passages" if fixed else ""), flush=True)
    elif args.cmd == "lesson-eval":
        from .eval.lesson_eval import format_report
        print(format_report(conn))
    elif args.cmd == "export-seed":
        from .seed import export_seed
        for table, n in export_seed(conn, args.path).items():
            print(f"{table:<14}{n:>7}")
    elif args.cmd == "concepts-backfill":
        from .knowledge import Knowledge
        know = Knowledge(conn, make_client(cfg, conn, args.replay), cfg)
        rows = conn.execute(
            """SELECT t.id, t.title FROM topics t WHERE t.status IN ('built', 'building')
               AND t.title NOT LIKE '%[langgraph]' AND t.id IN (SELECT topic_id FROM lesson_plans)
               AND t.id = (SELECT MAX(id) FROM topics WHERE title = t.title AND id IN (SELECT topic_id FROM lesson_plans))
               ORDER BY t.id""").fetchall()
        for t in rows:
            cid = know.adopt(t["id"])
            print(f"topic {t['id']:>3} -> {'concept ' + str(cid) if cid else 'skipped'}  {t['title'][:60]}", flush=True)
        for c in conn.execute("SELECT id, title FROM concepts WHERE topic_id IS NOT NULL ORDER BY id").fetchall():
            print(f"linked {c['title'][:50]:<52}{know.link(c['id'])} edges", flush=True)
    elif args.cmd == "link-all":
        from .knowledge import Knowledge
        know = Knowledge(conn, make_client(cfg, conn, args.replay), cfg)
        for c in conn.execute("SELECT id, title FROM concepts WHERE topic_id IS NOT NULL ORDER BY id").fetchall():
            print(f"linked {c['title'][:50]:<52}{know.link(c['id'])} edges", flush=True)
    elif args.cmd == "scope-eval":
        from .eval.scope_eval import run_scope_eval
        print(run_scope_eval(conn, make_client(cfg, conn, args.replay), cfg, args.file))
    elif args.cmd == "maintain":
        from .ops import maintain
        conn.close()
        print(maintain(args.db))
    elif args.cmd == "backup":
        from .backup import Backups, LocalBackend, backend_from_url
        conn.close()
        target = LocalBackend(args.to) if args.to else backend_from_url(os.environ.get("LEPENSEUR_BACKUP", ""))
        b = Backups(args.db, target)
        print("written" if b.run_once(force=True) else f"failed: {b.last_error}")
    elif args.cmd == "serve":
        import uvicorn
        conn.close()
        os.environ.setdefault("LEPENSEUR_DB", args.db)
        uvicorn.run("lepenseur.web:create_app", factory=True, host=args.host, port=args.port,
                    proxy_headers=True, forwarded_allow_ips="*" if args.host not in ("127.0.0.1", "localhost", "::1") else None,
                    log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
