"""The history job the crs workflows run after a squash, and the two composite actions in ../.github/actions they use: keep-one-issue, run with a fake gh, and install-poppler, run with a fake sudo."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTIONS = ROOT / ".github" / "actions"
SQUASHING = ["crs-pipeline.yml", "crs-summaries.yml", "crs-constitution.yml"]
POPPLER = ["crs-pipeline.yml", "crs-constitution.yml", "crs-test.yml"]
RUN_URL = "https://github.com/o/r/actions/runs/1"
TITLE = "crs: squash the history of x/y from the Mac"


def action(name):
    return yaml.safe_load((ACTIONS / name / "action.yml").read_text())


@pytest.mark.parametrize("name", SQUASHING)
def test_a_refused_squash_reaches_the_issue_job_and_the_writer_never_holds_issues_write(name):
    jobs = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]
    sync, history = jobs["sync"], jobs["history"]
    squash, = [step for step in sync["steps"] if "python -m crs_products squash" in step.get("run", "")]
    assert squash["id"] == "squash"
    assert {key: sync["outputs"][key] for key in ("history", "history_title", "history_message")} == {key: f"${{{{ steps.squash.outputs.{key} }}}}" for key in ("history", "history_title", "history_message")}
    assert sync["permissions"] == {"contents": "read", "id-token": "write"}
    assert history["needs"] == "sync" and history["permissions"] == {"contents": "read", "issues": "write"}
    assert history["if"] == """${{ contains(fromJSON('["short", "squashed", "refused"]'), needs.sync.outputs.history) }}""", "a deferred squash leaves the issue as it is"
    checkout, keep = history["steps"]
    assert checkout["uses"] == sync["steps"][0]["uses"] and checkout["with"] == {"sparse-checkout": ".github/actions"}
    assert keep == {"uses": "./.github/actions/keep-one-issue", "with": {"open": "${{ needs.sync.outputs.history == 'refused' }}", "title": "${{ needs.sync.outputs.history_title }}", "body": "${{ needs.sync.outputs.history_message }}"}}


@pytest.mark.parametrize("name", POPPLER)
def test_poppler_comes_from_the_one_action(name):
    text = (WORKFLOWS / name).read_text()
    assert "apt-get" not in text
    steps = [step for job in yaml.safe_load(text)["jobs"].values() for step in job["steps"]]
    install, = [step for step in steps if step.get("name") == "Install poppler"]
    assert install["uses"] == "./.github/actions/install-poppler"
    sync = next((step for step in steps if step.get("id") == "sync"), None)
    if sync is not None:
        assert steps.index(install) < steps.index(sync) and install.get("if") == sync.get("if"), "installed exactly when the sync runs"


def composite_script(name):
    step, = action(name)["runs"]["steps"]
    assert step["shell"] == "bash" and step["working-directory"] == "${{ github.workspace }}"
    assert "${{" not in step["run"], "inputs reach the script through env only"
    return step


FAKE_GH = r'''
import json, sys
from pathlib import Path
here = Path(sys.argv[0]).parent
state = json.loads((here / "gh.json").read_text())
calls = json.loads((here / "calls.json").read_text()) if (here / "calls.json").exists() else []
args = sys.argv[1:]
calls.append(args)
(here / "calls.json").write_text(json.dumps(calls))
command = args[1]
if command in state["fail"]:
    state["fail"].remove(command)
    (here / "gh.json").write_text(json.dumps(state))
    sys.exit(1)
if command == "list":
    print(json.dumps(state["open"]))
elif command == "create":
    url = "https://example.invalid/issues/9"
    state["open"].append({"title": args[args.index("--title") + 1], "url": url})
    print(url)
elif command == "close":
    state["open"] = [issue for issue in state["open"] if issue["url"] != args[2]]
(here / "gh.json").write_text(json.dumps(state))
'''


def keep_one_issue(directory, open_, open_issues=(), fail=()):
    """Runs the action's script as a runner would: (result, gh calls, issues left open, waits)."""
    step = composite_script("keep-one-issue")
    (directory / "gh.json").write_text(json.dumps({"open": list(open_issues), "fail": list(fail)}))
    (directory / "fake_gh.py").write_text(FAKE_GH)
    for command, body in {"gh": f'exec "{sys.executable}" "{directory}/fake_gh.py" "$@"', "sleep": 'echo "$1" >> sleeps'}.items():
        (directory / command).write_text("#!/bin/bash\n" + body + "\n")
        (directory / command).chmod(0o755)
    env = {"PATH": f"{directory}:{os.environ['PATH']}", "OPEN": open_, "TITLE": TITLE, "BODY": "x/y has 216 commits.", "RUN_URL": RUN_URL}
    assert set(step["env"]) == {"GH_TOKEN", "GH_REPO", *env} - {"PATH"}
    result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], cwd=directory, env=env, capture_output=True, text=True)
    calls = json.loads((directory / "calls.json").read_text()) if (directory / "calls.json").exists() else []
    sleeps = (directory / "sleeps").read_text().split() if (directory / "sleeps").exists() else []
    return result, calls, json.loads((directory / "gh.json").read_text())["open"], sleeps


