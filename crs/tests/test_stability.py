"""Acceptance tests for publishing through source outages and transient Hub failures."""

import time
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import huggingface_hub
import pytest
from huggingface_hub.errors import HfHubHTTPError

from crs_products import cli, pipeline, summaries
from crs_products.store import HubStore
from crs_products.verify import verify
from conftest import ScriptedSource
from test_http import fetcher_with
from test_store import FakeApi, FlakyApi, http_error
from test_summaries import backfilled, item
from test_verify import edit_manifest, synced


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Keep local runs independent of the enclosing workflow and record sleeps without waiting."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    return delays


def local_args(store):
    return ["--local", str(store.root), "--workdir", str(store.root.parent)]


def advance_clock(monkeypatch, hours):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(hours=hours)

    monkeypatch.setattr(pipeline, "datetime", Later)


def serve(monkeypatch, handler):
    send = Mock(side_effect=handler)
    monkeypatch.setattr(cli, "Fetcher", partial(fetcher_with, send))
    return send


SLICE = "094-hr"
SLICE_PATH = "/summaries/94/hr"


def refetch_slice(monkeypatch, api, store, bad_body=None):
    api.requests.clear()

    def answer(request):
        url = str(request.url).partition("?")[0]
        body = api.json(url, dict(request.url.params))
        if url == f"{summaries.API}{SLICE_PATH}":
            if len(api.listed(SLICE_PATH)) > 3:
                pytest.fail("queried the slice past the listing retry limit")
            if bad_body is not None:
                body = bad_body
        return httpx.Response(200, json=body)

    serve(monkeypatch, answer)
    code = cli.main(["run", "--dataset", "summaries", "--refetch", "--partitions", SLICE, *local_args(store)])
    return code, [params for _, params in api.listed(SLICE_PATH)]


@pytest.mark.parametrize("body, size, hours", [
    pytest.param({"message": "temporarily unavailable"}, 1, 71, id="missing-envelope"),
    pytest.param({"summaries": []}, 11, 73, id="missing-pagination-above-removal-guard-past-grace"),
    pytest.param({"pagination": [], "summaries": []}, 1, 71, id="pagination-not-an-object"),
    pytest.param({"pagination": {}, "summaries": []}, 1, 71, id="missing-count"),
    pytest.param({"pagination": {"count": "0"}, "summaries": []}, 1, 71, id="string-count"),
    pytest.param({"pagination": {"count": False}, "summaries": []}, 1, 71, id="boolean-count"),
    pytest.param({"pagination": {"count": 0}}, 1, 71, id="missing-summaries"),
    pytest.param({"pagination": {"count": 0}, "summaries": {}}, 1, 71, id="summaries-not-a-list"),
])
def test_stable_C3(tmp_path, monkeypatch, body, size, hours):
    """Retry the malformed page, then record a stop without changing its rows or partition; pass only within 72 hours."""
    api, store = backfilled(tmp_path, [item(94, "hr", n) for n in range(1, size + 1)])
    before = store.read_manifest()
    rows = store.read_partition(SLICE)
    entry = before["partitions"][SLICE]
    assert entry["complete"] and entry["listed"] == entry["rows"] == len(rows) == size
    advance_clock(monkeypatch, hours)

    code, requests = refetch_slice(monkeypatch, api, store, body)

    after = store.read_manifest()
    assert store.read_partition(SLICE) == rows
    assert after["partitions"][SLICE] == entry
    assert after["listing"] == before["listing"]
    stopped = after["runs"][-1]
    assert stopped["finished"] is False and stopped["stopped"]
    assert 1 < len(requests) <= 3 and all(params == requests[0] for params in requests)
    assert code == (0 if hours < 72 else 1)


def test_floor_C3_genuine_empty_slice(tmp_path, monkeypatch):
    """A genuine {"pagination": {"count": 0}, "summaries": []} clears the slice in one request without a stop."""
    api, store = backfilled(tmp_path, [item(94, "hr", 1)])
    assert store.read_partition(SLICE)
    api.items.clear()

    code, requests = refetch_slice(monkeypatch, api, store)

    manifest = store.read_manifest()
    run, entry = manifest["runs"][-1], manifest["partitions"][SLICE]
    assert code == 0 and len(requests) == 1
    assert run["finished"] and run["stopped"] is None and run["removed"] == 1
    assert entry["complete"] and entry["listed"] == entry["rows"] == 0
    assert store.read_partition(SLICE) == []


