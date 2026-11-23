# LePenseur — Requirements Specification

Status: requirements discovery complete (2026-11-12). No architecture or implementation decisions are made here.

## 1. Goals

**Product goal.** A multi-agent system that teaches any topic from first principles: it builds a checked derivation from fundamentals up to the target idea, then tutors the learner through it by questioning rather than telling.

**Career goal.** Serve as the reference project for AI-agent role applications. It must yield honest, specific answers to these five application questions:

| # | Application question | Evidence the project must produce |
|---|---|---|
| Q1 | Agent system architected end-to-end, behaviour in production | Deployed public site, real sessions, traces, usage numbers |
| Q2 | Frameworks/orchestration stacks used and for what | Own harness plus one slice re-implemented in a framework, with a written comparison |
| Q3 | Evaluation/harness: what it measured, success/failure definition, how it improved the system | Eval harness with four metric families and a changelog of design changes driven by eval results |
| Q4 | Most important failure modes and mitigations | Failure catalogue: observed failure, frequency, mitigation, before/after numbers |
| Q5 | Memory/state for long-running tasks | Per-learner model persisting across weeks; resumable multi-step builds |

**Learning goal.** Hands-on understanding of agent harnesses, tool use, multi-agent workflows, memory, and evaluation, gained by building the internals rather than only configuring a framework.

## 2. Decisions from discovery

| Topic | Decision |
|---|---|
| Session shape | Staged: agents build a derivation graph offline; a tutor agent uses it as a hidden map for a Socratic session |
| Domain | System accepts any topic; evaluation and headline numbers are on ML/math/physics |
| Stack stance | Own harness first; later re-implement one slice in a framework and compare |
| Production | Public website, real users |
| Model cost | Free or low-cost models, per-user rate limits, daily spend cap |
| Eval targets | Derivation correctness, tutor discipline, learner gain, cost and reliability |
| Learner identity | Accounts with login, persistent learner model |
| Timeline | No external deadline; milestone-gated (section 6) |

## 3. Functional requirements

### Stage A — Derivation builder
- FR-A1. Accept a target topic and the learner's stated starting knowledge.
- FR-A2. Produce a derivation graph: nodes are claims/concepts, edges are "depends on"; roots are axioms, definitions, or knowledge the learner already has.
- FR-A3. Every non-root node carries a justification that uses only its parent nodes.
- FR-A4. Every node is verified by at least one of: executed code, symbolic check, or citation to a retrieved source. Unverified nodes are marked as such, never presented as checked.
- FR-A5. Work is split across agents with distinct roles (at minimum: decomposition, research, verification/critique). Exact roles are a design decision.
- FR-A6. A build is resumable: an interrupted build continues from saved state without redoing verified nodes.
- FR-A7. A built graph is reusable across learners for the same topic.

### Stage B — Socratic tutor
- FR-B1. Lead the learner through the graph by asking questions; the learner reasons to each node.
- FR-B2. Do not reveal a node's content before the learner has attempted it. Hints escalate in defined levels; a direct reveal happens only on explicit request or after the hint ladder is exhausted.
- FR-B3. Detect a wrong answer, identify which prerequisite node it traces to, and route there.
- FR-B4. Stay on the graph: claims the tutor makes must be backed by graph nodes.
- FR-B5. Short quiz before and after each topic to measure gain.

### Learner memory
- FR-M1. Per-account learner model: nodes mastered, misconceptions observed, hint levels needed, progress per topic.
- FR-M2. A session can be resumed days later at the right node with the right context.
- FR-M3. Mastery in one topic shortens later topics that share nodes.
- FR-M4. Learner can view and delete their stored data.

### Harness and observability
- FR-H1. Own agent loop: model calls, tool dispatch, retries, step and budget limits, structured state.
- FR-H2. Full trace per run: every model call, tool call, token count, latency, and error, queryable afterward.
- FR-H3. Any production session can be replayed offline against a changed prompt or model.
- FR-H4. One slice (candidate: Stage A orchestration) re-implemented in a mainstream framework, measured on the same eval set.

### Evaluation
- FR-E1. Derivation correctness: fraction of nodes that pass verification; fraction whose justification uses only parents; measured on a fixed topic set in ML/math/physics with reference derivations.
- FR-E2. Tutor discipline: answer-leak rate, off-graph claim rate, and correct-routing rate, measured against simulated students with scripted misconceptions.
- FR-E3. Learner gain: pre/post quiz delta, for simulated learners and for real users.
- FR-E4. Cost and reliability: tokens, latency, tool-failure rate, loop/stall rate, and cost per completed session.
- FR-E5. Evals run from one command and on every change to prompts, models, or orchestration; results are stored with the version that produced them.
- FR-E6. Each eval-driven design change is logged: metric before, change made, metric after.

