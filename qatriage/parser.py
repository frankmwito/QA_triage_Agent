"""Read JUnit XML from any runner into one shape.

pytest (--junitxml), Maven Surefire/Failsafe, Gradle, Jest (jest-junit),
Playwright (junit reporter), Cypress (mocha-junit-reporter) and Robot all
write this format, so one parser covers most suites.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional

PASSED, FAILED, ERROR, SKIPPED = "passed", "failed", "error", "skipped"

_EXC_RE = re.compile(r"\b((?:[A-Za-z_][\w$]*\.)*[A-Za-z_][\w$]*(?:Error|Exception|Failure|Timeout))\b")
_E_LINE_RE = re.compile(r"^E\s+(.*)$", re.MULTILINE)


@dataclass
class TestResult:
    __test__ = False  # not a pytest test class
    classname: str
    name: str
    status: str
    duration: float = 0.0
    file: Optional[str] = None
    message: str = ""
    error_type: str = ""
    trace: str = ""
    stdout: str = ""
    source: str = ""          # which XML file it came from
    retried_pass: bool = False  # failed somewhere in this run but also passed (retry)
    extra: dict = field(default_factory=dict)

    @property
    def test_id(self) -> str:
        return f"{self.classname}::{self.name}" if self.classname else self.name

    @property
    def is_failure(self) -> bool:
        return self.status in (FAILED, ERROR)

    @property
    def short_type(self) -> str:
        return self.error_type.rsplit(".", 1)[-1] if self.error_type else ""

    def pytest_nodeid(self) -> str:
        """Best-effort pytest node id (path/to/test_x.py::Class::test_name)."""
        if self.file and self.file.endswith(".py"):
            parts = self.classname.split(".")
            mod = Path(self.file).stem
            cls = parts[parts.index(mod) + 1:] if mod in parts else []
            return "::".join([self.file, *cls, self.name])
        parts = self.classname.split(".")
        idx = None
        for i, p in enumerate(parts):
            if p.startswith("test_") or p.endswith("_test"):
                idx = i
        if idx is None:
            return self.test_id
        path = "/".join(parts[: idx + 1]) + ".py"
        return "::".join([path, *parts[idx + 1:], self.name])


def _text(el: Optional[ET.Element]) -> str:
    return (el.text or "").strip() if el is not None else ""


def _guess_type(type_attr: str, message: str, trace: str) -> str:
    if type_attr and type_attr.upper() not in ("FAILURE", "ERROR", ""):
        return type_attr
    for blob in (message, trace):
        e_lines = _E_LINE_RE.findall(blob)
        for line in e_lines:
            m = _EXC_RE.search(line)
            if m:
                return m.group(1)
        m = _EXC_RE.search(blob)
        if m:
            return m.group(1)
    if message.lstrip().startswith("assert ") or "\nE       assert " in trace or "AssertionError" in trace:
        return "AssertionError"
    if re.search(r"\bexpect\(|Expected[: ]", message + trace):
        return "AssertionError"
    return type_attr or ""


def _first_meaningful_message(message: str, trace: str) -> str:
    if message:
        return message.strip()
    e_lines = _E_LINE_RE.findall(trace)
    if e_lines:
        return "\n".join(l.strip() for l in e_lines[:6])
    lines = [l for l in trace.splitlines() if l.strip()]
    return lines[0].strip() if lines else ""


def parse_file(path: Path) -> List[TestResult]:
    tree = ET.parse(path)
    root = tree.getroot()
    out: List[TestResult] = []
    for case in root.iter("testcase"):
        classname = case.get("classname", "") or ""
        name = case.get("name", "") or ""
        try:
            duration = float(case.get("time", "0") or 0)
        except ValueError:
            duration = 0.0
        failure = case.find("failure")
        error = case.find("error")
        skipped = case.find("skipped")
        node = failure if failure is not None else error
        status = PASSED
        message = type_attr = trace = ""
        if node is not None:
            status = FAILED if failure is not None else ERROR
            message = node.get("message", "") or ""
            type_attr = node.get("type", "") or ""
            trace = _text(node)
        elif skipped is not None:
            status = SKIPPED
            message = skipped.get("message", "") or ""
        stdout = _text(case.find("system-out"))
        if status in (FAILED, ERROR):
            message = _first_meaningful_message(message, trace)
            etype = _guess_type(type_attr, message, trace)
        else:
            etype = ""
        out.append(
            TestResult(
                classname=classname,
                name=name,
                status=status,
                duration=duration,
                file=case.get("file"),
                message=message,
                error_type=etype,
                trace=trace,
                stdout=stdout[-4000:],
                source=str(path),
            )
        )
    return out


def parse_paths(paths: Iterable[Path]) -> List[TestResult]:
    """Parse many files and merge retries.

    If the same test shows up more than once (an original run plus a rerun
    file, or pytest-rerunfailures output), it counts as one result: failed
    if every attempt failed, passed-but-flagged if any attempt passed.
    """
    by_id: dict = {}
    order: List[str] = []
    for p in paths:
        for r in parse_file(Path(p)):
            if r.test_id not in by_id:
                by_id[r.test_id] = [r]
                order.append(r.test_id)
            else:
                by_id[r.test_id].append(r)
    merged: List[TestResult] = []
    for tid in order:
        attempts = by_id[tid]
        fails = [a for a in attempts if a.is_failure]
        passes = [a for a in attempts if a.status == PASSED]
        if fails and passes:
            keep = fails[-1]
            keep.retried_pass = True
            keep.extra["attempts"] = len(attempts)
            merged.append(keep)
        else:
            merged.append(attempts[-1])
    return merged
