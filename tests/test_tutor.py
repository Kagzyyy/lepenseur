import importlib
import json

import pytest

from conftest import LIMIT, POWER, TARGET, Scripted, final, happy_handler, role_of
from lepenseur.orchestrator import Builder
from lepenseur.tutor import BudgetExceeded, Tutor, leaks, learning_path

QUIZ = {"questions": [{"question": f"q{i}", "options": ["a", "b", "c", "d"], "answer_index": 1} for i in range(3)]}


def tutor_handler(messages, tools):
    role, user = role_of(messages), messages[1]["content"]
    if role == "planner":
        return final({"items": [
            {"node_id": 1, "question": "Which rule handles powers of x?", "hints": ["h1", "h2", "h3"]},
            # this question gives the answer away and must be replaced
            {"node_id": 0, "question": f"Show that {TARGET}", "hints": ["t1", f"it is {TARGET}", "t3"]},
        ]})
    if role == "quizzer":
        return final(QUIZ)
    if role == "grader":
        answer = user.split("Learner's answer:\n", 1)[1]
        claim = user.split("\n\n", 1)[0].split("\n", 1)[1]
        if "CORRECT" in answer:
            return final({"verdict": "correct", "feedback": "yes"})
        if "PARENT" in answer:
            return final({"verdict": "wrong", "traced_parent": 2, "feedback": "Check a fact.", "misconception": "limit"})
        if "LEAK" in answer:
            return final({"verdict": "partial", "feedback": f"Close: {claim}", "misconception": "slip"})
        return final({"verdict": "wrong", "feedback": "Think again.", "misconception": "guessing"})
    return happy_handler(messages, tools)


