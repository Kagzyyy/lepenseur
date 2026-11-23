from conftest import GOOD_SCRIPT, LIMIT, POWER, TARGET, Scripted, call, final, happy_handler, role_of
from lepenseur import graph
from lepenseur.eval import runner
from lepenseur.eval.metrics import topic_metrics
from lepenseur.orchestrator import Builder


def statuses(conn, topic_id):
    return {n["statement"]: n["status"] for n in graph.nodes(conn, topic_id)}


def test_full_build(conn, cfg):
    b = Builder(conn, Scripted(happy_handler), cfg)
    tid = b.create_topic("derivative of x squared", "limits", TARGET)
    assert b.build(tid) == "done"
    assert statuses(conn, tid) == {TARGET: "verified", POWER: "verified", LIMIT: "root"}
    # the definition was proposed twice (different case) and merged into one node
    assert len(graph.nodes(conn, tid)) == 3
    assert conn.execute("SELECT status FROM topics WHERE id=?", (tid,)).fetchone()[0] == "built"

    m = topic_metrics(conn, tid)
    assert m["verified_rate"] == 1.0 and m["tier1_rate"] == 1.0 and m["grounded_rate"] == 1.0
    assert m["build_completion"] == 1.0 and m["failures_total"] == 0
    assert m["tokens_paid"] == m["tokens_total"] > 0


def test_deriver_sees_only_parents(conn, cfg):
    seen = {}

    def handler(messages, tools):
        if role_of(messages) == "deriver" and f"Claim:\n{POWER}" in messages[1]["content"]:
            seen["prompt"] = messages[1]["content"]
        return happy_handler(messages, tools)

    b = Builder(conn, Scripted(handler), cfg)
    b.build(b.create_topic("t", "", TARGET))
    assert LIMIT.upper() not in seen["prompt"] and LIMIT in seen["prompt"]
    assert TARGET not in seen["prompt"]


def test_interrupted_build_resumes_without_redoing_work(conn, cfg):
    b = Builder(conn, Scripted(happy_handler, fail_after=6), cfg)
    tid = b.create_topic("t", "", TARGET)
    assert b.build(tid) == "provider_error"
    before = statuses(conn, tid)
    assert before[POWER] == "verified" and before[TARGET] != "verified"

    client = Scripted(happy_handler)
    assert Builder(conn, client, cfg).build(tid) == "done"
    assert statuses(conn, tid)[TARGET] == "verified"
    assert "decomposer" not in client.calls          # expansion was not repeated
    per_node = conn.execute("SELECT COUNT(*) FROM verifications GROUP BY node_id").fetchall()
    assert all(r[0] == 1 for r in per_node)          # nothing verified twice


