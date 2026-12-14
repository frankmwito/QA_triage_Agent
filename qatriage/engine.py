"""Glue: parse, fingerprint, classify, consult history, cluster, rank."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from . import classifier as C
from .fingerprint import headline, signature, signature_text, top_frame
from .history import History, SignatureHistory, TestHistory
from .parser import PASSED, SKIPPED, TestResult

PRIORITY = [C.PRODUCT, C.UNKNOWN, C.LOCATOR, C.TEST_CODE, C.DATA, C.TIMING, C.ENV, C.FLAKY]


@dataclass
class FailureInfo:
    result: TestResult
    verdict: C.Verdict
    signature: str
    history: Optional[TestHistory] = None

    @property
    def is_new(self) -> bool:
        """Passed last time it ran (and has run before)."""
        h = self.history
        return bool(h and h.last_status == PASSED)


@dataclass
class Cluster:
    signature: str
    pattern: str
    error_type: str
    failures: List[FailureInfo] = field(default_factory=list)
    verdict: Optional[C.Verdict] = None
    sig_history: Optional[SignatureHistory] = None
    frame: Optional[str] = None
    ai: Optional[dict] = None

    @property
    def size(self) -> int:
        return len(self.failures)

    @property
    def sample(self) -> TestResult:
        return self.failures[0].result

    @property
    def new_count(self) -> int:
        return sum(1 for f in self.failures if f.is_new)

    @property
    def is_new_cause(self) -> bool:
        return self.sig_history is not None and self.sig_history.runs_with_it == 0

    @property
    def priority(self) -> tuple:
        cat = self.verdict.category if self.verdict else C.UNKNOWN
        return (PRIORITY.index(cat) if cat in PRIORITY else 99, -int(self.is_new_cause), -self.size)


@dataclass
class Report:
    total: int
    passed: int
    failed: int
    skipped: int
    duration: float
    clusters: List[Cluster]
    run_number: int
    history_runs: int
    flaky_top: list = field(default_factory=list)
    slow_trend: list = field(default_factory=list)
    fixed: List[str] = field(default_factory=list)
    ai_used: bool = False

    def count_by_category(self) -> Dict[str, int]:
        out: Dict[str, int] = OrderedDict()
        for c in self.clusters:
            out[c.verdict.category] = out.get(c.verdict.category, 0) + c.size
        return out

    @property
    def actionable(self) -> List[Cluster]:
        return [c for c in self.clusters if c.verdict.category not in (C.FLAKY, C.ENV)]


def _cluster_verdict(failures: List[FailureInfo]) -> C.Verdict:
    """Majority vote, but flaky only wins if most members are flaky."""
    votes: Dict[str, List[C.Verdict]] = {}
    for f in failures:
        votes.setdefault(f.verdict.category, []).append(f.verdict)
    cat, vs = max(votes.items(), key=lambda kv: (len(kv[1]), max(v.confidence for v in kv[1])))
    best = max(vs, key=lambda v: v.confidence)
    if len(failures) >= 3 and cat != C.FLAKY and len(vs) == len(failures):
        # Many tests failing the same way at once: a shared cause, not noise.
        return C.Verdict(best.category, min(0.97, best.confidence + 0.1), best.reason, best.source)
    return best


def analyze(results: List[TestResult], history: Optional[History] = None) -> tuple:
    """Return (Report, per-test metadata for recording)."""
    failures: List[FailureInfo] = []
    meta: Dict[str, dict] = {}
    for r in results:
        if not r.is_failure:
            continue
        sig = signature(r)
        v = C.classify(r)
        th = history.test_history(r.test_id, r.status) if history else None
        v = C.apply_history(
            v,
            flake_score=th.flake_score if th else 0.0,
            runs_seen=th.runs_seen if th else 0,
            retried_pass=r.retried_pass,
        )
        failures.append(FailureInfo(r, v, sig, th))
        meta[r.test_id] = {"signature": sig, "category": v.category}

    groups: "OrderedDict[str, Cluster]" = OrderedDict()
    for f in failures:
        key = f.signature if f.verdict.category != C.FLAKY else f"flaky:{f.signature}"
        if key not in groups:
            groups[key] = Cluster(
                signature=f.signature,
                pattern=signature_text(f.result),
                error_type=f.result.short_type,
                frame=top_frame(f.result.trace),
            )
        groups[key].failures.append(f)

    clusters = list(groups.values())
    for c in clusters:
        c.verdict = _cluster_verdict(c.failures)
        if history:
            c.sig_history = history.signature_history(c.signature)
    clusters.sort(key=lambda c: c.priority)

    fixed: List[str] = []
    if history:
        for r in results:
            if r.status == PASSED:
                th = history.test_history(r.test_id, r.status)
                if th.fail_streak == 0 and th.last_status in ("failed", "error") and th.runs_seen > 1:
                    fixed.append(r.test_id)

    rep = Report(
        total=len(results),
        passed=sum(1 for r in results if r.status == PASSED),
        failed=len(failures),
        skipped=sum(1 for r in results if r.status == SKIPPED),
        duration=sum(r.duration for r in results),
        clusters=clusters,
        run_number=history.next_run_number() if history else 1,
        history_runs=history.run_count() if history else 0,
        fixed=fixed,
    )
    return rep, meta


def headline_of(f: FailureInfo) -> str:
    return headline(f.result)
