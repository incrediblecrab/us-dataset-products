"""The continue job's chain limit: a stuck `more` output cannot start runs without end."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

NAMES = ['crs-pipeline.yml', 'crs-summaries.yml']

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def start(tmp_path, name, chain):
    """Run the continue step's script as GitHub runs it, with a fake gh that records its arguments."""
    workflow = yaml.safe_load((WORKFLOWS / name).read_text())
    assert "chain" in workflow[True]["workflow_dispatch"]["inputs"]  # PyYAML reads the key `on` as True
    (step,) = workflow["jobs"]["continue"]["steps"]
    assert step["env"]["CHAIN"] == "${{ inputs.chain || '0' }}"
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "gh.log"
    (fake / "gh").write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    (fake / "gh").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "CHAIN": chain, "GITHUB_REF_NAME": "main"}
    result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)
    return result, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("chain", "next_chain"), [("0", "1"), ("9", "10")])
def test_continue_starts_the_next_run_with_the_chain_counted(tmp_path, name, chain, next_chain):
    result, calls = start(tmp_path, name, chain)
    assert result.returncode == 0, result.stderr
    assert calls == f"workflow run {name} --ref main -f chain={next_chain}\n"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("chain", ["10", "010", "57"])
def test_continue_stops_a_chain_at_its_limit_with_a_warning(tmp_path, name, chain):
    result, calls = start(tmp_path, name, chain)
    assert result.returncode == 0, result.stderr
    assert calls == ""
    assert "::warning::Not starting another run" in result.stdout


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("chain", ["", "abc", "-1", "1 2"])
def test_continue_rejects_a_chain_that_is_not_a_whole_number(tmp_path, name, chain):
    result, calls = start(tmp_path, name, chain)
    assert result.returncode == 1
    assert calls == ""
    assert "::error::chain must be a whole number" in result.stdout
