"""Stage B: Socratic tutoring over a built derivation graph.

The graph is the tutor's hidden map. Code, not the model, decides what the learner is shown:
a node's statement appears only after the learner derives it, exhausts the hint ladder, or
asks for it. The model writes the lesson plan once per topic and grades answers; everything it
writes for the learner is leak-checked against the hidden statement before it is sent.
"""
from __future__ import annotations

import difflib
import json
import random
import re
import sqlite3
import time

from . import graph
from .agents.roles import FIXER, GRADER, LESSON_PARTS, OUTLINER, PLANNER, QUIZZER, TEACHBACK
from .config import Config
from .llm.client import ModelClient
from .orchestrator import STOP_TO_CATEGORY, BuildAborted, Env
from .tools import build_registry
from .trace import Tracer

MAX_HINTS = 3
HINT_WORDS = {"hint", "/hint", "give me a hint", "i need a hint"}
REVEAL_WORDS = {"reveal", "/reveal", "show me", "show the answer", "i give up"}


# Signs that a string contains maths written as plain text instead of LaTeX.
_PLAIN_MATHS = re.compile(r"[σμθλαβπΣ∑∏√∞≤≥≠≈×²³₀-₉ᵢⱼₙ]|\w\^[\w({]|\w_\{|\b(?:sqrt|exp|log|sum)\(|\w\s?=\s?[-\w(]")


SECTION_OF = {"what_it_is": 1, "scope": 1, "why_it_exists": 2, "without_it": 2, "building_blocks": 3,
              "principles": 4, "how_they_connect": 5, "steps": 6, "mental_model": 7, "worked_example": 7,
              "problems": 8, "limitations": 9, "related": 10, "teach_back": 11, "key_points": 11}


def _lesson_text(written: dict, steps: list[dict]) -> str:
    """The lesson as the learner reads it, section by section, for the reviewer."""
    by_section: dict[int, list[str]] = {}
    statement = {s["id"]: s["statement"] for s in steps}

    def flat(value) -> str:
        if isinstance(value, dict):
            return " | ".join(f"{k}: {flat(v)}" for k, v in value.items() if v not in ("", [], None))
        if isinstance(value, list):
            return "\n".join("- " + flat(v) for v in value)
        return str(value)

    for part in ("foundations", "derivation", "practice"):
        for key, value in written[part].items():
            if key == "steps":
                value = [dict(statement=statement.get(s["id"], ""), **s) for s in value]
            by_section.setdefault(SECTION_OF.get(key, 0), []).append(f"{key}: {flat(value)}")
    return "\n\n".join(f"SECTION {n}\n" + "\n".join(by_section[n]) for n in sorted(by_section))