def test_failing_check_is_repaired_then_failed(conn, cfg):
    def handler(messages, tools):
        if role_of(messages) == "verifier" and messages[-1]["role"] != "tool":
            return call("run_python", {"code": "assert 1 == 2"})
        return happy_handler(messages, tools)

    client = Scripted(handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("t", "", TARGET)
    assert b.build(tid) == "done"
    st = statuses(conn, tid)
    assert st[POWER] == "failed" and st[TARGET] == "failed"
    assert client.calls.count("critic") == 0          # a failed check never reaches the critic
    cats = [r[0] for r in conn.execute("SELECT category FROM failures")]
    assert cats.count("check_failed") == 4            # 2 nodes x (first try + 1 repair)
    m = topic_metrics(conn, tid)
    assert m["verified_rate"] == 0.0 and m["build_completion"] == 0.0


def test_critic_rejection_and_unbacked_script_claim(conn, cfg):
    def strict(messages, tools):
        if role_of(messages) == "critic":
            return final({"uses_only_parents": True, "check_tests_claim": False, "reason": "trivial"})
        return happy_handler(messages, tools)

    b = Builder(conn, Scripted(strict), cfg)
    tid = b.create_topic("t", "", TARGET)
    b.build(tid)
    assert statuses(conn, tid)[POWER] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM failures WHERE category='vacuous_check'").fetchone()[0] > 0

    def liar(messages, tools):  # claims a script check without running one
        if role_of(messages) == "verifier":
            return final({"kind": "symbolic", "explanation": "trust me"})
        return happy_handler(messages, tools)

    tid2 = b.__class__(conn, Scripted(liar), cfg).create_topic("t2", "", TARGET)
    Builder(conn, Scripted(liar), cfg).build(tid2)
    assert statuses(conn, tid2)[TARGET] == "failed"


def test_citation_must_quote_a_fetched_source(conn, cfg, monkeypatch):
    from lepenseur.tools import sources
    monkeypatch.setattr(sources, "fetch", lambda title: ("https://example.org/a", "The power rule states d/dx x^n = n x^(n-1)."))

    def handler(passage):
        def h(messages, tools):
            if role_of(messages) == "verifier":
                if messages[-1]["role"] == "tool":
                    return final({"kind": "citation", "url": "https://example.org/a", "passage": passage})
                return call("fetch_source", {"title": "Power rule"})
            return happy_handler(messages, tools)
        return h

    b = Builder(conn, Scripted(handler("power rule states d/dx  x^n = n x^(n-1)")), cfg)
    tid = b.create_topic("t", "", TARGET)
    b.build(tid)
    assert statuses(conn, tid)[POWER] == "verified"
    assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 2
    assert topic_metrics(conn, tid)["tier1_rate"] == 0.0

    b2 = Builder(conn, Scripted(handler("a sentence the source never says")), cfg)
    tid2 = b2.create_topic("t2", "", TARGET)
    b2.build(tid2)
    assert statuses(conn, tid2)[POWER] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM failures WHERE category='unsupported_citation'").fetchone()[0] > 0


def test_eval_suite_with_mutations_and_diff(conn, cfg, tmp_path):
    (tmp_path / "a.toml").write_text(
        f'title = "x squared"\nsuite = "dev"\ntarget = "{TARGET}"\nknowledge = "limits"\n'
        f'key_claims = ["{POWER}", "something the graph lacks"]\n', encoding="utf-8")

    def handler(messages, tools):
        role = role_of(messages)
        if role == "judge":
            return final({"matches": [{"claim_index": 0, "node_id": 1}, {"claim_index": 1, "node_id": None}]})
        if role == "mutator":
            return final({"statement": "d/dx x^2 = 3x"})
        return happy_handler(messages, tools)

    client = Scripted(handler)
    run_a = runner.run_suite(conn, client, cfg, "dev", topics_dir=tmp_path, mutations=2, log=lambda s: None)
    s = runner.summarize(conn, run_a)
    assert s["key_claim_coverage"][0] == 0.5
    # the scripted verifier passes anything, so every corrupted claim gets through
    assert s["false_pass_rate"][0] == 1.0 and s["mutations_tested"][0] == 2

    calls_before = len(client.calls)
    run_b = runner.run_suite(conn, client, cfg, "dev", topics_dir=tmp_path, log=lambda s: None)
    assert "decomposer" not in client.calls[calls_before:]   # same config: graph reused, not rebuilt
    assert "verified_rate" in runner.format_diff(conn, run_a, run_b)
    assert "eval run" in runner.format_summary(conn, run_b)


def test_langgraph_engine_builds_the_same_graph(conn, cfg):
    from lepenseur.lg_orchestrator import LangGraphBuilder, compare_engines

    client = Scripted(happy_handler)
    b = Builder(conn, client, cfg)
    tid = b.create_topic("x squared", "limits", TARGET)
    assert b.build(tid) == "done"
    out = compare_engines(conn, client, cfg, tid)
    assert out["stop"] == "done" and out["identical_graph"]
    assert out["langgraph"]["verified_rate"] == 1.0
    assert out["langgraph"]["model_calls"] == out["handwritten"]["model_calls"]

    # interrupted LangGraph builds resume from the store, like the hand-written loop
    lg = LangGraphBuilder(conn, Scripted(happy_handler, fail_after=6), cfg)
    tid2 = lg.create_topic("again", "", TARGET)
    assert lg.build(tid2) == "provider_error"
    assert LangGraphBuilder(conn, Scripted(happy_handler), cfg).build(tid2) == "done"
    assert statuses(conn, tid2)[TARGET] == "verified"


def test_scripts_that_cannot_fail_are_rejected(conn, cfg):
    def with_script(code):
        def handler(messages, tools):
            if role_of(messages) == "verifier" and messages[-1]["role"] != "tool":
                return call("run_python", {"code": code})
            return happy_handler(messages, tools)
        return handler

    for i, code in enumerate(["print('looks fine')", "assert True\nprint('Numeric mismatch!')"]):
        b = Builder(conn, Scripted(with_script(code)), cfg)
        tid = b.create_topic(f"t{i}", "", TARGET)
        b.build(tid)
        assert statuses(conn, tid)[POWER] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM failures WHERE category='vacuous_check'").fetchone()[0] >= 4


def test_a_check_that_refutes_the_claim_does_not_verify_it(conn, cfg):
    """Found by the mutation test: for a false claim the Verifier wrote a script asserting the
    claim is wrong, the script passed, and the Critic approved the check as a good test."""
    from conftest import TARGET, Scripted, final, happy_handler, role_of
    from lepenseur import graph
    from lepenseur.orchestrator import Builder

    def handler(messages, tools):
        if role_of(messages) == "critic":
            return final({"uses_only_parents": True, "check_tests_claim": True, "claim_holds": False,
                          "reason": "the check correctly refutes the claim"})
        return happy_handler(messages, tools)

    b = Builder(conn, Scripted(handler), cfg)
    tid = b.create_topic("x squared", "limits", TARGET)
    b.build(tid)
    assert graph.target(conn, tid)["status"] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM failures WHERE category='refuted'").fetchone()[0] >= 1
