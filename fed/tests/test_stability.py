"""Offline acceptance tests for the publication checks and history maintenance."""

import time
from contextlib import closing
from math import inf
from unittest.mock import Mock

import httpx
import huggingface_hub
import pytest
from huggingface_hub.errors import HfHubHTTPError

from conftest import FakeFetcher, local_store
from fed_products import board, cli, minneapolis, store as store_module
from fed_products.beige_book import BeigeBookSource
from fed_products.http import Unavailable
from fed_products.pipeline import Context, sync
from test_cli import actions, outputs
from test_http import fetcher_with
from test_store import FakeApi, http_error
from test_verify import edit_manifest

MP = f"{board.BASE}/monetarypolicy/"
HISTORICAL = f"{MP}fomchistorical2020.htm"
PRE_REDBOOK = f"{MP}fomchistorical1969.htm"
PAGE_RETRIES = 2
PROBE = ["probe", "--repo", "x/y"]
SQUASH = ["squash", "--repo", "x/y", "--min-commits", "0"]


@pytest.fixture
def pages(monkeypatch):
    """List one edition; serve its report, the 1969 historical page and the sitemap from recordings."""
    pages = FakeFetcher({
        board.LANDING: b'<table><tr><th id="year">2021</th></tr><tr><td>January 13</td></tr></table>',
        board.ARCHIVE: b'<a href="beigebook2020.htm">2020</a>',
        f"{MP}beigebook2020.htm": b'<table><tr><th id="year">2020</th></tr><tr><td>January 15</td>'
                                  b'<td><a href="beigebook202001.htm">HTML</a></td></tr></table>',
        board.HISTORICAL_INDEX: b'<a href="fomchistorical1969.htm">1969</a><a href="fomchistorical2020.htm">2020</a>',
        HISTORICAL: b'<p><a href="files/BeigeBook_20200115.pdf">Beige Book (PDF)</a></p>',
    })

    def respond(request):
        return pages.get(str(request.url), request.headers)

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cli, "Fetcher", lambda: fetcher_with(respond, max_retries=PAGE_RETRIES))
    return pages


def live_args(store):
    return ["verify", "--live", "--local", str(store.root)]


@pytest.fixture
def published(tmp_path, pages, capsys):
    """A complete revision that has passed live verification before the fault is introduced."""
    with closing(local_store(tmp_path)) as store:
        run = sync(Context(store=store, deadline=inf), BeigeBookSource(pages))
        assert run["stopped"] is None and run["fetched"] == 1 and run["commits"] > 0
        assert cli.main(live_args(store)) == 0
        pages.requests.clear()
        capsys.readouterr()
        yield store


def stored_files(store):
    return {path: (store.root / path).read_bytes() for path in store.list_files()}


def assert_cli_fails(argv, boundary_error):
    """An uncaught boundary error, like a nonzero return from main, fails python -m fed_products."""
    try:
        code = cli.main(argv)
    except boundary_error:
        return
    assert code not in (None, 0)


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: live comparison skip for an unavailable Board or Minneapolis page. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
@pytest.mark.parametrize(("url", "response"), [
    pytest.param(PRE_REDBOOK, 503, id="board-503"),
    pytest.param(minneapolis.SITEMAP, httpx.ReadTimeout("sitemap timed out"), id="minneapolis-timeout"),
])
def test_stable_F1(published, pages, capsys, url, response):
    """Exhausted source retries print 'live comparison skipped' and exit 0 without changing valid stored files."""
    before = stored_files(published)
    pages.routes[url] = response
    assert cli.main(live_args(published)) == 0
    assert "live comparison skipped" in "\n".join(capsys.readouterr())
    assert pages.urls().count(url) == PAGE_RETRIES + 1
    assert stored_files(published) == before


def test_floor_F1_stored_corruption(published, pages):
    """A stored checksum mismatch fails live verification both with readable pages and during an outage."""
    edit_manifest(published, lambda manifest: manifest["partitions"]["2020"].update(sha256="0" * 64))
    argv = live_args(published)
    assert cli.main(argv) not in (None, 0)
    pages.routes[PRE_REDBOOK] = 503
    assert_cli_fails(argv, Unavailable)


def test_floor_F1_live_mismatch(published, pages):
    """A readable list naming an unstored edition in a complete year still fails live verification."""
    pages.routes[HISTORICAL] += b'<p><a href="files/BeigeBook_20200304.pdf">March Beige Book (PDF)</a></p>'
    assert cli.main(["verify", "--local", str(published.root)]) == 0
    assert cli.main(live_args(published)) not in (None, 0)


