"""Run history in a local SQLite file, so the tool learns across runs.

Commit the file to a cache (CI cache, artifact, shared drive) and every
run makes the next triage smarter: flaky scores, "new since last run",
"first seen in run #N".
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .parser import FAILED, ERROR, PASSED, TestResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    label TEXT
);
CREATE TABLE IF NOT EXISTS results (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    test_id TEXT NOT NULL,
    status TEXT NOT NULL,
    signature TEXT,
    category TEXT,
    duration REAL
);
CREATE INDEX IF NOT EXISTS ix_results_test ON results(test_id, run_id);
CREATE INDEX IF NOT EXISTS ix_results_sig ON results(signature, run_id);
"""


@dataclass
class TestHistory:
    statuses: List[str]          # most recent first, previous runs only
    last_status: Optional[str]
    flake_score: float           # flip rate incl. current result
    runs_seen: int
    fail_streak: int             # consecutive failing runs incl. current


@dataclass
class SignatureHistory:
    first_run: Optional[int]
    first_seen: Optional[str]
    runs_with_it: int


class History:
    def __init__(self, path: Path, window: int = 20):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.executescript(SCHEMA)
        self.window = window

    def close(self) -> None:
        self.db.close()

    def run_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

    def next_run_number(self) -> int:
        row = self.db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM runs").fetchone()
        return row[0]

    def test_history(self, test_id: str, current_status: str) -> TestHistory:
        rows = self.db.execute(
            "SELECT status FROM results WHERE test_id=? ORDER BY run_id DESC LIMIT ?",
            (test_id, self.window - 1),
        ).fetchall()
        prev = [r[0] for r in rows]
        seq = [current_status] + prev
        pf = ["F" if s in (FAILED, ERROR) else "P" for s in seq if s in (PASSED, FAILED, ERROR)]
        flips = sum(1 for a, b in zip(pf, pf[1:]) if a != b)
        score = flips / (len(pf) - 1) if len(pf) > 1 else 0.0
        streak = 0
        for s in pf:
            if s == "F":
                streak += 1
            else:
                break
        return TestHistory(prev, prev[0] if prev else None, score, len(pf), streak)

    def signature_history(self, sig: str) -> SignatureHistory:
        row = self.db.execute(
            "SELECT MIN(r.run_id), COUNT(DISTINCT r.run_id) FROM results r WHERE r.signature=?",
            (sig,),
        ).fetchone()
        if not row or row[0] is None:
            return SignatureHistory(None, None, 0)
        started = self.db.execute("SELECT started_at FROM runs WHERE id=?", (row[0],)).fetchone()
        return SignatureHistory(row[0], started[0] if started else None, row[1])

    def record(self, results: Iterable[TestResult], meta: Dict[str, dict], label: str = "") -> int:
        cur = self.db.execute(
            "INSERT INTO runs(started_at, label) VALUES (?, ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), label),
        )
        run_id = cur.lastrowid
        self.db.executemany(
            "INSERT INTO results(run_id, test_id, status, signature, category, duration) VALUES (?,?,?,?,?,?)",
            [
                (run_id, r.test_id, r.status,
                 meta.get(r.test_id, {}).get("signature"),
                 meta.get(r.test_id, {}).get("category"),
                 r.duration)
                for r in results
            ],
        )
        self.db.commit()
        return run_id

    def flakiest(self, limit: int = 15, min_runs: int = 4):
        """Tests ranked by flip rate across the history window."""
        ids = [r[0] for r in self.db.execute("SELECT DISTINCT test_id FROM results").fetchall()]
        scored = []
        for tid in ids:
            rows = self.db.execute(
                "SELECT status FROM results WHERE test_id=? ORDER BY run_id DESC LIMIT ?",
                (tid, self.window),
            ).fetchall()
            pf = ["F" if s in (FAILED, ERROR) else "P" for (s,) in rows if s in (PASSED, FAILED, ERROR)]
            if len(pf) < min_runs:
                continue
            flips = sum(1 for a, b in zip(pf, pf[1:]) if a != b)
            score = flips / (len(pf) - 1)
            fails = pf.count("F")
            if flips >= 2:  # broke once and stayed broken is a regression, not a flake
                scored.append((tid, score, fails, len(pf), "".join(reversed(pf))))
        scored.sort(key=lambda x: (-x[1], -x[2]))
        return scored[:limit]

    def slowest_trend(self, limit: int = 10):
        """Tests whose latest duration grew the most against their median."""
        last = self.db.execute("SELECT MAX(id) FROM runs").fetchone()[0]
        if not last:
            return []
        out = []
        for tid, dur in self.db.execute("SELECT test_id, duration FROM results WHERE run_id=?", (last,)):
            hist = sorted(d for (d,) in self.db.execute(
                "SELECT duration FROM results WHERE test_id=? AND run_id<? AND status='passed' ORDER BY run_id DESC LIMIT ?",
                (tid, last, self.window)) if d)
            if len(hist) < 3 or not dur:
                continue
            med = hist[len(hist) // 2]
            if med > 0.05 and dur / med >= 2:
                out.append((tid, med, dur, dur / med))
        out.sort(key=lambda x: -x[3])
        return out[:limit]
