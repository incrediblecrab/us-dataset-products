"""python -m scotus_products squash: each of the seven Hub datasets is squashed past --min-commits; in a job a squash the Hub refuses warns and is reported for the history job's issue, as in crs and fed."""

from pathlib import Path

import httpx
import huggingface_hub
import pytest
import yaml
from huggingface_hub.errors import HfHubHTTPError

from scotus_products import cli, store

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "scotus-pipeline.yml"
REPOS = cli.hub_repos()


def http_error(status):
    return HfHubHTTPError(f"HTTP {status}", response=httpx.Response(status, request=httpx.Request("POST", "https://huggingface.co/api/datasets/x/super-squash/main")))


class FakeHub:
    """Commit counts per repo, and the failures its calls raise."""

    def __init__(self, counts, list_fails=None, squash_fails=None):
        self.counts, self.list_fails, self.squash_fails = counts, list_fails or {}, squash_fails or {}
        self.squashed, self.squash_calls = [], {}

    def api(self, token=None):
        return self

    def list_repo_commits(self, repo_id, repo_type):
        if repo_id in self.list_fails:
            raise self.list_fails[repo_id]
        return [None] * self.counts[repo_id]

    def super_squash_history(self, repo_id, repo_type, commit_message):
        self.squash_calls[repo_id] = self.squash_calls.get(repo_id, 0) + 1
        if repo_id in self.squash_fails:
            raise self.squash_fails[repo_id]
        self.squashed.append(repo_id)


@pytest.fixture
def actions(tmp_path, monkeypatch):
    output = tmp_path / "github_output"
    output.touch()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    traded = []
    monkeypatch.setattr(cli, "trusted_publishing", traded.append)
    monkeypatch.setattr(store.time, "sleep", lambda seconds: None)
    return output, traded


def hub(monkeypatch, counts, **fails):
    fake = FakeHub({repo: counts.get(repo, 1) for repo in REPOS}, **fails)
    monkeypatch.setattr(huggingface_hub, "HfApi", fake.api)
    return fake


def written(output):
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def test_the_seven_repos_are_every_category_and_the_cases_dataset():
    assert len(REPOS) == len(set(REPOS)) == 7 and REPOS[-1] == "incrediblecrab/us-scotus-cases"


def test_only_histories_past_the_threshold_are_squashed_each_with_its_own_token(actions, monkeypatch):
    output, traded = actions
    fake = hub(monkeypatch, {REPOS[0]: 1001, REPOS[2]: 1000})
    assert cli.main(["squash"]) == 0
    assert fake.squashed == [REPOS[0]] and traded == REPOS
    assert written(output)["history"] == "squashed" and written(output)["history_title"] == cli.ISSUE_TITLE


def test_all_short_writes_short(actions, monkeypatch):
    output, _ = actions
    hub(monkeypatch, {})
    assert cli.main(["squash"]) == 0
    assert written(output)["history"] == "short"


@pytest.mark.parametrize("status", [401, 403])
def test_a_job_s_refused_squash_warns_names_the_mac_command_and_goes_on(actions, monkeypatch, capsys, status):
    output, _ = actions
    fake = hub(monkeypatch, {REPOS[0]: 1087, REPOS[1]: 1050}, squash_fails={REPOS[0]: http_error(status)})
    assert cli.main(["squash"]) == 0
    assert fake.squash_calls[REPOS[0]] == 1, "a refusal is not retried"
    assert fake.squashed == [REPOS[1]], "the other repos are still squashed"
    values = written(output)
    assert values["history"] == "refused" and f"{REPOS[0]} (1087 commits)" in values["history_message"] and REPOS[1] not in values["history_message"]
    assert "`cd scotus && keychain-env run -- .venv/bin/python -m scotus_products squash --min-commits 1000`" in values["history_message"]
    assert f"::warning::{REPOS[0]} has 1087 commits" in capsys.readouterr().out


def test_a_refusal_wins_over_a_deferral(actions, monkeypatch):
    output, _ = actions
    hub(monkeypatch, {REPOS[0]: 1087, REPOS[1]: 1050}, squash_fails={REPOS[0]: http_error(401), REPOS[1]: http_error(503)})
    assert cli.main(["squash"]) == 0
    assert written(output)["history"] == "refused"


def test_a_refused_squash_run_from_the_mac_fails(actions, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS")
    hub(monkeypatch, {REPOS[0]: 1087}, squash_fails={REPOS[0]: http_error(401)})
    with pytest.raises(HfHubHTTPError):
        cli.main(["squash"])


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_while_listing_fails(actions, monkeypatch, status):
    hub(monkeypatch, {}, list_fails={REPOS[0]: http_error(status)})
    with pytest.raises(HfHubHTTPError):
        cli.main(["squash"])


@pytest.mark.parametrize("count, defers", [(2000, True), (2001, False)])
def test_a_busy_squash_defers_only_up_to_twice_the_threshold(actions, monkeypatch, count, defers):
    output, _ = actions
    fake = hub(monkeypatch, {REPOS[0]: count}, squash_fails={REPOS[0]: http_error(503)})
    if defers:
        assert cli.main(["squash"]) == 0 and written(output)["history"] == "deferred"
    else:
        with pytest.raises(HfHubHTTPError):
            cli.main(["squash"])
    assert fake.squash_calls[REPOS[0]] == store.HUB_ATTEMPTS


def test_repo_limits_the_squash(actions, monkeypatch):
    _, traded = actions
    fake = hub(monkeypatch, {REPOS[3]: 1500})
    assert cli.main(["squash", "--repo", REPOS[3], "--min-commits", "10"]) == 0
    assert fake.squashed == [REPOS[3]] and traded == [REPOS[3]]


def test_the_workflow_squashes_after_verify_and_the_writer_never_holds_issues_write():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    sync, history = jobs["sync"], jobs["history"]
    steps = sync["steps"]
    verify = next(step for step in steps if step.get("name") == "Verify what changed")
    squash = next(step for step in steps if step.get("name") == "Squash long history")
    assert verify["id"] == "verify" and steps.index(verify) + 1 == steps.index(squash)
    assert squash == {"name": "Squash long history", "id": "squash", "if": "${{ !cancelled() && !inputs.args && steps.verify.outcome == 'success' }}", "run": "python -m scotus_products squash"}
    assert {key: sync["outputs"][key] for key in ("history", "history_title", "history_message")} == {key: f"${{{{ steps.squash.outputs.{key} }}}}" for key in ("history", "history_title", "history_message")}
    assert sync["permissions"] == {"contents": "read", "id-token": "write"}
    assert history["needs"] == "sync" and history["permissions"] == {"contents": "read", "issues": "write"}
    assert history["if"] == """${{ contains(fromJSON('["short", "squashed", "refused"]'), needs.sync.outputs.history) }}"""
    checkout, keep = history["steps"]
    assert checkout["uses"] == steps[0]["uses"] and checkout["with"] == {"sparse-checkout": ".github/actions"}
    assert keep == {"uses": "./.github/actions/keep-one-issue", "with": {"open": "${{ needs.sync.outputs.history == 'refused' }}", "title": "${{ needs.sync.outputs.history_title }}", "body": "${{ needs.sync.outputs.history_message }}"}}
