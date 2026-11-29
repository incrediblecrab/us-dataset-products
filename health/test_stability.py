from datetime import timedelta
from pathlib import Path

import pytest

# The checker and its fake GitHub API are standalone modules in the parent directory.
with pytest.MonkeyPatch.context() as imports:
    imports.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import health
    from test_health import NOW, run, workflow_api


def pipeline_rows(monkeypatch, runs):
    workflow_api(monkeypatch, runs)
    return health.check_pipeline("fed-pipeline", "test/repo", "test-token", NOW)


@pytest.mark.parametrize("age", [timedelta(hours=35, seconds=1), timedelta(hours=59)],
                         ids=["just-missed", "at-stale-limit"])
def test_stable_H1(monkeypatch, age):
    """A 'scheduled' warning, not an error, covers ages over 35 through 59 hours despite a newer successful dispatch."""
    rows = pipeline_rows(monkeypatch, [run(NOW - age), run(NOW, event="workflow_dispatch")])
    assert any(row.status == "warning" and "scheduled" in row.detail.lower() for row in rows)
    assert all(row.status != "error" for row in rows)


@pytest.mark.parametrize(
    ("age", "expected"),
    [(timedelta(hours=35), "ok"), (timedelta(hours=59, seconds=1), "error"), (None, "error")],
    ids=["at-missed-limit", "past-stale-limit", "empty-history"],
)
def test_floor_H1_schedule_limits(monkeypatch, age, expected):
    """The 'scheduled' check stays ok at exactly 35 hours but errors past 59 hours or with no runs at all."""
    runs = [] if age is None else [run(NOW - age)]
    rows = pipeline_rows(monkeypatch, runs)
    assert any(row.status == expected and "scheduled" in row.detail.lower() for row in rows)
    if expected == "ok":
        assert all(row.status not in ("warning", "error") for row in rows)


def h2_rows(monkeypatch, scheduled_result, dispatch_result):
    scheduled = run(NOW - timedelta(hours=2), conclusion=scheduled_result)
    dispatch = run(NOW - timedelta(hours=1), event="workflow_dispatch", conclusion=dispatch_result)
    rows = pipeline_rows(monkeypatch, [
        run(NOW - timedelta(hours=3), conclusion="cancelled"), scheduled, dispatch, run(NOW, conclusion=None),
    ])
    return scheduled, dispatch, rows


def test_stable_H2(monkeypatch):
    """A newer failed dispatch (a manual smoke test or a continuation) after a successful scheduled run only warns, naming the dispatch run; the scheduled run's ok verdict stands."""
    scheduled, dispatch, rows = h2_rows(monkeypatch, "success", "failure")
    assert any(row.status == "ok" and scheduled["html_url"] in row.detail for row in rows)
    assert any(row.status == "warning" and dispatch["html_url"] in row.detail for row in rows)
    assert all(row.status != "error" for row in rows)


def test_floor_H2_recovered_by_a_newer_success(monkeypatch):
    """A failed scheduled run followed by a newer successful run of any event is recovered: no error (the owner can clear a failure by re-running)."""
    scheduled, dispatch, rows = h2_rows(monkeypatch, "failure", "success")
    assert all(row.status != "error" for row in rows)
    assert any(row.status == "ok" and dispatch["html_url"] in row.detail for row in rows)


def test_floor_H2_failure_not_hidden_by_a_failed_dispatch(monkeypatch):
    """A failed scheduled run followed by a failed dispatch is still an error."""
    scheduled, dispatch, rows = h2_rows(monkeypatch, "failure", "failure")
    assert any(row.status == "error" for row in rows)


@pytest.mark.parametrize(("conclusion", "expected"), [
    ("failure", "error"), ("timed_out", "error"), ("cancelled", "warning"),
])
def test_floor_H2_scheduled_conclusions(monkeypatch, conclusion, expected):
    """A scheduled failure or timeout errors, and a cancellation only warns, each identifying the completed run by URL."""
    scheduled = run(NOW - timedelta(hours=1), conclusion=conclusion)
    rows = pipeline_rows(monkeypatch, [scheduled, run(NOW, conclusion=None)])
    assert any(row.status == expected and scheduled["html_url"] in row.detail for row in rows)
    if conclusion == "cancelled":
        assert all(row.status != "error" for row in rows)
