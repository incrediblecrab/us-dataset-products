"""Offline regressions for verification, retry bounds and evidence of a source deletion."""

from unittest.mock import Mock

import httpx
import pytest
import yaml
from huggingface_hub.errors import HfHubHTTPError

from crs_products import cli, summaries
from crs_products.http import Unavailable, _retry_after
from crs_products.source import CrsSource, InvalidListingPage
from crs_products.store import HubStore, retry_delay
from test_cli import DATASETS, WORKFLOWS, actions, outputs
from test_http import fetcher_with
from test_stability import HISTORY_STEPS, SLICE, SQUASH, local_args, published_hub, refetch_slice, serve, throttle, waits
from test_store import FlakyApi, http_error
from test_summaries import backfilled, item, run
from test_verify import edit_manifest, synced


@pytest.mark.parametrize("check,code,verified", [
    ("complete", 0, "true"), ("unavailable", 0, "false"), ("incomplete", 0, "false"),
    ("manifest-only", 0, "false"), ("corrupt", 1, "false"),
])
def test_r2_R1_verify_only_authorizes_squash_after_a_passing_live_comparison(synced, actions, monkeypatch, check, code, verified):
    store, state = synced
    products = [{"id": uid, "updateDate": stamp} for uid, stamp in state.units.items()]

    def answer(request):
        assert request.url.path == "/v3/crsreport"
        if check == "unavailable":
            return httpx.Response(429, headers={"Retry-After": "0"})
        offset = int(request.url.params["offset"])
        count = len(products) + (check == "incomplete")
        return httpx.Response(200, json={"pagination": {"count": count}, "CRSReports": products[offset:]})

    serve(monkeypatch, answer)
    if check == "corrupt":
        edit_manifest(store, lambda manifest: manifest["partitions"]["R40"].update(rows=4))
    args = ["verify", *local_args(store)]
    if check != "manifest-only":
        args.append("--live")
    assert cli.main(args) == code
    assert outputs(actions)["live_verified"] == verified


@pytest.mark.parametrize("name", ["crs-constitution.yml", "crs-pipeline.yml"])
def test_r2_R1_workflows_require_the_verify_steps_output(name):
    steps = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]["sync"]["steps"]
    verify, = [step for step in steps if "python -m crs_products verify " in step.get("run", "")]
    squash, = [step for step in steps if "python -m crs_products squash" in step.get("run", "")]
    assert steps.index(verify) < steps.index(squash)
    assert "--live" in verify["run"].split() and verify["env"]["DATA_GOV_API_KEY"] == "${{ secrets.DATA_GOV_API_KEY }}"
    assert squash["if"] == "${{ steps." + verify["id"] + ".outputs.live_verified == 'true' }}"


def test_r2_R1_summaries_keeps_its_manifest_only_verify():
    """Summaries runs no live comparison after a commit (its daily count check is the comparison with the API), so it cannot skip one: it keeps verify without --live and squashes after that verify passes, as before November 29, 2026. Adding --live there would add a full count pass to every committing run and fail runs whose backfill is still continuing."""
    steps = yaml.safe_load((WORKFLOWS / "crs-summaries.yml").read_text())["jobs"]["sync"]["steps"]
    verify, = [step for step in steps if "python -m crs_products verify " in step.get("run", "")]
    squash, = [step for step in steps if "python -m crs_products squash" in step.get("run", "")]
    assert "--live" not in verify["run"].split()
    assert squash["if"] == verify["if"] == "${{ !inputs.args && steps.sync.outputs.commits > 0 }}"


@pytest.mark.parametrize("step", HISTORY_STEPS)
@pytest.mark.parametrize("status,defer", [(501, False), (521, False), (408, False), (500, True), (502, True), (504, True)])
def test_r2_R2_squash_only_defers_busy_statuses(published_hub, step, status, defer):
    call = getattr(published_hub, step)
    call.side_effect = http_error(status)
    if defer and step == "list_repo_commits":  # SQUASH sets a zero threshold; this repo has one commit.
        assert cli.main(SQUASH) == 0
    else:
        with pytest.raises(HfHubHTTPError) as caught:
            cli.main(SQUASH)
        assert caught.value.response.status_code == status
    assert call.called
    if step == "list_repo_commits":
        published_hub.super_squash_history.assert_not_called()


@pytest.mark.parametrize("header", ["1000000", "9" * 5000], ids=["seven-digits", "over-int-limit"])
def test_r2_R3_long_numeric_retry_after_uses_the_source_cap(header, waits):
    replies = iter([httpx.Response(429, headers={"Retry-After": header}), httpx.Response(200, json={"ok": True})])
    fetcher = fetcher_with(lambda request: next(replies))
    try:
        assert fetcher.json("https://api.congress.gov/v3/crsreport") == {"ok": True}
    finally:
        fetcher.close()
    assert waits == [3600]


def test_r2_R4_hub_caps_each_retry_after_at_three_minutes(tmp_path, waits):
    api = FlakyApi(throttle(181), throttle(7), throttle(900))
    HubStore("x/y", workdir=tmp_path, api=api).close()
    assert api.calls == 4 and waits == [180, 120, 180]


