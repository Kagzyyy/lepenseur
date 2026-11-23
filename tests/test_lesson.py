"""The written lesson: three independent parts and a graded teach-back."""
import pytest

from conftest import TARGET, Scripted, final, role_of
from lepenseur.orchestrator import Builder
from lepenseur.tutor import Tutor
from test_tutor import tutor_handler

FOUNDATIONS = {
    "what_it_is": "a slope", "scope": "one variable", "why_it_exists": "rates of change", "without_it": "no speed",
    "building_blocks": [{"name": "slope", "plain": "rise over run", "example": "2 up, 1 across"}],
    "principles": [{"statement": "limits exist", "kind": "assumption", "why": "smooth curve", "when_it_fails": "corners"}],
    "how_they_connect": "slope then limit",
}
PRACTICE = {
    "problems": [{"question": f"q{i}", "hint": "h", "answer": "a", "why": "w"} for i in range(4)],
    "limitations": [{"limit": "corners", "instead": "one-sided slopes"}],
    "related": [{"concept": "integral", "relation": "undoes it"}],
    "teach_back": "Explain it from scratch.", "key_points": ["what a slope is", "the limit", "the power rule"],
}


def lesson_handler(messages, tools):
    role, user = role_of(messages), messages[1]["content"]
    if role == "teacher_foundations":
        return final(FOUNDATIONS)
    if role == "teacher_derivation":
        assert "(claim) " + TARGET in user and "uses:" in user          # it is given the real steps
        return final({"steps": [{"id": 0, "explain": "the slope of x^2 is 2x", "why": "no maths here"}],
                      "mental_model": "m", "worked_example": "x"})
        return final({"steps": [{"id": 0, "explain": "e", "why": "w"}], "mental_model": "m", "worked_example": "x"})
    if role == "teacher_practice":
        return final(PRACTICE)
    if role == "typesetter":
        return final({"items": [{"id": 0, "text": "$\\frac{d}{dx} x^2 = 2x$"}, {"id": 99, "text": "not a step"},
                                {"id": 1, "text": "x" * 500}]})          # unknown id and a runaway rewrite
    if role == "reviewer":
        assert "SECTION 6" in user and "SECTION 8" in user and "statement: " in user   # it reads the whole lesson
        return final({"issues": [
            {"section": 1, "quote": "a slope", "problem": "too vague", "fix": "say what the slope is of"},
            {"section": 8, "quote": "this sentence is nowhere in the lesson", "problem": "p", "fix": "f"}]})
    if role == "fixer":
        assert "TEXT: a slope" in user and "SHOULD SAY: say what the slope is of" in user
        return final({"items": [{"id": 0, "text": "the slope of a curve at a point"}]})
    if role == "teachback_grader":
        return final({"covered": [0, 2, 9], "feedback": "Good start.", "revisit": "the limit"})
    return tutor_handler(messages, tools)


def test_lesson_parts_and_teach_back(conn, cfg):
    client = Scripted(lesson_handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("x squared", "", TARGET)
    assert b.build(tid) == "done"
    conn.execute("INSERT INTO users(username, pw_hash, pw_salt) VALUES ('u', x'00', x'00')")
    t = Tutor(conn, client, cfg)

    with pytest.raises(ValueError):                 # nothing to grade against yet
        t.teach_back(1, tid, "my explanation")
    for part in ("foundations", "derivation", "practice"):
        assert t.write_lesson_part(tid, part) is True
    calls = len(client.calls)
    assert t.write_lesson_part(tid, "practice") is True and len(client.calls) == calls   # written once
    lesson = t.lesson(tid)
    assert set(lesson) == {"foundations", "derivation", "practice"}
    assert lesson["foundations"]["principles"][0]["kind"] == "assumption"
    assert len(lesson["practice"]["problems"]) == 4
    # the writer used plain-text maths in one string; only that string went through the typesetter
    assert lesson["derivation"]["steps"][0] == {"id": 0, "explain": "$\\frac{d}{dx} x^2 = 2x$",
                                                "why": "no maths here", "assumption": ""}

    # a second agent reviews the finished lesson; its findings are stored beside it
    assert t.write_lesson_part(tid, "review") is True
    after_review = t.lesson(tid)
    found, lost = after_review["review"]["issues"]
    assert found["applied"] is True and after_review["foundations"]["what_it_is"] == "the slope of a curve at a point"
    assert lost["applied"] is False                    # its quote matched nothing, so it stays a visible flag
    assert t.apply_review(tid) == 0                    # nothing is corrected twice

    # the tutor's stored questions are typeset once, and its answers are untouched
    before = t.ensure_plan(tid)
    assert not t.plan_is_typeset(tid) and t.write_lesson_part(tid, "plan") is True and t.plan_is_typeset(tid)
    after = t.ensure_plan(tid)
    assert [q["answer_index"] for q in after["quiz"]] == [q["answer_index"] for q in before["quiz"]]
    assert after["items"].keys() == before["items"].keys()

    # typesetting changes what is displayed, never what is checked or graded
    assert t.write_lesson_part(tid, "notation") is True
    assert t.typeset(tid) == {0: "$\\frac{d}{dx} x^2 = 2x$"}
    shown = {s["id"]: s["statement"] for s in t.explain(tid)}
    assert shown[0] == "$\\frac{d}{dx} x^2 = 2x$" and shown[1] != "x" * 500
    assert {s["id"]: s["statement"] for s in t.explain(tid, plain=True)}[0] == TARGET
    assert b.conn.execute("SELECT statement FROM nodes WHERE topic_id=? ORDER BY id", (tid,)).fetchone()[0] == TARGET

    g = t.teach_back(1, tid, "A slope is rise over run, and the power rule gives 2x.")
    assert g["covered"] == [0, 2] and g["missing"] == [1] and g["revisit"] == "the limit"


def test_unusable_lesson_reply_is_not_stored(conn, cfg):
    def handler(messages, tools):
        if role_of(messages) == "teacher_foundations":
            return final({"what_it_is": "only this"})                      # fails the schema, twice
        return tutor_handler(messages, tools)

    client = Scripted(handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("x squared", "", TARGET)
    assert b.build(tid) == "done"
    t = Tutor(conn, client, cfg)
    assert t.write_lesson_part(tid, "foundations") is False and t.lesson(tid) == {}