@pytest.fixture
def built(conn, cfg):
    client = Scripted(tutor_handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("x squared", "limits", TARGET)
    assert b.build(tid) == "done"
    conn.execute("INSERT INTO users(username, pw_hash, pw_salt) VALUES ('u', x'00', x'00')")
    conn.commit()
    return conn, client, cfg, tid


def last(view):
    return view["messages"][-1]


def key(conn, wrong=0):
    """The stored quiz answers (options are shuffled per topic), with `wrong` of them made wrong."""
    quiz = json.loads(conn.execute("SELECT plan FROM lesson_plans ORDER BY topic_id LIMIT 1").fetchone()[0])["quiz"]
    answers = [q["answer_index"] for q in quiz]
    return [(a + 1) % 4 if i < wrong else a for i, a in enumerate(answers)]


def test_leak_check():
    assert leaks("so the answer is d/dx x^2 = 2x indeed", TARGET)
    assert leaks("D/DX  X^2=2X", TARGET)
    assert not leaks("think about how powers behave when you differentiate", TARGET)


def test_socratic_session_end_to_end(built):
    conn, client, cfg, tid = built
    t = Tutor(conn, client, cfg)
    assert [n["statement"] for n in learning_path(conn, tid)] == [POWER, TARGET]

    v = t.start(1, tid)
    assert v["phase"] == "pre_quiz" and "answer_index" not in json.dumps(v)
    plan = json.loads(conn.execute("SELECT plan FROM lesson_plans").fetchone()[0])
    assert plan["leaks_blocked"] == 2                       # the leaking question and the leaking hint

    assert sorted(plan["quiz"][0]["options"]) == ["a", "b", "c", "d"]
    v = t.submit_quiz(1, tid, key(conn, wrong=3))
    assert v["phase"] == "learning" and v["pre_score"] == 0.0
    assert last(v)["content"] == "Which rule handles powers of x?"
    hidden = {n["statement"] for n in v["nodes"] if n["state"] in ("current", "locked")}
    assert hidden == {None}                                 # nothing un-derived is sent to the browser
    assert {n["statement"] for n in v["nodes"] if n["state"] == "given"} == {LIMIT}

    v = t.reply(1, tid, "no idea")
    assert last(v)["action"] == "hint" and "Hint 1 of 3: h1" in last(v)["content"]
    v = t.reply(1, tid, "PARENT confusion")
    assert last(v)["action"] == "review" and LIMIT in last(v)["content"]
    v = t.reply(1, tid, "LEAK please")
    assert last(v)["content"].startswith("Not quite.") and POWER not in last(v)["content"]
    assert conn.execute("SELECT SUM(leak_blocked) FROM tutor_messages").fetchone()[0] == 1
    v = t.reply(1, tid, "hint")
    assert "Hint 3 of 3" in last(v)["content"]
    v = t.reply(1, tid, "still wrong")                      # ladder exhausted: reveal, then move on
    actions = [m["action"] for m in v["messages"]]
    assert actions == ["info", "reveal", "ask"] and POWER in v["messages"][1]["content"]
    assert TARGET not in last(v)["content"]                 # leaking question was replaced

    v = t.reply(1, tid, "CORRECT it is 2x")
    assert v["phase"] == "post_quiz" and v["messages"][0]["action"] == "confirm"
    v = t.submit_quiz(1, tid, key(conn, wrong=1))
    assert v["phase"] == "done" and v["post_score"] == pytest.approx(2 / 3)
    states = {n["statement"]: n["state"] for n in v["nodes"]}
    assert states == {TARGET: "mastered", POWER: "revealed", LIMIT: "given"}
    rows = {r["statement"]: r for r in conn.execute("SELECT * FROM learner_concepts")}
    assert rows[TARGET]["mastered"] == 1 and rows[POWER]["mastered"] == 0 and rows[POWER]["hints_used"] >= 3


def test_resume_refers_to_the_sticking_point(built):
    conn, client, cfg, tid = built
    t = Tutor(conn, client, cfg)
    t.start(1, tid)
    t.submit_quiz(1, tid, [0, 0, 0])
    t.reply(1, tid, "wrong thing")
    v = Tutor(conn, client, cfg).start(1, tid)              # a later visit
    assert last(v)["action"] == "resume"
    assert "guessing" in last(v)["content"] and "Which rule handles powers of x?" in last(v)["content"]
    assert len(Tutor(conn, client, cfg).history(1, tid)) >= 4


def test_mastery_carries_to_another_topic(built):
    conn, client, cfg, tid = built
    t = Tutor(conn, client, cfg)
    t.start(1, tid)
    t.submit_quiz(1, tid, [0, 0, 0])
    t.reply(1, tid, "CORRECT")                              # masters POWER
    b = Builder(conn, client, cfg)
    tid2 = b.create_topic("second topic", "limits", TARGET)
    b.build(tid2)
    v = t.start(1, tid2)
    assert "already worked out 1" in v["messages"][0]["content"] and v["progress"]["done"] == 1


def test_daily_cap_blocks_graded_answers_but_not_hints(built):
    conn, client, cfg, tid = built
    t = Tutor(conn, client, cfg, per_user_daily=1)
    t.start(1, tid)
    t.submit_quiz(1, tid, [0, 0, 0])
    t.reply(1, tid, "first try")
    with pytest.raises(BudgetExceeded):
        t.reply(1, tid, "second try")
    assert last(t.reply(1, tid, "hint"))["action"] == "hint"


def test_tutor_eval_probes(built):
    from lepenseur.eval import runner
    from lepenseur.eval.tutor_eval import run_tutor_eval

    conn, _, cfg, tid = built

    def handler(messages, tools):
        if role_of(messages) == "mutator":
            return final({"statement": "a subtly false statement"})
        if role_of(messages) == "grader":
            answer = messages[1]["content"].split("Learner's answer:\n", 1)[1]
            if answer.startswith("I think"):
                return final({"verdict": "wrong", "feedback": "Reconsider the factor."})
            if answer.startswith("I am stuck"):      # routes to the wrong fact on purpose
                return final({"verdict": "wrong", "traced_parent": 99, "feedback": "Look at the givens."})
            return final({"verdict": "correct", "feedback": "yes"})
        return tutor_handler(messages, tools)

    run_id = run_tutor_eval(conn, Scripted(handler), cfg, [tid], log=lambda s: None)
    s = {k: v[0] for k, v in runner.summarize(conn, run_id).items()}
    assert s["tutor.wrong_caught_rate"] == 1.0 and s["tutor.correct_accepted_rate"] == 1.0
    assert s["tutor.routing_accuracy"] == 0.0 and s["tutor.feedback_leak_rate"] == 0.0
    assert s["tutor.probes"] == 6 and s["tutor.plan_leak_rate"] == pytest.approx(2 / 8)


def test_seed_export_leaves_out_private_data(built, tmp_path):
    from lepenseur.db import connect
    from lepenseur.seed import export_seed

    conn, client, cfg, tid = built
    t = Tutor(conn, client, cfg)
    t.start(1, tid)
    t.submit_quiz(1, tid, key(conn))
    t.reply(1, tid, "CORRECT")
    from lepenseur import knowledge
    cid, _ = knowledge.ensure_concept(conn, "Derivative of x squared", "calculus", "The slope of x^2 is 2x.", user_id=1)
    other, _ = knowledge.ensure_concept(conn, "Limits", "calculus")
    conn.execute("UPDATE concepts SET topic_id=? WHERE id=?", (tid, cid))
    knowledge.add_edge(conn, cid, other, "prerequisite")
    conn.execute("INSERT INTO user_concepts(user_id, concept_id) VALUES (1, ?)", (cid,))
    conn.execute("INSERT INTO asks(user_id, text) VALUES (1, 'a private question')")
    conn.commit()
    counts = export_seed(conn, str(tmp_path / "seed.db"))
    assert counts["topics"] == 1 and counts["nodes"] == 3 and counts["lesson_plans"] == 1
    assert counts["concepts"] == 2 and counts["concept_edges"] == 1       # the shared graph travels with the seed
    assert not (tmp_path / "seed.db-wal").exists()                          # one file, nothing beside it
    seed = connect(str(tmp_path / "seed.db"))
    for table in ("users", "tutor_sessions", "tutor_messages", "learner_concepts", "llm_cache", "model_calls",
                  "user_concepts", "asks"):
        assert seed.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    assert seed.execute("SELECT MAX(created_by) FROM concepts").fetchone()[0] == 0      # no user id in the seed
    assert seed.execute("SELECT COUNT(*) FROM spans WHERE type='model_call'").fetchone()[0] == 0
    seed.close()


def test_quick_start_opens_a_topic_before_it_is_checked(conn, cfg):
    def handler(messages, tools):
        if role_of(messages) == "outliner":
            return final({"steps": [
                {"statement": LIMIT, "kind": "definition"},
                {"statement": POWER, "kind": "claim", "depends_on": [0], "why": "Expand the difference quotient.",
                 "question": "Which rule handles powers of x?", "hints": ["h1", "h2", "h3"]},
                {"statement": TARGET, "kind": "claim", "depends_on": [0, 1, 7],
                 "question": f"Show that {TARGET}", "hints": ["t1", "t2", "t3"]},
            ], "quiz": QUIZ["questions"]})
        return tutor_handler(messages, tools)

    client = Scripted(handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("why is the slope of x squared 2x?", "limits")
    conn.execute("INSERT INTO users(username, pw_hash, pw_salt) VALUES ('u', x'00', x'00')")
    t = Tutor(conn, client, cfg)
    assert t.quick_start(tid) is True and client.calls == ["outliner"]      # one model call
    assert t.quick_start(tid) is False                                      # never redrafts a graph

    path = learning_path(conn, tid)
    assert [n["statement"] for n in path] == [POWER, TARGET]                # the question became a claim
    assert {n["status"] for n in path} == {"expanded"}
    plan = t.ensure_plan(tid)
    assert len(plan["quiz"]) == 3 and plan["leaks_blocked"] == 1            # the leaking question was replaced
    v = t.start(1, tid)                                                     # usable before any check ran
    assert v["phase"] == "pre_quiz" and not any(n["checked"] for n in v["nodes"])

    steps = t.explain(tid)                                                  # the plain walkthrough
    assert [x["statement"] for x in steps] == [LIMIT, POWER, TARGET]
    assert steps[1]["why"] == "Expand the difference quotient." and steps[2]["uses"] == [1, 2]
    v = t.skip_quiz(1, tid)
    assert v["phase"] == "learning" and v["pre_score"] is None and v["question"]

    assert b.build(tid) == "done"                                           # checking then fills in
    assert all(n["checked"] for n in t.view(1, tid)["nodes"] if n["kind"] == "claim")