@pytest.mark.parametrize("recovers", [False, True])
def test_r2_R5_non_json_products_page_retries_the_same_offset(recovers):
    urls = []
    product = {"id": "R40001"}

    def answer(request):
        urls.append(request.url)
        if recovers and len(urls) == 2:
            return httpx.Response(200, json={"pagination": {"count": 251}, "CRSReports": [product]})
        return httpx.Response(200, html="<html>Maintenance</html>")

    fetcher = fetcher_with(answer)
    source = CrsSource(fetcher)
    try:
        if recovers:
            assert source.page(250) == (251, [product])
        else:
            with pytest.raises(InvalidListingPage, match=r"offset 250.*3 attempts"):
                source.page(250)
    finally:
        fetcher.close()
    assert len(urls) == (2 if recovers else 3) and len(set(urls)) == 1
    assert urls[0].params["offset"] == "250"


def test_r2_R6_zero_count_with_summaries_preserves_the_slice(tmp_path, monkeypatch):
    summary = item(94, "hr", 1)
    api, store = backfilled(tmp_path, [summary])
    before, rows = store.read_manifest(), store.read_partition(SLICE)
    code, requests = refetch_slice(monkeypatch, api, store, {"pagination": {"count": 0}, "summaries": [summary]})
    after = store.read_manifest()
    last = after["runs"][-1]
    assert code == 0 and not last["finished"] and last["stopped"].startswith("Unavailable:")
    assert len(requests) == 3 and all(params == requests[0] for params in requests)
    assert after["partitions"][SLICE] == before["partitions"][SLICE] and after["listing"] == before["listing"]
    assert store.read_partition(SLICE) == rows


@pytest.mark.parametrize("bad_body", [[], {"message": "busy"}, {"summaries": {}}, {"pagination": {"count": 1}, "summaries": []}],
                         ids=["not-an-object", "missing-list", "not-a-list", "empty-despite-count"])
def test_r2_R7_malformed_bill_confirmation_cannot_remove_a_stored_version(tmp_path, monkeypatch, bad_body):
    api, store = backfilled(tmp_path, [item(94, "hr", 1)])
    before, rows = store.read_manifest(), store.read_partition(SLICE)
    api.hidden.add("94-hr-1-00")  # Counted but not listed: resync needs the bill's confirmation.
    path = "/bill/94/hr/1/summaries"
    original = api.json

    def answer(url, params=None):
        body = original(url, params)
        return bad_body if url == summaries.API + path else body

    monkeypatch.setattr(api, "json", answer)
    record, _ = run(store, api, refetch=True, only=frozenset({SLICE}))
    assert not record["finished"] and record["stopped"].startswith("Unavailable:") and record["removed"] == 0
    requests = api.listed(path)
    assert len(requests) == 3 and all(request == requests[0] for request in requests)
    after = store.read_manifest()
    assert after["partitions"][SLICE] == before["partitions"][SLICE] and after["listing"] == before["listing"]
    assert store.read_partition(SLICE) == rows


@pytest.mark.parametrize("responses,expected", [
    ([httpx.Response(404)], False),
    ([httpx.Response(200, json={"summaries": [None, {}, {"versionCode": "07"}]})], False),
    ([httpx.Response(200, json={"pagination": {"count": 1}, "summaries": []}),
      httpx.Response(200, json={"summaries": [None, {}, {"versionCode": "00"}]})], True),
    ([httpx.Response(200, content=b"null") for _ in range(3)], None),
], ids=["not-found", "no-match", "inconsistent-then-match", "json-null"])
def test_r3_A_bill_confirmation_distinguishes_absence_from_invalid_responses(responses, expected):
    send = Mock(side_effect=responses)
    fetcher = fetcher_with(send)
    source = summaries.SummariesSource(fetcher)
    try:
        if expected is None:
            with pytest.raises(Unavailable, match="3 attempts"):
                source.exists("94-hr-1-00")
        else:
            assert source.exists("94-hr-1-00") is expected
    finally:
        fetcher.close()
    assert send.call_count == len(responses) and len({call.args[0].url for call in send.call_args_list}) == 1


def test_r3_B_hub_retry_after_can_extend_but_not_shorten_backoff():
    delays = [retry_delay(throttle(header), attempt) for attempt, header in enumerate((7, 150, 0))]
    assert delays == [60, 150, 180]


@pytest.mark.parametrize("header,seconds", [("0000001", 1), ("0" * 5000, 0)], ids=["padded-one", "all-zeros"])
def test_r3_C_retry_after_counts_only_significant_digits(header, seconds):
    assert _retry_after(httpx.Response(429, headers={"Retry-After": header}), default=60) == seconds


@pytest.mark.parametrize("count,defers", [(4, True), (5, False)])
def test_r3_D_busy_squash_fails_only_above_twice_min_commits(published_hub, count, defers):
    published_hub.list_repo_commits.return_value = list(range(count))
    busy = http_error(503)
    published_hub.super_squash_history.side_effect = busy
    args = ["squash", "--repo", "x/y", "--min-commits", "2"]
    if defers:
        assert cli.main(args) == 0
    else:
        with pytest.raises(HfHubHTTPError) as caught:
            cli.main(args)
        assert caught.value is busy
    assert published_hub.super_squash_history.call_count == 4
