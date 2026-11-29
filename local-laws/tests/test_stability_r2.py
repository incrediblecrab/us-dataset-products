"""Regression for the pin review's final issue lookup."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize("exact", [True, False], ids=["landed", "near-title-only"])
def test_r2_R8_last_failed_create_rechecks_exact_title(tmp_path, exact):
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/local-laws-pipeline.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["sync"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == "Check reviewed source pins")
    title, url = "local-laws: review LOCUS-v1 release 99354c4", "https://example.invalid/issues/7"
    pins = {"review": [{"title": title, "source": "locus"}], "problems": {"locus": "new release"}}
    (tmp_path / "review.json").write_text(json.dumps(pins) + "\n")  # check-pins prints its JSON with a trailing newline
    issues = [{"title": title + "0", "url": url + "0"}]
    if exact:
        issues.append({"title": title, "url": url})
    (tmp_path / "open.json").write_text(json.dumps(issues))
    commands = {
        "python": "cat review.json\nexit 3",
        "sleep": "exit 0",
        "gh": """echo "$2" >> calls
case "$2" in
  list) if [ "$(grep -c '^create$' calls)" -eq 3 ]; then cat open.json; else echo '[]'; fi ;;
  create) echo 'HTTP 502: Bad Gateway' >&2; exit 1 ;;
  *) exit 99 ;;
esac""",
    }
    for name, body in commands.items():
        path = tmp_path / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "RUN_URL": "https://example.invalid/run"}
    result = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == (0 if exact else 1), result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["list", "create"] * 3 + ["list"]
    if exact:
        assert result.stdout.splitlines()[-1] == f"::warning::{title}: {url}"
