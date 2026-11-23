# LePenseur — M1 Architecture Design

Status: proposed, awaiting approval (2026-11-12). Scope is milestone 1 of [REQUIREMENTS.md](REQUIREMENTS.md): the derivation builder, the harness it runs on, tracing, and the derivation-correctness eval. No tutor, website, accounts, or framework comparison.

Covers: FR-A1–A6, FR-H1–H3, FR-E1, FR-E4–E6, NFR-4, NFR-6, NFR-7.
Deferred: FR-A7 (graph reuse across learners), everything in Stage B, memory, and website.

## 1. Design principles

1. **Code orchestrates, models fill in.** The build is driven by a deterministic state machine over node statuses. LLM agents are called at the leaves for one bounded job each. There is no supervisor agent deciding what happens next. This makes runs resumable, debuggable, and cheap enough for weak models, and it leaves an open-ended supervisor as a later experiment to measure against.
2. **Structure enforces what prompts cannot.** "A justification uses only its parents" is enforced by giving the deriving agent only the parent nodes as context, then checked separately.
3. **Every model and tool call is a recorded event.** Tracing is part of the harness, so replay and evals read the same data.
4. **Nothing is called verified unless a check ran.** Checks have strength tiers, and the eval measures how often the verifier passes claims that are known to be false.

## 2. Component view

```mermaid
flowchart TD
    CLI[CLI: build / eval / trace] --> ORCH[Orchestrator<br/>state machine, no LLM]
    CLI --> EVAL[Eval runner]
    EVAL --> ORCH
    ORCH --> AG[Agents: Decomposer, Deriver,<br/>Verifier, Critic]
    AG --> LOOP[Harness: agent loop]
    LOOP --> LLM[ModelClient<br/>OpenAI-compatible adapter]
    LOOP --> TOOLS[Tool registry]
    TOOLS --> PY[run_python sandbox]
    TOOLS --> SRCH[search_sources / fetch_source]
    TOOLS --> GL[graph_lookup]
    ORCH --> STORE[(SQLite: graph + traces + eval)]
    LOOP --> STORE
    EVAL --> STORE
```

| Component | Responsibility | Knows about |
|---|---|---|
| ModelClient | One call to a chat model with tools and a response schema; retries, backoff, rate limiting, token accounting | Provider endpoint only |
| Harness loop | Run one agent to a structured result within budgets | ModelClient, tool registry, tracer |
| Tool registry | Schema-validated tool dispatch with timeouts; errors returned to the model as tool results | Tools |
| Agents | A role = prompt + allowed tools + output schema + budget | Harness |
| Orchestrator | Decide the next node and the next step for it from stored state | Agents, graph store |
| Graph store | Nodes, edges, verifications; invariants (acyclic, valid transitions) | SQLite |
| Tracer | Append-only runs, spans, model calls, tool calls | SQLite |
| Eval runner | Build each topic in a suite, compute metrics, store and diff results | Orchestrator, store |

## 3. Harness

### Agent loop

```
run_agent(role, input, budget) -> AgentResult
  loop:
    response = model.complete(messages, role.tools, role.output_schema)
    if response has tool calls: validate args -> dispatch -> append results
    else: validate final output against schema -> return
  stop reasons: done | max_steps | token_budget | repeated_call |
                schema_fail | provider_error
```

- `repeated_call`: the same tool with the same arguments twice in a row ends the run. This is the loop/stall guard.
- `schema_fail`: one corrective retry with the validation error, then stop.
- Every stop reason other than `done` creates a row in the failure catalogue.

### ModelClient

- Single interface: `complete(messages, tools, response_schema, model_config) -> Response{content, tool_calls, usage, latency}`.
- One adapter for OpenAI-compatible chat endpoints, which covers most free and low-cost hosts. Role-to-model mapping lives in config, so changing a model is a config edit (NFR-7).
- **Replay cache**: each request is hashed (model, messages, tools, params). In `record` mode responses are stored; in `replay` mode a hit is served from the store. This gives free re-runs of unchanged steps, deterministic tests, and offline replay of a past run against a changed prompt (FR-H3).

### Tools (M1)

