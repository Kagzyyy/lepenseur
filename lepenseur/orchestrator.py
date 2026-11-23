"""Deterministic build scheduler. It holds no state between steps: each step reads the
next actionable node from the store, runs one agent job, and commits the result. Resuming
an interrupted build is calling build() again.
"""
from __future__ import annotations

import ast
import re
import sqlite3
from dataclasses import dataclass, field

from . import graph
from .agents.roles import CRITIC, DECOMPOSER, DERIVER, VERIFIER
from .config import Config
from .harness.loop import AgentResult, Role, run_agent
from .harness.tools import ToolContext, ToolRegistry
from .llm.client import ModelClient
from .tools import build_registry
from .tools.python_sandbox import run_python
from .trace import Tracer

STOP_TO_CATEGORY = {"schema_fail": "schema_violation", "repeated_call": "loop_or_stall",
                    "max_steps": "loop_or_stall"}
TIER = {"symbolic": 1, "numeric": 1, "citation": 2, "none": 3}
MAX_PREREQUISITES = 5


class BuildAborted(Exception):
    """The provider is unavailable; stop now and resume later."""


@dataclass
class Env:
    conn: sqlite3.Connection
    client: ModelClient
    cfg: Config
    registry: ToolRegistry
    tracer: Tracer

    def run(self, role: Role, user_input: str, *, node_id=None, ctx=None) -> AgentResult:
        model = self.cfg.model_for(role.name) + (":fast" if role.fast else "")
        res = run_agent(role, user_input, client=self.client, model=model,
                        registry=self.registry, tracer=self.tracer, ctx=ctx, node_id=node_id,
                        max_steps=self.cfg.max_agent_steps)
        if res.stop_reason == "provider_error":
            raise BuildAborted(res.error)
        return res


@dataclass
class Verdict:
    status: str                      # verified | unverified | failed
    kind: str = "none"
    artefact: str | None = None
    passed: bool = False
    output: str = ""
    uses_only_parents: bool | None = None
    check_tests_claim: bool | None = None
    critic_reason: str = ""
    category: str | None = None      # failure-catalogue category when not verified
    note: str = ""
    agent_stop: str | None = None    # set when an agent run itself failed
    source: tuple[str, str] | None = None
    has_check: bool = field(default=False)


def asserts_something(code: str) -> bool:
    """A script with no assert and no raise can only fail by accident."""
    try:
        return any(isinstance(n, (ast.Assert, ast.Raise)) for n in ast.walk(ast.parse(code)))
    except SyntaxError:
        return False


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _parent_block(parents, base: int = 0) -> str:
    """Ids are shown relative to the topic's target node so that prompts, and with them
    replay-cache keys, do not depend on global row ids."""
    if not parents:
        return "(none)"
    return "\n".join(f"- [{p['id'] - base}] {p['statement']}" for p in parents)


