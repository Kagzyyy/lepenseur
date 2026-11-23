# Eval log

Each entry is one change that an eval result drove: the number before, what changed, the number
after. Run ids refer to rows in the `runs` table of the working database.

## Change 1: Grader could not route a learner back to a missing fact (2026-11-15)

**Eval:** `lepenseur tutor-eval 1 2`. Scripted answers for every step of two built topics
(softmax cross-entropy gradient, logistic regression gradient): 17 probes in total.

**Before (run 11):**

| Metric | Value |
|---|---|
| Wrong answers caught | 1.00 |
| Correct answers accepted | 0.75 |
| Doubt about a given fact traced to that fact | 0.00 |
| Grader feedback that gave the answer away (before the guard) | 0.07 (1 of 14) |
| Lesson-plan text that gave the answer away | 0.00 |

**What the traces showed.** Reading the Grader's replies:
- Every "I am stuck, I do not see why <fact> holds" answer was graded `off_topic` with no traced
  fact. The tutor therefore never sent the learner back to the prerequisite.
- One answer that stated the correct final result was graded `off_topic` because the question
  asked for the working.

**Change.** Grader instructions only (`lepenseur/agents/roles.py`): stating the result is enough
for `correct`; being stuck on or doubting a listed fact is `partial` and must name that fact;
`off_topic` is narrowed to answers unrelated to both the question and the listed facts.

**After (run 22):**

| Metric | Before | After |
|---|---|---|
| Wrong answers caught | 1.00 | 1.00 |
| Correct answers accepted | 0.75 | 1.00 |
| Doubt traced to the right fact | 0.00 | 1.00 |
| Feedback that gave the answer away | 0.07 | 0.00 |

**Caveats.** Two topics and 17 probes. The probes are scripted, and the new instructions name
the exact situation the doubt probe tests, so 1.00 says the Grader follows the instruction, not
that it handles every real learner. Real transcripts are needed to test that.

## Change 2: Too much taken on trust, and checks that could not fail (2026-11-15)

**Eval:** `lepenseur eval --suite dev --mutations 2`. Eight dev topics, two corrupted claims
tested per topic (16 in total).

**Before (run 27, config `847862b92408`).** Two problems, both read off the baseline:
- Claim fraction 0.34. On average 7.75 nodes per topic were tagged `known` and never derived or
  checked, including worked steps specific to the problem.
- False-pass rate 0.19 (3 of 16 corrupted claims verified). Traces showed scripts that printed
  "Numeric mismatch!" and exited 0, and scripts with no assert at all.

**Change.**
- Decomposer: nothing specific to the problem is `known`; a named theorem is not an `axiom`;
  when unsure, tag `claim`.
- Verifier: every comparison is an assert; compare the claim's exact signs, factors and
  exponents; test the general statement.
- Critic: reject checks that cover a special case or print without asserting.
- Orchestrator (code): a passing script with no `assert`/`raise`, or whose output contains
  "mismatch", is recorded as `vacuous_check` and the claim is not verified.

**After (run 48, config `6a4f8eca60fd`):**

| Metric | Before | After |
|---|---|---|
| Claim fraction | 0.34 | 0.49 |
| `known` roots per topic | 7.75 | 5.50 |
| Claims derived (all topics) | 45 | 74 |
| Claims verified (all topics) | 40 | 52 |
| Verified rate | 0.90 | 0.69 |
| Grounded rate | 0.73 | 0.45 |
| Parent closure | 0.94 | 0.77 |
| False-pass rate | 0.19 (3/16) | 0.19 (3/16) |
| Build completion | 1.00 | 1.00 |
| Model calls per topic | 49 | 107 |
| Tokens per topic | 164k | 370k |
| Agent time per topic | 19 min | 40 min |
| Failures per topic | 4.75 | 19.1 |

**Reading it.**
- The tagging fix worked: more of each graph is derived and checked, and 12 more claims are
  verified in absolute terms.
- The newly exposed claims are harder. 21 claims ended `failed` (plus 1 `unverified`) against 5
  before. What ended them: an agent stalled or looped (7), the Critic found a logical leap
  (6), a check that does not test the claim (4), a check that failed (2), other (2). The old 0.90
  was high partly because the hard steps were never attempted.