def _locate(quote: str, strings: list[str]) -> int | None:
    """Which string a reviewer's quote came from. The reviewer often re-types the notation (plain
    text for LaTeX, or the reverse), so compare letters and digits only and accept the string that
    shares the longest run with the quote, if that run is long enough to be no accident."""
    bare = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    needle = bare(quote)
    if len(needle) < 6:
        return None
    best, size = None, 0
    for i, text in enumerate(strings):
        hay = bare(text)
        if needle[:60] in hay:
            return i
        m = difflib.SequenceMatcher(None, needle, hay, autojunk=False).find_longest_match(0, len(needle), 0, len(hay))
        if m.size > size:
            best, size = i, m.size
    return best if size >= max(12, min(40, len(needle) // 3)) else None


class BudgetExceeded(Exception):
    """A daily usage cap was reached."""


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def leaks(text: str, statement: str) -> bool:
    """True if `text` gives away `statement`: half of it, or 15+ characters, appears verbatim."""
    a, b = _squash(text), _squash(statement)
    if not a or not b:
        return False
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b))
    return m.size >= min(len(b), max(15, len(b) // 2))


def learning_path(conn: sqlite3.Connection, topic_id: int) -> list[sqlite3.Row]:
    """Claim nodes in an order where every claim comes after the claims it depends on."""
    claims = [n for n in graph.nodes(conn, topic_id) if n["kind"] == "claim"]
    deps = {n["id"]: {p["id"] for p in graph.parents(conn, n["id"]) if p["kind"] == "claim"} for n in claims}
    ordered, placed = [], set()
    pending = sorted(claims, key=lambda n: (-n["depth"], n["id"]))
    while pending:
        ready = [n for n in pending if deps[n["id"]] <= placed] or pending[:1]
        node = ready[0]
        ordered.append(node)
        placed.add(node["id"])
        pending.remove(node)
    return ordered


def charge(conn: sqlite3.Connection, user_id: int, per_user: int, overall: int) -> None:
    """Count one model call against today's caps; raise BudgetExceeded when either is spent."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    used = {r["user_id"]: r["calls"] for r in conn.execute(
        "SELECT user_id, calls FROM usage WHERE day=? AND user_id IN (0, ?)", (day, user_id))}
    if overall and used.get(0, 0) >= overall:
        raise BudgetExceeded("Today's free usage for the whole site is used up. Please come back tomorrow.")
    if per_user and used.get(user_id, 0) >= per_user:
        raise BudgetExceeded("You have reached today's limit. Your progress is saved; come back tomorrow.")
    for uid in {0, user_id}:
        conn.execute("INSERT INTO usage(day, user_id, calls) VALUES (?,?,1) "
                     "ON CONFLICT(day, user_id) DO UPDATE SET calls = calls + 1", (day, uid))
    conn.commit()


class Tutor:
    def __init__(self, conn: sqlite3.Connection, client: ModelClient, cfg: Config, *,
                 per_user_daily: int = 0, overall_daily: int = 0):
        self.conn, self.client, self.cfg = conn, client, cfg
        self.registry = build_registry(cfg)
        self.per_user_daily, self.overall_daily = per_user_daily, overall_daily

    # --- lesson plan (one-off per topic) ------------------------------------

    def _env(self, topic_id: int) -> Env:
        return Env(self.conn, self.client, self.cfg, self.registry,
                   Tracer.start(self.conn, "tutor", topic_id, self.cfg.hash))

    def ensure_plan(self, topic_id: int) -> dict:
        row = self.conn.execute("SELECT plan FROM lesson_plans WHERE topic_id=?", (topic_id,)).fetchone()
        if row:
            return json.loads(row["plan"])
        ns = graph.nodes(self.conn, topic_id)
        base = ns[0]["id"]
        claims = {n["id"]: n for n in ns if n["kind"] == "claim"}
        listing = "\n".join(
            f"[{n['id'] - base}] {'CLAIM' if n['kind'] == 'claim' else 'given'}: {n['statement']}"
            + (f"\n     depends on: {[p['id'] - base for p in graph.parents(self.conn, n['id'])]}"
               if n["kind"] == "claim" else "")
            for n in ns)
        env = self._env(topic_id)
        res = env.run(PLANNER, f"Derivation:\n{listing}")
        proposed = ({it.node_id + base: (it.question, it.hints) for it in res.output.items}
                    if res.stop_reason == "done" else {})
        qres = env.run(QUIZZER, f"Derivation:\n{listing}")
        quiz = qres.output.questions if qres.stop_reason == "done" else []
        env.tracer.end("done")
        return self._save_plan(topic_id, proposed, quiz)

    def _save_plan(self, topic_id: int, proposed: dict, quiz: list) -> dict:
        """Leak-check model-written questions and hints against each hidden claim, then store."""
        claims = {n["id"]: n for n in graph.nodes(self.conn, topic_id) if n["kind"] == "claim"}
        plan = {"items": {}, "quiz": [], "leaks_blocked": 0, "items_checked": 0}
        for node_id, node in claims.items():
            question, hints = proposed.get(node_id, ("", []))
            hints = list(hints[:MAX_HINTS])
            parents = "; ".join(p["statement"] for p in graph.parents(self.conn, node_id)) or "what you know"
            fallback = [f"Look again at the facts you already have: {parents}",
                        "Try combining those facts one step at a time.",
                        "Write out the first line of the working and see what cancels or combines."]
            texts = [question] + hints
            plan["items_checked"] += len(texts)
            if not question or leaks(question, node["statement"]):
                plan["leaks_blocked"] += bool(question)
                question = "Using the facts shown so far, what result can you work out next? State it and say why."
            hints = hints + fallback[len(hints):]
            for i, h in enumerate(hints):
                if leaks(h, node["statement"]):
                    plan["leaks_blocked"] += 1
                    hints[i] = fallback[i]
            plan["items"][str(node_id)] = {"question": question, "hints": hints}

        plan["quiz"] = [q.model_dump() for q in quiz[:3] if len(q.options) == 4 and 0 <= q.answer_index < 4]
        rng = random.Random(topic_id)   # models tend to put the right answer first
        for q in plan["quiz"]:
            order = rng.sample(range(4), 4)
            q["options"] = [q["options"][i] for i in order]
            q["answer_index"] = order.index(q["answer_index"])
        self.conn.execute("INSERT OR REPLACE INTO lesson_plans(topic_id, plan) VALUES (?,?)",
                          (topic_id, json.dumps(plan)))
        self.conn.commit()
        return plan

    def quick_start(self, topic_id: int) -> bool:
        """Draft the whole derivation and its lesson in one model call, so tutoring can begin at once.

        Claims are stored as `expanded`: the Builder then derives and checks each one in the
        background and the learner sees every step as unchecked until it passes. Returns False,
        changing nothing, if the topic already has a graph or the draft is unusable.
        """
        topic = self.conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        ns = graph.nodes(self.conn, topic_id)
        if len(ns) != 1 or ns[0]["status"] != "proposed":
            return False
        target = ns[0]
        env = self._env(topic_id)
        res = env.run(OUTLINER, f"What the learner wants to understand:\n{topic['title']}\n\n"
                                f"Learner already knows: {topic['learner_knowledge'] or '(not stated)'}")
        steps = res.output.steps[-self.cfg.max_nodes:] if res.stop_reason == "done" else []
        if len(steps) < 2 or steps[-1].kind != "claim":
            env.tracer.failure(STOP_TO_CATEGORY.get(res.stop_reason, "schema_violation"),
                               f"outline unusable: {res.stop_reason} {res.error or ''}", target["id"])
            env.tracer.end(res.stop_reason if res.stop_reason != "done" else "schema_fail")
            return False

        offset = len(res.output.steps) - len(steps)
        last = len(steps) - 1
        self.conn.execute("UPDATE nodes SET statement=? WHERE id=?", (steps[last].statement, target["id"]))
        ids: list[int | None] = []
        for i, st in enumerate(steps):
            if i == last:
                ids.append(target["id"])
            elif graph.find_node(self.conn, topic_id, st.statement) is not None:
                ids.append(None)                                   # repeats an earlier step or the result
            else:
                ids.append(graph.add_node(self.conn, topic_id, st.statement, st.kind, 1))
        for i, st in enumerate(steps):
            if ids[i] is None or st.kind != "claim":
                continue
            for j in st.depends_on:
                j -= offset
                if 0 <= j < i and ids[j] is not None:
                    try:
                        graph.add_edge(self.conn, ids[i], ids[j])
                    except (graph.CycleError, sqlite3.IntegrityError):
                        pass
            graph.set_status(self.conn, ids[i], "expanded", attempts=0)
            if st.why:                                  # shown in the walkthrough until the Deriver replaces it
                self.conn.execute("UPDATE nodes SET justification=? WHERE id=?", (st.why, ids[i]))
        depth, frontier = {target["id"]: 0}, [target["id"]]         # distance from the result
        while frontier:
            nxt = []
            for nid in frontier:
                for par in graph.parents(self.conn, nid):
                    if par["id"] not in depth:
                        depth[par["id"]] = depth[nid] + 1
                        nxt.append(par["id"])
            frontier = nxt
        for nid, d in depth.items():
            self.conn.execute("UPDATE nodes SET depth=? WHERE id=?", (d, nid))

        proposed = {ids[i]: (st.question, st.hints) for i, st in enumerate(steps)
                    if ids[i] is not None and st.kind == "claim"}
        env.tracer.end("done")
        self._save_plan(topic_id, proposed, res.output.quiz)
        return True

    # --- session state -----------------------------------------------------

    def _session(self, user_id: int, topic_id: int):
        return self.conn.execute("SELECT * FROM tutor_sessions WHERE user_id=? AND topic_id=?",
                                 (user_id, topic_id)).fetchone()

    def _save(self, s, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE tutor_sessions SET {cols}, updated_at=datetime('now') WHERE id=?",
                          (*fields.values(), s["id"]))

    def _say(self, s, role: str, content: str, *, node_id=None, action=None, verdict=None,
             traced_parent=None, leak_blocked=0) -> dict:
        self.conn.execute(
            """INSERT INTO tutor_messages(session_id, role, node_id, action, verdict, traced_parent,
                   leak_blocked, content) VALUES (?,?,?,?,?,?,?,?)""",
            (s["id"], role, node_id, action, verdict, traced_parent, leak_blocked, content))
        return {"role": role, "content": content, "action": action}

    def _current(self, s):
        done = set(json.loads(s["done"]))
        return next((n for n in learning_path(self.conn, s["topic_id"]) if n["id"] not in done), None)

    def _concept(self, user_id: int, node, **changes) -> None:
        key = graph.normalize(node["statement"])
        self.conn.execute("INSERT OR IGNORE INTO learner_concepts(user_id, concept_key, statement) VALUES (?,?,?)",
                          (user_id, key, node["statement"]))
        sets = ", ".join(f"{k}={v}" if k in ("attempts", "hints_used") and isinstance(v, str) else f"{k}=?"
                         for k, v in changes.items())
        params = [v for k, v in changes.items() if not (k in ("attempts", "hints_used") and isinstance(v, str))]
        self.conn.execute(f"UPDATE learner_concepts SET {sets}, updated_at=datetime('now') "
                          f"WHERE user_id=? AND concept_key=?", (*params, user_id, key))

    def _ask(self, s, plan: dict) -> dict:
        node = self._current(s)
        return self._say(s, "tutor", plan["items"][str(node["id"])]["question"], node_id=node["id"], action="ask")

    def _finish_node(self, s, plan: dict, out: list[dict]):
        """Move on after the current node is done. Returns the refreshed session row."""
        node = self._current(s)
        self._save(s, done=json.dumps(json.loads(s["done"]) + [node["id"]]), hint_level=0)
        s = self._session(s["user_id"], s["topic_id"])
        if self._current(s) is not None:
            out.append(self._ask(s, plan))
        else:
            phase = "post_quiz" if plan["quiz"] else "done"
            self._save(s, phase=phase)
            out.append(self._say(s, "tutor", "You have derived the whole result from the ground up."
                                 + (" One short quiz to finish." if plan["quiz"] else ""), action="info"))
            s = self._session(s["user_id"], s["topic_id"])
        return s

    # --- public API --------------------------------------------------------

    def start(self, user_id: int, topic_id: int) -> dict:
        """Open or resume a session. Resuming refers back to where the learner struggled."""
        plan = self.ensure_plan(topic_id)
        s, out = self._session(user_id, topic_id), []
        if s is None:
            known = {r["concept_key"] for r in self.conn.execute(
                "SELECT concept_key FROM learner_concepts WHERE user_id=? AND mastered=1", (user_id,))}
            carried = [n["id"] for n in learning_path(self.conn, topic_id)
                       if graph.normalize(n["statement"]) in known]
            phase = "pre_quiz" if plan["quiz"] else "learning"
            self.conn.execute("INSERT INTO tutor_sessions(user_id, topic_id, phase, done) VALUES (?,?,?,?)",
                              (user_id, topic_id, phase, json.dumps(carried)))
            s = self._session(user_id, topic_id)
            if carried:
                out.append(self._say(s, "tutor", f"You already worked out {len(carried)} of these steps in "
                                     f"another topic, so we will skip them.", action="info"))
            if phase == "learning":
                s = self._begin(s, plan, out)
        elif s["phase"] == "learning":
            node = self._current(s)
            done, total = len(json.loads(s["done"])), len(learning_path(self.conn, topic_id))
            trouble = self.conn.execute(
                """SELECT misconception FROM learner_concepts WHERE user_id=? AND misconception IS NOT NULL
                   ORDER BY updated_at DESC LIMIT 1""", (user_id,)).fetchone()
            text = f"Welcome back. You have worked out {done} of {total} steps."
            if trouble:
                text += f" Last time the sticking point was: {trouble['misconception']}."
            text += f" We were on this question: {plan['items'][str(node['id'])]['question']}"
            out.append(self._say(s, "tutor", text, node_id=node["id"], action="resume"))
        self.conn.commit()
        return self.view(user_id, topic_id, out)

    def _begin(self, s, plan, out):
        if self._current(s) is None:           # everything was carried over from other topics
            self._save(s, phase="post_quiz" if plan["quiz"] else "done")
            return self._session(s["user_id"], s["topic_id"])
        out.append(self._ask(s, plan))
        return s

    def submit_quiz(self, user_id: int, topic_id: int, answers: list[int]) -> dict:
        plan, s, out = self.ensure_plan(topic_id), self._session(user_id, topic_id), []
        if s is None or s["phase"] not in ("pre_quiz", "post_quiz"):
            raise ValueError("no quiz is open for this topic")
        quiz = plan["quiz"]
        score = sum(a == q["answer_index"] for a, q in zip(answers, quiz)) / len(quiz)
        if s["phase"] == "pre_quiz":
            self._save(s, pre_score=score, phase="learning")
            s = self._begin(self._session(user_id, topic_id), plan, out)
        else:
            self._save(s, post_score=score, phase="done")
        self.conn.commit()
        return self.view(user_id, topic_id, out)

    def skip_quiz(self, user_id: int, topic_id: int) -> dict:
        """Go on without answering. The score stays empty, so it does not count as a zero."""
        plan, s, out = self.ensure_plan(topic_id), self._session(user_id, topic_id), []
        if s is None or s["phase"] not in ("pre_quiz", "post_quiz"):
            raise ValueError("no quiz is open for this topic")
        if s["phase"] == "pre_quiz":
            self._save(s, phase="learning")
            self._begin(self._session(user_id, topic_id), plan, out)
        else:
            self._save(s, phase="done")
        self.conn.commit()
        return self.view(user_id, topic_id, out)

    def typeset(self, topic_id: int) -> dict[int, str]:
        """Step statements with their maths in LaTeX, by step number. Display only: checking,
        grading and the leak guard always use the plain statement."""
        row = self.conn.execute("SELECT content FROM lessons WHERE topic_id=? AND part='notation'",
                                (topic_id,)).fetchone()
        return {it["id"]: it["text"] for it in json.loads(row["content"])["items"]} if row else {}

    def explain(self, topic_id: int, plain: bool = False) -> list[dict]:
        """The whole derivation in reading order, nothing hidden: each claim after the facts it uses."""
        ns = graph.nodes(self.conn, topic_id)
        base, out, placed = ns[0]["id"], [], set()
        shown = {} if plain else self.typeset(topic_id)

        def put(n) -> None:
            if n["id"] in placed:
                return
            placed.add(n["id"])
            out.append({"id": n["id"] - base, "kind": n["kind"],
                        "statement": shown.get(n["id"] - base, n["statement"]),
                        "why": (n["justification"] or "") if n["kind"] == "claim" else "",
                        "uses": [p["id"] - base for p in graph.parents(self.conn, n["id"])],
                        "checked": n["status"] == "verified"})

        for claim in learning_path(self.conn, topic_id):
            for par in graph.parents(self.conn, claim["id"]):
                if par["kind"] != "claim":
                    put(par)
            put(claim)
        return out

    # --- the written lesson ----------------------------------------------------

    def lesson(self, topic_id: int) -> dict:
        return {r["part"]: json.loads(r["content"]) for r in self.conn.execute(
            "SELECT part, content FROM lessons WHERE topic_id=?", (topic_id,))}

    def write_lesson_part(self, topic_id: int, part: str) -> bool:
        """One model call writes one part of the lesson. Parts are independent, so they can be
        written side by side on separate connections. Returns False if the reply was unusable."""
        if part == "plan":
            return self.typeset_plan(topic_id)
        if self.conn.execute("SELECT 1 FROM lessons WHERE topic_id=? AND part=?", (topic_id, part)).fetchone():
            return True
        topic = self.conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        steps = self.explain(topic_id, plain=True)
        result = graph.target(self.conn, topic_id)["statement"]
        head = (f"Topic: {topic['title']}\n"
                f"Learner already knows: {topic['learner_knowledge'] or 'nothing assumed; start from the very beginning'}\n")
        if len(steps) > 1:
            head += f"The result the lesson builds up to: {result}\n"
        if part == "notation":
            head = "Statements:\n" + "\n".join(f"[{s['id']}] {s['statement']}" for s in steps)
        if part == "review":
            written = self.lesson(topic_id)
            if not all(p in written for p in ("foundations", "derivation", "practice")):
                return False
            head += "\n" + _lesson_text(written, self.explain(topic_id))
        if part == "derivation":
            if len(steps) < 2:
                return False
            head += "\nSteps:\n" + "\n".join(
                f"[{s['id']}] ({'claim' if s['kind'] == 'claim' else 'given'}) {s['statement']}"
                + (f"\n     uses: {s['uses']}" if s["uses"] else "") for s in steps)
        if part not in ("notation", "review"):
            head += ("\n\nReminder: in everything you write, every formula, variable and symbol goes in "
                     "LaTeX between dollar signs: write $\\sigma^2$, never sigma^2 or σ²; write "
                     "$\\frac{1}{n}\\sum_{i=1}^{n} x_i$, never (1/n) Σ x_i.")
        env = self._env(topic_id)
        res = env.run(LESSON_PARTS[part], head)
        if res.stop_reason != "done":
            env.tracer.end(res.stop_reason)
            self.conn.commit()
            return False
        content = res.output.model_dump()
        if part == "notation":            # keep only rewrites that are plausibly the same statement
            plain = {s["id"]: s["statement"] for s in steps}
            content["items"] = [it for it in content["items"] if it["id"] in plain and it["text"].strip()
                                and len(it["text"]) <= 3 * len(plain[it["id"]]) + 60]
        else:
            self._typeset_leftovers(env, content)
        if part == "review":
            self._apply_review(env, topic_id, content)
        env.tracer.end("done")
        self.conn.execute("INSERT OR REPLACE INTO lessons(topic_id, part, content) VALUES (?,?,?)",
                          (topic_id, part, json.dumps(content)))
        self.conn.commit()
        return True

    def apply_review(self, topic_id: int) -> int:
        """Correct a stored lesson from its stored review. Returns how many findings were applied."""
        review = self.lesson(topic_id).get("review")
        if not review or not any(not i.get("applied") for i in review["issues"]):
            return 0
        env = self._env(topic_id)
        n = self._apply_review(env, topic_id, review)
        env.tracer.end("done")
        self.conn.execute("UPDATE lessons SET content=? WHERE topic_id=? AND part='review'",
                          (json.dumps(review), topic_id))
        self.conn.commit()
        return n

    def _apply_review(self, env: Env, topic_id: int, review: dict) -> int:
        """Rewrite the passages the reviewer flagged, in the stored lesson, and mark them in `review`.

        A finding is tied to a passage by its quote. Findings whose quote cannot be found are left
        for the learner to read as flags.
        """
        written = self.lesson(topic_id)
        index: list[tuple[str, object, object]] = []          # (part, container, key) of every string

        def walk(part: str, node) -> None:
            for key, value in (node.items() if isinstance(node, dict) else enumerate(node)):
                if isinstance(value, str):
                    index.append((part, node, key))
                elif isinstance(value, (dict, list)):
                    walk(part, value)

        for part in ("foundations", "derivation", "practice"):
            if part in written:
                walk(part, written[part])
        targets: dict[int, list[dict]] = {}                   # position in `index` -> findings on it
        for issue in review["issues"]:
            if issue.get("applied"):
                continue
            hit = _locate(issue["quote"], [box[key] for _, box, key in index])
            if hit is not None:
                targets.setdefault(hit, []).append(issue)
        if not targets:
            return 0
        # A wrong number in an answer usually sits beside working that uses it. Send the other text
        # of the same item (the same problem, step or block) along, to be made consistent.
        primary = set(targets)
        for pos in list(primary):
            for other, (_, box, key) in enumerate(index):
                nested = isinstance(box, dict) and all(box is not top for top in written.values())
                if other not in targets and box is index[pos][1] and nested:
                    targets[other] = [{"problem": "A passage next to this one in the same item was corrected.",
                                       "fix": f"Stay consistent with this correction: {i['fix']}"} for i in targets[pos]]
        order = list(targets)
        prompt = "\n\n".join(
            f"[{n}] TEXT: {index[pos][1][index[pos][2]]}\n" + "\n".join(
                f"    PROBLEM: {i['problem']}\n    SHOULD SAY: {i['fix']}" for i in targets[pos])
            for n, pos in enumerate(order))
        res = env.run(FIXER, prompt)
        if res.stop_reason != "done":
            return 0
        changed, applied = set(), 0
        for it in res.output.items:
            if not 0 <= it.id < len(order):
                continue
            part, box, key = index[order[it.id]]
            if it.text.strip() and it.text != box[key] and len(it.text) <= 3 * len(box[key]) + 200:
                box[key] = it.text
                changed.add(part)
                if order[it.id] in primary:
                    for issue in targets[order[it.id]]:
                        issue["applied"] = True
                        applied += 1
        for part in changed:
            self.conn.execute("UPDATE lessons SET content=? WHERE topic_id=? AND part=?",
                              (json.dumps(written[part]), topic_id, part))
        self.conn.commit()
        return applied

    def plan_is_typeset(self, topic_id: int) -> bool:
        row = self.conn.execute("SELECT plan FROM lesson_plans WHERE topic_id=?", (topic_id,)).fetchone()
        return bool(row) and bool(json.loads(row["plan"]).get("typeset"))

    def typeset_plan(self, topic_id: int) -> bool:
        """Typeset the tutor's stored questions, hints and quiz. Wording and answers are unchanged."""
        row = self.conn.execute("SELECT plan FROM lesson_plans WHERE topic_id=?", (topic_id,)).fetchone()
        if not row:
            return False
        plan = json.loads(row["plan"])
        if plan.get("typeset"):
            return True
        env = self._env(topic_id)
        shown = {"items": plan["items"], "quiz": [{"question": q["question"], "options": q["options"]} for q in plan["quiz"]]}
        self._typeset_leftovers(env, shown)
        env.tracer.end("done")
        for q, new in zip(plan["quiz"], shown["quiz"]):
            q["question"], q["options"] = new["question"], new["options"]
        plan["typeset"] = True
        self.conn.execute("UPDATE lesson_plans SET plan=? WHERE topic_id=?", (json.dumps(plan), topic_id))
        self.conn.commit()
        return True

    def _typeset_leftovers(self, env: Env, content) -> None:
        """A writer sometimes ignores the LaTeX rule and writes maths as plain text. Send only those
        strings through the typesetter, which changes notation and nothing else. Edits in place."""
        slots = []                                           # (container, key) of each string to fix

        def walk(node) -> None:
            for key, value in (node.items() if isinstance(node, dict) else enumerate(node)):
                if isinstance(value, str):
                    if _PLAIN_MATHS.search(re.sub(r"\$[^$]*\$", "", value)):
                        slots.append((node, key))
                elif isinstance(value, (dict, list)):
                    walk(value)

        walk(content)
        if not slots:
            return
        res = env.run(LESSON_PARTS["notation"], "Statements:\n" + "\n".join(
            f"[{i}] {box[key]}" for i, (box, key) in enumerate(slots)))
        if res.stop_reason != "done":
            return                                           # plain text is still readable; keep it
        for it in res.output.items:
            if 0 <= it.id < len(slots):
                box, key = slots[it.id]
                if it.text.strip() and len(it.text) <= 3 * len(box[key]) + 60:
                    box[key] = it.text

    def teach_back(self, user_id: int, topic_id: int, text: str) -> dict:
        """Grade a from-scratch explanation against the lesson's key points."""
        practice = self.lesson(topic_id).get("practice")
        if not practice:
            raise ValueError("the lesson is not ready yet")
        charge(self.conn, user_id, self.per_user_daily, self.overall_daily)
        points = practice["key_points"]
        topic = self.conn.execute("SELECT title FROM topics WHERE id=?", (topic_id,)).fetchone()
        env = self._env(topic_id)
        res = env.run(TEACHBACK, f"Topic: {topic['title']}\n\nKey points:\n"
                      + "\n".join(f"[{i}] {p}" for i, p in enumerate(points))
                      + f"\n\nLearner's explanation:\n{text[:6000]}")
        env.tracer.end(res.stop_reason)
        self.conn.commit()
        if res.stop_reason != "done":
            raise ValueError("could not read your explanation just now; please try again")
        covered = sorted({i for i in res.output.covered if 0 <= i < len(points)})
        return {"covered": covered, "missing": [i for i in range(len(points)) if i not in covered],
                "key_points": points, "feedback": res.output.feedback, "revisit": res.output.revisit}

    def reply(self, user_id: int, topic_id: int, text: str) -> dict:
        plan, s = self.ensure_plan(topic_id), self._session(user_id, topic_id)
        if s is None or s["phase"] != "learning":
            raise ValueError("no question is open for this topic")
        node, out = self._current(s), []
        item = plan["items"][str(node["id"])]
        self._say(s, "learner", text[:2000], node_id=node["id"])
        command = text.strip().lower().rstrip(".!")

        if command in REVEAL_WORDS:
            self._reveal(s, node, out)
            s = self._finish_node(s, plan, out)
        elif command in HINT_WORDS:
            self._hint(s, node, item, out, prefix="")
        else:
            charge(self.conn, user_id, self.per_user_daily, self.overall_daily)
            self._graded_turn(s, node, item, plan, text, out)
        self.conn.commit()
        return self.view(user_id, topic_id, out)

    def _reveal(self, s, node, out) -> None:
        self._concept(s["user_id"], node, hints_used=MAX_HINTS + 1)
        text = f"Here it is: {node['statement']}"
        if node["justification"]:
            text += f"\n\nWhy: {node['justification']}"
        out.append(self._say(s, "tutor", text, node_id=node["id"], action="reveal"))

    def _hint(self, s, node, item, out, prefix: str, **meta) -> bool:
        """Give the next hint. Returns False when the ladder is already exhausted."""
        level = s["hint_level"]
        if level >= MAX_HINTS:
            return False
        self._save(s, hint_level=level + 1)
        self._concept(s["user_id"], node, hints_used="hints_used + 1")
        out.append(self._say(s, "tutor", f"{prefix}Hint {level + 1} of {MAX_HINTS}: {item['hints'][level]}".strip(),
                             node_id=node["id"], action="hint", **meta))
        return True

    def grade(self, env: Env, node, question: str, text: str):
        """One Grader call for a learner answer to `node`. Used by sessions and by the tutor eval."""
        base = graph.target(self.conn, node["topic_id"])["id"]
        parents = graph.parents(self.conn, node["id"])
        facts = "\n".join(f"[{p['id'] - base}] {p['statement']}" for p in parents) or "(none)"
        prompt = (f"Claim the learner is working towards (hidden from them):\n{node['statement']}\n\n"
                  f"Facts they already have:\n{facts}\n\nQuestion asked:\n{question}\n\n"
                  f"Learner's answer:\n{text[:2000]}")
        return env.run(GRADER, prompt, node_id=node["id"])

    def _graded_turn(self, s, node, item, plan, text, out) -> None:
        base = graph.target(self.conn, s["topic_id"])["id"]
        parents = graph.parents(self.conn, node["id"])
        env = self._env(s["topic_id"])
        try:
            res = self.grade(env, node, item["question"], text)
        except BuildAborted:
            env.tracer.end("provider_error")
            out.append(self._say(s, "tutor", "The tutor's model is unavailable right now. Your progress is "
                                 "saved; please try again in a minute.", node_id=node["id"], action="info"))
            return
        env.tracer.end(res.stop_reason)
        if res.stop_reason != "done":
            out.append(self._say(s, "tutor", "I could not assess that answer. Could you put it another way?",
                                 node_id=node["id"], action="info"))
            return
        g = res.output
        self._concept(s["user_id"], node, attempts="attempts + 1")

        if g.verdict == "correct":
            self._concept(s["user_id"], node, mastered=1, misconception=None)
            out.append(self._say(s, "tutor", f"Yes, that is it: {node['statement']}", node_id=node["id"],
                                 action="confirm", verdict="correct"))
            self._finish_node(s, plan, out)
            return
        if g.verdict == "off_topic":
            out.append(self._say(s, "tutor", f"Let's stay with the question: {item['question']}",
                                 node_id=node["id"], action="ask", verdict="off_topic"))
            return

        blocked = int(leaks(g.feedback, node["statement"]))
        feedback = "Not quite." if blocked else g.feedback.strip()
        self._concept(s["user_id"], node, misconception=(g.misconception or text)[:200])
        traced = next((p for p in parents if g.traced_parent is not None and p["id"] - base == g.traced_parent), None)
        meta = {"verdict": g.verdict, "leak_blocked": blocked,
                "traced_parent": traced["id"] if traced else None}
        if traced:  # route back to the fact the gap traces to; the learner has already seen it
            out.append(self._say(s, "tutor", f"{feedback} Go back to this fact you already have: "
                                 f"{traced['statement']}", node_id=node["id"], action="review", **meta))
        elif not self._hint(s, node, item, out, prefix=feedback + " ", **meta):
            out.append(self._say(s, "tutor", feedback, node_id=node["id"], action="info", **meta))
            self._reveal(s, node, out)          # hint ladder exhausted
            self._finish_node(s, plan, out)

    def view(self, user_id: int, topic_id: int, new_messages: list[dict] | None = None) -> dict:
        """What the learner may see: given facts and finished steps in full, the rest hidden."""
        s = self._session(user_id, topic_id)
        plan = self.ensure_plan(topic_id)
        done = set(json.loads(s["done"]))
        current = self._current(s) if s["phase"] == "learning" else None
        ns = graph.nodes(self.conn, topic_id)
        base = ns[0]["id"]
        mastered = {r["concept_key"] for r in self.conn.execute(
            "SELECT concept_key FROM learner_concepts WHERE user_id=? AND mastered=1", (user_id,))}
        nodes, shown = [], self.typeset(topic_id)
        for n in ns:
            if n["kind"] != "claim":
                state = "given"
            elif n["id"] in done:
                state = "mastered" if graph.normalize(n["statement"]) in mastered else "revealed"
            else:
                state = "current" if current is not None and n["id"] == current["id"] else "locked"
            nodes.append({"id": n["id"] - base, "kind": n["kind"], "depth": n["depth"], "state": state,
                          "checked": n["status"] == "verified",
                          "statement": (shown.get(n["id"] - base, n["statement"])
                                        if state in ("given", "mastered", "revealed") else None),
                          "parents": [p["id"] - base for p in graph.parents(self.conn, n["id"])]})
        quiz = None
        if s["phase"] in ("pre_quiz", "post_quiz"):
            quiz = [{"question": q["question"], "options": q["options"]} for q in plan["quiz"]]
        total = sum(n["kind"] == "claim" for n in ns)
        return {"phase": s["phase"], "nodes": nodes, "quiz": quiz,
                "progress": {"done": len(done), "total": total},
                "question": plan["items"][str(current["id"])]["question"] if current is not None else None,
                "hint_level": s["hint_level"], "pre_score": s["pre_score"], "post_score": s["post_score"],
                "messages": new_messages or []}

    def history(self, user_id: int, topic_id: int) -> list[dict]:
        s = self._session(user_id, topic_id)
        if s is None:
            return []
        return [{"role": r["role"], "content": r["content"], "action": r["action"]} for r in self.conn.execute(
            "SELECT role, content, action FROM tutor_messages WHERE session_id=? ORDER BY id", (s["id"],))]