def verify_claim(env: Env, statement: str, justification: str, parents, *,
                 node_id: int | None = None, attempt: int = 0, base: int = 0) -> Verdict:
    """Run Verifier then Critic on one claim. Writes traces only; the caller stores the verdict."""
    ctx = ToolContext()
    prompt = (f"Claim:\n{statement}\n\nParent statements:\n{_parent_block(parents, base)}\n\n"
              f"Justification that was given:\n{justification}\n\nAttempt: {attempt + 1}")
    res = env.run(VERIFIER, prompt, node_id=node_id, ctx=ctx)
    if res.stop_reason != "done":
        return Verdict("failed", category=STOP_TO_CATEGORY[res.stop_reason],
                       note=f"verifier stopped: {res.stop_reason} {res.error}", agent_stop=res.stop_reason)
    check = res.output
    v = Verdict("failed", kind=check.kind)

    if check.kind == "none":
        v.status, v.note, v.has_check = "unverified", check.explanation or "no check possible", True
        return v

    if not check.claim_holds:
        # A passing script only means something was asserted successfully. If what it asserted
        # was that the claim is wrong, the claim is refuted, not verified.
        v.category, v.note, v.has_check = "refuted", f"verifier found the claim false: {check.explanation}", True
        return v

    if check.kind in ("symbolic", "numeric"):
        scripts = [t["args"]["code"] for t in res.tool_log
                   if t["name"] == "run_python" and t["args"] and "code" in t["args"]]
        if not scripts:
            v.category, v.note = "vacuous_check", "verifier reported a script check but ran no script"
            return v
        # Do not trust the agent's word that it passed: run the final script again here.
        run = run_python(scripts[-1], env.cfg.sandbox_timeout_s, env.cfg.sandbox_memory_mb)
        v.artefact, v.passed, v.output, v.has_check = scripts[-1], run.ok, run.output, True
        if run.ok and not asserts_something(scripts[-1]):
            v.passed, v.category = False, "vacuous_check"
            v.note = "check script contains no assert or raise, so it cannot fail"
            return v
        if run.ok and re.search(r"\bmismatch\b", run.output, re.IGNORECASE):
            v.passed, v.category = False, "vacuous_check"
            v.note = "check script reported a mismatch but still exited normally"
            return v
        if not run.ok:
            v.category = "sandbox_timeout" if run.timed_out else "check_failed"
            v.note = f"check script did not pass: {run.output[-400:]}"
            return v
    else:  # citation
        passage, url = (check.passage or "").strip(), (check.url or "").strip()
        v.artefact, v.has_check = f"{url}\n{passage}", True
        fetched = ctx.fetched.get(url)
        if not passage or fetched is None or _squash(passage) not in _squash(fetched):
            v.category = "unsupported_citation"
            v.note = "quoted passage was not found in a source fetched during this check"
            return v
        v.passed, v.source = True, (url, passage)

    critic_prompt = (f"Claim:\n{statement}\n\nParent statements:\n{_parent_block(parents, base)}\n\n"
                     f"Justification:\n{justification}\n\nCheck ({check.kind}):\n{v.artefact}\n\n"
                     f"Attempt: {attempt + 1}")
    cres = env.run(CRITIC, critic_prompt, node_id=node_id)
    if cres.stop_reason != "done":
        v.category, v.agent_stop = STOP_TO_CATEGORY[cres.stop_reason], cres.stop_reason
        v.note = f"critic stopped: {cres.stop_reason} {cres.error}"
        return v
    c = cres.output
    v.uses_only_parents, v.check_tests_claim, v.critic_reason = c.uses_only_parents, c.check_tests_claim, c.reason
    if not c.claim_holds:
        v.category, v.note = "refuted", f"critic found the claim false: {c.reason}"
    elif not c.uses_only_parents:
        v.category, v.note = "logical_leap", f"justification uses facts outside its parents: {c.reason}"
    elif not c.check_tests_claim:
        v.category = "unsupported_citation" if check.kind == "citation" else "vacuous_check"
        v.note = f"check does not test the claim: {c.reason}"
    else:
        v.status = "verified"
    return v


