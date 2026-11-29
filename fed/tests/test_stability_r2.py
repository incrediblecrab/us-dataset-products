"""Offline regressions for Hub history maintenance after verification."""

from unittest.mock import Mock

import pytest
from huggingface_hub.errors import HfHubHTTPError

from fed_products import cli
from fed_products.store import HUB_ATTEMPTS
from test_cli import actions
from test_stability import SQUASH, assert_cli_fails, fake_hub, history_call, pages, published
from test_store import http_error


@pytest.mark.parametrize("status", [501, 505])
def test_r2_R2_unlisted_server_errors_fail_history_maintenance(history_call, status):
    error = http_error(status)
    history_call.side_effect = error
    with pytest.raises(HfHubHTTPError) as caught:
        cli.main(SQUASH)
    assert caught.value is error
    history_call.assert_called_once()


@pytest.mark.parametrize(("options", "commits", "defer"), [
    ([], 2 * cli.SQUASH_AFTER_COMMITS + 1, False),
    (["--min-commits", "3"], 6, True),
    (["--min-commits", "3"], 7, False),
    (["--min-commits", "0"], 1, False),
])
def test_r3_D_busy_squash_defers_only_through_twice_the_threshold(fake_hub, capsys, options, commits, defer):
    fake_hub.list_repo_commits = Mock(return_value=[None] * commits)
    fake_hub.super_squash_history = Mock(side_effect=http_error(503))
    argv = ["squash", "--repo", "x/y", *options]
    if defer:
        assert cli.main(argv) == 0
        assert "::warning::" in capsys.readouterr().err
    else:
        assert_cli_fails(argv, HfHubHTTPError)
    assert fake_hub.super_squash_history.call_count == HUB_ATTEMPTS
