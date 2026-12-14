import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from qatriage import classifier as C
from qatriage.ai import redact
from qatriage.cli import main
from qatriage.engine import analyze
from qatriage.fingerprint import headline, signature, top_frame
from qatriage.history import History
from qatriage.parser import FAILED, PASSED, TestResult, parse_file, parse_paths

ROOT = Path(__file__).resolve().parents[1]


def xml(tmp_path, body, name="r.xml"):
    p = tmp_path / name
    p.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="s">{body}</testsuite></testsuites>')
    return p


def fail(msg, typ="", trace="", **kw):
    return TestResult(classname=kw.get("cls", "tests.test_x"), name=kw.get("name", "test_a"), status=FAILED,
                      message=msg, error_type=typ, trace=trace)


# ---------------------------------------------------------------- parsing

def test_parses_pytest_surefire_and_playwright_shapes(tmp_path):
    p = xml(tmp_path, """
      <testcase classname="tests.api.test_users.TestUsers" name="test_ok" time="0.2"/>
      <testcase classname="tests.api.test_users.TestUsers" name="test_bad" time="0.3">
        <failure message="assert 500 == 200">E   assert 500 == 200
tests/api/test_users.py:12: AssertionError</failure></testcase>
      <testcase classname="com.shop.LoginIT" name="login" time="1">
        <error type="org.openqa.selenium.NoSuchElementException" message="no such element">at com.shop.LoginIT.login(LoginIT.java:40)</error></testcase>
      <testcase classname="checkout.spec.ts" name="pays" time="3">
        <failure message="Timeout 30000ms exceeded." type="FAILURE">Error: Timeout 30000ms exceeded.
    at /repo/tests/checkout.spec.ts:22:5</failure></testcase>
      <testcase classname="x" name="skipped"><skipped message="later"/></testcase>
    """)
    rs = {r.name: r for r in parse_file(p)}
    assert rs["test_ok"].status == PASSED
    assert rs["test_bad"].error_type == "AssertionError"
    assert rs["login"].status == "error" and rs["login"].short_type == "NoSuchElementException"
    assert rs["skipped"].status == "skipped"
    assert top_frame(rs["login"].trace) == "LoginIT.java:40"
    assert top_frame(rs["pays"].trace).endswith("checkout.spec.ts:22")


def test_pytest_nodeid_is_built_from_classname():
    r = TestResult("tests.ui.test_login.TestLogin", "test_x[chrome]", FAILED)
    assert r.pytest_nodeid() == "tests/ui/test_login.py::TestLogin::test_x[chrome]"


def test_retry_that_passes_is_flagged(tmp_path):
    a = xml(tmp_path, '<testcase classname="t.test_a" name="test_1"><failure message="Timeout"/></testcase>', "a.xml")
    b = xml(tmp_path, '<testcase classname="t.test_a" name="test_1"/>', "b.xml")
    [r] = parse_paths([a, b])
    assert r.retried_pass and r.is_failure
    v = C.apply_history(C.classify(r), flake_score=0, runs_seen=1, retried_pass=True)
    assert v.category == C.FLAKY


# ---------------------------------------------------------------- classification

@pytest.mark.parametrize("msg,typ,expected", [
    ("assert 500 == 201", "AssertionError", C.PRODUCT),
    ("assert 404 == 200", "AssertionError", C.PRODUCT),
    ("assert 409 == 201", "AssertionError", C.DATA),
    ("assert 503 == 200", "AssertionError", C.ENV),
    ("expected: <200> but was: <500>", "org.opentest4j.AssertionFailedError", C.PRODUCT),
    ("Max retries exceeded ... Connection refused", "requests.exceptions.ConnectionError", C.ENV),
    ("AttributeError: 'Client' object has no attribute 'get_user'", "AttributeError", C.TEST_CODE),
    ("fixture 'admin_token' not found", "", C.TEST_CODE),
    ("Unable to locate element: #buy", "NoSuchElementException", C.LOCATOR),
    ("locator.click: Error: strict mode violation: locator('button') resolved to 3 elements", "Error", C.LOCATOR),
    ("stale element reference", "StaleElementReferenceException", C.TIMING),
    ("Timeout 30000ms exceeded.", "TimeoutError", C.TIMING),
    ("duplicate key value violates unique constraint", "IntegrityError", C.DATA),
    ("expect(received).toBe(expected) Expected: 3 Received: 2", "Error", C.PRODUCT),
    ("something odd", "WeirdThing", C.UNKNOWN),
])
def test_classify(msg, typ, expected):
    assert C.classify(fail(msg, typ)).category == expected


def test_history_overrides_to_flaky_but_not_env():
    v = C.Verdict(C.LOCATOR, 0.7, "x")
    assert C.apply_history(v, flake_score=0.5, runs_seen=8, retried_pass=False).category == C.FLAKY
    assert C.apply_history(v, flake_score=0.5, runs_seen=2, retried_pass=False).category == C.LOCATOR
    env = C.Verdict(C.ENV, 0.9, "x")
    assert C.apply_history(env, flake_score=0.9, runs_seen=8, retried_pass=False).category == C.ENV


# ---------------------------------------------------------------- fingerprinting

