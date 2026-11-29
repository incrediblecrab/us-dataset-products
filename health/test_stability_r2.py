from datetime import timedelta

import pytest

from test_health import NOW, run
from test_stability import pipeline_rows


@pytest.mark.parametrize("scheduled_result", ["cancelled", "failure", "timed_out"])
@pytest.mark.parametrize("dispatch_result", ["failure", "timed_out"])
def test_r3_H3_newer_failure_names_the_dispatch_as_an_error(monkeypatch, scheduled_result, dispatch_result):
    scheduled = run(NOW - timedelta(hours=2), conclusion=scheduled_result)
    dispatch = run(NOW - timedelta(hours=1), "workflow_dispatch", dispatch_result)
    rows = pipeline_rows(monkeypatch, [run(NOW - timedelta(days=1)), scheduled, dispatch])
    assert [row.status for row in rows if dispatch["html_url"] in row.detail] == ["error"]


@pytest.mark.parametrize(("hours", "prior_result", "expected"), [
    (36, "failure", "warning"), (60, "timed_out", "error"), (4, "cancelled", "unknown"), (60, "cancelled", "error"),
])
def test_r3_H4_cancellation_does_not_reset_schedule_age(monkeypatch, hours, prior_result, expected):
    prior = run(NOW - timedelta(hours=hours), conclusion=prior_result, updated_at=NOW - timedelta(hours=2))
    cancelled = run(NOW - timedelta(hours=1), conclusion="cancelled")
    older = [] if prior_result == "cancelled" else [run(NOW - timedelta(days=4))]
    outcome, timing = pipeline_rows(monkeypatch, [*older, prior, cancelled])
    assert outcome.status == "warning" and cancelled["html_url"] in outcome.detail
    assert timing.status == expected and "scheduled" in timing.detail.lower()


@pytest.mark.parametrize(("schedule_result", "rerun_result", "expected"), [
    ("failure", "success", "ok"), ("success", "failure", "warning"),
])
@pytest.mark.parametrize(("created_hours_ago", "seconds_after"), [(48, 1), (48, 0), (1, -1)],
                         ids=["later-completion", "equal-completion", "earlier-completion"])
def test_r3_H5_rerun_order_uses_completion(monkeypatch, schedule_result, rerun_result, expected,
                                          created_hours_ago, seconds_after):
    finished = NOW - timedelta(minutes=5)
    scheduled = run(NOW - timedelta(hours=2), conclusion=schedule_result, updated_at=finished)
    rerun = run(NOW - timedelta(hours=created_hours_ago), "workflow_dispatch", rerun_result,
                updated_at=finished + timedelta(seconds=seconds_after))
    # The older-created re-run is on the next API page, behind newer-created successes.
    intervening = [run(NOW - timedelta(hours=3, minutes=i), "workflow_dispatch") for i in range(100)]
    rows = pipeline_rows(monkeypatch, [scheduled, *intervening, rerun])
    assert [row.status for row in rows if rerun["html_url"] in row.detail] == ([expected] if seconds_after >= 0 else [])
    assert any(row.status == "error" for row in rows) == (schedule_result == "failure" and seconds_after < 0)
