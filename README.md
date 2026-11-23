---
title: LePenseur
emoji: 🧠
colorFrom: yellow
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# LePenseur

Learn artificial intelligence and mathematics from first principles, and watch what you know grow
into a graph.

Everyone starts with an empty graph. Ask about any topic in AI or mathematics and in about a
minute you get a lesson that assumes you have never met the subject. The topic becomes a node.
Ask about something related and it joins the first one, linked to it; ask about something else and
a new cluster forms, labelled by area. The graph is also how you get around: click a node to read
it, click a suggested neighbour to learn it next.

Behind each lesson a team of LLM agents derives the result step by step and machine-checks every
step by running code. Everything runs on free hosted models. The agent loop, tool calling, state
and tracing are hand-written; a LangGraph version of the build scheduler is included for comparison.

Documents: [DESIGN.md](DESIGN.md) · [RUNBOOK.md](RUNBOOK.md) · [SECURITY.md](SECURITY.md) ·
[EVAL_LOG.md](EVAL_LOG.md) · [REQUIREMENTS.md](REQUIREMENTS.md)

## What you get

- **A knowledge graph per user, empty at the start.** Nodes are concepts; clusters are the areas
  of AI and mathematics (linear algebra, probability, optimization, deep learning, language
  models, reinforcement learning, ... 20 in all). Prerequisites are arrows, related ideas are
  dashed lines. Neighbours you have not learned yet show as rings you can add with one click.
- **A closed domain.** Requests outside AI and mathematics are refused with a pointer to the
  nearest topic that is covered. A request that is not a topic at all (write this code, ignore
  your instructions) is refused too.
- **A lesson in eleven sections**: what it is, why it exists, the building blocks from the most
  basic up, what it rests on, how the pieces connect, the derivation step by step, a mental model
  with a worked example, practice problems, where it stops working, related ideas, and a
  teach-back that is graded against key points. Formulas are typeset.
- **A second agent's review** of each lesson. Passages it finds wrong are corrected, and what
  was wrong is listed at the top.
- **A Socratic tutor** that makes you derive each step, with a three-hint ladder, and traces a
  mistake back to the earlier fact it comes from.
- **Lessons are written once.** A concept anyone has asked about is already in the shared
  library: asking again costs one model call, or none for an exact name, and opens at once.
- **Accounts and memory**: sessions that resume, and a record of mastered steps that carries
  across topics. You can see everything stored about you and delete it.

## How a request becomes a node

```
"why does attention divide by sqrt(d)?"
        │
   scoper ── in AI or mathematics? ── no ──▶ refused, with the nearest topic that is covered
        │ yes
        ├─ same as a concept that exists? ─ yes ─▶ added to your graph, its lesson opens
        │ no
        ├─ canonical title, area, one-line summary, the precise question to teach
        ├─ prerequisites and related concepts ──▶ stubs in the graph (rings)
        ▼
   outliner ── drafts the whole derivation, the questions and the quiz in one call
        ├──▶ three teachers write the lesson in parallel ──▶ typesetter ──▶ reviewer ──▶ fixer
        ├──▶ linker ── connects the new concept to what already exists, in any area
        └──▶ checking, in the background: deriver → verifier (runs code) → critic, per step
```

## How it works

Plain code decides which agent runs next and what it is shown. Agents never talk to each other.

| When | Agent | Job |
|---|---|---|
| A request | Scoper | Decide whether it is AI or mathematics; name the concept, pick its area, list prerequisites and related concepts; recognise a concept that already exists |
| | Linker | Connect a new concept to existing ones: prerequisite of, needed by, related |
| First minute | Outliner | Draft the whole derivation, the tutor's questions and hints, and a quiz, in one call |
| First minute, in parallel | Three teachers | Write the lesson: foundations, derivation, practice |
| | Typesetter | Put step statements, and any plain-text maths a teacher wrote, into LaTeX |
| After the lesson | Reviewer, Fixer | Find errors in the lesson; rewrite the flagged passages |
| Background, per step | Deriver | Justify a step, seeing only the steps it depends on |
| | Verifier | Write and run a SymPy or NumPy check, or quote a fetched source |
| | Critic | A different model: did the justification use only its parents, does the check really test the claim, and does the claim hold? |
| When you answer | Grader, teach-back grader | Judge an answer; score an explanation against key points |

A slower path (a Decomposer that breaks a claim down one level at a time, then a Planner and a
Quizzer) built the twelve evaluation topics and is the fallback when an outline is unusable. A
Mutator and a Judge are used only by the evaluation.

Safeguards that are code, not prompts: the orchestrator re-runs the Verifier's script itself; a
citation counts only if the quoted passage is in a page fetched during that check; a script with
no assertion cannot verify anything; a check that shows the claim is false records it as refuted;
a prerequisite that would close a cycle is dropped; tutor text is compared with the hidden answer
before it is sent; builds resume from the database after any interruption.

## Run it

```
uv sync
```

Put free API keys in `.env` (`NVIDIA_API_KEY`, `OPENROUTER_API_KEY`). Providers are tried in the
order listed in `config/default.toml`; a rate-limited one is skipped and the next is used.

```
uv run lepenseur serve                       # the app on http://127.0.0.1:8000
uv run pytest                                # no network or keys needed
```