| Tool | Purpose | Notes |
|---|---|---|
| `run_python` | Execute a check script (SymPy, NumPy) | Sandbox: separate process, empty temp dir, isolated interpreter mode, wall-clock timeout, memory cap, no network. Adequate for local M1 only; must become a container before public deployment in M3. |
| `search_sources` | Find references | Wikipedia and arXiv APIs: free, no key, enough for ML/math/physics. |
| `fetch_source` | Get a passage | Returned text is data, never instructions (NFR-2). |
| `graph_lookup` | Find an existing node that states the same claim | Prevents duplicate nodes. |

## 4. Agents

| Role | Input | Output | Tools |
|---|---|---|---|
| Decomposer | One claim, learner's stated knowledge, existing node list | Prerequisite claims, each tagged `known`, `definition`, `axiom`, or `claim` | `graph_lookup`, `search_sources` |
| Deriver | One claim and **only** its parent statements | Justification text | none |
| Verifier | Claim, justification, parents | A check (script or citation) and its result | `run_python`, `search_sources`, `fetch_source` |
| Critic | Claim, justification, parents, check artefact | Verdicts: uses only parents? check actually tests the claim? | none |

The Critic runs in a fresh context, on a different model from the Deriver where the budget allows, so it does not inherit the Deriver's mistakes.

## 5. Build algorithm

Two passes over the graph.

**Pass 1, backward (expand).** Start with the target as the only node. For each unexpanded claim, the Decomposer proposes prerequisites. Each one is merged with an existing node, marked as a root (`known`, `definition`, `axiom`), or added as a new claim to expand. Stops at roots, at depth cap, or at node cap. Edges that would create a cycle are rejected.

**Pass 2, forward (derive and verify).** In topological order from the roots: Deriver writes the justification, Verifier checks it, Critic reviews both. On failure the node gets a repair attempt with the failure message, up to the attempt cap, then is marked `unverified` or `failed`.

### Node state machine

```mermaid
stateDiagram-v2
    [*] --> proposed
    proposed --> root: tagged known / definition / axiom
    proposed --> expanded: prerequisites added
    expanded --> derived: justification written
    derived --> verified: check passed and critic approved
    derived --> derived: repair (attempts < cap)
    derived --> unverified: no runnable check, citation only weak
    derived --> failed: attempts exhausted
```

### Resumability (FR-A6)

The orchestrator holds no state in memory. Each step is: read the next actionable node from the store, run one agent, write the result and the status change in one transaction. Resuming an interrupted build is running the same scheduler again. Verified nodes are never redone.

### Default budgets (proposed, tuned after baseline)

| Limit | Value |
|---|---|
| Max depth | 5 |
| Max nodes per topic | 40 |
| Repair attempts per node | 2 |
| Steps per agent run | 8 |
| Token ceiling per build | set after first baseline run |

M1 runs nodes sequentially because free tiers are rate-limited. Nodes at the same depth are independent, so bounded parallelism can be added without redesign.

## 6. Verification

| Tier | Kind | How |
|---|---|---|
| 1 | Symbolic | SymPy script asserting the identity |
| 1 | Numeric | Script testing the claim on random inputs (for example, finite-difference gradient check) |
| 2 | Citation | Retrieved passage plus an entailment judgment that it supports the claim |
| 3 | None | Labelled `unverified` |

Known weakness: the model writes its own checks, so a check can pass while testing nothing. Two controls: the Critic judges whether the check tests the claim, and the eval runs **mutation tests** (section 8) that measure how often corrupted claims still pass.

## 7. Data model

SQLite for M1, written in portable SQL so it can move to Postgres in M3.

```mermaid
erDiagram
    topics ||--o{ nodes : has
    nodes ||--o{ edges : child
    nodes ||--o{ verifications : checked_by
    nodes ||--o{ sources : cites
    runs ||--o{ spans : contains
    spans ||--o| model_calls : is
    spans ||--o| tool_calls : is
    runs ||--o{ eval_results : produces
    runs ||--o{ failures : logs
```

| Table | Key fields |
|---|---|
| `topics` | id, title, learner_knowledge, status, created_at |
| `nodes` | id, topic_id, statement, kind (claim / definition / axiom / known), status, depth, justification, attempts |
| `edges` | child_id, parent_id (composite key; cycle check on insert) |
| `verifications` | id, node_id, kind, tier, artefact, passed, output, critic_verdict |
| `sources` | id, node_id, url, passage, retrieved_at |
| `runs` | id, kind (build / eval), topic_id, config_hash, git_sha, started_at, ended_at, stop_reason |
| `spans` | id, run_id, parent_span_id, type (agent_run / model_call / tool_call), name, node_id, started_at, ended_at, status |
| `model_calls` | span_id, model, request_hash, request, response, tokens_in, tokens_out, latency_ms, error |
| `tool_calls` | span_id, tool, args, result, latency_ms, error |
| `eval_results` | run_id, suite, topic_id, metric, value |
| `failures` | id, run_id, span_id, node_id, category, note |