def test_signature_ignores_volatile_parts_but_keeps_status_codes():
    a = fail("TimeoutError: waited 30000ms for order 3f2a9c1e-1111-2222-3333-444455556666 at 2026-12-01T10:00:00Z", "TimeoutError")
    b = fail("TimeoutError: waited 15000ms for order 9a9a9a9a-1111-2222-3333-444455556666 at 2026-12-02T11:30:00Z", "TimeoutError")
    assert signature(a) == signature(b)
    assert signature(fail("assert 500 == 200", "AssertionError")) != signature(fail("assert 404 == 200", "AssertionError"))


def test_headline_does_not_repeat_the_type():
    r = fail("selenium.common.exceptions.TimeoutException: Message: boom", "selenium.common.exceptions.TimeoutException")
    assert headline(r) == "TimeoutException: boom"


# ---------------------------------------------------------------- engine + history

def test_clusters_and_ranks_product_bugs_first(tmp_path):
    rs = [fail("assert 500 == 201", "AssertionError", name=f"t{i}") for i in range(3)]
    rs += [fail("Connection refused", "ConnectionError", name="e1")]
    rep, _ = analyze(rs)
    assert [c.verdict.category for c in rep.clusters] == [C.PRODUCT, C.ENV]
    assert rep.clusters[0].size == 3 and len(rep.actionable) == 1


def test_history_flip_rate_and_new_failure(tmp_path):
    h = History(tmp_path / "h.db")
    pattern = [PASSED, FAILED, PASSED, FAILED, PASSED]
    for st in pattern:
        r = TestResult("t.test_a", "flappy", st, message="x" if st == FAILED else "")
        h.record([r], {})
    th = h.test_history("t.test_a::flappy", FAILED)
    assert th.last_status == PASSED and th.flake_score == 1.0 and th.runs_seen == 6
    assert h.flakiest()[0][0] == "t.test_a::flappy"
    h.close()


# ---------------------------------------------------------------- redaction

def test_redact_masks_secrets():
    s = redact('Authorization: Bearer abc.def.ghi password=hunter2 {"api_key": "sk-123"} me@corp.com')
    for secret in ("abc.def.ghi", "hunter2", "sk-123", "me@corp.com"):
        assert secret not in s


# ---------------------------------------------------------------- CLI end to end

@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    d = tmp_path_factory.mktemp("demo")
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_demo.py"), str(d)], check=True, capture_output=True)
    db = d / "h.db"
    for i in range(1, 8):
        assert main(["analyze", str(d / f"run0{i}.xml"), "--db", str(db), "--quiet", "--gate", "off"]) == 0
    return d, db


def test_demo_end_to_end(demo, capsys):
    d, db = demo
    code = main(["analyze", str(d / "run08.xml"), str(d / "run08-rerun.xml"), "--db", str(db), "--dry-run",
                 "--json", "--html", str(d / "r.html"), "--md", str(d / "s.md"), "--bugs", str(d / "bugs")])
    out = json.loads(capsys.readouterr().out)
    cats = {c["category"] for c in out["clusters"]}
    assert {C.PRODUCT, C.FLAKY, C.ENV, C.TEST_CODE, C.LOCATOR, C.DATA} <= cats
    assert out["clusters"][0]["category"] == C.PRODUCT and len(out["clusters"][0]["tests"]) == 4
    assert code == 1
    bug = next((d / "bugs").glob("BUG-*.md")).read_text()
    assert "POST https://staging.shop.test/api/v1/orders" in bug and "eyJ" not in bug
    assert "Expected:** `201`" in bug and "Actual:** `500`" in bug
    assert "<html" in (d / "r.html").read_text()


def test_smart_gate_passes_when_only_flaky_and_env(demo, tmp_path):
    d, db = demo
    p = xml(tmp_path, '<testcase classname="tests.api.test_payments.TestPayments" name="test_refund">'
                      '<failure message="Connection refused" type="ConnectionError"/></testcase>')
    assert main(["analyze", str(p), "--db", str(db), "--dry-run", "--quiet", "--gate", "smart"]) == 0
    assert main(["analyze", str(p), "--db", str(db), "--dry-run", "--quiet"]) == 1


def test_ai_enrich_with_fake_client(monkeypatch):
    calls = {}

    class FakeMessages:
        def create(self, **kw):
            calls.update(kw)
            payload = {"run_summary": "One real bug.", "clusters": [{
                "id": 0, "category": "environment", "confidence": "high",
                "root_cause": "Discount service down", "next_step": "check pod", "bug_title": ""}]}
            block = types.SimpleNamespace(type="text", text=json.dumps(payload))
            return types.SimpleNamespace(stop_reason="end_turn", content=[block])

    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda: types.SimpleNamespace(beta=types.SimpleNamespace(messages=FakeMessages()))
    for n in ("AuthenticationError", "RateLimitError", "APIStatusError", "APIConnectionError"):
        setattr(fake, n, type(n, (Exception,), {}))
    monkeypatch.setitem(sys.modules, "anthropic", fake)

    from qatriage.ai import enrich
    rep, _ = analyze([fail("assert 500 == 201 password=hunter2", "AssertionError")])
    summary = enrich(rep)
    assert summary == "One real bug."
    assert rep.clusters[0].verdict.category == C.ENV and rep.clusters[0].verdict.source == "ai"
    assert "hunter2" not in calls["messages"][0]["content"]
    assert calls["model"] == "claude-opus-5-5"
