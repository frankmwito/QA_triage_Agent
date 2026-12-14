"""qatriage command line.

  qatriage analyze reports/*.xml [--html out.html] [--md summary.md] [--bugs bugs/] [--ai] [--gate smart]
  qatriage flaky                  # flakiest tests from history
  qatriage rerun reports/*.xml    # print a pytest command for only the flaky/env/timing failures
"""
from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path
from typing import List

from . import __version__
from .engine import analyze
from .history import History
from .parser import parse_paths
from .report import (render_html, render_json, render_markdown, render_terminal, rerun_command,
                     write_bugs)

DEFAULT_DB = ".qatriage/history.db"


def _expand(patterns: List[str]) -> List[Path]:
    out: List[Path] = []
    for p in patterns:
        matches = glob.glob(p, recursive=True)
        if not matches and Path(p).is_dir():
            matches = glob.glob(str(Path(p) / "**" / "*.xml"), recursive=True)
        out += [Path(m) for m in (matches or [p])]
    missing = [str(p) for p in out if not p.exists()]
    if missing:
        sys.exit(f"qatriage: no such file: {', '.join(missing)}")
    if not out:
        sys.exit("qatriage: no JUnit XML files given")
    return out


def cmd_analyze(a) -> int:
    results = parse_paths(_expand(a.reports))
    hist = None if a.no_history else History(Path(a.db))
    try:
        rep, meta = analyze(results, hist)
        ai_summary = ""
        if a.ai and rep.clusters:
            from .ai import enrich
            try:
                ai_summary = enrich(rep, max_clusters=a.ai_max_clusters)
            except RuntimeError as e:
                print(f"qatriage: AI step skipped: {e}", file=sys.stderr)
        if hist:
            # Use the final (possibly AI-refined) verdict per test when recording.
            for c in rep.clusters:
                for f in c.failures:
                    meta[f.result.test_id]["category"] = c.verdict.category
            if not a.dry_run:
                hist.record(results, meta, label=a.label or "")
            rep.flaky_top = hist.flakiest()
            rep.slow_trend = hist.slowest_trend() if not a.dry_run else []
    finally:
        if hist:
            hist.close()

    if a.json:
        print(render_json(rep, ai_summary))
    elif not a.quiet:
        print(render_terminal(rep, ai_summary))

    if a.md:
        Path(a.md).write_text(render_markdown(rep, ai_summary), encoding="utf-8")
    if a.html:
        Path(a.html).write_text(render_html(rep, ai_summary, title=a.title), encoding="utf-8")
    if a.bugs:
        written = write_bugs(rep, Path(a.bugs), run_label=a.label or f"#{rep.run_number}")
        if written and not a.json and not a.quiet:
            print(f"\nBug drafts: {', '.join(str(p) for p in written)}")
    if a.html and not a.json and not a.quiet:
        print(f"HTML report: {a.html}")

    if a.gate == "off" or rep.failed == 0:
        return 0
    if a.gate == "smart":
        return 1 if rep.actionable else 0
    return 1


def cmd_flaky(a) -> int:
    hist = History(Path(a.db))
    rows = hist.flakiest(limit=a.limit, min_runs=a.min_runs)
    hist.close()
    if not rows:
        print("No flaky tests found yet (history needs at least a few runs).")
        return 0
    w = max(len(r[0]) for r in rows)
    print(f"{'test'.ljust(w)}  flip  fails  history (old -> new)")
    for tid, score, fails, n, seq in rows:
        print(f"{tid.ljust(w)}  {score:4.0%}  {fails:>2}/{n:<2}  {seq.replace('P', '.').replace('F', 'x')}")
    return 0


def cmd_rerun(a) -> int:
    results = parse_paths(_expand(a.reports))
    hist = History(Path(a.db)) if Path(a.db).exists() else None
    rep, _ = analyze(results, hist)
    if hist:
        hist.close()
    cmd = rerun_command(rep.clusters)
    print(cmd or "# nothing to re-run: no flaky/env/timing failures")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="qatriage", description="Triage a red test run in seconds.")
    p.add_argument("--version", action="version", version=f"qatriage {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    an = sub.add_parser("analyze", help="triage JUnit XML results")
    an.add_argument("reports", nargs="+", help="JUnit XML files, globs or folders (add rerun files too)")
    an.add_argument("--db", default=DEFAULT_DB, help=f"history database (default {DEFAULT_DB})")
    an.add_argument("--no-history", action="store_true", help="do not read or write history")
    an.add_argument("--dry-run", action="store_true", help="read history but do not record this run")
    an.add_argument("--label", help="label for this run, e.g. a build number or commit")
    an.add_argument("--html", help="write an HTML dashboard here")
    an.add_argument("--md", help="write a Markdown summary here (PR comment, Slack, Teams)")
    an.add_argument("--bugs", help="write a bug-report draft per product-bug cluster into this folder")
    an.add_argument("--json", action="store_true", help="print machine-readable JSON instead of text")
    an.add_argument("--quiet", action="store_true", help="no terminal output")
    an.add_argument("--title", default="Test run triage", help="title for the HTML report")
    an.add_argument("--ai", action="store_true", help="ask Claude for a second opinion per cluster")
    an.add_argument("--ai-max-clusters", type=int, default=25)
    an.add_argument("--gate", choices=["strict", "smart", "off"], default="strict",
                    help="exit code: strict = fail on any failure; smart = fail only if some failure "
                         "is not flaky/env; off = always 0")
    an.set_defaults(func=cmd_analyze)

    fl = sub.add_parser("flaky", help="list the flakiest tests from history")
    fl.add_argument("--db", default=DEFAULT_DB)
    fl.add_argument("--limit", type=int, default=20)
    fl.add_argument("--min-runs", type=int, default=4)
    fl.set_defaults(func=cmd_flaky)

    rr = sub.add_parser("rerun", help="print a pytest command for flaky/env/timing failures only")
    rr.add_argument("reports", nargs="+")
    rr.add_argument("--db", default=DEFAULT_DB)
    rr.set_defaults(func=cmd_rerun)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