@pytest.fixture
def malformed_listing(monkeypatch):
    bodies = iter([{"CRSReports": []}, {"pagination": {"count": 4}}, {}])

    def answer(request):
        assert request.url.path == "/v3/crsreport" and request.url.params["offset"] == "0"
        body = next(bodies, None)
        assert body is not None, "retried a malformed products listing more than twice"
        return httpx.Response(200, json=body)

    return serve(monkeypatch, answer)


def test_stable_C1(synced, malformed_listing, capsys):
    """After three malformed listing responses, intact data pass verify --live with 'live comparison skipped'."""
    store, _ = synced
    assert cli.main(["verify", "--live", *local_args(store)]) == 0
    assert malformed_listing.call_count == 3
    assert "live comparison skipped" in "\n".join(capsys.readouterr())


def test_floor_C1_corrupt_manifest(synced, malformed_listing):
    """A stored row-count mismatch still fails verification when the live products listing is malformed."""
    store, _ = synced
    edit_manifest(store, lambda m: m["partitions"]["R40"].update(rows=4))
    args = ["verify", *local_args(store)]
    assert cli.main(args) == 1
    try:
        code = cli.main([*args, "--live"])
    except ValueError:
        # Today the exhausted listing raises out of main, a nonzero process exit.
        assert malformed_listing.call_count == 3
    else:
        assert code not in (None, 0)


