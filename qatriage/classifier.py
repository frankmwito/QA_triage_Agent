"""Decide what kind of failure this is, and what to do about it.

Rules come first (fast, offline, explainable). Run history can then
override them: a test that keeps flipping between pass and fail is
flaky regardless of what its error looks like. The optional AI pass
(ai.py) can refine the result further.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Pattern, Tuple

from .parser import ERROR, TestResult

PRODUCT = "product_bug"
FLAKY = "flaky"
ENV = "environment"
TEST_CODE = "test_code"
LOCATOR = "ui_locator"
DATA = "test_data"
TIMING = "timing"
UNKNOWN = "unknown"

LABELS = {
    PRODUCT: "Product bug",
    FLAKY: "Flaky test",
    ENV: "Environment / infra",
    TEST_CODE: "Test code defect",
    LOCATOR: "UI changed / locator broken",
    DATA: "Test data / state",
    TIMING: "Timing / sync",
    UNKNOWN: "Needs a human",
}

ACTIONS = {
    PRODUCT: "File a bug (draft generated). Reproduce manually or with the failing request.",
    FLAKY: "Quarantine or stabilize. Re-run to confirm; do not file a product bug yet.",
    ENV: "Check service/infra health and re-trigger the pipeline. Usually not a code defect.",
    TEST_CODE: "Fix the test or framework code; the product was probably never exercised.",
    LOCATOR: "Compare the UI with the last green build. Update the page object, or file a bug if the change was unintended.",
    DATA: "Reset or isolate test data; make the test create its own data and clean up.",
    TIMING: "Replace fixed sleeps with explicit waits. If it is new and consistent, check for a performance regression.",
    UNKNOWN: "Read the trace; teach a new rule to qatriage if this pattern repeats.",
}

RULES: List[Tuple[str, float, Pattern, str]] = [
    # (category, confidence, pattern over "type: message\ntrace", reason)
    (ENV, 0.9, re.compile(
        r"ConnectionRefused|Connection refused|ECONNREFUSED|ECONNRESET|NewConnectionError|Max retries exceeded"
        r"|NameResolutionError|getaddrinfo|Temporary failure in name resolution|Name or service not known"
        r"|net::ERR_(CONNECTION|NAME|INTERNET|ADDRESS)|SessionNotCreated|session not created|chrome not reachable"
        r"|No space left on device|OutOfMemory|Cannot allocate memory|SSLError|CERTIFICATE_VERIFY_FAILED"
        r"|\b(502|503|504)\b[^\n]{0,40}(Bad Gateway|Service Unavailable|Gateway Time-?out)|Bad Gateway|Service Unavailable"
        r"|docker|kubectl|pod .*(not ready|CrashLoop)", re.I),
     "The test could not reach a dependency (network, DNS, browser, gateway, disk)."),
    (TEST_CODE, 0.85, re.compile(
        r"^(AttributeError|NameError|ImportError|ModuleNotFoundError|SyntaxError|IndentationError|UnboundLocalError)\b"
        r"|fixture '[^']+' not found|TypeError: .*(positional argument|unexpected keyword|missing \d+ required)"
        r"|ReferenceError: .* is not defined|TypeError: Cannot read propert(y|ies) of (undefined|null)"
        r"|NullPointerException|ClassCastException|NoSuchMethodError|InvalidSelectorException|is not a valid selector", re.I | re.M),
     "Error raised by the test or framework code itself, before or instead of checking the product."),
    (DATA, 0.75, re.compile(
        r"already exists|duplicate key|Duplicate entry|IntegrityError|UniqueViolation|unique constraint"
        r"|\b409\b|Conflict\b|stale data|seed(ed)? data|fixture data|record not found in setup", re.I),
     "Conflicting or missing test data: leftovers from an earlier run, shared accounts, or missing seed data."),
    (TIMING, 0.7, re.compile(
        r"StaleElementReference|stale element|ElementClickIntercepted|ElementNotInteractable"
        r"|element is not attached|detached from (the )?DOM|not clickable at point", re.I),
     "The page changed under the test (re-render, overlay, animation): a synchronization problem."),
    (LOCATOR, 0.7, re.compile(
        r"NoSuchElement|Unable to locate element|no such element|locator resolved to 0 elements"
        r"|strict mode violation|waiting for (locator|selector)\(.*\) to be visible[\s\S]{0,200}0 elements"
        r"|cy\.get\(\) .*never found", re.I),
     "The element the test looks for is not on the page: either the UI changed or the locator is brittle."),
    (TIMING, 0.65, re.compile(
        r"TimeoutException|TimeoutError|Timeout \d+ ?ms exceeded|Timed out|ReadTimeout|timed out after"
        r"|StaleElementReference|ElementClickIntercepted|ElementNotInteractable|element is not attached"
        r"|not clickable at point|detached from DOM|waiting for .* to be (visible|enabled)", re.I),
     "Synchronization problem: the test acted before the app was ready, or the app got slower."),
    (PRODUCT, 0.6, re.compile(
        r"^(AssertionError|AssertionFailedError|ComparisonFailure|AssertError|ExpectationFailed)\b"
        r"|^expect\(|Expected[: ].*(Received|but was|got|to (be|equal))|assert .* ==|assertEquals|toBe\(|toEqual\(", re.I | re.M),
     "An assertion on product behaviour failed: the app returned something other than expected."),
]


@dataclass
class Verdict:
    category: str
    confidence: float
    reason: str
    source: str = "rules"   # rules | history | ai

    @property
    def label(self) -> str:
        return LABELS.get(self.category, self.category)

    @property
    def action(self) -> str:
        return ACTIONS.get(self.category, "")


def _blob(r: TestResult) -> str:
    return f"{r.short_type}: {r.message}\n{r.trace}"


def http_status_mismatch(r: TestResult) -> Optional[Tuple[str, str]]:
    """Find 'got X, expected Y' status codes in common assertion shapes."""
    text = f"{r.message}\n{r.trace}"
    pats = [
        r"assert (\d{3}) == (\d{3})",
        r"Expected[^\d]{0,30}(\d{3})[^\d]{1,40}(?:but was|got|received|actual)[^\d]{0,15}(\d{3})",
        r"expected:? ?<?(\d{3})>? but was:? ?<?(\d{3})>?",
        r"status(?:_code| code)?\D{0,20}(\d{3})\D{1,20}(?:!=|==|expected)\D{0,10}(\d{3})",
    ]
    for i, p in enumerate(pats):
        m = re.search(p, text, re.I)
        if m:
            a, b = m.group(1), m.group(2)
            if i == 0:          # pytest: assert actual == expected
                return a, b
            if i in (1, 2):     # expected X but was Y
                return b, a
            return a, b
    return None


def classify(r: TestResult) -> Verdict:
    blob = _blob(r)
    status = http_status_mismatch(r)
    if status:
        got, expected = status
        if got in ("502", "503", "504"):
            return Verdict(ENV, 0.8, f"Gateway answered {got} where {expected} was expected: a service behind it is down or overloaded.")
        if got.startswith("5"):
            return Verdict(PRODUCT, 0.9, f"Server answered {got} where {expected} was expected: the system under test failed.")
        if got == "409":
            return Verdict(DATA, 0.75, f"409 Conflict where {expected} was expected: test data clashes with existing state.")
        if got in ("401", "403") and expected.startswith("2"):
            return Verdict(ENV, 0.55, f"{got} where {expected} was expected: expired token, wrong credentials or role in this environment (or an auth bug).")
        return Verdict(PRODUCT, 0.75, f"API returned {got}, the test expected {expected}: behaviour or contract changed.")

    for cat, conf, rx, reason in RULES:
        if rx.search(blob):
            if cat == PRODUCT and r.status == ERROR:
                continue
            return Verdict(cat, conf, reason)

    if r.status == ERROR:
        return Verdict(TEST_CODE, 0.5, "Errored in setup/teardown rather than failing an assertion.")
    return Verdict(UNKNOWN, 0.3, "No known pattern matched.")


def apply_history(v: Verdict, *, flake_score: float, runs_seen: int, retried_pass: bool) -> Verdict:
    """History beats pattern matching for flakiness."""
    if retried_pass:
        return Verdict(FLAKY, 0.95, "Failed, then passed on retry in this same run.", "history")
    if v.category == ENV:
        return v
    if runs_seen >= 4 and flake_score >= 0.3:
        return Verdict(FLAKY, min(0.95, 0.5 + flake_score / 2),
                       f"Flips between pass and fail ({flake_score:.0%} flip rate over the last {runs_seen} runs). Original guess: {v.label}.",
                       "history")
    return v