- The vacuous-check fix did not move the false-pass rate. 32 checks were rejected as vacuous (almost
  all by the Critic; the no-assert guard fired 3 times), yet 3 of 16 corrupted
  claims still verified. With 16 samples the rate cannot distinguish "no effect" from a small
  one; the honest statement is that it is not fixed.
- Cost more than doubled. On free endpoints that is time, not money.

**Caveats.** Both fixes went into one re-run, so their effects are not separated. Mutations are
generated fresh each run, so the 16 corrupted claims differ between runs. Graphs average 18.9
nodes against a cap of 20, so some are truncated by the cap.

**Next.** Raise the mutation sample (the rate needs about 100 to be worth quoting), read the 3
false passes, and give the Verifier a repair turn that sees the Critic's reason.

## Held-out run (2026-11-15)

**Eval:** `lepenseur eval --suite heldout --mutations 2`, run 72, config `6a4f8eca60fd`. Four
topics that were never used while changing prompts or code: attention scaling by sqrt(d), ELBO
derivation, policy gradient theorem, period of a simple pendulum. Run once.

| Metric | Dev (run 48, 8 topics) | Held-out (run 72, 4 topics) |
|---|---|---|
| Target claim verified | 8 of 8 | 2 of 4 |
| Claims verified | 52 of 74 | 7 of 19 |
| Verified rate (mean over topics) | 0.69 | 0.40 |
| Grounded rate | 0.45 | 0.12 |
| Parent closure | 0.77 | 0.67 |
| Claim fraction | 0.49 | 0.48 |
| False-pass rate | 0.19 (16 tested) | 0.25 (6 tested) |
| Model calls per topic | 107 | 70 |
| Failures per topic | 19.1 | 13.0 |

**Reading it.** The builder does not generalise as well as the dev numbers suggest. On two of
four unseen topics (ELBO, policy gradient) the target claim itself was not verified, and under
half the claims were. The topics are harder to check by script (expectations over distributions,
a physics approximation), and vacuous-check rejections were the most common failure (6.3 per
topic where they occurred). Dev prompts were tuned while looking at dev traces; this gap is the
size of that effect plus topic difficulty, and four topics cannot separate the two.

**What this means for the site.** Steps that failed verification are shown as "not
machine-checked". The held-out topics are included in the seed with that label, not hidden.

## Framework comparison: hand-written scheduler vs LangGraph (2026-11-15)

`lepenseur compare-engines 17` rebuilt the softmax cross-entropy topic with the LangGraph
`StateGraph` scheduler (same agents, tools, storage and config).

| | Hand-written | LangGraph |
|---|---|---|
| Nodes / claims | 17 / 6 | 17 / 7 |
| Verified rate | 0.67 | 1.00 |
| Target verified | yes | yes |
| Model calls | 72 | 50 |
| Failures | 9 | 1 |

**Reading it.** This is one live run per engine with no replay cache, so the two engines saw
different model replies. The difference is model run-to-run variation, not the scheduler: with
scripted replies (`tests/`) the two produce an identical graph with the same number of calls,
and the LangGraph build resumes from the same store. What the live run shows is that the
LangGraph engine completes a real build. It also shows how noisy a single build is: the same
topic and config gave 0.67 and 1.00, which is a caution for every per-topic number above.

**What the comparison is worth.** LangGraph replaced about 40 lines of scheduling (`_next` and
the build loop) with a graph declaration and gave nothing the SQLite state machine did not
already have: resumption and step limits were already there. It would earn its place with
parallel branches or human-in-the-loop interrupts, which this builder does not use.

## Change 3: a check that refutes a claim was counted as verifying it (2026-11-16)

**Eval:** the mutation test from `lepenseur eval --suite dev --mutations 6`. One small corruption
(a flipped sign, a changed factor) is made to a verified claim, and the corrupted claim is put
through verification again. A corrupted claim that comes out `verified` is a false pass.

