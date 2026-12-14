# qatriage: a triage agent for red test runs

A nightly run goes red with 40 failures. Usually the next hour goes to opening
each one, finding that 30 share one root cause, that 6 are the usual flaky
tests, that 3 come from a dead staging service, and that only one is a new bug.
Then you write that bug up by hand.

**qatriage does that first pass in a few seconds.** Give it the JUnit XML your
runner already writes (pytest, Maven/Gradle, Playwright, Jest, Cypress, Robot):

1. **Clusters failures by root cause.** Volatile parts of each error (ids,
   timestamps, ports, durations) are masked, so 30 failures become 1 card.
2. **Classifies each cluster** as product bug, flaky, environment/infra,
   test-code defect, UI/locator change, test data, or timing. Each verdict
   comes with a reason and a next step.
3. **Learns from history** (a local SQLite file). It works out flip rates,
   tells new failures from recurring ones ("first seen in run #6"), lists
   tests fixed since the last run, and flags tests that are getting slower.
4. **Detects pass-on-retry**: give it the original XML and the rerun XML, and
   a test that failed and then passed is marked flaky.
5. **Drafts bug reports** for product bugs: title, request, expected vs
   actual, captured response, repro command, affected tests, history. Secrets
   are masked.
6. **Prints a rerun command** for only the flaky, environment and timing
   failures.
7. **Writes a Markdown summary** to paste into a PR comment, Slack or Teams,
   and an **HTML dashboard**.
8. **Optional smart CI gate** (`--gate smart`): the build fails only when at
   least one failure needs action, not for known flaky or infra noise.
9. **Optional AI second opinion** (`--ai`): one Claude call per run, not per
   test, adds a root-cause hypothesis and a concrete next step to each
   cluster.

No dependencies for the core: Python 3.9+ standard library only.

## Limitations

- It reads test results; it does not run your tests or call your API.
- Labels come from fixed rules, so treat them as a first pass and confirm
  before filing a bug.
- It does not link a failure to the earlier one that caused it. A step that
  was skipped because a previous step failed is reported separately, possibly
  as a test-code defect.
- Flaky detection needs history from several runs, or a rerun file.
- Secret masking covers tokens, passwords, keys and emails. It does **not**
  mask names, phone numbers, account numbers or card numbers, so check reports
  and bug drafts before sharing or committing them.

## Install

```bash
pip install -e .            # core
pip install -e '.[ai]'      # + Claude second opinion
```

## Daily use

```bash
pytest --junitxml=reports/junit.xml || true
qatriage analyze reports/junit.xml --html triage.html --md triage.md --bugs bugs/
```

With a retry pass (for example `pytest --lf --junitxml=reports/rerun.xml`), pass both files:

```bash
qatriage analyze reports/junit.xml reports/rerun.xml
```

Other commands:

```bash
qatriage flaky                       # flakiest tests across history
qatriage rerun reports/junit.xml     # pytest command for flaky/env/timing failures only
qatriage analyze reports/ --json     # machine-readable, for your own tooling
```

Try the demo (8 nightly runs of a shop API + UI suite with planted bugs, flakes and outages):

```bash
python examples/make_demo.py demo
for i in 1 2 3 4 5 6 7; do qatriage analyze demo/run0$i.xml --db demo/history.db --quiet --gate off; done
qatriage analyze demo/run08.xml demo/run08-rerun.xml --db demo/history.db --html demo/report.html --bugs demo/bugs
```

## AI mode

```bash
ant auth login   # or set ANTHROPIC_API_KEY
qatriage analyze reports/junit.xml --ai --html triage.html
```

Only the clusters are sent: the error pattern, a trimmed sample trace, test
names and history facts. The whole payload goes through secret masking first
(bearer tokens, JWTs, `password=`, API keys, AWS/GitHub keys, emails). Check
your company's policy before you send test output to an external API. If the
AI call fails, the rule-based results are still produced.

## In CI (GitHub Actions)

```yaml
- name: Run tests
  run: pytest --junitxml=reports/junit.xml
  continue-on-error: true
- name: Restore triage history
  uses: actions/cache@v4
  with:
    path: .qatriage
    key: qatriage-${{ github.ref_name }}-${{ github.run_id }}
    restore-keys: qatriage-${{ github.ref_name }}-
- name: Triage
  run: |
    pip install ./qa-triage
    qatriage analyze reports/junit.xml --label "${{ github.sha }}" \
      --html triage.html --md triage.md --bugs bugs/ --gate smart
- name: Summary
  if: always()
  run: cat triage.md >> "$GITHUB_STEP_SUMMARY"
- uses: actions/upload-artifact@v4
  if: always()
  with: { name: triage, path: "triage.html\nbugs/" }
```

The same works in Jenkins, GitLab or Azure DevOps. What matters is keeping
`.qatriage/history.db` between runs (cache, artifact or a shared volume).

## Exit codes (`--gate`)

| gate | exits 1 when |
|---|---|
| `strict` (default) | any test failed |
| `smart` | a failure is not classified as flaky or environment |
| `off` | never |

## Teaching it new patterns

The rules are in `qatriage/classifier.py` (`RULES`): a category, a
confidence, a regex and a reason. Add your team's own signatures there (an
internal gateway error, a known SSO timeout) and add a case to
`tests/test_qatriage.py`.

## Layout

```
qatriage/parser.py       JUnit XML from any runner, retry merging
qatriage/fingerprint.py  error normalization and signatures
qatriage/classifier.py   rules + history overrides
qatriage/history.py      SQLite run history, flip rate, slowdowns
qatriage/engine.py       clustering and ranking
qatriage/ai.py           optional Claude second opinion (redacted)
qatriage/report.py       terminal, Markdown, HTML, bug drafts, rerun command
```