@pytest.fixture
def fake_hub(monkeypatch, actions, pages):
    api = FakeApi()
    factory = Mock(return_value=api)
    monkeypatch.setattr(store_module, "HfApi", factory)
    monkeypatch.setattr(huggingface_hub, "HfApi", factory)
    return api


def test_stable_F4(fake_hub, actions, capsys):
    """Exhausted Hub 408s print 'probe skipped', write needed=false to GitHub's output file and exit 0."""
    fake_hub.dataset_info = Mock(side_effect=http_error(408))
    assert cli.main(PROBE) == 0
    assert "probe skipped" in "\n".join(capsys.readouterr())
    assert outputs(actions) == {"needed": "false"}
    assert fake_hub.dataset_info.call_count == store_module.HUB_ATTEMPTS


@pytest.mark.parametrize("status", [401, 404])
def test_floor_F4_hub_refusal(fake_hub, status):
    """A Hub 401 or 404 still fails the probe."""
    fake_hub.dataset_info = Mock(side_effect=http_error(status))
    assert_cli_fails(PROBE, HfHubHTTPError)
    assert fake_hub.dataset_info.called


@pytest.fixture(params=["count", "squash"])
def history_call(request, fake_hub, published):
    """Serve the verified revision on the fake Hub; its history exceeds --min-commits 0."""
    fake_hub.files.update(stored_files(published))
    fake_hub.list_repo_commits = Mock(return_value=published.commits)
    fake_hub.super_squash_history = Mock()
    return fake_hub.list_repo_commits if request.param == "count" else fake_hub.super_squash_history


@pytest.mark.parametrize("fault", [429, 503, "transport"])
def test_stable_F5(fake_hub, history_call, capsys, fault):
    """After verify passes, exhausted history calls leave files unchanged, print a line starting '::warning::' and exit 0."""
    before = fake_hub.files.copy()
    history_call.side_effect = httpx.ConnectError("Hub disconnected") if fault == "transport" else http_error(fault)
    fake_hub.list_repo_commits.return_value = [{}] * 10  # 10 commits: over a threshold of 6 and within twice it, where a busy Hub defers (revised November 29, 2026: past twice the threshold a busy squash fails)
    assert cli.main(["squash", "--repo", "x/y", "--min-commits", "6"]) == 0
    output = "\n".join(capsys.readouterr())
    assert any(line.startswith("::warning::") for line in output.splitlines()), output
    assert history_call.call_count == store_module.HUB_ATTEMPTS
    if history_call is fake_hub.list_repo_commits:
        fake_hub.super_squash_history.assert_not_called()
    assert fake_hub.files == before


@pytest.mark.parametrize("status", [401, 403])
def test_floor_F5_hub_refusal(fake_hub, history_call, status):
    """A 401 or 403 counting commits still fails the command: that call is the first to use the traded token. Revised December 16, 2026: a job's refused squash warns and writes history=refused (the Hub answered 401 to every CRS summaries squash from December 12), while a squash refused on the Mac still fails."""
    history_call.side_effect = http_error(status)
    if history_call is fake_hub.list_repo_commits:
        assert_cli_fails(SQUASH, HfHubHTTPError)
    else:
        assert cli.main(SQUASH) == 0
    assert history_call.called


def test_a_job_s_refused_squash_warns_and_names_the_mac_command(fake_hub, published, tmp_path, monkeypatch, capsys):
    fake_hub.list_repo_commits = Mock(return_value=published.commits)
    fake_hub.super_squash_history = Mock(side_effect=http_error(401))
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert cli.main(SQUASH) == 0
    assert fake_hub.super_squash_history.call_count == 1, "a refusal is not retried"
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert written["history"] == "refused" and written["history_title"] == "fed: squash the history of x/y from the Mac"
    assert "(HTTP 401)" in written["history_message"] and "`cd fed && keychain-env run -- .venv/bin/python -m fed_products squash --repo x/y --min-commits 0`" in written["history_message"]
    assert any(line.startswith("::warning::x/y has") for line in capsys.readouterr().out.splitlines())


def test_a_refused_squash_run_from_the_mac_fails(fake_hub, published, monkeypatch):
    fake_hub.list_repo_commits = Mock(return_value=published.commits)
    fake_hub.super_squash_history = Mock(side_effect=http_error(401))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert_cli_fails(SQUASH, HfHubHTTPError)