## 8. Evaluation

### Topic suite (proposal for open question 1)

Twelve topics, eight for development and four held out and only run before reporting numbers.

| Dev | Held out |
|---|---|
| Backpropagation in a two-layer MLP | Policy gradient theorem |
| Gradient of softmax cross-entropy | ELBO derivation |
| OLS normal equations | Why attention scales by sqrt(d) |
| Bias-variance decomposition | Period of a simple pendulum (small angle) |
| PCA as variance maximisation | |
| Non-negativity of KL divergence | |
| Logistic regression gradient | |
| Bellman optimality equation | |

For each topic you write 5–10 **key claims** a correct derivation must contain. Full reference derivations are not required. Writing these is about a day of work and cannot be delegated to the system being evaluated.

### Metrics

| Metric | Definition | Requirement |
|---|---|---|
| Verified rate | verified nodes / non-root nodes | FR-E1 |
| Tier-1 rate | nodes verified by symbolic or numeric check / non-root nodes | FR-E1 |
| Parent-closure rate | justifications judged to use only their parents | FR-E1 |
| Key-claim coverage | key claims matched by a node / key claims | FR-E1 |
| False-pass rate | corrupted claims (sign flip, dropped factor, swapped index) that still pass verification | FR-E1, NFR-6 |
| Build completion | topics whose target node ends `verified` | FR-E4 |
| Cost and reliability | tokens, cost, wall time, tool error rate, repair attempts, stop-reason distribution | FR-E4 |

Parent-closure and key-claim matching use an LLM judge. Before those numbers are trusted, you hand-label about 50 nodes and the judge's agreement with your labels is reported next to the metric.

### Runner

- `lepenseur eval --suite dev` builds every topic, computes all metrics, and stores them under the config hash and git commit (FR-E5).
- `lepenseur eval diff <run_a> <run_b>` shows per-metric change.
- `EVAL_LOG.md` records each eval-driven change: metric before, what changed, metric after (FR-E6).
- Unchanged steps are served from the replay cache, so a re-run after a prompt change only pays for the affected role.

### Failure catalogue

Starting taxonomy; each stop reason, failed check, and critic rejection is filed under one category.

`schema_violation`, `invalid_tool_args`, `loop_or_stall`, `vacuous_check`, `unsupported_citation`, `circular_dependency`, `over_decomposition` (node cap hit), `logical_leap` (parent-closure fail), `rate_limit`, `sandbox_timeout`.

## 9. Sequence: one node through pass 2

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant D as Deriver
    participant V as Verifier
    participant C as Critic
    participant S as Store
    O->>S: next node in topological order
    O->>D: claim + parent statements only
    D-->>O: justification
    O->>V: claim, justification, parents
    V->>V: run_python or fetch_source
    V-->>O: check artefact + result
    O->>C: claim, justification, parents, check
    C-->>O: closure verdict, check-validity verdict
    alt all pass
        O->>S: status = verified
    else fail and attempts left
        O->>D: repair with failure message
    else attempts exhausted
        O->>S: status = failed or unverified, file failure
    end
```

## 10. Stack and layout

Python 3.11+, `uv`, Pydantic for schemas, `httpx` for the model client, standard-library `sqlite3`, SymPy and NumPy for checks, `pytest`.

```
lepenseur/
  llm/        client interface, adapter, replay cache
  harness/    agent loop, tool registry, budgets
  tools/      run_python, sources, graph_lookup
  agents/     role definitions and prompts
  graph/      model, store, invariants
  orchestrator/  scheduler and state machine
  trace/      tracer and queries
  eval/       suites, metrics, runner, mutations
  cli.py