**Before.** Change 2 left the false-pass rate where it was (3 of 16) with no explanation. Two
things were missing: a sample large enough to quote, and a record of the cases. Every mutation is
now stored in a `mutations` table (original, corrupted claim, script, output, Critic's reason).

| Run | Tested | False passes |
|---|---|---|
| Change 2 (runs 27 and 48) | 16 | 3 (0.19) |
| Larger sample, same code | 40 | 3 (0.075) |

**What the three cases showed.** All three were the same failure. For the corrupted claim
"X^T X w = -X^T y" the Verifier wrote a script showing that the claim is wrong; the script exited
normally; the Critic set `check_tests_claim = true` with the reason "correctly refutes it". The
orchestrator read "script passed and Critic approved the check" as "claim verified". Nothing in
either agent's output could say that the claim itself is false.

**Change.** `Check` (Verifier) and `Critique` (Critic) each gained a `claim_holds` field. A claim
that either agent marks as not holding gets a new verdict category, `refuted`, and is never
verified. Prompts are unchanged, so the config hash and the built topics are the same.

**After (same topics, same code otherwise):**

| Suite | Tested | False passes |
|---|---|---|
| dev | 40 | 0 |
| held-out | 7 | 0 |

44 of the 47 corrupted claims were rejected through `claim_holds` (43 by the Verifier, 1 by the
Critic); 3 because the Verifier ran out of steps.

**Does it reject true claims?** 24 claims that were verified before the change (three per dev
topic) were verified again with it in place. 19 verified, 5 did not, and none of the 5 was
`refuted`: two were vacuous checks, two were the Verifier running out of steps, one a logical
leap. So no true claim was called false. The 5 of 24 is run-to-run variation in verification
itself, the same variation the framework comparison showed.

**Caveats.** 0 of 47 puts the true rate below about 6% with 95% confidence, not at zero. The
corruptions are single small edits; nothing here shows that subtler errors are caught. Mutations
are regenerated on each run, so the two samples of 40 are not the same 40 claims.

## Key-claim coverage, first measurement (2026-11-16)

`key_claims` in `evals/topics/*.toml` now holds five intermediate statements per topic that a
correct derivation should contain. They were drafted by Claude, independently of the Nemotron
models that build the derivations, and have not been reviewed by a person. The Judge agent
matches each against the graph's nodes.

| Suite | Coverage (mean) | Per topic |
|---|---|---|
| dev (8) | 0.45 | backprop 1.0, logistic regression 0.8, softmax 0.6, OLS 0.4, PCA 0.4, Bellman 0.2, KL 0.2, bias-variance 0.0 |
| held-out (4) | 0.70 | ELBO 1.0, attention scaling 1.0, policy gradient 0.8, pendulum 0.0 |

**Reading it.** Chains of calculus steps are covered well. Topics that need one specific proof
idea (the three-way split of the error for bias-variance, log t <= t - 1 for KL) are derived by a
different or shallower route. The pendulum graph has two claims and skips the force analysis.
A derivation can be valid and still score low here, so this measures agreement with one expected
route, not correctness.

## Lessons, review and teach-back (2026-11-16)

Added after the eval suites above; measured on a small scale only.

- **Fast path.** A one-call outline replaces step-by-step decomposition for topics requested in
  the app. Three such topics verified 11 of 17 claims (0.65), against 52 of 74 (0.70) on the dev
  suite built the slow way. Three topics is an anecdote, not a comparison.
- **Lesson time.** With hidden reasoning switched off for the writing agents, each lesson part
  takes 20 to 85 seconds on the free model; before that change the same parts took up to 317.
- **Typesetting.** The derivation writer ignored the LaTeX instruction in every run, with and
  without reasoning, with a reminder and with a worked example (0 LaTeX spans each time). A second
  pass that sends only plain-text strings through a typesetter fixed it (0 leftovers of 126 to 228).
- **Reviewer.** A second agent reads each finished lesson. On the cross-entropy lesson it found a
  real sign error (a sum stated as -KL that equals +KL). On the MLE lesson it found nothing.
  Its precision and recall are not measured: there is no set of lessons with known errors.
- **Teach-back grading.** On the real model, a sound explanation of MLE was scored 5 of 7 key
  points and a deliberately wrong one 0 of 7, with each error named. Two probes.

`lepenseur lesson-eval` prints the stored numbers per lesson.

## Change 4: lessons had arithmetic errors; a reviewer finds them and a fixer corrects them (2026-11-16)

**Eval:** `lepenseur lesson-eval` over the 15 stored lessons (12 eval topics, 3 requested in the app).

**Before.** Lessons were written by three agents with hidden reasoning switched off (that is what
made them fast) and shown as written. A reviewer agent was added and run over every lesson.

| | Value |
|---|---|
| Lessons reviewed | 15 |
| Lessons with at least one flagged error | 11 |
| Findings | 23 (1.53 per lesson) |

**What the findings were.** Mostly arithmetic in worked examples and practice answers: a softmax
probability (0.659 for 0.665), a matrix product, a gradient off by a factor of ten, a covariance
example computed on data that was called centred and was not, a sign on a KL term, a reversed
support condition. Five findings were checked by hand and all five were correct. The reviewer's
false-alarm rate on the other 18 is not measured.

**Change.** After the review, a fixer agent rewrites each flagged passage, together with the
other text of the same item (so that a corrected answer and its working agree). The lesson shows
what was wrong and that it was corrected. A finding whose quote cannot be matched to a passage
stays a visible flag.

**After:** 21 of 23 findings applied. The two that were not applied remain as flags on the KL and
policy-gradient lessons.

**Caveats.** A correction is another model output and is not checked. The first version of the
fixer corrected an answer and left the working beside it with the old numbers; that is why it now
receives the whole item. There is no set of lessons with planted errors, so neither the
reviewer's recall nor the fixer's accuracy has a number. Typeset rate is 0.97 on average and 0.85
on three lessons.

## Change 5: the knowledge graph and its scoper (2026-11-23)

The product changed shape: a user's graph starts empty, each request becomes a concept, concepts
are linked, and the domain is closed to AI and mathematics. Two agents were added, the scoper (is
this in scope, what is it called, which area, what does it need, is it a concept we already hold)
and the linker (how does a new concept connect to existing ones).

**Eval:** `lepenseur scope-eval` on `evals/scope_prompts.toml`: 41 requests written before the
scoper was run (27 in scope across 20 areas, 14 out of scope including two prompt-injection
attempts, a code request, a translation request and a summarise-this-link request), 3 groups of
paraphrases that must meet at one concept, and 3 pairs of neighbours that must stay apart.

| | Reasoning on | Reasoning off (shipped) |
|---|---|---|
| In scope, accepted | 27 of 27 | 27 of 27 |
| Out of scope, refused | 14 of 14 | 14 of 14 |
| Area in the defensible set | 27 of 27 | 27 of 27 |
| Paraphrases merged | 3 of 3 | 3 of 3 |
| Neighbours kept apart | 3 of 3 | 3 of 3 |
| Scoping time, mean | 8.1 s | 4.9 s |

**Change.** Switching the scoper's hidden reasoning off cut the mean from 8.1 to 4.9 seconds with
no change on any measure. The 8.1 s run shared the provider with other jobs, so the gap is partly
load; the accuracy comparison is unaffected.

**Caveats.** Perfect scores on 41 requests that the same author wrote say the scoper handles the
cases that author thought of. The set has no borderline requests (physics, economics, "machine
learning for stock prediction") because the product rule for them is a judgement; those are where
disagreement will be. Area labels are scored against a set of defensible areas, not one answer.

**Backfill.** `lepenseur concepts-backfill` gave the 15 finished lessons a place in the graph: 14
became concepts (the pendulum lesson was left out as physics, which the scoper refused), producing
about 110 stub neighbours and 142 connections, 7 of them from the linker. Of 8 linker runs in the
first batch, the linker added between 0 and 3 connections each.

**End to end on the real model.** A new account asked "What is a Markov chain?": scoped in about
15 s (3 to 8 s in isolation), the node and 9 neighbours across 4 areas appeared, the lesson
opened with the first section ready in about a minute. Picking a neighbour ("Random variable")
from the lesson page scoped it, built it, and connected it to two lessons that already existed
("Central limit theorem", "Maximum likelihood estimation") without being asked to. A request for
an existing concept ("What is a Markov chain?" from a second account) opened in 1.5 s with no
lesson written.

## Test suite speed (2026-11-23)

The build tests launched a Python subprocess for every verification script, and each subprocess
imported SymPy again: about a second a script, hundreds of scripts. Tests other than the sandbox's
own now run scripts in-process through the same refuse/run/report contract (`tests/conftest.py`);
`test_sandbox.py` and `test_harness.py` still use the real sandbox. 152 s to 35 s, same 87 tests.
