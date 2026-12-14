"""Optional: a second opinion from Claude on each root-cause cluster.

One request per run, no matter how many tests failed: only the clusters
are sent (pattern, a trimmed sample trace, test names, history facts),
never the whole XML. Secrets that look like tokens/passwords are masked
before anything leaves the machine.

Needs `pip install anthropic` and credentials (`ant auth login`, or set
ANTHROPIC_API_KEY).
"""
from __future__ import annotations

import json
import re
from typing import List

from . import classifier as C
from .engine import Cluster, Report

MODEL = "claude-opus-5-5"

_SECRET_PATTERNS = [
    (re.compile(r"(?i)(authorization:\s*)(bearer|basic|token)\s+[\w\-.=:+/]+"), r"\1\2 <redacted>"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]{12,}=*"), r"\1 <redacted>"),
    (re.compile(r"(?i)((?:api[_-]?key|apikey|token|secret|password|passwd|pwd|access[_-]?key|client[_-]?secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,}]+"), r"\1<redacted>"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "<jwt>"),
    (re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"), "<aws-key>"),
    (re.compile(r"\b(ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"), "<gh-token>"),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{20,}\b"), "<api-key>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<email>"),
]


def redact(text: str) -> str:
    for rx, rep in _SECRET_PATTERNS:
        text = rx.sub(rep, text)
    return text


SYSTEM = """You are a senior SDET triaging a failed automated test run. \
You get failure clusters: each is one error signature shared by one or more tests, \
with a rule-based guess, a trimmed trace and run-history facts.

For each cluster decide the most likely category:
- product_bug: the application behaved wrongly (wrong status/value, 5xx, broken contract)
- flaky: intermittent, history shows flipping, passes on retry
- environment: infra, network, DNS, auth/token expiry in env, dependency service down, browser/grid
- test_code: bug in the test or framework code (bad import, wrong fixture, null in test helper)
- ui_locator: element missing because the UI changed or locator is brittle
- test_data: data conflicts, missing seed data, state leaking between tests
- timing: waits/synchronization, slowness
- unknown: genuinely cannot tell

Be concrete and brief. Base every claim on the evidence given; say "unclear" rather than invent. \
root_cause is one or two sentences a teammate can act on. next_step is one specific action \
(a command, a file:line to look at, a request to replay). bug_title is a Jira-style title \
for product bugs only, otherwise an empty string."""

SCHEMA = {
    "type": "object",
    "properties": {
        "clusters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "category": {"type": "string", "enum": [
                        C.PRODUCT, C.FLAKY, C.ENV, C.TEST_CODE, C.LOCATOR, C.DATA, C.TIMING, C.UNKNOWN]},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "root_cause": {"type": "string"},
                    "next_step": {"type": "string"},
                    "bug_title": {"type": "string"},
                },
                "required": ["id", "category", "confidence", "root_cause", "next_step", "bug_title"],
                "additionalProperties": False,
            },
        },
        "run_summary": {"type": "string"},
    },
    "required": ["clusters", "run_summary"],
    "additionalProperties": False,
}

_CONF = {"low": 0.5, "medium": 0.7, "high": 0.9}


def _payload(clusters: List[Cluster], max_trace: int = 2500) -> str:
    items = []
    for i, c in enumerate(clusters):
        s = c.sample
        h = c.failures[0].history
        items.append({
            "id": i,
            "rule_guess": c.verdict.category,
            "rule_reason": c.verdict.reason,
            "error_type": c.error_type,
            "pattern": c.pattern,
            "top_frame": c.frame,
            "tests": [f.result.test_id for f in c.failures[:15]],
            "test_count": c.size,
            "newly_failing_tests": c.new_count,
            "seen_in_previous_runs": c.sig_history.runs_with_it if c.sig_history else None,
            "flip_rate_of_sample": round(h.flake_score, 2) if h else None,
            "passed_on_retry": any(f.result.retried_pass for f in c.failures),
            "sample_message": redact(s.message[:800]),
            "sample_trace_tail": redact(s.trace[-max_trace:]),
            "sample_stdout_tail": redact(s.stdout[-600:]),
        })
    # Redact the whole payload: patterns and test names can carry secrets too.
    return redact(json.dumps(items, indent=1))


def enrich(report: Report, max_clusters: int = 25) -> str:
    """Annotate clusters in place. Returns a one-paragraph run summary."""
    try:
        import anthropic
    except ImportError as e:
        raise RuntimeError("AI mode needs the SDK: pip install 'qatriage[ai]' (or pip install anthropic)") from e

    clusters = report.clusters[:max_clusters]
    if not clusters:
        return ""
    client = anthropic.Anthropic()
    user = (
        f"Run: {report.total} tests, {report.failed} failed, {len(report.clusters)} clusters. "
        f"History available: {report.history_runs} earlier runs.\n\nClusters:\n{_payload(clusters)}"
    )
    try:
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM,
            messages=[{"role": "user", "content": user}],
        )
    except anthropic.AuthenticationError:
        raise RuntimeError("No valid Claude credentials. Run `ant auth login` or set ANTHROPIC_API_KEY.")
    except anthropic.RateLimitError:
        raise RuntimeError("Claude API rate limit hit; rule-based results are still valid.")
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Claude API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise RuntimeError("Could not reach the Claude API (network).")

    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined this request; rule-based results are still valid.")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("AI answer was cut off; try --ai-max-clusters with a smaller number.")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    data = json.loads(text)
    for item in data.get("clusters", []):
        i = item.get("id")
        if not isinstance(i, int) or not 0 <= i < len(clusters):
            continue
        c = clusters[i]
        c.ai = item
        if item["category"] != c.verdict.category:
            c.verdict = C.Verdict(item["category"], _CONF.get(item["confidence"], 0.6),
                                  f"{item['root_cause']} (rules said: {c.verdict.label})", "ai")
        else:
            c.verdict = C.Verdict(c.verdict.category, max(c.verdict.confidence, _CONF.get(item["confidence"], 0.6)),
                                  c.verdict.reason, c.verdict.source)
    report.clusters.sort(key=lambda c: c.priority)
    report.ai_used = True
    return data.get("run_summary", "")
