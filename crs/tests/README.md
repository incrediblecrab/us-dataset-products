# tests

Offline tests: `pip install '.[test]'`, then `python -m pytest -q`. No network or key; PDF tests are skipped without `pdftotext`.

**Objective:** pin down the behavior an unattended pipeline depends on. Each load-bearing check was also tested by planting the defect it should catch and confirming that a test fails.

**Inputs:** real API responses in [`fixtures/`](fixtures/README.md), and scripted fakes.

**Files:**

- `conftest.py`: a scripted CRS source, and a fetcher that serves fixtures by URL.
- `test_pipeline.py`: the sync loop: first sync, idle runs, changes, re-stamps, removals, retries, the suspect-listing guard, resumption, the writer lease, the probe's decision.
- `test_source.py`: rows from real API records, text renditions, bot challenges, listing pages, a pass with a few duplicates in place of products, and a listing page that is not a listing, asked again.
- `test_summaries.py`: summaries against a fake API that reorders ties: complete reads where offset paging skips, the daily check, removals.
- `test_constitution.py`: Constitution Annotated ids, listing, rows, a sync.
- `test_http.py`: pacing, challenges, quota exhaustion, missing keys, outages.
- `test_store.py`: partition keys, Parquet round trips, an empty partition written without a row group, the commit fence and which failures it retries, the same retry for every Hub read and the token trade (a refusal raised at once), no scratch left behind.
- `test_verify.py`: each planted data defect is named; exit 1. An unreconciled listing is read again after each wait and, if it never reconciles, leaves the last complete sync in place; stored products a duplicates-only pass omitted are confirmed and compared exactly.
- `test_card.py`: the products card's front matter and numbers.
- `test_cli.py`: exit codes (a source outage fails only once no run has finished for 72 hours), `$GITHUB_OUTPUT`, Trusted Publishing, dataset routing, and every workflow's commands, options, outputs and schedule.
- `test_workflow_actions.py`: the `history` job that keeps one issue open while the Hub refuses a workflow's squash, and the two composite actions in `../.github/actions`: `keep-one-issue` run with a fake `gh` (file, comment, close, retries) and `install-poppler` run with a fake `apt-get` (a failed update only warns, a failed install is retried, `pdftotext -v` must run).
