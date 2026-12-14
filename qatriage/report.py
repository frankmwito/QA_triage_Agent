"""Outputs: terminal summary, Markdown (PR comment / Slack), HTML dashboard,
bug-report drafts, and rerun commands."""
from __future__ import annotations

import html
import json
import os
import re
import sys
from pathlib import Path
from typing import List, Optional

from . import classifier as C
from .ai import redact
from .engine import PRIORITY, Cluster, Report

# ---------------------------------------------------------------- helpers

def _fmt_dur(s: float) -> str:
    if s < 60:
        return f"{s:.1f}s"
    m, s = divmod(int(s), 60)
    return f"{m}m{s:02d}s" if m < 60 else f"{m // 60}h{m % 60:02d}m"


def _cause_badge(c: Cluster) -> str:
    if c.sig_history is None:
        return ""
    if c.sig_history.runs_with_it == 0:
        return "NEW"
    return f"seen in {c.sig_history.runs_with_it} earlier run(s), first in run #{c.sig_history.first_run}"


def _http_call(text: str) -> Optional[str]:
    m = re.search(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(https?://[^\s'\"]+|/[^\s'\"]*)", text)
    return f"{m.group(1)} {m.group(2)}" if m else None


def _expected_actual(text: str):
    pats = [
        (r"assert (.+?) == (.+?)(?=\s+\+\s+where|\n|$)", "actual_first"),
        (r"[Ee]xpected:? ?<?(.+?)>?,? but (?:was|got):? ?<?(.+?)>?(?:\n|$)", "expected_first"),
        (r"Expected:?\s+(.+?)\n\s*Received:?\s+(.+?)(?:\n|$)", "expected_first"),
    ]
    for p, order in pats:
        m = re.search(p, text)
        if m:
            a, b = m.group(1).strip(), m.group(2).strip()
            return (b, a) if order == "actual_first" else (a, b)
    return None


def rerun_command(clusters: List[Cluster], categories=(C.FLAKY, C.TIMING, C.ENV)) -> Optional[str]:
    ids = []
    for c in clusters:
        if c.verdict.category in categories:
            ids += [f.result.pytest_nodeid() for f in c.failures]
    if not ids:
        return None
    return "pytest " + " ".join(f"'{i}'" for i in ids)


# ---------------------------------------------------------------- terminal

_COLORS = {
    C.PRODUCT: "31;1", C.UNKNOWN: "35", C.LOCATOR: "36", C.TEST_CODE: "33",
    C.DATA: "35", C.TIMING: "33", C.ENV: "34", C.FLAKY: "90",
}


def render_terminal(rep: Report, ai_summary: str = "", color: Optional[bool] = None) -> str:
    if color is None:
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def paint(s, code):
        return f"\033[{code}m{s}\033[0m" if color else s

    out = []
    head = f"{rep.failed} failed / {rep.total} tests"
    if rep.failed == 0:
        out.append(paint(f"All {rep.total} tests passed ({rep.skipped} skipped).", "32;1"))
    else:
        out.append(paint(head, "31;1") + f"  ->  {len(rep.clusters)} root cause(s), "
                   f"{len(rep.actionable)} need action  (run #{rep.run_number}, {rep.history_runs} in history)")
    if ai_summary:
        out.append("")
        out.append(paint("AI summary: ", "1") + ai_summary)
    for i, c in enumerate(rep.clusters, 1):
        v = c.verdict
        out.append("")
        tag = paint(f"[{v.label}]", _COLORS.get(v.category, "0"))
        badge = _cause_badge(c)
        badge = f"  {paint(badge, '33;1') if badge == 'NEW' else paint(badge, '90')}" if badge else ""
        out.append(f"{i}. {tag} {c.size} test(s)  conf {v.confidence:.0%} ({v.source}){badge}")
        out.append(f"   {paint(c.pattern[:160], '1')}")
        if c.frame:
            out.append(f"   at {c.frame}")
        out.append(f"   why:  {v.reason}")
        out.append(f"   next: {c.ai['next_step'] if c.ai else v.action}")
        for f in c.failures[:5]:
            flags = []
            if f.is_new:
                flags.append("newly failing")
            if f.result.retried_pass:
                flags.append("passed on retry")
            if f.history and f.history.fail_streak > 1:
                flags.append(f"failing {f.history.fail_streak} runs in a row")
            out.append(f"     - {f.result.test_id}" + (paint(f"  ({', '.join(flags)})", "90") if flags else ""))
        if c.size > 5:
            out.append(f"     ... and {c.size - 5} more")
    if rep.fixed:
        out.append("")
        out.append(paint(f"Fixed since last run: {len(rep.fixed)}", "32") + " - " + ", ".join(rep.fixed[:5]))
    cmd = rerun_command(rep.clusters)
    if cmd:
        out.append("")
        out.append(paint("Re-run only the suspected flaky/env/timing failures:", "1"))
        out.append("  " + cmd)
    return "\n".join(out)


# ---------------------------------------------------------------- markdown

_EMOJI = {C.PRODUCT: "🐞", C.FLAKY: "🎲", C.ENV: "🌩️", C.TEST_CODE: "🧪", C.LOCATOR: "🧭",
          C.DATA: "🗃️", C.TIMING: "⏱️", C.UNKNOWN: "❓"}


def render_markdown(rep: Report, ai_summary: str = "") -> str:
    lines = []
    if rep.failed == 0:
        lines.append(f"### ✅ All {rep.total} tests passed")
        return "\n".join(lines) + "\n"
    counts = rep.count_by_category()
    parts = ", ".join(f"{_EMOJI[k]} {n} {C.LABELS[k].lower()}" for k, n in counts.items())
    lines.append(f"### ❌ {rep.failed} of {rep.total} tests failed: {len(rep.clusters)} root cause(s)")
    lines.append(f"{parts}  ")
    lines.append(f"**{len(rep.actionable)} need action**; the rest look like flakiness or infrastructure.")
    if ai_summary:
        lines.append("")
        lines.append(f"> {ai_summary}")
    lines.append("")
    lines.append("| # | Verdict | Tests | Error | Status | Next step |")
    lines.append("|---|---|---|---|---|---|")
    for i, c in enumerate(rep.clusters, 1):
        v = c.verdict
        badge = _cause_badge(c)
        badge = "🆕 new" if badge == "NEW" else (f"recurring ×{c.sig_history.runs_with_it}" if c.sig_history else "")
        nxt = (c.ai["next_step"] if c.ai else v.action).replace("|", "\\|")
        pat = c.pattern[:110].replace("|", "\\|").replace("`", "'")
        lines.append(f"| {i} | {_EMOJI[v.category]} {v.label} | {c.size} | `{pat}` | {badge} | {nxt} |")
    lines.append("")
    lines.append("<details><summary>Failing tests by root cause</summary>\n")
    for i, c in enumerate(rep.clusters, 1):
        lines.append(f"**{i}. {c.verdict.label}**: {c.verdict.reason}")
        for f in c.failures[:25]:
            lines.append(f"- `{f.result.test_id}`" + (" (newly failing)" if f.is_new else ""))
        lines.append("")
    lines.append("</details>")
    cmd = rerun_command(rep.clusters)
    if cmd:
        lines.append("")
        lines.append("Re-run suspected flaky/env/timing failures only:")
        lines.append(f"```bash\n{cmd}\n```")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- bug drafts

def render_bug(c: Cluster, run_label: str = "") -> str:
    s = c.sample
    text = f"{s.message}\n{s.trace}\n{s.stdout}"
    ea = _expected_actual(f"{s.message}\n{s.trace}")
    call = _http_call(text)
    title = (c.ai or {}).get("bug_title") or c.pattern[:100]
    tests = "\n".join(f"* {f.result.test_id}" for f in c.failures[:30])
    first = ""
    if c.sig_history and c.sig_history.first_run:
        first = f"First seen in run #{c.sig_history.first_run} ({c.sig_history.first_seen}); present in {c.sig_history.runs_with_it} earlier run(s)."
    elif c.sig_history is not None:
        first = "New in this run (not seen in earlier runs)."
    nodeids = " ".join(f"'{f.result.pytest_nodeid()}'" for f in c.failures[:10])
    body = [
        f"# {title}",
        "",
        "**Type:** Bug  ",
        f"**Detected by:** automated tests ({c.size} test(s) affected){f', run {run_label}' if run_label else ''}  ",
        f"**Triage confidence:** {c.verdict.confidence:.0%} ({c.verdict.source})  ",
        f"**History:** {first or 'no history available'}",
        "",
        "## Summary",
        (c.ai or {}).get("root_cause") or c.verdict.reason,
        "",
    ]
    if call:
        body += ["## Request", f"`{redact(call)}`", ""]
    if s.stdout.strip():
        body += ["## Captured output (response, logs)", "```", redact(s.stdout[-1500:]), "```", ""]
    body += ["## Steps to reproduce",
             "1. Run the failing test(s):",
             f"   ```bash\n   pytest {nodeids}\n   ```",
             "2. Or replay the request/flow above manually against the same environment.",
             ""]
    if ea:
        body += ["## Expected vs actual", f"* **Expected:** `{redact(ea[0])}`", f"* **Actual:** `{redact(ea[1])}`", ""]
    body += [
        "## Error",
        "```",
        redact(s.message[:1500]),
        "```",
        "",
        "<details><summary>Stack trace (tail)</summary>\n",
        "```",
        redact(s.trace[-3000:]),
        "```",
        "</details>",
        "",
        "## Affected tests",
        tests,
        "",
        "_Drafted by qatriage. Check it before filing._",
    ]
    return "\n".join(body) + "\n"


def write_bugs(rep: Report, folder: Path, run_label: str = "") -> List[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    for i, c in enumerate(rep.clusters, 1):
        if c.verdict.category != C.PRODUCT:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", c.pattern.lower())[:50].strip("-") or c.signature
        p = folder / f"BUG-{i:02d}-{slug}.md"
        p.write_text(render_bug(c, run_label), encoding="utf-8")
        written.append(p)
    return written


# ---------------------------------------------------------------- json

def render_json(rep: Report, ai_summary: str = "") -> str:
    return json.dumps({
        "total": rep.total, "passed": rep.passed, "failed": rep.failed, "skipped": rep.skipped,
        "run_number": rep.run_number, "ai_summary": ai_summary,
        "actionable_clusters": len(rep.actionable),
        "clusters": [{
            "signature": c.signature, "category": c.verdict.category, "label": c.verdict.label,
            "confidence": round(c.verdict.confidence, 2), "source": c.verdict.source,
            "reason": c.verdict.reason, "action": c.verdict.action, "pattern": c.pattern,
            "frame": c.frame, "new_cause": c.is_new_cause,
            "tests": [f.result.test_id for f in c.failures], "ai": c.ai,
        } for c in rep.clusters],
        "fixed": rep.fixed,
    }, indent=2)


# ---------------------------------------------------------------- html

# Categorical slots in fixed order (validated default palette), one per category.
_SLOT = {cat: i + 1 for i, cat in enumerate(PRIORITY)}
_LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
_DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def render_html(rep: Report, ai_summary: str = "", title: str = "Test run triage") -> str:
    light_vars = "".join(f"--s{i + 1}:{c};" for i, c in enumerate(_LIGHT))
    dark_vars = "".join(f"--s{i + 1}:{c};" for i, c in enumerate(_DARK))
    counts = rep.count_by_category()
    total_f = max(rep.failed, 1)

    seg_html = []
    legend_html = []
    for cat in PRIORITY:
        n = counts.get(cat, 0)
        if not n:
            continue
        slot = _SLOT[cat]
        pct = 100 * n / total_f
        tip = f"{C.LABELS[cat]}: {n} test(s), {pct:.0f}% of failures"
        seg_html.append(f'<div class="seg" style="flex:{n};background:var(--s{slot})" title="{_e(tip)}" '
                        f'tabindex="0" aria-label="{_e(tip)}"></div>')
        legend_html.append(f'<li><span class="sw" style="background:var(--s{slot})"></span>{_e(C.LABELS[cat])}'
                           f' <b>{n}</b></li>')

    cards = []
    for i, c in enumerate(rep.clusters, 1):
        v = c.verdict
        slot = _SLOT.get(v.category, 8)
        badge = _cause_badge(c)
        badge_html = ""
        if badge == "NEW":
            badge_html = '<span class="badge new">New cause</span>'
        elif badge:
            badge_html = f'<span class="badge">{_e(badge)}</span>'
        ai_html = ""
        if c.ai:
            ai_html = (f'<div class="ai"><span class="ai-tag">AI</span><p><b>Root cause:</b> {_e(c.ai["root_cause"])}</p>'
                       f'<p><b>Next step:</b> {_e(c.ai["next_step"])}</p></div>')
        tests = []
        for f in c.failures:
            flags = []
            if f.is_new:
                flags.append('<span class="flag">newly failing</span>')
            if f.result.retried_pass:
                flags.append('<span class="flag">passed on retry</span>')
            if f.history and f.history.runs_seen > 1:
                flags.append(f'<span class="flag mute">flip {f.history.flake_score:.0%}</span>')
            tests.append(f"<li><code>{_e(f.result.test_id)}</code> {''.join(flags)}</li>")
        cards.append(f"""
<article class="card" style="--cat:var(--s{slot})">
  <header>
    <span class="num">{i}</span>
    <span class="chip"><span class="sw" style="background:var(--s{slot})"></span>{_e(v.label)}</span>
    <span class="meta">{c.size} test{'s' if c.size != 1 else ''} · confidence {v.confidence:.0%} · {_e(v.source)}</span>
    {badge_html}
  </header>
  <p class="pattern">{_e(c.pattern)}</p>
  {f'<p class="frame">at <code>{_e(c.frame)}</code></p>' if c.frame else ''}
  <p><b>Why:</b> {_e(v.reason)}</p>
  <p><b>Do:</b> {_e(v.action)}</p>
  {ai_html}
  <details><summary>Tests ({c.size})</summary><ul class="tests">{''.join(tests)}</ul></details>
  <details><summary>Sample trace</summary><pre>{_e(redact(c.sample.trace[-4000:]) or redact(c.sample.message))}</pre></details>
</article>""")

    flaky_rows = []
    for tid, score, fails, n, seq in rep.flaky_top:
        dots = "".join(f'<i class="{"f" if ch == "F" else "p"}" title="{"fail" if ch == "F" else "pass"}"></i>' for ch in seq)
        flaky_rows.append(f"<tr><td><code>{_e(tid)}</code></td><td class='r'>{score:.0%}</td>"
                          f"<td class='r'>{fails}/{n}</td><td><span class='dots' aria-label='{_e(seq)}'>{dots}</span></td></tr>")
    slow_rows = [f"<tr><td><code>{_e(t)}</code></td><td class='r'>{_fmt_dur(m)}</td><td class='r'>{_fmt_dur(d)}</td>"
                 f"<td class='r'>{x:.1f}×</td></tr>" for t, m, d, x in rep.slow_trend]

    rerun = rerun_command(rep.clusters)
    pass_rate = 100 * rep.passed / max(rep.total - rep.skipped, 1)

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)}</title>
<style>
:root{{color-scheme:light;--bg:#f6f6f4;--surface:#ffffff;--text:#191919;--text2:#5f5f5f;--line:#e4e4e0;--code:#f0f0ec;{light_vars}}}
@media (prefers-color-scheme:dark){{:root{{color-scheme:dark;--bg:#121212;--surface:#1c1c1c;--text:#efefef;--text2:#a0a0a0;--line:#2e2e2e;--code:#262626;{dark_vars}}}}}
*{{box-sizing:border-box}}
body{{margin:0;font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--text)}}
main{{max-width:1080px;margin:0 auto;padding:32px 20px 64px}}
h1{{font-size:22px;margin:0 0 4px;letter-spacing:-.01em}} h2{{font-size:16px;margin:36px 0 12px}}
.sub{{color:var(--text2);margin:0 0 24px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:20px}}
.kpi{{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
.kpi .v{{font-size:28px;font-weight:650;font-variant-numeric:tabular-nums;line-height:1.1}}
.kpi .l{{color:var(--text2);font-size:13px}}
.panel{{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:16px}}
.bar{{display:flex;gap:2px;height:14px;margin:4px 0 12px}}
.seg{{border-radius:4px;min-width:6px}} .seg:focus{{outline:2px solid var(--text);outline-offset:2px}}
.legend{{display:flex;flex-wrap:wrap;gap:6px 18px;list-style:none;margin:0;padding:0;font-size:13px;color:var(--text2)}}
.legend b{{color:var(--text);font-weight:600}}
.sw{{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}}
.ai-summary{{border-left:3px solid var(--s7);padding:10px 14px;background:var(--surface);border-radius:0 8px 8px 0;margin:16px 0}}
.card{{background:var(--surface);border:1px solid var(--line);border-left:4px solid var(--cat);border-radius:10px;padding:14px 18px;margin-bottom:12px}}
.card header{{display:flex;flex-wrap:wrap;align-items:center;gap:10px}}
.num{{font-weight:700;color:var(--text2);font-variant-numeric:tabular-nums}}
.chip{{font-weight:600;font-size:13px;border:1px solid var(--line);border-radius:999px;padding:2px 10px}}
.meta{{color:var(--text2);font-size:13px}}
.badge{{font-size:12px;border-radius:6px;padding:1px 8px;background:var(--code);color:var(--text2)}}
.badge.new{{background:var(--text);color:var(--surface);font-weight:600}}
.pattern{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13.5px;background:var(--code);padding:8px 10px;border-radius:6px;overflow-x:auto;white-space:pre-wrap;word-break:break-word}}
.frame{{color:var(--text2);font-size:13px;margin-top:-6px}}
.card p{{margin:8px 0}}
.ai{{display:flex;flex-direction:column;gap:0;border:1px dashed var(--line);border-radius:8px;padding:4px 12px 6px;margin:10px 0;position:relative}}
.ai-tag{{position:absolute;top:-9px;left:10px;background:var(--surface);padding:0 6px;font-size:11px;font-weight:700;color:var(--text2);letter-spacing:.06em}}
details{{margin-top:6px}} summary{{cursor:pointer;color:var(--text2);font-size:13px}}
pre{{background:var(--code);padding:10px;border-radius:6px;overflow:auto;max-height:340px;font-size:12px}}
ul.tests{{margin:6px 0;padding-left:18px;font-size:13px}} code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}}
.flag{{font-size:11px;border:1px solid var(--line);border-radius:5px;padding:0 6px;margin-left:6px;color:var(--text)}}
.flag.mute{{color:var(--text2)}}
table{{width:100%;border-collapse:collapse;font-size:13px}} th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line)}}
th{{color:var(--text2);font-weight:600}} .r{{text-align:right;font-variant-numeric:tabular-nums}}
.dots{{display:inline-flex;gap:3px}} .dots i{{width:9px;height:9px;border-radius:2px;display:inline-block}}
.dots i.p{{background:var(--line)}} .dots i.f{{background:var(--text)}}
.cmd{{font-family:ui-monospace,Menlo,monospace;font-size:12.5px;background:var(--code);padding:10px;border-radius:6px;white-space:pre-wrap;word-break:break-all}}
.empty{{color:var(--text2)}}
</style></head><body><main>
<h1>{_e(title)}</h1>
<p class="sub">Run #{rep.run_number} · {rep.history_runs} earlier run(s) in history · total test time {_fmt_dur(rep.duration)}{' · AI-assisted' if rep.ai_used else ''}</p>
<section class="kpis">
  <div class="kpi"><div class="v">{rep.total}</div><div class="l">tests</div></div>
  <div class="kpi"><div class="v">{pass_rate:.1f}%</div><div class="l">pass rate ({rep.skipped} skipped)</div></div>
  <div class="kpi"><div class="v">{rep.failed}</div><div class="l">failed</div></div>
  <div class="kpi"><div class="v">{len(rep.clusters)}</div><div class="l">root causes</div></div>
  <div class="kpi"><div class="v">{len(rep.actionable)}</div><div class="l">need action</div></div>
</section>
{f'<div class="panel"><div class="bar" role="img" aria-label="Failures by verdict">{"".join(seg_html)}</div><ul class="legend">{"".join(legend_html)}</ul></div>' if rep.failed else '<p class="panel">All tests passed.</p>'}
{f'<div class="ai-summary"><b>AI summary.</b> {_e(ai_summary)}</div>' if ai_summary else ''}
<h2>Root causes, most urgent first</h2>
{''.join(cards) or '<p class="empty">Nothing to triage.</p>'}
{f'<h2>Re-run only the suspected flaky / env / timing failures</h2><div class="cmd">{_e(rerun)}</div>' if rerun else ''}
<h2>Flakiest tests (from history)</h2>
{('<div class="panel"><table><thead><tr><th>Test</th><th class="r">Flip rate</th><th class="r">Fails</th><th>Recent runs (oldest → newest; dark = fail)</th></tr></thead><tbody>' + ''.join(flaky_rows) + '</tbody></table></div>') if flaky_rows else '<p class="empty">Not enough history yet. It builds up as you run qatriage on each CI run.</p>'}
{('<h2>Getting slower (latest run vs. median of passing runs)</h2><div class="panel"><table><thead><tr><th>Test</th><th class="r">Median</th><th class="r">Now</th><th class="r">Change</th></tr></thead><tbody>' + ''.join(slow_rows) + '</tbody></table></div>') if slow_rows else ''}
{f'<h2>Fixed since last run</h2><ul class="tests">' + ''.join(f'<li><code>{_e(t)}</code></li>' for t in rep.fixed) + '</ul>' if rep.fixed else ''}
</main></body></html>
"""
