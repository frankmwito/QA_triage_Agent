"""Turn an error into a stable signature so one root cause = one cluster.

Volatile parts (ids, timestamps, addresses, durations, ports) are masked;
things that carry meaning (HTTP status codes, locators, exception type)
are kept.
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

from .parser import TestResult

_SUBS = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?\b"), "<ts>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<date>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(\.\d+)?\b"), "<time>"),
    (re.compile(r"0x[0-9a-f]+", re.I), "<addr>"),
    (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<hex>"),
    (re.compile(r"(?<=:)\d{4,5}\b"), "<port>"),
    (re.compile(r"\b\d+(\.\d+)?\s?(ms|s|sec|seconds)\b"), "<dur>"),
    (re.compile(r"(?<=/)\d+(?=[/?#\s'\"]|$)"), "<id>"),
    (re.compile(r"\b\d{5,}\b"), "<n>"),
    (re.compile(r"\b\d+\.\d+\b"), "<f>"),
    (re.compile(r"(id|Id|ID)[=:]\s*\d+"), r"\1=<id>"),
    (re.compile(r"\s+"), " "),
]

_FRAME_PATTERNS = [
    re.compile(r"^([\w./\\-]+\.py):(\d+): ", re.M),                      # pytest short
    re.compile(r'File "([^"]+)", line (\d+)', re.M),                     # python long
    re.compile(r"at [\w.$<>]+\(([\w$]+\.(?:java|kt|scala)):(\d+)\)", re.M),  # JVM
    re.compile(r"\(?((?:[\w.-]+/)*[\w.-]+\.(?:ts|js|tsx|jsx|mjs)):(\d+):\d+\)?", re.M),  # JS
]


def normalize(text: str) -> str:
    s = text.strip()
    for rx, rep in _SUBS:
        s = rx.sub(rep, s)
    return s.strip()


def headline(r: TestResult) -> str:
    """One-line summary of the error."""
    msg = r.message or ""
    first = next((l.strip() for l in msg.splitlines() if l.strip()), "")
    # "pkg.mod.SomeError: Message: text" -> "text" (the type is re-added below)
    first = re.sub(r"^(?:[\w$]+\.)*%s:\s*(?:Message:\s*)?" % re.escape(r.short_type), "", first) if r.short_type else first
    if r.short_type and first and not first.startswith(r.short_type):
        return f"{r.short_type}: {first}"[:300]
    return (first or r.short_type or "unknown failure")[:300]


def top_frame(trace: str) -> Optional[str]:
    """The deepest frame in project code; library frames are skipped."""
    best = None
    for rx in _FRAME_PATTERNS:
        for m in rx.finditer(trace):
            path = m.group(1)
            if any(x in path for x in ("site-packages", "node_modules", "/lib/python", "java.base", "_pytest")):
                continue
            best = f"{path}:{m.group(2)}"
    return best


def signature(r: TestResult) -> str:
    norm = normalize(headline(r))
    raw = f"{r.short_type}|{norm}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def signature_text(r: TestResult) -> str:
    return normalize(headline(r))