### Website
- FR-W1. Sign up, log in, start a topic, resume a topic, see progress.
- FR-W2. Learner can view the derivation graph for nodes they have already reached.
- FR-W3. Public page showing live eval numbers and the failure catalogue.

### UI direction (reference only, not started; applies from M3)
Two reference images are saved in `docs/ui-reference/` (added 2026-11-13):
- `agent-flow-terminal.png`: dark terminal-style diagram of an agent system. Colour-coded roles,
  boxed agents joined by flow lines, per-agent status and progress bars, a live session log at
  the bottom, monospace type.
- `live-agent-dashboard.webp`: dense dark dashboard with a central animated graph of agents as
  nodes, surrounded by live panels (trace, metrics, timeline).

What to take from them: the site should show the agents working live, with the derivation graph
as the centrepiece, each agent visibly active, and the trace streaming alongside. The data for
this already exists in the `spans`, `model_calls`, `tool_calls` and `nodes` tables.

## 4. Non-functional requirements
- NFR-1. Cost: hard daily spend cap; per-user rate limits; the site degrades to a clear "budget reached" state rather than failing silently.
- NFR-2. Abuse: prompt-injection and off-purpose use are treated as expected input; retrieved web content is data, never instructions.
- NFR-3. Privacy: store only what the learner model needs; credentials handled by an established auth provider, not hand-rolled.
- NFR-4. Reliability: a failed agent step does not lose the session; the learner sees a recoverable state.
- NFR-5. Responsiveness: a tutor turn feels conversational; Stage A builds may run in the background with visible progress.
- NFR-6. Honesty: unverified content is labelled; reported eval numbers are reproducible from the repo.
- NFR-7. Model portability: swapping the model is a configuration change, since cheap models will change often.

## 5. User stories and acceptance criteria

1. *As a learner, I enter "backpropagation" and what I already know, and get a derivation built from my level.*
   Accepted when the graph's roots match the stated knowledge and every node is verified or labelled unverified.
2. *As a learner, I am questioned toward each step instead of being told.*
   Accepted when the measured answer-leak rate on the simulated-student suite is below a threshold set in design.
3. *As a learner, I come back a week later and continue where I stopped.*
   Accepted when the session resumes at the correct node and references a misconception from the earlier session.
4. *As a learner, when I answer wrongly I am taken back to the idea I am missing.*
   Accepted when routing matches the scripted misconception's source node at a rate set in design.
5. *As the builder, I change a prompt and know within one command whether the system got better or worse.*
   Accepted when the eval run reports all four metric families against the previous version.
6. *As an applicant, I can answer Q1–Q5 with numbers and links.*
   Accepted when each row of the table in section 1 points to a live artefact.

## 6. Milestones

There is no deadline, so each milestone must be usable and citable by itself, and the next one does not start until the current one has eval numbers.

- M1. Stage A on ML/math topics with own harness, tracing, and derivation-correctness eval. Answers Q3 and Q4 in part.
- M2. Stage B with simulated students and tutor-discipline eval. Usable by the builder daily.
- M3. Accounts, learner memory, public deployment with cost caps. Answers Q1 and Q5.
- M4. Framework re-implementation and comparison; learner-gain data from real users. Answers Q2.

## 7. Risks
- Scope: every discovery answer chose the largest option. The milestone gate in section 6 is the control.
- Cheap models may fail often at derivation and verification. This is useful material for Q4 but may make the tutor poor to use; NFR-7 keeps a stronger model available as a fallback.
- Learner gain needs enough real users to be meaningful; simulated learners carry the metric until then.
- Simulated students may not behave like real ones; real transcripts should be used to correct them.

## 8. Open questions
1. Which 10–20 topics form the fixed eval set, and where do the reference derivations come from?
2. How deep is "first principles" — where does a derivation stop descending for a given learner?
3. What is the monthly spend ceiling in rupees?
4. How will the first real users be found (classmates, a community, a public post)?
5. Is the learner model shared across topics from M3, or added later?
6. Is graph reuse across learners (FR-A7) worth the staleness risk when a graph is found to be wrong?

## 9. Next step
`/sc:design` for architecture, starting with M1 only.
