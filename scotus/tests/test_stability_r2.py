"""Offline regressions for cases progress counts and last-complete timestamps."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import BASE
from scotus_products import cases
from scotus_products.store import MANIFEST
from test_cases import NEW, read, world
from test_stability import isolate_step_outputs


@pytest.mark.parametrize("outcome", ["failures-only", "mixed", "interrupted"])
def test_r2_R6_counts_successful_pages_not_requests(world, monkeypatch, capsys, outcome):
    outputs = world.root.parent / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    original, regular = (BASE + "oral_arguments/audio/2025/" + slug for slug in ("22O141", "25-1"))
    world.site.pages[BASE + "oral_arguments/argument_audio/2025"] = (
        f"<div id='pagemaindiv'>Term Year: 2025 <a href='{original}'>141, Orig.</a> <a href='{regular}'>25-1</a></div>"
    ).encode()
    world.site.status[NEW + "25-1.html"] = 400
    if outcome == "failures-only":
        world.site.status[NEW + "22O141.html"] = 400
    else:
        world.site.pages[original] = read("audio_case.html")
    if outcome == "interrupted":
        world.site.blocked_after = 4  # The first audio page succeeded before the second was refused.
    monkeypatch.setattr(cases, "out_of_time", lambda deadline: world.site.asked(regular) > 0)
    status, report = world.run(capsys)
    assert world.site.asked(original) == 1
    if outcome == "interrupted":
        assert status == 1 and "Blocked" in report["stopped"]
        assert outputs.read_text() == "more=false\nfetched=3\n"
    else:
        assert status == 0 and report["stopped"] == "budget"
        assert sum(report["requests"].values()) == 5  # Two dockets, one listing, two audio pages.
        assert outputs.read_text() == f"more=true\nfetched={1 if outcome == 'failures-only' else 3}\n"


@pytest.mark.parametrize("outcome,audio_fetch,output", [
    ("missing-page", {"listing_status": 200, "pages": 1}, "more=true\nfetched=1\n"),
    ("refused-page", {}, "more=false\nfetched=1\n"),
    ("no-commit", None, "more=true\nfetched=0\n"),
])
def test_r3_R6_separates_manifest_attempts_from_workflow_progress(world, tmp_path, monkeypatch, capsys, outcome, audio_fetch, output):
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    for slug in ("22O141", "25-1"):
        world.site.status[NEW + slug + ".html"] = 400
    listing = BASE + "oral_arguments/argument_audio/2025"
    if outcome == "no-commit":
        last_url = listing  # The listing also returns 404, and no checkpoint lands.
        monkeypatch.setattr(cases.LocalStore, "commit", lambda self, message: None)
    else:
        last_url = BASE + "oral_arguments/audio/2025/25-1"
        world.site.pages[listing] = f"<div id='pagemaindiv'><a href='{last_url}'>25-1</a></div>".encode()
        if outcome == "refused-page":
            world.site.blocked_after = 3  # Two docket requests and the listing.
    monkeypatch.setattr(cases, "out_of_time", lambda deadline: world.site.asked(last_url) > 0)
    status, _ = world.run(capsys)
    assert status == (1 if outcome == "refused-page" else 0)
    if outcome == "no-commit":
        assert not (world.root / MANIFEST).exists()
    else:
        manifest = world.manifest()
        assert manifest["terms"]["OT2025"]["audio_fetch"] == audio_fetch
        assert manifest["runs"][0]["fetched"] == {}
    assert outputs.read_text() == output


@pytest.mark.parametrize("age,republishes", [(timedelta(0), False), (cases.REPUBLISH_AFTER + timedelta(hours=1), True)], ids=["recent", "stale"])
def test_r2_R7_unchanged_run_reads_naive_last_complete_as_utc(world, capsys, age, republishes):
    assert world.run(capsys)[0] == 0
    manifest = world.manifest()
    stamp = datetime.now(timezone.utc) - age
    last = stamp.replace(tzinfo=None).isoformat()
    manifest["last_complete_at"] = last
    (world.root / MANIFEST).write_text(json.dumps(manifest))
    code, report = world.run(capsys)
    assert cases.parse_time(last) == stamp
    assert code == 0 and not report["terms"]
    assert (world.manifest()["last_complete_at"] != last) is republishes