@pytest.fixture
def quota(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")

    def answer(request):
        assert request.url.host == "api.congress.gov" and request.url.path == "/v3/crsreport"
        return httpx.Response(429, headers={"Retry-After": "0"})

    return serve(monkeypatch, answer)


def quota_run(store):
    listing = store.read_manifest()["listing"]
    code = cli.main(["run", *local_args(store)])
    manifest = store.read_manifest()
    run = manifest["runs"][-1]
    assert run["finished"] is False and "429" in (run["stopped"] or "")
    assert manifest["listing"] == listing
    return code


@pytest.mark.parametrize("command", ["run", "verify"])
def test_stable_C5(synced, monkeypatch, quota, capsys, command):
    """Inside grace, sync records a '429' stop and succeeds; verify --live succeeds with 'live comparison skipped'."""
    store, _ = synced
    advance_clock(monkeypatch, 71)
    if command == "run":
        assert quota_run(store) == 0
    else:
        assert cli.main(["verify", "--live", *local_args(store)]) == 0
        assert "live comparison skipped" in "\n".join(capsys.readouterr())
    assert quota.call_count == 3


def test_floor_C5_quota_past_grace(synced, monkeypatch, quota):
    """A sync stopped by source quota records '429' and fails 73 hours after the last finished run."""
    store, _ = synced
    advance_clock(monkeypatch, 73)
    assert quota_run(store) not in (None, 0)
    assert quota.call_count == 3


def throttle(seconds):
    error = http_error(429)
    error.response.headers["Retry-After"] = str(seconds)
    return error


def test_stable_C2(tmp_path, waits):
    """A Hub read honors numeric Retry-After up to 180 seconds, never waiting less than the ordinary delay (revised November 29, 2026: three 600-second waits could push a run past its job timeout, and a 1-second header made the retries faster than before), and uses the ordinary delay when the header is absent."""
    api = FlakyApi(throttle(7), throttle(900), http_error(429))
    HubStore("x/y", workdir=tmp_path, api=api).close()
    assert api.calls == 4
    assert waits == [60, 180, 180]


def test_floor_C2_exhausted_attempts(tmp_path, waits):
    """Headerless Hub 429s keep the 60/120/180-second waits; even a Retry-After on the fourth refusal cannot extend them."""
    api = FlakyApi(http_error(429), http_error(429), http_error(429), throttle(7))
    with pytest.raises(HfHubHTTPError) as error:
        HubStore("x/y", workdir=tmp_path, api=api)
    assert error.value.response.status_code == 429
    assert api.calls == 4 and waits == [60, 120, 180]


HISTORY_STEPS = ("list_repo_commits", "super_squash_history")
SQUASH = ["squash", "--repo", "x/y", "--min-commits", "0"]


@pytest.fixture
def published_hub(synced, monkeypatch):
    """Publish the same files that passed live verification to the in-memory Hub."""
    store, state = synced
    assert any("data/R40.parquet" in commit["files"] for commit in store.commits)
    assert verify(store, ScriptedSource(state))["problems"] == []
    api = FakeApi()
    operations = [SimpleNamespace(path_in_repo=p, path_or_fileobj=store.root / p) for p in store.list_files()]
    api.create_commit("x/y", operations, "Publish verified products", repo_type="dataset", parent_commit=api.head)
    api.list_repo_commits = Mock(return_value=api.commits)
    api.super_squash_history = Mock()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("HF_OIDC_RESOURCE", "datasets/x/y")
    monkeypatch.setattr(huggingface_hub, "HfApi", Mock(return_value=api))
    return api


@pytest.mark.parametrize("step", HISTORY_STEPS)
@pytest.mark.parametrize("fault", [429, 503, "timeout"])  # 521 was dropped November 29, 2026: only 429, 500, 502, 503, 504 and transport errors defer
def test_stable_C6(published_hub, capsys, step, fault):
    """After publication and verification, transient history failures preserve all files, exit zero and print a line starting '::warning::'."""
    files = published_hub.files.copy()
    call = getattr(published_hub, step)
    call.side_effect = httpx.ReadTimeout("Hub timed out") if fault == "timeout" else http_error(fault)
    published_hub.list_repo_commits.return_value = [{}] * 10  # 10 commits: over a threshold of 6 and within twice it, where a busy Hub defers (revised November 29, 2026: past twice the threshold a busy squash fails)

    assert cli.main(["squash", "--repo", "x/y", "--min-commits", "6"]) == 0
    assert call.called
    if step == "list_repo_commits":
        published_hub.super_squash_history.assert_not_called()
    assert any(line.startswith("::warning::") for line in "\n".join(capsys.readouterr()).splitlines())
    assert published_hub.files == files


@pytest.mark.parametrize("status", [401, 403])
def test_floor_C6_authorization_refused_listing(published_hub, status):
    """A Hub authorization refusal while listing history still exits nonzero: that call is the first to use the traded token, so a refusal there is a broken publisher."""
    published_hub.list_repo_commits.side_effect = http_error(status)
    try:
        code = cli.main(SQUASH)
    except HfHubHTTPError as error:
        assert error.response.status_code == status
    else:
        assert code not in (None, 0)
    published_hub.super_squash_history.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
def test_a_job_s_refused_squash_warns_and_names_the_mac_command(published_hub, tmp_path, monkeypatch, capsys, status):
    """Revised December 16, 2026: the Hub answered 401 to every crs-summaries squash from December 12, while the same token listed commits and committed. A job's refused squash warns, keeps every file and writes history=refused, with the title and the local command for the issue job."""
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    files = published_hub.files.copy()
    published_hub.super_squash_history.side_effect = http_error(status)
    assert cli.main(["squash", "--repo", "x/y", "--min-commits", "0"]) == 0
    assert published_hub.super_squash_history.call_count == 1, "a refusal is not retried"
    assert published_hub.files == files
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert written["history"] == "refused" and written["history_title"] == "crs: squash the history of x/y from the Mac"
    assert f"(HTTP {status})" in written["history_message"] and "`cd crs && keychain-env run -- .venv/bin/python -m crs_products squash --repo x/y --min-commits 0`" in written["history_message"]
    assert any(line.startswith("::warning::x/y has") for line in capsys.readouterr().out.splitlines())


def test_a_refused_squash_run_from_the_mac_fails(published_hub, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS")
    published_hub.super_squash_history.side_effect = http_error(401)
    with pytest.raises(HfHubHTTPError):
        cli.main(SQUASH)


@pytest.mark.parametrize("commits, history", [(1, "short"), (2, "squashed")])
def test_squash_writes_whether_the_history_is_short_or_squashed(published_hub, tmp_path, monkeypatch, commits, history):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    published_hub.list_repo_commits.return_value = [{}] * commits
    assert cli.main(["squash", "--repo", "x/y", "--min-commits", "1"]) == 0
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert written["history"] == history and written["history_title"] == "crs: squash the history of x/y from the Mac" and "\n" not in written["history_message"]
