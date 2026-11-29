"""Progress from one job must not restart a failed workflow."""

from pathlib import Path

import yaml


def test_continue_allows_skipped_cases_but_neither_failure():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/scotus-pipeline.yml").read_text())
    assert workflow["jobs"]["continue"]["if"] == (
        "${{ !cancelled() && !inputs.args && "
        "needs.sync.result != 'failure' && needs.cases.result != 'failure' && "
        "((needs.sync.outputs.more == 'true' && needs.sync.outputs.fetched != '0') || "
        "(needs.cases.outputs.more == 'true' && needs.cases.outputs.fetched != '0')) }}"
    )