class Builder:
    def __init__(self, conn: sqlite3.Connection, client: ModelClient, cfg: Config,
                 registry: ToolRegistry | None = None):
        self.conn, self.client, self.cfg = conn, client, cfg
        self.registry = registry or build_registry(cfg)
        self.env: Env | None = None

    def create_topic(self, title: str, knowledge: str = "", target: str | None = None) -> int:
        """`target` is the precise claim to derive; it defaults to the title."""
        cur = self.conn.execute(
            "INSERT INTO topics(title, learner_knowledge, config_hash) VALUES (?,?,?)",
            (title, knowledge, self.cfg.hash),
        )
        graph.add_node(self.conn, cur.lastrowid, target or title, "claim", 0)
        self.conn.commit()
        return cur.lastrowid

    def build(self, topic_id: int) -> str:
        """Run until nothing is actionable. Returns the stop reason."""
        tracer = Tracer.start(self.conn, "build", topic_id, self.cfg.hash)
        self.env = Env(self.conn, self.client, self.cfg, self.registry, tracer)
        stop = "done"
        try:
            while True:
                if self.cfg.max_build_tokens and tracer.tokens_spent() >= self.cfg.max_build_tokens:
                    stop = "token_budget"
                    break
                step = self._next(topic_id)
                if step is None:
                    break
                action, node = step
                action(node)
        except BuildAborted as e:
            self.conn.rollback()
            stop = "provider_error"
            tracer.failure("provider_error", str(e))
        finally:
            if stop == "done":
                self.conn.execute("UPDATE topics SET status='built' WHERE id=?", (topic_id,))
            tracer.end(stop)
        return stop

    # --- scheduling -------------------------------------------------------

    def _next(self, topic_id: int):
        q = self.conn.execute
        node = q("SELECT * FROM nodes WHERE topic_id=? AND status='proposed' ORDER BY depth, id LIMIT 1",
                 (topic_id,)).fetchone()
        if node:
            return self._expand, node
        node = q("SELECT * FROM nodes WHERE topic_id=? AND status='derived' ORDER BY id LIMIT 1",
                 (topic_id,)).fetchone()
        if node:
            return self._verify, node
        node = q(
            """SELECT n.* FROM nodes n WHERE n.topic_id=? AND n.status='expanded'
               AND NOT EXISTS (
                   SELECT 1 FROM edges e JOIN nodes p ON p.id = e.parent_id
                   WHERE e.child_id = n.id AND p.status NOT IN ('root','verified','unverified','failed'))
               ORDER BY n.depth DESC, n.id LIMIT 1""",
            (topic_id,)).fetchone()
        if node:
            return self._derive, node
        return None

    def _agent_failed(self, node, res: AgentResult, phase: str) -> None:
        """An agent run ended without an answer: retry with a new attempt number, or give up."""
        category = STOP_TO_CATEGORY[res.stop_reason]
        attempts = node["attempts"] + 1
        if attempts <= self.cfg.max_repairs:
            self.conn.execute("UPDATE nodes SET attempts=? WHERE id=?", (attempts, node["id"]))
        elif phase == "expand":
            graph.set_status(self.conn, node["id"], "expanded", attempts=0)  # becomes a leaf
        else:
            graph.set_status(self.conn, node["id"], "failed", attempts=attempts)
        self.conn.commit()
        self.env.tracer.failure(category, f"{phase}: {res.stop_reason} {res.error}", node["id"])

    # --- pass 1: backward expansion ---------------------------------------

    def _expand(self, node) -> None:
        topic = self.conn.execute("SELECT * FROM topics WHERE id=?", (node["topic_id"],)).fetchone()
        existing = [n for n in graph.nodes(self.conn, topic["id"]) if n["id"] != node["id"]]
        notes: list[tuple[str, str]] = []

        if node["depth"] >= self.cfg.max_depth or len(existing) + 1 >= self.cfg.max_nodes:
            if len(existing) + 1 >= self.cfg.max_nodes:
                notes.append(("over_decomposition", "node cap reached; claim left unexpanded"))
            graph.set_status(self.conn, node["id"], "expanded", attempts=0)
            self.conn.commit()
            for cat, note in notes:
                self.env.tracer.failure(cat, note, node["id"])
            return

        base = graph.target(self.conn, topic["id"])["id"]
        listing = "\n".join(f"[{n['id'] - base}] ({n['kind']}) {n['statement']}" for n in existing) or "(none)"
        prompt = (f"Target topic: {topic['title']}\n"
                  f"Learner already knows: {topic['learner_knowledge'] or '(not stated)'}\n\n"
                  f"Claim to break down:\n{node['statement']}\n\n"
                  f"Existing nodes:\n{listing}\n\nAttempt: {node['attempts'] + 1}")
        res = self.env.run(DECOMPOSER, prompt, node_id=node["id"])
        if res.stop_reason != "done":
            return self._agent_failed(node, res, "expand")

        ids = {n["id"] for n in existing}
        count = len(existing) + 1
        for pre in res.output.prerequisites[:MAX_PREREQUISITES]:
            if graph.normalize(pre.statement) == graph.normalize(node["statement"]):
                continue
            ref = pre.existing_id + base if pre.existing_id is not None else None
            parent_id = ref if ref in ids else None
            parent_id = parent_id or graph.find_node(self.conn, topic["id"], pre.statement)
            if parent_id is None:
                if count >= self.cfg.max_nodes:
                    notes.append(("over_decomposition", f"node cap reached; dropped: {pre.statement[:120]}"))
                    continue
                parent_id = graph.add_node(self.conn, topic["id"], pre.statement, pre.kind, node["depth"] + 1)
                count += 1
            try:
                graph.add_edge(self.conn, node["id"], parent_id)
            except graph.CycleError as e:
                notes.append(("circular_dependency", str(e)))
        graph.set_status(self.conn, node["id"], "expanded", attempts=0)
        self.conn.commit()
        for cat, note in notes:
            self.env.tracer.failure(cat, note, node["id"])

    # --- pass 2: forward derive and verify --------------------------------

    def _derive(self, node) -> None:
        parents = graph.parents(self.conn, node["id"])
        base = graph.target(self.conn, node["topic_id"])["id"]
        prompt = f"Claim:\n{node['statement']}\n\nParent statements:\n{_parent_block(parents, base)}\n"
        if node["feedback"]:
            prompt += f"\nYour previous attempt was rejected:\n{node['feedback']}\n"
        prompt += f"\nAttempt: {node['attempts'] + 1}"
        res = self.env.run(DERIVER, prompt, node_id=node["id"])
        if res.stop_reason != "done":
            return self._agent_failed(node, res, "derive")
        graph.set_status(self.conn, node["id"], "derived", justification=res.output.justification)
        self.conn.commit()
        if res.output.missing:
            self.env.tracer.failure("logical_leap", f"deriver needed: {res.output.missing}", node["id"])

    def _verify(self, node) -> None:
        parents = graph.parents(self.conn, node["id"])
        v = verify_claim(self.env, node["statement"], node["justification"], parents,
                         node_id=node["id"], attempt=node["attempts"],
                         base=graph.target(self.conn, node["topic_id"])["id"])
        if v.agent_stop and not v.has_check:
            res = AgentResult(stop_reason=v.agent_stop, error=v.note)
            return self._agent_failed(node, res, "verify")

        if v.has_check:
            self.conn.execute(
                """INSERT INTO verifications(node_id, kind, tier, artefact, passed, output,
                       uses_only_parents, check_tests_claim, critic_reason) VALUES (?,?,?,?,?,?,?,?,?)""",
                (node["id"], v.kind, TIER[v.kind], v.artefact, int(v.passed), v.output,
                 v.uses_only_parents, v.check_tests_claim, v.critic_reason),
            )
        if v.source:
            self.conn.execute("INSERT INTO sources(node_id, url, passage) VALUES (?,?,?)",
                              (node["id"], *v.source))

        if v.status in ("verified", "unverified"):
            graph.set_status(self.conn, node["id"], v.status)
        else:
            attempts = node["attempts"] + 1
            if attempts <= self.cfg.max_repairs:  # send it back to the Deriver with the reason
                graph.set_status(self.conn, node["id"], "expanded", attempts=attempts, feedback=v.note)
            else:
                graph.set_status(self.conn, node["id"], "failed", attempts=attempts)
        self.conn.commit()
        if v.category:
            self.env.tracer.failure(v.category, v.note, node["id"])
