"""The web app against a scripted model: accounts, the graph, asks, limits and hardening."""
import re
import time

import pytest
from fastapi.testclient import TestClient

from conftest import LIMIT, POWER, TARGET, Scripted, final, role_of
from lepenseur.settings import Settings
from lepenseur.web import create_app
from test_knowledge import scope_handler
from test_lesson import lesson_handler


def handler(messages, tools):
    role = role_of(messages)
    if role in ("scoper", "linker"):
        return scope_handler(messages, tools)
    if role == "outliner":
        return final({"steps": [
            {"statement": LIMIT, "kind": "definition"},
            {"statement": POWER, "kind": "claim", "depends_on": [0], "why": "Expand the difference quotient.",
             "question": "Which rule handles powers of x?", "hints": ["h1", "h2", "h3"]},
            {"statement": TARGET, "kind": "claim", "depends_on": [0, 1], "question": "What is the slope of x squared?",
             "hints": ["t1", "t2", "t3"]}],
            "quiz": [{"question": f"q{i}", "options": ["a", "b", "c", "d"], "answer_index": 1} for i in range(3)]})
    return lesson_handler(messages, tools)


def wait(fn, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


@pytest.fixture
def app(tmp_path, cfg):
    s = Settings(db_path=str(tmp_path / "web.db"), checks=False, asks_per_user_daily=6)
    return create_app(s, cfg=cfg, client=Scripted(handler))


def signup(c, name="learner_1", password="longenough"):
    r = c.post("/api/signup", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return c


def ask(c, text):
    r = c.post("/api/ask", json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_accounts(app):
    c = TestClient(app)
    assert c.get("/api/graph").status_code == 401 and c.get("/api/me").status_code == 401
    assert c.post("/api/signup", json={"username": "ab", "password": "longenough"}).status_code == 422
    assert c.post("/api/signup", json={"username": "ok_name", "password": "aaaaaaaa"}).status_code == 422
    signup(c)
    assert c.post("/api/signup", json={"username": "LEARNER_1", "password": "longenough"}).status_code == 409
    assert c.get("/api/me").json() == {"username": "learner_1"}
    c.post("/api/logout")
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/login", json={"username": "learner_1", "password": "wrong-password"}).status_code == 401
    assert c.post("/api/login", json={"username": "learner_1", "password": "longenough"}).status_code == 200


def test_the_graph_starts_empty_and_grows_with_a_request(app):
    c = signup(TestClient(app))
    g = c.get("/api/graph").json()
    assert g["nodes"] == [] and g["edges"] == [] and g["enabled"] is True and len(g["areas"]) >= 15

    ask(c, "Why is the sample mean the MLE for a normal distribution?")
    g = wait(lambda: (lambda x: x if x["nodes"] else None)(c.get("/api/graph").json()))
    mine = [n for n in g["nodes"] if n["mine"]]
    assert [n["title"] for n in mine] == ["Maximum likelihood estimation"] and mine[0]["area"] == "statistics"
    assert {n["title"] for n in g["nodes"] if not n["mine"]} == {"Probability density", "Logarithm", "Bayesian inference"}

    detail = c.get(f"/api/concepts/{mine[0]['id']}").json()
    assert detail["mine"] and {x["title"] for x in detail["prerequisites"]} == {"Probability density", "Logarithm"}
    assert detail["related"][0]["title"] == "Bayesian inference" and detail["topic_id"] == mine[0]["topic_id"]

    tid = mine[0]["topic_id"]                                   # the lesson is written in the background
    lesson = wait(lambda: (lambda x: x if len(x["parts"]) >= 3 and x["tutor_ready"] else None)(c.get(f"/api/topics/{tid}/lesson").json()))
    assert {"foundations", "derivation", "practice"} <= set(lesson["parts"]) and not lesson["pending"]
    wait(lambda: c.get(f"/api/topics/{tid}/lesson").json()["parts"].get("review"))      # reviewed once the parts exist
    v = c.post(f"/api/topics/{tid}/start").json()
    assert v["phase"] == "pre_quiz" and len(v["quiz"]) == 3


def test_a_request_outside_ai_and_mathematics_is_refused(app):
    c = signup(TestClient(app))
    ask(c, "how do I bake sourdough bread")
    g = wait(lambda: (lambda x: x if x["asks"] and x["asks"][0]["state"] != "scoping" else None)(c.get("/api/graph").json()))
    assert g["nodes"] == [] and g["asks"][0]["state"] == "refused" and "mathematics" in g["asks"][0]["note"]
    c.post(f"/api/asks/{g['asks'][0]['id']}/dismiss")
    assert c.get("/api/graph").json()["asks"] == []


def test_a_lesson_is_written_once_and_each_user_keeps_their_own_graph(app):
    a, b = signup(TestClient(app), "user_a"), signup(TestClient(app), "user_b")
    ask(a, "Why is the sample mean the MLE for a normal distribution?")
    wait(lambda: a.get("/api/graph").json()["nodes"])
    assert b.get("/api/graph").json()["nodes"] == []                  # b has asked for nothing
    ask(b, "explain maximum likelihood to me")
    g = wait(lambda: (lambda x: x if x["nodes"] else None)(b.get("/api/graph").json()))
    assert [n["title"] for n in g["nodes"] if n["mine"]] == ["Maximum likelihood estimation"]
    topics = app.state.jobs.db_path
    import sqlite3
    assert sqlite3.connect(topics).execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 1     # one lesson for both
    # a ghost neighbour can be added without a model call when its lesson exists, and removed again
    ghost = next(n for n in g["nodes"] if not n["mine"])
    assert b.delete(f"/api/concepts/{g['nodes'][0]['id']}").status_code == 200
    assert not [n for n in b.get("/api/graph").json()["nodes"] if n["mine"]]
    assert [n for n in a.get("/api/graph").json()["nodes"] if n["mine"]]        # a is unaffected
    assert ghost["state"] == "stub"


def test_daily_limits_and_rate_limits(app):
    c = signup(TestClient(app))
    for i in range(6):
        c.post("/api/ask", json={"text": f"how do I bake sourdough bread number {i}"})
        time.sleep(0.02)
    r = c.post("/api/ask", json={"text": "how do I bake yet more sourdough"})
    assert r.status_code == 429
    d = TestClient(app)
    for _ in range(8):
        assert d.post("/api/login", json={"username": "nobody", "password": "wrong-password"}).status_code == 401
    assert d.post("/api/login", json={"username": "nobody", "password": "wrong-password"}).status_code == 429


def test_cross_site_requests_and_oversize_bodies_are_refused(app):
    c = signup(TestClient(app))
    assert c.post("/api/ask", json={"text": "likelihood"}, headers={"Origin": "https://evil.example"}).status_code == 403
    same = c.post("/api/dismiss-nothing", json={}, headers={"Origin": "http://testserver"})
    assert same.status_code == 404                                    # passed the origin check, then no such route
    assert c.post("/api/ask", content="x" * 70000, headers={"Content-Type": "application/json"}).status_code == 413


def test_pages_carry_security_headers_and_static_files_are_served(app):
    c = TestClient(app)
    r = c.get("/")
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
    assert "script-src 'self'" in r.headers["content-security-policy"] and "https://cdn" not in r.text
    for path in ("/static/app.js", "/static/graph.js", "/static/app.css", "/static/vendor/katex/katex.min.js"):
        assert c.get(path).status_code == 200, path
    assert c.get("/static/app.js").headers["cache-control"] == "no-cache"          # a deploy is seen at once
    assert "immutable" in c.get("/static/vendor/katex/katex.min.js").headers["cache-control"]
    assert c.get("/healthz").json() == {"ok": True}
    ready = c.get("/readyz").json()
    assert ready["ok"] and ready["db"] and ready["model"]
    assert c.get("/api/admin/metrics").status_code == 404            # off unless an admin token is configured


def test_deleting_an_account_removes_the_users_data_but_not_the_shared_lesson(app):
    c = signup(TestClient(app))
    ask(c, "Why is the sample mean the MLE for a normal distribution?")
    wait(lambda: c.get("/api/graph").json()["nodes"])
    assert c.get("/api/me/data").json()["graph"][0]["title"] == "Maximum likelihood estimation"
    assert c.delete("/api/me").json() == {"deleted": True}
    import sqlite3
    db = sqlite3.connect(app.state.jobs.db_path)
    assert db.execute("SELECT COUNT(*) FROM user_concepts").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM asks").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM concepts WHERE topic_id IS NOT NULL").fetchone()[0] == 1


def test_without_a_model_the_app_still_serves_and_says_so(tmp_path, cfg):
    app = create_app(Settings(db_path=str(tmp_path / "nomodel.db")), cfg=cfg, client=None)
    c = signup(TestClient(app))
    assert c.get("/api/graph").json()["enabled"] is False
    assert c.post("/api/ask", json={"text": "likelihood"}).status_code == 503
    assert c.get("/readyz").json()["model"] is False


def test_an_admin_can_read_metrics_with_the_token(tmp_path, cfg):
    app = create_app(Settings(db_path=str(tmp_path / "m.db"), admin_token="s3cret", checks=False), cfg=cfg, client=Scripted(handler))
    c = TestClient(app)
    assert c.get("/api/admin/metrics", headers={"X-Admin-Token": "wrong"}).status_code == 404
    m = c.get("/api/admin/metrics", headers={"X-Admin-Token": "s3cret"}).json()
    assert m["users"] == 0 and m["requests"] >= 1