LIST = ["issue", "list", "--state", "open", "--limit", "500", "--json", "title,url"]
BODY = f"x/y has 216 commits.\n\nRun: {RUN_URL}"
OPEN = {"title": TITLE, "url": "https://example.invalid/issues/7"}
NEAR = {"title": TITLE + " again", "url": "https://example.invalid/issues/5"}


def test_a_refusal_files_one_issue_then_comments_on_it(tmp_path):
    result, calls, left, sleeps = keep_one_issue(tmp_path, "true", [NEAR])
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "create", "--title", TITLE, "--body", BODY]] and sleeps == []
    assert left == [NEAR, {"title": TITLE, "url": "https://example.invalid/issues/9"}]
    assert result.stdout.splitlines()[-1] == f"::warning::{TITLE}: https://example.invalid/issues/9"
    (tmp_path / "calls.json").unlink()
    result, calls, left, sleeps = keep_one_issue(tmp_path, "true", left)
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "comment", "https://example.invalid/issues/9", "--body", BODY]] and len(left) == 2


def test_a_short_or_squashed_history_closes_the_issue_and_leaves_others(tmp_path):
    result, calls, left, _ = keep_one_issue(tmp_path, "false", [NEAR, OPEN])
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "close", OPEN["url"], "--comment", BODY]] and left == [NEAR]
    (tmp_path / "calls.json").unlink()
    result, calls, left, _ = keep_one_issue(tmp_path, "false", [NEAR])
    assert result.returncode == 0 and calls == [LIST] and left == [NEAR]


def test_gh_failures_are_retried_and_a_lost_create_is_not_filed_twice(tmp_path):
    result, calls, left, sleeps = keep_one_issue(tmp_path, "true", [], fail=["list", "create"])
    assert result.returncode == 0, result.stderr
    assert [call[1] for call in calls] == ["list", "list", "create", "list", "create"] and sleeps == ["10", "10"]
    assert [issue["title"] for issue in left] == [TITLE]


def test_an_empty_title_fails(tmp_path):
    step = composite_script("keep-one-issue")
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=tmp_path, env={"PATH": os.environ["PATH"], "OPEN": "true", "TITLE": "", "BODY": "b", "RUN_URL": RUN_URL}, capture_output=True, text=True)
    assert result.returncode == 1 and "::error::keep-one-issue needs a title" in result.stdout


def install_poppler(directory, update_fails, install_fails, pdftotext=True):
    """Runs install-poppler's script with sudo, apt-get's outcomes and pdftotext faked: (result, apt-get calls, waits)."""
    step = composite_script("install-poppler")
    (directory / "fails").write_text(json.dumps({"update": update_fails, "install": install_fails}))
    fakes = {
        "sudo": 'exec "$@"',
        "apt-get": f'''exec "{sys.executable}" - "$@" <<'EOF'
import json, sys
from pathlib import Path
here = Path("{directory}")
fails = json.loads((here / "fails").read_text())
with open(here / "apt", "a") as log:
    log.write(sys.argv[1] + "\\n")
if fails[sys.argv[1]] > 0:
    fails[sys.argv[1]] -= 1
    (here / "fails").write_text(json.dumps(fails))
    sys.exit(100)
EOF''',
        "sleep": 'echo "$1" >> sleeps',
    }
    # A failing fake, not a missing one: the CI runner has the real pdftotext in /usr/bin.
    fakes["pdftotext"] = 'echo "pdftotext version 24.02.0" >&2' if pdftotext else 'echo "pdftotext: command not found" >&2; exit 127'
    for command, body in fakes.items():
        (directory / command).write_text("#!/bin/bash\n" + body + "\n")
        (directory / command).chmod(0o755)
    path = f"{directory}:/usr/bin:/bin"
    result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], cwd=directory, env={"PATH": path}, capture_output=True, text=True)
    apt = (directory / "apt").read_text().split() if (directory / "apt").exists() else []
    sleeps = (directory / "sleeps").read_text().split() if (directory / "sleeps").exists() else []
    return result, apt, sleeps


def test_a_broken_third_party_source_only_warns(tmp_path):
    """December 14, 2026: packages.microsoft.com 'is no longer signed' made apt-get update exit 100, and `update && install` skipped the install."""
    result, apt, sleeps = install_poppler(tmp_path, update_fails=1, install_fails=0)
    assert result.returncode == 0, result.stderr
    assert apt == ["update", "install"] and sleeps == []
    assert "::warning::apt-get update failed (attempt 1)" in result.stdout


def test_a_failed_install_is_retried_then_fails(tmp_path):
    result, apt, sleeps = install_poppler(tmp_path, update_fails=0, install_fails=1)
    assert result.returncode == 0 and apt == ["update", "install", "update", "install"] and sleeps == ["20"]
    (tmp_path / "apt").unlink()
    (tmp_path / "sleeps").unlink()
    result, apt, sleeps = install_poppler(tmp_path, update_fails=0, install_fails=3)
    assert result.returncode == 1 and apt == ["update", "install"] * 3 and sleeps == ["20", "40"]
    assert "::error::apt-get install poppler-utils failed 3 times" in result.stdout


def test_the_install_is_proved_by_pdftotext(tmp_path):
    result, apt, _ = install_poppler(tmp_path, update_fails=0, install_fails=0, pdftotext=False)
    assert result.returncode != 0 and apt == ["update", "install"]