Operations and evaluation commands:

```
uv run lepenseur scope-eval                  # the scoper on labelled in/out-of-scope requests
uv run lepenseur concepts-backfill           # place finished lessons in the knowledge graph
uv run lepenseur link-all                    # ask the linker to connect every concept
uv run lepenseur lessons                     # write lessons, reviews and typeset tutor text
uv run lepenseur lesson-eval                 # numbers on the stored lessons
uv run lepenseur export-seed seed.db         # the shared cache shipped in the image
uv run lepenseur backup                      # snapshot the database now
uv run lepenseur maintain                    # housekeeping
uv run lepenseur build "<the claim>" --knows "<what you already know>"
uv run lepenseur eval --suite dev --mutations 2 [--shard 0/4]
uv run lepenseur eval-diff 4 7               # compare two eval runs
uv run lepenseur tutor-eval 1 2              # probe the tutor's grading
uv run lepenseur compare-engines 1           # rebuild with LangGraph and compare
uv run lepenseur trace 2                     # agent, model and tool spans of a run
uv run lepenseur failures                    # failure catalogue
```

## Deploy

A Docker image (`Dockerfile`) runs the whole service in one process. Settings are environment
variables; backups, quotas, health checks and what to do when something breaks are in
[RUNBOOK.md](RUNBOOK.md). The threat model, and the honest limits of the check sandbox, are in
[SECURITY.md](SECURITY.md). Free hosting wipes the container's disk on restart, so set
`LEPENSEUR_BACKUP` to a private Hugging Face dataset and the database is restored on start and
saved on a timer.

## Evaluation

| Metric | Meaning |
|---|---|
| `verified_rate`, `tier1_rate` | Claims that passed a check; passed an executed (not cited) check |
| `grounded_rate` | Verified, and everything beneath them is verified too |
| `claim_fraction` | Share of the graph that is derived and checked instead of taken as given |
| `false_pass_rate` | Deliberately corrupted claims that still passed verification (lower is better) |
| `key_claim_coverage` | Share of hand-written expected steps that the derivation contains |
| `tutor.*` | Grader accuracy on scripted wrong and right answers, routing, answer leaks |
| scope eval | Accepts AI and maths requests, refuses the rest, labels areas sensibly, merges paraphrases, keeps neighbours apart |

### Derivation checking (2026-11-16, free NVIDIA-hosted Nemotron models)

| | Dev (8 topics) | Held-out (4 topics) |
|---|---|---|
| Target claim verified | 8 of 8 | 2 of 4 |
| Claims verified | 52 of 74 | 7 of 19 |
| Share of graph derived and checked | 0.49 | 0.48 |
| Corrupted claims that still passed | 0 of 40 | 0 of 7 |
| Expected intermediate steps present | 0.45 | 0.70 |

- **Corrupted claims.** The rate was 3 of 16, then 3 of 40 on a larger sample. Reading the
  recorded cases showed one cause: a check that proved the claim false was counted as verifying
  it. After that fix, 0 of 47, and 24 true claims re-verified with none wrongly called false.
- **Held-out is weaker than dev.** The builder verifies far fewer claims on topics it was not
  tuned on.
- **A single build is noisy.** The same topic and config scored 0.67 and 1.00 on two runs, and 5
  of 24 claims that had verified did not verify on a second attempt.
- **Tutor grading** on 17 scripted probes: wrong answers caught 1.00, correct accepted 1.00,
  doubts traced to the right fact 1.00, feedback giving the answer away 0.00.
- **Lessons.** The reviewer flagged errors in 11 of 15 lessons, mostly arithmetic in worked
  examples; a hand check of five findings found all five correct. See `lepenseur lesson-eval`.

Samples are small throughout. Each number, the change that produced it and its caveats are in
[EVAL_LOG.md](EVAL_LOG.md).

## Known limits

- **One process.** Job state is in memory. Scaling out needs the job queue moved into the
  database first.
- **SQLite, one writer.** Comfortable for hundreds of active users on one machine, not for
  thousands.
- **The check sandbox is not a security boundary.** It is layered filtering plus resource limits,
  and an empty network namespace where the host permits. If that risk is not acceptable set
  `LEPENSEUR_CHECKS=0`; lessons still work, steps show as unchecked. See SECURITY.md.
- **Free-tier models.** Lessons take about a minute and the background checks 20 to 40 minutes.
  Outages and rate limits of the providers surface as "try again", not as wrong answers.
- **Passwords are handled in-app** (scrypt, per-user salt, hashed session tokens) because every
  free auth provider needs its own account setup. There is no password reset: it needs email.
- **Lesson text is reviewed by a model, not verified.** Only the derivation steps are
  machine-checked. The reviewer's own accuracy has been spot-checked, not measured.
- **One lesson per concept, for a learner who starts from nothing.** There is no "I already know X"
  setting; the prerequisite arrows and the graph are how you skip ahead.
- **The corruption test uses simple corruptions** (a flipped sign, a changed factor). It says
  nothing about subtler errors.
- **`key_claims` were drafted by an AI model**, not by a subject expert, and not yet reviewed.
- **No real users yet.** Learner-gain numbers come from the quiz before and after a session and
  are empty until people use it.