evals/topics/   one file per topic: title, assumed knowledge, key claims
config/         role-to-model mapping, budgets
tests/
```

Unit tests run in replay mode with recorded model responses, so they need no network or API spend.

## 11. Requirement trace

| Requirement | Where met |
|---|---|
| FR-A1, A2 | Sections 5, 7 |
| FR-A3 | Deriver context isolation, Critic closure verdict |
| FR-A4 | Section 6 tiers; `unverified` status |
| FR-A5 | Section 4 |
| FR-A6 | Section 5 resumability |
| FR-H1, H2 | Sections 3, 7 |
| FR-H3 | Replay cache |
| FR-E1, E4–E6 | Section 8 |
| NFR-6 | Tiers, false-pass rate, judge agreement reported |
| NFR-7 | Role-to-model config |

## 12. M1 exit criteria

1. `lepenseur build "<topic>"` produces a stored graph and survives being killed and resumed.
2. `lepenseur eval --suite dev` reports every metric in section 8 for all eight dev topics.
3. A baseline is recorded, and at least three eval-driven changes are logged in `EVAL_LOG.md` with before and after numbers.
4. The failure catalogue has entries from real runs, with counts per category.
5. Held-out numbers are reported once, after the changes above.

Quality thresholds are set after the baseline run, not before.

## 13. Decisions that need your input

1. **Model provider(s).** Which free or low-cost hosts to target first. The design only requires an OpenAI-compatible endpoint with tool calling.
2. **Topic suite.** Accept or edit the twelve topics in section 8.
3. **Sandbox.** Whether Docker is available on the laptop. If so, `run_python` should use it from the start.

## 14. Next step

On approval, `/sc:implement` in this order: store and tracer, ModelClient with replay, harness loop, tools, agents, orchestrator, then eval.

---

# v1.0: the knowledge graph and the service

## Model

```
concepts(id, slug UNIQUE, title, summary, area, status, topic_id → topics, focus, created_by)
concept_edges(src, dst, kind: prerequisite | related, reason, source: scoper | linker)
user_concepts(user_id, concept_id)          -- a user's graph = these, plus their neighbours
asks(id, user_id, text, state, note, concept_id, dismissed)   -- a request and what became of it
```

Concepts, edges and lessons are shared; only `user_concepts`, `asks`, tutoring sessions and the
learner model are personal. A lesson is written once per concept. `topics` and everything under it
(derivation nodes, lessons, plans, checks) is unchanged: a concept points at the topic that holds
its lesson.

A concept's state is derived, not stored: `stub` (no topic), `ready` (three lesson parts exist),
`building` (a job is working on it), `stalled` (unfinished with no job, which after a restart is
picked up again by `JobManager.recover`).

## Request flow

1. `POST /api/ask` records the request and returns at once; a thread runs `Knowledge.handle`.
2. An exact name that already has a lesson skips the model. Otherwise the scoper sees the request
   as delimited data and up to 12 lexically similar concepts (BM25 over title and summary) and
   returns in-scope or a refusal, a canonical title, an area from a closed list, a summary, a
   focus, prerequisites, related concepts, and `same_as` when a candidate is the same concept.
3. The concept is found or created; prerequisites and related concepts become stubs; edges are
   added unless they would close a prerequisite cycle or duplicate an existing connection.
4. If the concept has no topic and the user and site are within their quotas, a topic is created
   and `JobManager.begin` starts the lesson. The linker then connects the concept to up to 14
   lexical candidates and 4 same-area concepts.
5. The client polls `GET /api/graph`, which returns the user's concepts, their neighbours (a few
   per concept, strongest ties first) and the edges among them.

Why lexical candidates and not embeddings: no free embedding endpoint is dependable, and a
prefilter of a dozen titles is enough for a model to decide identity. It breaks down when two
names share no words (an acronym against its expansion); the scoper then sees no candidate and
creates a second concept. Measured on 3 paraphrase groups, it did not.

## Process model

One process. `JobManager` holds the in-memory job state and the threads: one per ask, one per
lesson part, N checkers. Every thread opens its own SQLite connection (WAL). A semaphore bounds
concurrent model calls across all of them. Quotas (per user per day, per site per day, queue
depth) are checked before work is accepted, so overload shows up as a refusal with a reason.

## Front end

No build step. `graph.js` is a canvas force layout (repulsion, link springs, a pull toward each
area's anchor on a ring, so areas form clusters), cluster labels at each cluster's top edge, node
labels placed greedily around them, pan/zoom/pinch, and a loop that runs only while something
moves. It pre-lays-out new nodes before the first frame and keeps the whole graph framed until the
user moves the camera. A list of the user's topics is the accessible equivalent of the canvas.
`app.js` holds everything else. All code, styles and fonts, KaTeX included, are served from the
app so the page runs under `script-src 'self'`.
