"""python -m local_laws end to end on the fixtures: exit codes, what is written, and what is refused."""

import copy
import datetime
import hashlib
import itertools
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import CODE, NFIP_CSV, NY_SAMPLE, TRIBES_NOTICE, FakeFetcher, FakeNYApi, fake_locus_download, nfip_snapshot, rezipped
from local_laws import census, cli, locus, nfip, nyindex, nylaws, tribes
from local_laws.http import Blocked, Unavailable
from local_laws.schema import TABLES
from local_laws.store import CARD, MANIFEST, LocalStore, Superseded

TABLE_NFIP = TABLES["nfip_communities"]["file"]

FILES = [CARD, "data/federally_recognized_tribes.parquet", "data/governments.parquet", "data/locus_crosswalk.parquet", "data/nfip_communities.parquet", "data/ny_local_law_index.parquet", "data/ny_local_laws.parquet", MANIFEST, nfip.SNAPSHOT]


@pytest.fixture
def offline(monkeypatch, pins):
    """The CLI with the Census, New York index and notice fixtures for downloads, the synthetic LOCUS, and a clean committed tree."""
    monkeypatch.setattr(cli, "Fetcher", FakeFetcher)
    monkeypatch.setattr(locus, "download", fake_locus_download)
    monkeypatch.setattr(locus, "stated_rows", lambda: 46)
    monkeypatch.setattr(cli, "code_version", lambda: dict(CODE))


def run(*argv):
    return cli.main(list(argv))


@pytest.fixture
def snapshot(tmp_path):
    """The New York sample saved as harvest-ny saves a snapshot."""
    path = tmp_path / "ny.json.gz"
    nylaws.save(NY_SAMPLE, path)
    return str(path)


@pytest.fixture
def flood(tmp_path):
    """The NFIP samples saved as harvest-nfip saves a snapshot."""
    path = tmp_path / "nfip.zip"
    nfip.save(nfip_snapshot(), path)
    return str(path)


class DownNYApi(FakeNYApi):
    def answer(self, url):
        raise Unavailable("HTTP 503 from locallaws.static-assets.ny.gov")


def test_the_old_locus_manifest_needs_a_rebuild_not_a_card_update(published, offline, capsys):
    store, manifest = published
    sources = manifest["sources"]
    sources["locus"]["revision"] = locus.PREVIOUS["revision"]
    del manifest["stats"]["locus"]["geoid_name_check"]
    report = cli.probe_decision(manifest, "", {"ny": sources["ny_local_laws"] | {"stable": True}})
    assert report["needed"] and report["reasons"] == ["LOCUS revision changed"]
    (store.root / MANIFEST).write_text(json.dumps(manifest))
    assert run("card", "--local", str(store.root)) == cli.STOPPED
    assert "rebuild the crosswalk" in capsys.readouterr().err


def test_run_writes_a_build_that_verifies_and_an_unchanged_rerun_writes_nothing(tmp_path, offline, capsys, snapshot, flood):
    out, work = tmp_path / "out", tmp_path / "work"
    assert run("run", "--local", str(out), "--workdir", str(work), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    assert json.loads(capsys.readouterr().out) == {"governments": 50, "locus_jurisdictions": 16, "matched": 14, "ny_filings": 25, "ny_matched": 10, "ny_index_rows": 14, "ny_index_matched": 7, "tribes": 19, "nfip_communities": 25, "requests": 5, "commit": "1", "unchanged": False}
    assert LocalStore(out).list_files() == FILES
    assert not any(path.name.startswith("locus-") for path in work.iterdir()), "LOCUS's download is deleted after the build"
    manifest = (out / MANIFEST).read_text()
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is True
    assert (out / MANIFEST).read_text() == manifest, "an unchanged rebuild is not committed, so even built_at stays"
    assert run("verify", "--local", str(out)) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["problems"], report["org02_counts_compared"], report["locus_stated_rows"], report["nfip_report"], report["nfip_snapshot"]) == ([], 312, 46, {"same_file": True, "rows": 25}, {"same_file": True, "rows": 25})


def test_a_run_without_a_snapshot_reads_the_api_and_harvest_ny_saves_the_same_reading(tmp_path, offline, monkeypatch, capsys):
    clock = (f"2026-09-26T04:{minute:02d}:00Z" for minute in itertools.count())
    monkeypatch.setattr(nylaws, "now", lambda: next(clock))
    monkeypatch.setattr(nfip, "now", lambda: next(clock))
    live, saved, path = tmp_path / "live", tmp_path / "saved", tmp_path / "ny.json.gz"
    assert run("run", "--local", str(live)) == 0
    summary = json.loads(capsys.readouterr().out)
    assert (summary["ny_filings"], summary["ny_matched"], summary["requests"] > 5, summary["unchanged"]) == (25, 10, True, False)
    assert run("run", "--local", str(live)) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is False, "a new reading of the API is a new build: the manifest says when it was read"
    assert run("harvest-ny", "--out", str(path)) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["total"], report["years"], report["requests"]) == (25, NY_SAMPLE["years"], summary["requests"] - 7), "the run also made the two Census requests, the index's, the two notices' and FEMA's two"
    assert nylaws.load(path)["items"] == NY_SAMPLE["items"]
    assert run("run", "--local", str(saved), "--ny-snapshot", str(path)) == 0
    capsys.readouterr()
    assert (saved / "data/ny_local_laws.parquet").read_bytes() == (live / "data/ny_local_laws.parquet").read_bytes()


def test_harvest_ny_stops_with_nothing_written_when_the_api_does_not_answer(tmp_path, offline, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher(ny=DownNYApi()))
    path = tmp_path / "ny.json.gz"
    assert run("harvest-ny", "--out", str(path)) == cli.STOPPED
    assert "stopped, nothing written: Unavailable: HTTP 503 from locallaws.static-assets.ny.gov" in capsys.readouterr().err
    assert not path.exists()


def test_harvest_nfip_saves_what_run_builds_from_and_writes_nothing_it_could_not_reconcile(tmp_path, offline, monkeypatch, capsys):
    clock = iter(["2026-09-26T08:18:00Z", "2026-09-26T08:23:00Z"])
    monkeypatch.setattr(nfip, "now", lambda: next(clock))
    path = tmp_path / "nfip.zip"
    assert run("harvest-nfip", "--out", str(path)) == 0
    assert json.loads(capsys.readouterr().out) == {"out": str(path), "rows": 25, "api_rows": 28, "only_in_api": {"participating": 1, "not_participating": 2}, "retrieved_at": "2026-09-26T08:18:00Z", "api_retrieved_at": "2026-09-26T08:23:00Z", "requests": 2}
    assert nfip.load(path) == nfip_snapshot()
    for response, stop in (({nfip.CSV_URL: b"<html>"}, "SourceChanged: the report's header is ['<html>']"), ({nfip.API_URL: b"<html>"}, "SourceChanged: the OpenFEMA file cannot be read as parquet"), ({nfip.API_URL: Unavailable("HTTP 503 from www.fema.gov")}, "Unavailable: HTTP 503 from www.fema.gov")):
        monkeypatch.setattr(nfip, "now", lambda: "2026-09-26T09:00:00Z")
        monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher(response))
        other = tmp_path / "other.zip"
        assert run("harvest-nfip", "--out", str(other)) == cli.STOPPED
        assert f"stopped, nothing written: {stop}" in capsys.readouterr().err
        assert not other.exists()


def test_verify_exits_1_on_a_problem_and_card_repairs_the_card(tmp_path, offline, capsys):
    out = tmp_path / "out"
    assert run("run", "--local", str(out)) == 0
    (out / CARD).write_text((out / CARD).read_text().replace("Coverage", "Coverage (edited)"))
    capsys.readouterr()
    assert run("verify", "--local", str(out), "--offline") == 1
    assert json.loads(capsys.readouterr().out)["problems"] == [f"{CARD} is not the card this code renders from the manifest; run `python -m local_laws card`"]
    assert run("card", "--local", str(out)) == 0 and capsys.readouterr().out == "card updated\n"
    assert run("card", "--local", str(out)) == 0 and capsys.readouterr().out == "card unchanged\n"
    assert run("verify", "--local", str(out), "--offline") == 0


@pytest.mark.parametrize("plant, stop", [
    (lambda monkeypatch: monkeypatch.setattr(census, "GOVT_UNITS_SHA256", "0" * 64), "SourceChanged: https://www2.census.gov/programs-surveys/gus/datasets/2022/govt_units_2022.ZIP has SHA-256"),
    (lambda monkeypatch: monkeypatch.setattr(locus, "stated_rows", lambda: 47) or monkeypatch.setattr(locus, "download", lambda directory: (fake_locus_download(directory)[0], 47)), "SourceChanged: read 46 LOCUS rows; its card states 47"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({census.GOVT_UNITS_URL: Blocked("bot challenge at www2.census.gov/")})), "Blocked: bot challenge"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({census.ORG02_URL: Unavailable("HTTP 503 from www2.census.gov")})), "Unavailable: HTTP 503"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher(ny=DownNYApi())), "Unavailable: HTTP 503 from locallaws.static-assets.ny.gov"),
    (lambda monkeypatch: monkeypatch.setattr(nyindex, "SHA256", "0" * 64), f"SourceChanged: {nyindex.URL} has SHA-256"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nyindex.URL: Blocked("HTTP 403 from zenodo.org")})), "Blocked: HTTP 403 from zenodo.org"),
    (lambda monkeypatch: monkeypatch.setitem(tribes.PREVIOUS, "sha256", "0" * 64), f"SourceChanged: {tribes.PREVIOUS['url']} has SHA-256"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({tribes.NOTICE["url"]: TRIBES_NOTICE.replace(b"Absentee-Shawnee", b"Absentee Shawnee")})), f"SourceChanged: {tribes.NOTICE['url']} has SHA-256"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: Blocked("HTTP 403 from www.fema.gov")})), "Blocked: HTTP 403 from www.fema.gov"),
    (lambda monkeypatch: monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.API_URL: b"<html>"})), "SourceChanged: the OpenFEMA file cannot be read as parquet"),
])
def test_a_source_that_is_not_what_was_checked_stops_the_run_with_nothing_written(tmp_path, offline, monkeypatch, capsys, plant, stop):
    plant(monkeypatch)
    out = tmp_path / "out"
    assert run("run", "--local", str(out)) == cli.STOPPED
    assert f"stopped, nothing written: {stop}" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("edit, stop", [
    (lambda sample: sample["items"].pop(), "the NY snapshot holds 24 filings; its API counts say 25"),
    (lambda sample: sample["items"][0]["fields"].update(dateFiled=["2002-05-05T05:00:00Z"]), "the NY snapshot holds 25 filings; its API counts say 25, by year"),
])
def test_a_snapshot_whose_filings_are_not_its_counts_stops_the_run_with_nothing_written(tmp_path, offline, capsys, edit, stop):
    sample = copy.deepcopy(NY_SAMPLE)
    assert sample["years"].get("2002") == 0
    edit(sample)
    path, out = tmp_path / "ny.json.gz", tmp_path / "out"
    nylaws.save(sample, path)
    assert run("run", "--local", str(out), "--ny-snapshot", str(path)) == cli.STOPPED
    assert f"stopped, nothing written: SourceChanged: {stop}" in capsys.readouterr().err
    assert not out.exists()


def test_a_superseded_commit_exits_1(tmp_path, offline, monkeypatch, capsys):
    def commit(self, files, message):
        raise Superseded("x/y has a commit this run did not write")

    monkeypatch.setattr(LocalStore, "commit", commit)
    assert run("run", "--local", str(tmp_path / "out")) == 1
    assert "not written: x/y has a commit this run did not write" in capsys.readouterr().err


@pytest.mark.parametrize("code", [{"version": "0.2.0", "commit": "a" * 40, "dirty": True}, {"version": "0.2.0", "commit": None, "dirty": None}])
@pytest.mark.parametrize("command", ["run", "card"])
def test_the_hub_is_not_written_from_code_that_is_not_committed(offline, monkeypatch, capsys, code, command):
    monkeypatch.setattr(cli, "code_version", lambda: code)

    def hub(*args, **kwargs):
        raise AssertionError("the Hub was contacted")

    monkeypatch.setattr(cli, "HubStore", hub)
    assert run(command) == cli.STOPPED
    assert "refusing to write to the Hub" in capsys.readouterr().err


def test_a_rerun_commits_a_card_that_is_not_the_current_render(tmp_path, offline, capsys, snapshot, flood):
    # Both runs read the same FEMA snapshot: a live reading stamps retrieved_at from the clock, and two runs a second apart would differ in the manifest, hiding whether the card alone forces the commit.
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    card = (out / CARD).read_text()
    (out / CARD).write_text("an older card\n")
    capsys.readouterr()
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is False and (out / CARD).read_text() == card


def test_card_needs_a_manifest(tmp_path, offline, capsys):
    assert run("card", "--local", str(tmp_path / "empty")) == cli.STOPPED
    assert "no manifest.json" in capsys.readouterr().err


def test_probe_skips_a_build_when_new_york_fema_and_the_card_match(published, offline, monkeypatch, capsys):
    store, _ = published
    assert run("probe", "--local", str(store.root)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["needed"] is False
    assert report["reasons"] == ["published sources match"]
    assert report["requests"] == 38


def test_probe_requests_a_build_when_a_cheap_head_changes(published, offline, monkeypatch, capsys):
    store, _ = published

    original = cli.ny_head

    def changed(fetcher):
        head = original(fetcher)
        head["total"] += 1
        return head

    monkeypatch.setattr(cli, "ny_head", changed)
    assert run("probe", "--local", str(store.root)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["needed"] is True
    assert "New York local-law counts changed" in report["reasons"]


def test_github_actions_writes_set_the_hugging_face_oidc_resource(monkeypatch):
    seen = {}

    class Args:
        local = None
        repo = "owner/data"

    def hub(repo, token=None, create=False, tolerate=()):
        seen.update(repo=repo, token=token, create=create, tolerate=tolerate, oidc=os.environ.get("HF_OIDC_RESOURCE"))
        raise RuntimeError("stop before network")

    monkeypatch.setattr(cli, "HubStore", hub)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("HF_OIDC_RESOURCE", raising=False)
    with pytest.raises(RuntimeError):
        cli.open_store(Args, write=True)
    assert seen == {"repo": "owner/data", "token": None, "create": True, "tolerate": (nfip.HARVEST,), "oidc": "datasets/owner/data"}


def test_reads_do_not_request_an_oidc_token_in_github_actions(monkeypatch):
    seen = {}

    class Args:
        local = None
        repo = "owner/data"

    def hub(repo, token=None, create=False, tolerate=()):
        seen.update(token=token, create=create, oidc=os.environ.get("HF_OIDC_RESOURCE"))
        raise RuntimeError("stop before network")

    monkeypatch.setattr(cli, "HubStore", hub)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("HF_OIDC_RESOURCE", raising=False)
    with pytest.raises(RuntimeError):
        cli.open_store(Args, write=False)
    assert seen == {"token": False, "create": False, "oidc": None}


@pytest.mark.parametrize("new_locus, new_bia", [(False, False), (True, False), (False, True), (True, True)])
def test_check_pins_reports_one_review_per_new_release(offline, monkeypatch, capsys, new_locus, new_bia):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pinned = [tribes.NOTICE["document_number"], tribes.PREVIOUS["document_number"]]
    numbers = ["2027-00001", pinned[0]] if new_bia else pinned
    sha = "1234567890abcdef1234567890abcdef12345678" if new_locus else locus.REVISION
    notices = [{"document_number": number} for number in numbers]
    monkeypatch.setattr(tribes, "latest", lambda fetcher: notices)
    monkeypatch.setattr(locus, "latest", lambda: {"repo_id": locus.REPO_ID, "sha": sha, "pinned": locus.REVISION})

    assert run("check-pins", "--local", "unused") == (3 if new_locus or new_bia else 0)
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["bia_notices"] == notices and report["locus"]["sha"] == sha
    expected = []
    if new_bia:
        expected.append({"source": "bia_notices", "pinned": pinned, "latest": numbers, "title": f"local-laws: review BIA notices 2027-00001, {pinned[0]}"})
        assert "::warning::Federal Register has newer BIA recognized-Tribes notices" in err
    if new_locus:
        expected.append({"source": "locus", "pinned": locus.REVISION, "latest": sha, "title": "local-laws: review LOCUS-v1 1234567890ab"})
        assert "::warning::LOCUS-v1 latest revision" in err
    assert report["review"] == expected
    assert err.splitlines() == [f"::warning::{report['problems'][item['source']]}" for item in expected]


def test_check_pins_fails_if_it_cannot_finish(offline, monkeypatch, capsys):
    def unavailable(fetcher):
        raise Unavailable("Federal Register offline")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(tribes, "latest", unavailable)
    assert run("check-pins", "--local", "unused") == 1
    assert "::error::pin check could not finish: Unavailable: Federal Register offline" in capsys.readouterr().err


@pytest.mark.parametrize("hours, status, code", [(1, "unverified", 0), (nfip.MAX_UNVERIFIED_HOURS, "stale", 1)])
def test_check_freshness_alerts_when_fema_is_unreadable_and_its_reading_ages(published, offline, monkeypatch, capsys, hours, status, code):
    store, manifest = published
    read = manifest["sources"]["nfip_communities"]["retrieved_at"]
    checked = datetime.datetime.fromisoformat(read) + datetime.timedelta(hours=hours)
    monkeypatch.setattr(nfip, "now", lambda: checked.isoformat())
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert run("check-freshness", "--local", str(store.root)) == code
    out = capsys.readouterr().out
    report, _ = json.JSONDecoder().raw_decode(out)
    assert report["status"] == status and "HTTPStatusError" in report["unreadable"]
    assert f"::{'error' if code else 'warning'}::FEMA freshness is unverified" in out
    assert report["retrieved_at"] == read


def test_check_freshness_accepts_live_matches_even_when_the_stored_reading_is_old(published, offline, monkeypatch, capsys):
    store, _ = published
    before = store.read_text(MANIFEST)
    monkeypatch.setattr(nfip, "now", lambda: "2026-10-06T12:00:00Z")
    assert run("check-freshness", "--local", str(store.root)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "current" and report["problems"] == []
    assert store.read_text(MANIFEST) == before


def test_check_freshness_fails_for_changed_source_bytes(published, offline, monkeypatch, capsys):
    store, _ = published
    monkeypatch.setattr(nfip, "now", lambda: "2026-10-06T12:00:00Z")
    original = cli.nfip_head
    monkeypatch.setattr(cli, "nfip_head", lambda fetcher: dict(original(fetcher), api_sha256="changed"))
    assert run("check-freshness", "--local", str(store.root)) == 1
    report, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert report["status"] == "changed" and report["problems"]


def test_check_freshness_lets_a_newer_harvest_wait_for_the_next_run_until_the_published_reading_ages(published, offline, monkeypatch, capsys):
    """The scheduled run starts before the day's harvest lands: Sync builds from yesterday's, and the check half an hour later sees today's."""
    store, manifest = published
    assert (manifest["sources"]["nfip_communities"]["retrieved_at"], manifest["sources"]["nfip_communities"]["api"]["retrieved_at"]) == ("2026-09-26T08:18:00Z", "2026-09-26T08:23:00Z")
    nfip.save(harvested(csv=NFIP_CSV + b"\n"), store.root / nfip.HARVEST)
    before = store.file_sha256s(store.list_files())
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def check(now):
        monkeypatch.setattr(nfip, "now", lambda: now)
        code = run("check-freshness", "--local", str(store.root))
        out = capsys.readouterr().out
        return code, json.JSONDecoder().raw_decode(out)[0], [line for line in out.splitlines() if line.startswith("::")]

    for now, age in (("2026-09-27T13:10:00Z", "28.9"), ("2026-09-28T08:17:59Z", "48.0")):
        code, report, said = check(now)
        assert (code, report["status"], report["problems"]) == (0, "pending", [])
        assert report["compared_with"] == {"path": nfip.HARVEST, "retrieved_at": "2026-09-27T08:18:00Z"} and "verified_by" not in report and "HTTPStatusError" in report["unreadable"]
        assert said == [f"::warning::FEMA refresh pending: {nfip.HARVEST}, FEMA's files as read on 2026-09-27T08:18:00Z, differs from the published files and the next run builds from it; the oldest published source reading is {age} hours old, below the 48-hour alert limit."]
    code, report, said = check("2026-09-28T08:18:00Z")
    assert (code, report["status"]) == (1, "stale") and "verified_by" not in report
    assert said == ["::error::The published FEMA reading is 48.0 hours old (limit 48 hours) and a newer harvest from 2026-09-27T08:18:00Z has not been built yet. New York updates are independent; the FEMA table refreshes when a run builds from the harvest."]
    assert said == [f"::error::{problem}" for problem in report["problems"]]
    assert store.file_sha256s(store.list_files()) == before, "the check writes nothing"

    nfip.save(harvested(csv=NFIP_CSV + b"\n", retrieved_at="2026-09-26T08:18:00Z"), store.root / nfip.HARVEST)
    code, report, said = check("2026-09-27T13:10:00Z")
    assert (code, report["status"]) == (1, "changed"), "a harvest no newer than the published reading is not one the next run builds from"
    assert said == ["::error::Published FEMA files differ from the live source; a refresh is still needed."]


def test_check_freshness_fails_at_once_when_fema_itself_serves_other_files_whatever_the_harvest_holds(published, offline, monkeypatch, capsys):
    store, _ = published
    nfip.save(harvested(csv=NFIP_CSV + b"\n"), store.root / nfip.HARVEST)
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-27T13:10:00Z")
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: NFIP_CSV + b"\n"}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert run("check-freshness", "--local", str(store.root)) == 1
    out = capsys.readouterr().out
    report, _ = json.JSONDecoder().raw_decode(out)
    assert report["status"] == "changed" and "compared_with" not in report and "unreadable" not in report
    assert [line for line in out.splitlines() if line.startswith("::")] == ["::error::Published FEMA files differ from the live source; a refresh is still needed."]


def test_a_run_stops_with_nothing_written_when_the_notice_is_not_served_and_the_package_s_copy_is_not_the_pinned_one(tmp_path, offline, monkeypatch, capsys):
    path = tribes.VENDORED / "2026-01899.xml"
    path.write_bytes(TRIBES_NOTICE + b"\n")
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({tribes.NOTICE["url"]: Blocked("bot challenge at www.federalregister.gov/")}))
    out = tmp_path / "out"
    assert run("run", "--local", str(out)) == cli.STOPPED
    assert f"stopped, nothing written: SourceChanged: {path} has SHA-256 {hashlib.sha256(TRIBES_NOTICE + b'\n').hexdigest()}, not the pinned {tribes.NOTICE['sha256']}" in capsys.readouterr().err
    assert not out.exists()


def test_a_run_the_federal_register_does_not_serve_a_notice_to_builds_and_verifies_from_the_package_s_copy(tmp_path, offline, monkeypatch, capsys, caplog, snapshot, flood):
    served, copied = tmp_path / "served", tmp_path / "copied"
    assert run("run", "--local", str(served), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    page = b"<!DOCTYPE html><html><head><title>Request Access</title></head><body>automated access</body></html>"
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({tribes.NOTICE["url"]: page, tribes.PREVIOUS["url"]: Unavailable("HTTP 503 from www.federalregister.gov/documents")}))
    with caplog.at_level(logging.WARNING, logger="local_laws"):
        assert run("run", "--local", str(copied), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 2 and f"did not serve {tribes.NOTICE['url']}: NotServed: {tribes.NOTICE['url']} answered with {len(page):,} bytes with SHA-256 {hashlib.sha256(page).hexdigest()}, beginning '<!DOCTYPE html><html><head><title>Request Access</title></head><body>automated access</body></html>'" in said[0]
    assert f"did not serve {tribes.PREVIOUS['url']}: Unavailable: HTTP 503 from www.federalregister.gov/documents. Reading the notice from {tribes.VENDORED / '2024-29005.xml'}" in said[1]
    tables = [path for path in FILES if path.startswith("data/")]
    assert LocalStore(copied).file_sha256s(tables) == LocalStore(served).file_sha256s(tables)
    recorded = lambda root: json.loads((root / MANIFEST).read_text())["sources"]["federally_recognized_tribes"]
    assert recorded(copied) == recorded(served), "the manifest records the notices as pinned, however they were read"
    caplog.clear()
    capsys.readouterr()
    with caplog.at_level(logging.WARNING, logger="local_laws"):
        assert run("verify", "--local", str(copied)) == 0
    assert json.loads(capsys.readouterr().out)["problems"] == [] and len(caplog.records) == 2


def test_check_freshness_cannot_succeed_without_a_published_reading(tmp_path, offline, capsys):
    assert run("check-freshness", "--local", str(tmp_path)) == 1
    report, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert report["status"] == "unknown" and report["problems"]


def test_workflow_handles_pin_reviews_and_checks_freshness_even_after_failure():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/local-laws-pipeline.yml").read_text())
    assert workflow["permissions"] == {}
    assert {name: job["permissions"] for name, job in workflow["jobs"].items()} == {
        "sync": {"contents": "read", "id-token": "write", "issues": "write"},
        "inactivity": {"contents": "read"},
    }
    steps = workflow["jobs"]["sync"]["steps"]
    pin_index = next(i for i, step in enumerate(steps) if step.get("name") == "Check reviewed source pins")
    pins = steps[pin_index]
    assert pins["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "set -euo pipefail" in pins["run"]
    assert 'if [ "$status" -ne 3 ]; then exit "$status"; fi' in pins["run"]
    assert "gh issue list --state open" in pins["run"] and "select(.title == $title)" in pins["run"]
    assert 'gh issue create --title "$title" --body "$body"' in pins["run"]
    freshness_index = next(i for i, step in enumerate(steps) if step.get("name") == "Check FEMA freshness")
    assert freshness_index > pin_index
    step = steps[freshness_index]
    assert step["if"] == "${{ !inputs.args && !cancelled() }}"
    assert "set -o pipefail" in step["run"] and "python -m local_laws check-freshness | tee freshness.json" in step["run"]
    summary = next(step for step in steps if step.get("name") == "Summary")
    assert summary["if"] == "${{ !cancelled() }}" and "verify pins freshness" in summary["run"]


def test_no_trusted_publisher_message_is_a_github_actions_error(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert cli.trusted_publisher_error(RuntimeError("invalid_grant: No trusted publisher configured"), "owner/data") is True
    output = capsys.readouterr().out
    assert "::error::No trusted publisher configured for owner/data" in output
    assert "Register repository incrediblecrab/us-dataset-products, branch main and workflow local-laws-pipeline.yml" in output


def test_probe_can_skip_fema_when_the_report_host_refuses_the_cheap_read(published, offline, monkeypatch, capsys):
    store, _ = published
    response = httpx.Response(403, request=httpx.Request("GET", nfip.CSV_URL))
    monkeypatch.setattr(cli, "nfip_head", lambda fetcher: (_ for _ in ()).throw(httpx.HTTPStatusError("forbidden", request=response.request, response=response)))
    assert run("probe", "--local", str(store.root)) == 0
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{"):])
    assert report["needed"] is False
    assert report["head"]["nfip"] is None
    assert report["status"] == "degraded"
    assert report["reasons"] == ["checked sources match; FEMA freshness is unverified"]
    assert report["sources"]["ny"]["status"] == "unchanged"
    assert report["sources"]["nfip"] == {"status": "unavailable", "retrieved_at": published[1]["sources"]["nfip_communities"]["retrieved_at"]}
    assert "Last successful FEMA fetch" in out


def test_unavailable_fema_does_not_block_a_changed_new_york_probe(published, offline, monkeypatch, capsys):
    store, _ = published
    monkeypatch.setattr(cli, "nfip_head", lambda fetcher: (_ for _ in ()).throw(fema_403()))
    original = cli.ny_head

    def changed(fetcher):
        head = original(fetcher)
        return dict(head, total=head["total"] + 1, stable=False)

    monkeypatch.setattr(cli, "ny_head", changed)
    assert run("probe", "--local", str(store.root)) == 0
    report = output_json(capsys.readouterr().out)
    assert report["needed"] is True and report["card_only"] is False and report["status"] == "degraded"
    assert report["sources"]["ny"]["status"] == "changed"



def test_github_actions_fema_403_warns_and_leaves_the_schedule_green(tmp_path, offline, monkeypatch, capsys):
    request = httpx.Request("GET", nfip.CSV_URL)
    response = httpx.Response(403, headers={"content-type": "text/html", "server": "Akamai"}, request=request)
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: httpx.HTTPStatusError("forbidden", request=request, response=response)}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert run("run", "--local", str(tmp_path / "out")) == 0
    out = capsys.readouterr().out
    assert "::warning::FEMA Community Status Book refresh from GitHub Actions failed: GET https://www.fema.gov/cis/nation.csv returned HTTP 403" in out
    assert "'content-type': 'text/html'" in out
    assert "No commit was written" in out
    assert not (tmp_path / "out" / MANIFEST).exists()


def fema_403():
    request = httpx.Request("GET", nfip.CSV_URL)
    return httpx.HTTPStatusError("forbidden", request=request, response=httpx.Response(403, headers={"content-type": "text/html", "server": "AkamaiGHost"}, request=request))


def later_new_york(tmp_path):
    """The New York sample read again a day later, saved as harvest-ny saves it: a new reading, so a new build."""
    later = copy.deepcopy(NY_SAMPLE) | {"started_at": "2026-09-27T04:00:00Z", "finished_at": "2026-09-27T04:20:00Z"}
    path = tmp_path / "ny-later.json.gz"
    nylaws.save(later, path)
    return str(path)


def output_json(out):
    """The run's summary, printed after any warning lines."""
    return json.loads(out[out.index("\n{\n") + 1:] if not out.startswith("{") else out)


@pytest.mark.parametrize("refusal, actions, says", [
    (fema_403, "true", "::warning::FEMA's Community Status Book could not be read: GET https://www.fema.gov/cis/nation.csv returned HTTP 403 with headers {'server': 'AkamaiGHost', 'content-type': 'text/html'}"),
    (lambda: Blocked("bot challenge at www.fema.gov/cis/nation.csv"), None, "warning: FEMA's Community Status Book could not be read: Blocked: bot challenge at www.fema.gov/cis/nation.csv"),
    (lambda: Unavailable("HTTP 503 from www.fema.gov/cis/nation.csv"), None, "warning: FEMA's Community Status Book could not be read: Unavailable: HTTP 503 from www.fema.gov/cis/nation.csv"),
])
def test_a_run_fema_refuses_builds_the_fema_table_from_the_stored_files_and_new_york_still_updates(tmp_path, offline, monkeypatch, capsys, snapshot, flood, refusal, actions, says):
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    capsys.readouterr()
    before = json.loads((out / MANIFEST).read_text())
    stored = (out / nfip.SNAPSHOT).read_bytes()
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: refusal()}))
    if actions:
        monkeypatch.setenv("GITHUB_ACTIONS", actions)
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert run("run", "--local", str(out), "--ny-snapshot", later_new_york(tmp_path)) == 0
    printed = capsys.readouterr().out
    assert says in printed and "Building nfip_communities from sources/nfip_snapshot.zip, FEMA's files as read on 2026-09-26T08:18:00Z." in printed
    summary = output_json(printed)
    assert (summary["unchanged"], summary["commit"] is not None, summary["nfip_communities"]) == (False, True, 25)
    after = json.loads((out / MANIFEST).read_text())
    assert after["sources"]["ny_local_laws"]["finished_at"] == "2026-09-27T04:20:00Z", "New York's new reading is published"
    assert after["sources"]["nfip_communities"] == before["sources"]["nfip_communities"], "the FEMA table stays at the reading it was built from"
    assert [after["files"][path] for path in (TABLE_NFIP, nfip.SNAPSHOT)] == [before["files"][path] for path in (TABLE_NFIP, nfip.SNAPSHOT)] and (out / nfip.SNAPSHOT).read_bytes() == stored
    assert "the FEMA table stays at the report as read on September 26, 2026" in (out / CARD).read_text()
    assert run("verify", "--local", str(out)) == 0, "verify checks the rows against the stored report when fema.gov refuses it too"
    report = json.loads(capsys.readouterr().out)
    assert (report["problems"], report["nfip_snapshot"], report["nfip_report"]["same_file"]) == ([], {"same_file": True, "rows": 25}, None)
    monkeypatch.setattr(nfip, "now", lambda: "2026-10-06T12:00:00Z")
    assert run("check-freshness", "--local", str(out)) == 1
    freshness, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert freshness["status"] == "stale"
    assert json.loads((out / MANIFEST).read_text()) == after, "the final freshness alert does not roll back the New York update"


@pytest.mark.parametrize("changes, relist, stop", [
    ({}, False, "SourceChanged: sources/nfip_snapshot.zip is not the file the manifest lists"),
    ({"retrieved_at": "2026-09-27T08:18:00Z"}, True, "SourceChanged: sources/nfip_snapshot.zip is not the reading the manifest records: its ['retrieved_at'] differ"),
    ({"api_retrieved_at": "2026-09-27T08:23:00Z"}, True, "SourceChanged: sources/nfip_snapshot.zip is not the reading the manifest records: its ['api_retrieved_at'] differ"),
])
def test_stored_fema_files_that_are_not_the_manifests_reading_stop_the_run(tmp_path, offline, monkeypatch, capsys, snapshot, flood, changes, relist, stop):
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    data = rezipped(nfip.load(out / nfip.SNAPSHOT), **changes)
    (out / nfip.SNAPSHOT).write_bytes(data)
    if relist:
        manifest = json.loads((out / MANIFEST).read_text())
        manifest["files"][nfip.SNAPSHOT] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        (out / MANIFEST).write_text(json.dumps(manifest))
    published = (out / MANIFEST).read_text()
    capsys.readouterr()
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert run("run", "--local", str(out), "--ny-snapshot", later_new_york(tmp_path)) == cli.STOPPED
    assert f"stopped, nothing written: {stop}" in capsys.readouterr().err
    assert (out / MANIFEST).read_text() == published


def harvested(**changes):
    """The NFIP samples as harvest-nfip --publish stores them, read a day after the published build unless changes say otherwise."""
    return nfip_snapshot() | {"retrieved_at": "2026-09-27T08:18:00Z", "api_retrieved_at": "2026-09-27T08:23:00Z"} | changes


def test_harvest_nfip_publish_stores_the_checked_reading_where_refused_runs_look(tmp_path, offline, monkeypatch, capsys):
    clock = iter(["2026-09-27T08:18:00Z", "2026-09-27T08:23:00Z"])
    monkeypatch.setattr(nfip, "now", lambda: next(clock))
    out, hub = tmp_path / "nfip.zip", tmp_path / "hub"
    assert run("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish") == 0
    assert json.loads(capsys.readouterr().out)["commit"] is not None
    assert nfip.load(hub / nfip.HARVEST) == harvested()
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-27T09:00:00Z")
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: b"<html>"}))
    assert run("harvest-nfip", "--out", str(tmp_path / "bad.zip"), "--local", str(tmp_path / "other"), "--publish") == cli.STOPPED
    assert not (tmp_path / "other" / nfip.HARVEST).exists(), "a reading that does not parse is not published"


# A harvest stuck as the launchd job was on December 17, 2026: blocked in a socket read that never returns.
STUCK_HARVEST = """
import socket, sys
from local_laws import cli, nfip
nfip.HARVEST_DEADLINE_SECONDS = 1
waiting, _ = socket.socketpair()
nfip.harvest = lambda fetcher: waiting.recv(1)
cli.main(["harvest-nfip", "--out", sys.argv[1], "--local", sys.argv[2], "--publish"])
"""


def test_harvest_nfip_stuck_in_a_read_ends_with_a_traceback_after_its_deadline(tmp_path):
    code = Path(cli.__file__).resolve().parents[1]
    try:
        result = subprocess.run([sys.executable, "-c", STUCK_HARVEST, str(tmp_path / "nfip.zip"), str(tmp_path / "hub")], cwd=code, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("a harvest stuck in a read was never ended, so launchd would not start the next one")
    assert result.returncode == 1
    assert "Timeout" in result.stderr and "harvest_nfip" in result.stderr, "the log says where the harvest was stuck"
    assert not (tmp_path / "hub").exists()


def test_harvest_nfip_cancels_its_deadline_when_it_returns(tmp_path, offline, monkeypatch, capsys):
    monkeypatch.setattr(nfip, "HARVEST_DEADLINE_SECONDS", 1)
    assert run("harvest-nfip", "--out", str(tmp_path / "nfip.zip")) == 0
    time.sleep(2)  # the watchdog would have ended this test process by now


# The record FEMA's report held from December 2 to 4, 2026, after the sample's last community, and how the parser refuses it.
REFUSED_CSV = NFIP_CSV + b',"RESERVATION","COUNTY"' + b"," * 11 + b"\n"
REFUSAL = "SourceChanged: record 41: a line without a community number that is neither a note nor the rest of a county list: ['', 'RESERVATION', 'COUNTY', '', '', '', '', '', '', '', '', '', '', '']"


@pytest.mark.parametrize("responses, stop", [({nfip.CSV_URL: REFUSED_CSV}, REFUSAL), ({nfip.API_URL: b"<html>"}, "SourceChanged: the OpenFEMA file cannot be read as parquet")], ids=["report", "openfema"])
def test_a_harvest_that_is_read_and_refused_is_kept_as_read_and_never_published(tmp_path, offline, monkeypatch, capsys, snapshot, responses, stop):
    clock = iter(["2026-12-02T13:00:07Z", "2026-12-02T13:00:27Z"])
    monkeypatch.setattr(nfip, "now", lambda: next(clock))
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher(responses))
    read = nfip_snapshot() | {"retrieved_at": "2026-12-02T13:00:07Z", "api_retrieved_at": "2026-12-02T13:00:27Z"} | {"csv" if url == nfip.CSV_URL else "api": data for url, data in responses.items()}
    out, hub, kept = tmp_path / "nfip.zip", tmp_path / "hub", tmp_path / "rejected"
    kept.mkdir()
    older = [kept / f"nfip-rejected-2026-11-{day:02d}T130007Z.zip" for day in range(1, 31)]
    for each in older:
        each.write_bytes(b"an older refused harvest")
    assert run("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish", "--keep-rejected", str(kept)) == cli.STOPPED
    captured = capsys.readouterr()
    path = kept / "nfip-rejected-2026-12-02T130007Z.zip"
    assert nfip.load(path) == read, "exactly the files that were read, in the snapshot format"
    assert sorted(kept.iterdir()) == older[1:] + [path], "the newest 30 stay"
    report = json.loads(captured.out)
    assert report["stopped"].startswith(stop)
    assert report | {"stopped": None} == {"stopped": None, "rejected": str(path), "retrieved_at": "2026-12-02T13:00:07Z", "api_retrieved_at": "2026-12-02T13:00:27Z", "requests": 2}
    assert captured.err == f"stopped, nothing written: {report['stopped']}; the files read are kept in {path}\n"
    assert not out.exists() and not (hub / nfip.HARVEST).exists(), "a refused reading is neither saved to --out nor published"
    # The kept file is a snapshot a local build reads, and refuses for the same reason.
    assert run("run", "--local", str(tmp_path / "out"), "--workdir", str(tmp_path / "work"), "--ny-snapshot", snapshot, "--nfip-snapshot", str(path)) == cli.STOPPED
    assert f"stopped, nothing written: {report['stopped']}" in capsys.readouterr().err


@pytest.mark.parametrize("error", [KeyError("communityIdNumber"), ValueError("invalid literal for int() with base 10: 'A'")], ids=["KeyError", "ValueError"])
def test_a_harvest_the_parser_breaks_on_is_kept_and_the_error_still_propagates(tmp_path, offline, monkeypatch, capsys, error):
    clock = itertools.cycle(["2026-12-02T13:00:07Z", "2026-12-02T13:00:27Z"])
    monkeypatch.setattr(nfip, "now", lambda: next(clock))

    def broken(table, data):
        raise error

    monkeypatch.setattr(nfip, "reconcile", broken)
    out, hub, kept = tmp_path / "nfip.zip", tmp_path / "hub", tmp_path / "rejected"
    with pytest.raises(type(error)) as raised:
        run("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish", "--keep-rejected", str(kept))
    assert raised.value is error
    captured = capsys.readouterr()
    path = kept / "nfip-rejected-2026-12-02T130007Z.zip"
    assert nfip.load(path) == nfip_snapshot() | {"retrieved_at": "2026-12-02T13:00:07Z", "api_retrieved_at": "2026-12-02T13:00:27Z"}
    assert captured.err == f"failed, nothing written: {type(error).__name__}: {error}; the files read are kept in {path}\n" and json.loads(captured.out)["rejected"] == str(path)
    assert not out.exists() and not (hub / nfip.HARVEST).exists()
    # Without --keep-rejected the same error propagates and nothing is said or kept, as before.
    with pytest.raises(type(error)):
        run("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish")
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "") and list(kept.iterdir()) == [path] and not out.exists()


@pytest.mark.parametrize("responses, stop", [
    ({nfip.CSV_URL: Blocked("bot challenge at www.fema.gov/cis/nation.csv")}, "Blocked: bot challenge at www.fema.gov/cis/nation.csv"),
    ({nfip.CSV_URL: Unavailable("HTTP 503 from www.fema.gov/cis/nation.csv")}, "Unavailable: HTTP 503 from www.fema.gov/cis/nation.csv"),
    # The report arrived and OpenFEMA's file did not: there is no snapshot of the two to keep.
    ({nfip.API_URL: Unavailable("HTTP 503 from www.fema.gov")}, "Unavailable: HTTP 503 from www.fema.gov"),
    ({nfip.CSV_URL: "HTTP 403"}, None),
], ids=["challenge", "unavailable", "openfema-unavailable", "http-403"])
def test_a_harvest_fema_does_not_answer_has_nothing_to_keep(tmp_path, offline, monkeypatch, capsys, responses, stop):
    monkeypatch.setattr(nfip, "now", lambda: "2026-12-02T13:00:07Z")
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({url: fema_403() if answer == "HTTP 403" else answer for url, answer in responses.items()}))
    out, hub, kept = tmp_path / "nfip.zip", tmp_path / "hub", tmp_path / "rejected"
    argv = ("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish", "--keep-rejected", str(kept))
    if stop is None:
        with pytest.raises(httpx.HTTPStatusError):
            run(*argv)
    else:
        assert run(*argv) == cli.STOPPED
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"stopped, nothing written: {stop}\n" if stop else "")
    assert not kept.exists() and not out.exists() and not (hub / nfip.HARVEST).exists()


def test_a_refused_harvest_that_cannot_be_kept_still_stops_for_its_own_reason(tmp_path, offline, monkeypatch, capsys):
    monkeypatch.setattr(nfip, "now", lambda: "2026-12-02T13:00:07Z")
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: REFUSED_CSV}))
    out, hub, kept = tmp_path / "nfip.zip", tmp_path / "hub", tmp_path / "rejected"
    kept.write_text("a file where the directory should be")
    assert run("harvest-nfip", "--out", str(out), "--local", str(hub), "--publish", "--keep-rejected", str(kept)) == cli.STOPPED
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["stopped"] == REFUSAL and report["rejected"] is None and report["not_kept"].startswith("FileExistsError: ")
    assert captured.err == f"stopped, nothing written: {REFUSAL}; the files read could not be kept in {kept}: {report['not_kept']}\n"
    assert kept.read_text() == "a file where the directory should be" and not out.exists() and not (hub / nfip.HARVEST).exists()


def aged(hours, **changes):
    """A time hours after the older reading of harvested(**changes), as nfip.now gives one."""
    snapshot = harvested(**changes)
    older = min(datetime.datetime.fromisoformat(snapshot[key]) for key in ("retrieved_at", "api_retrieved_at"))
    return (older + datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


# OpenFEMA's file read before the report, so that the older reading is not the one the report gives.
API_FIRST = {"retrieved_at": "2026-09-27T08:23:00Z", "api_retrieved_at": "2026-09-27T08:18:00Z"}


@pytest.mark.parametrize("actions", [True, False], ids=["actions", "local"])
@pytest.mark.parametrize("seconds, status, code", [(-1, "fresh", 0), (0, "late", 1), (3600 * 30, "late", 1)], ids=["under", "at-limit", "over"])
def test_check_harvest_calls_the_stored_harvest_late_once_its_older_reading_is_26_hours_old(published, offline, monkeypatch, capsys, actions, seconds, status, code):
    store, manifest = published
    nfip.save(harvested(**API_FIRST), store.root / nfip.HARVEST)
    checked = aged(nfip.HARVEST_LATE_HOURS + seconds / 3600, **API_FIRST)
    monkeypatch.setattr(nfip, "now", lambda: checked)
    monkeypatch.setenv("GITHUB_ACTIONS", "true") if actions else monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert nfip.HARVEST_LATE_HOURS == 26 and nfip.HARVEST_LATE_HOURS < nfip.MAX_UNVERIFIED_HOURS
    assert run("check-harvest", "--local", str(store.root)) == code
    captured = capsys.readouterr()
    report = json.loads(captured.out)  # nothing but the report on stdout: the watch reads it with jq
    age = report.pop("age_hours")
    message = report.pop("message")
    assert report == {"status": status, "checked_at": checked, "retrieved_at": "2026-09-27T08:23:00Z", "api_retrieved_at": "2026-09-27T08:18:00Z", "limit_hours": 26, "published_reading": manifest["sources"]["nfip_communities"]["retrieved_at"], "max_unverified_hours": 48, "title": "local-laws: the FEMA harvest on the owner's Mac is late"}
    assert age == pytest.approx(26 + seconds / 3600) and captured.err == ""
    found = f"The newest FEMA harvest in {store.root} (`sources/nfip_harvest.zip`) holds FEMA's report as read on 2026-09-27T08:23:00Z and OpenFEMA's file as read on 2026-09-27T08:18:00Z. At this check, {checked}, the older reading is {age:.1f} hours old; the harvest is late at 26 hours."
    if status == "fresh":
        assert message == f"The FEMA harvest is current again. {found}"
    else:
        assert message.split("\n\n") == [
            found,
            "Until a harvest is stored, the FEMA table stays at the published reading of 2026-09-26T08:18:00Z, and the pipeline's freshness check fails once that reading is 48 hours old.",
            "On the Mac, check the log, `~/Library/Logs/local-laws-fema.log`; the `--keep-rejected` directory, which holds the files of any harvest that was read and refused; whether the Mac was off or asleep at the hour of the harvest; and the launchd job `com.incrediblecrab.local-laws-fema`.",
            "The watch closes this issue when it next finds a harvest younger than the limit.",
        ]


def test_check_harvest_takes_its_limits_from_nfip(published, offline, monkeypatch, capsys):
    store, _ = published
    nfip.save(harvested(), store.root / nfip.HARVEST)
    monkeypatch.setattr(nfip, "now", lambda: aged(20))
    monkeypatch.setattr(nfip, "HARVEST_LATE_HOURS", 20)
    monkeypatch.setattr(nfip, "MAX_UNVERIFIED_HOURS", 36)
    assert run("check-harvest", "--local", str(store.root)) == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["status"], report["limit_hours"], report["max_unverified_hours"]) == ("late", 20, 36)
    assert "the harvest is late at 20 hours." in report["message"] and "fails once that reading is 36 hours old." in report["message"]


@pytest.mark.parametrize("built", [True, False], ids=["published", "empty"])
def test_check_harvest_fails_when_no_harvest_is_stored(tmp_path, published, offline, monkeypatch, capsys, built):
    root = published[0].root if built else tmp_path / "empty"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-27T15:30:00Z")
    assert run("check-harvest", "--local", str(root)) == 1
    report = json.loads(capsys.readouterr().out)
    assert {key: report[key] for key in ("status", "retrieved_at", "api_retrieved_at", "age_hours", "published_reading")} == {"status": "missing", "retrieved_at": None, "api_retrieved_at": None, "age_hours": None, "published_reading": "2026-09-26T08:18:00Z" if built else None}
    first, stays = report["message"].split("\n\n")[:2]
    assert first == f"{root} holds no `sources/nfip_harvest.zip` at 2026-09-27T15:30:00Z, so no FEMA harvest from the owner's Mac is stored."
    assert stays.startswith("Until a harvest is stored, the FEMA table stays " + ("at the published reading of 2026-09-26T08:18:00Z" if built else "as published") + ", and the pipeline's freshness check fails")


def unreadable_store(args, write=False):
    raise httpx.ConnectError("All connection attempts failed")


@pytest.mark.parametrize("actions", [True, False], ids=["actions", "local"])
@pytest.mark.parametrize("plant, stop", [
    (lambda path, monkeypatch: path.write_bytes(b"<html>"), "SourceChanged: sources/nfip_harvest.zip cannot be read as a snapshot: BadZipFile"),
    (lambda path, monkeypatch: nfip.save(harvested(api_retrieved_at="2026-09-29T08:23:00Z"), path), "SourceChanged: sources/nfip_harvest.zip gives readings on 2026-09-27T08:18:00Z and 2026-09-29T08:23:00Z, after this check at 2026-09-28T15:30:00Z"),
    (lambda path, monkeypatch: nfip.save(harvested(retrieved_at="yesterday"), path), "ValueError: Invalid isoformat string: 'yesterday'"),
    (lambda path, monkeypatch: nfip.save(harvested(retrieved_at="2026-09-27T08:18:00"), path), "TypeError: can't subtract offset-naive and offset-aware datetimes"),
    (lambda path, monkeypatch: monkeypatch.setattr(cli, "open_store", unreadable_store), "ConnectError: All connection attempts failed"),
], ids=["not-a-zip", "future", "not-a-time", "no-timezone", "hub-unreachable"])
def test_check_harvest_that_cannot_finish_does_not_exit_as_a_late_harvest_does(published, offline, monkeypatch, capsys, actions, plant, stop):
    store, _ = published
    plant(store.root / nfip.HARVEST, monkeypatch)
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-28T15:30:00Z")
    monkeypatch.setenv("GITHUB_ACTIONS", "true") if actions else monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert run("check-harvest", "--local", str(store.root)) == cli.STOPPED != 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.rstrip().splitlines()[-1].startswith(f"{'::error::' if actions else 'error: '}harvest check could not finish: {stop}")


def test_check_harvest_reads_the_dataset_anonymously(monkeypatch, capsys):
    seen = {}

    def hub(repo, token=None, create=False, tolerate=()):
        seen.update(repo=repo, token=token, create=create)
        raise RuntimeError("stop before network")

    monkeypatch.setattr(cli, "HubStore", hub)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("HF_OIDC_RESOURCE", raising=False)
    assert run("check-harvest") == cli.STOPPED
    assert seen == {"repo": "incrediblecrab/us-local-laws", "token": False, "create": False} and "HF_OIDC_RESOURCE" not in os.environ
    assert "::error::harvest check could not finish: RuntimeError: stop before network" in capsys.readouterr().err


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
WATCH_TITLE = "local-laws: the FEMA harvest on the owner's Mac is late"
WATCH_URL = "https://example.invalid/issues/8"
WATCH_RUN = "https://example.invalid/run"
# A stand-in for gh in the watch's issue step. gh.json holds the open issues, the calls still to fail, by subcommand, and whether a failing create opens the issue anyway; calls.json collects each call's arguments.
FAKE_GH = """import json, sys
from pathlib import Path

args = sys.argv[1:]
calls, state = Path("calls.json"), json.loads(Path("gh.json").read_text())
calls.write_text(json.dumps((json.loads(calls.read_text()) if calls.exists() else []) + [args]))
command = args[1]
failing = command in state["fail"]
if failing:
    state["fail"].remove(command)
if command == "create" and (not failing or state["lost"]):
    state["open"].append({"title": args[args.index("--title") + 1], "url": "%s"})
if command == "close" and not failing:
    state["open"] = [issue for issue in state["open"] if issue["url"] != args[2]]
Path("gh.json").write_text(json.dumps(state))
if failing:
    sys.exit("HTTP 502: Bad Gateway")
if command == "list":
    print(json.dumps(state["open"]))
if command == "create":
    print("%s")
""" % (WATCH_URL, WATCH_URL)


def watch_step(name):
    steps = yaml.safe_load((WORKFLOWS / "local-laws-harvest-watch.yml").read_text())["jobs"]["watch"]["steps"]
    return next(step for step in steps if step.get("name") == name)


KEEP_ONE_ISSUE = WORKFLOWS.parent / "actions" / "keep-one-issue" / "action.yml"


def run_script(directory, script, commands, env=None):
    """Runs a step's script as a runner would, with commands (name -> bash script) ahead of the real ones on PATH."""
    for command, body in commands.items():
        path = directory / command
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)
    env = {"PATH": f"{directory}:{os.environ['PATH']}", "RUN_URL": WATCH_RUN, **(env or {})}
    return subprocess.run(["bash", "-e", "-c", script], cwd=directory, env=env, capture_output=True, text=True)


def run_watch_step(directory, name, commands, env=None):
    return run_script(directory, watch_step(name)["run"], commands, env)


def step_outputs(path):
    """$GITHUB_OUTPUT as GitHub reads it: name=value lines, and name<<DELIMITER blocks."""
    values, lines = {}, iter(path.read_text().splitlines())
    for line in lines:
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            name, delimiter = line.split("<<", 1)
            block = []
            for inner in lines:
                if inner == delimiter:
                    break
                block.append(inner)
            values[name] = "\n".join(block)
        else:
            name, value = line.split("=", 1)
            values[name] = value
    return values


def watch_issues(directory, status, open_issues=(), fail=(), lost=False, report=None):
    """The report step, then keep-one-issue with its outputs, run on a report of status, or on the text report, with open_issues open: (result, the gh subcommands called, their arguments, the issues left open, the waits)."""
    (directory / "harvest.json").write_text(json.dumps({"status": status, "title": WATCH_TITLE, "message": f"The harvest is {status}.\n\nWhat to check."}, indent=1) + "\n" if report is None else report)
    (directory / "gh.json").write_text(json.dumps({"open": list(open_issues), "fail": list(fail), "lost": lost}))
    (directory / "fake_gh.py").write_text(FAKE_GH)
    fakes = {"gh": f'exec "{sys.executable}" "{directory}/fake_gh.py" "$@"', "sleep": 'echo "$1" >> sleeps'}
    output = directory / "github_output"
    output.write_text("")
    result = run_watch_step(directory, "Read the report", fakes, {"GITHUB_OUTPUT": str(output)})
    if result.returncode == 0:
        keep = watch_step("Keep one issue open while the harvest is late")
        assert keep == {"name": "Keep one issue open while the harvest is late", "uses": "./.github/actions/keep-one-issue", "with": {"open": "${{ steps.report.outputs.open }}", "title": "${{ steps.report.outputs.title }}", "body": "${{ steps.report.outputs.body }}"}}
        values = step_outputs(output)
        script = yaml.safe_load(KEEP_ONE_ISSUE.read_text())["runs"]["steps"][0]["run"]
        result = run_script(directory, script, fakes, {"OPEN": values["open"], "TITLE": values["title"], "BODY": values["body"]})
    calls = json.loads((directory / "calls.json").read_text()) if (directory / "calls.json").exists() else []
    sleeps = (directory / "sleeps").read_text().split() if (directory / "sleeps").exists() else []
    return result, [call[1] for call in calls], calls, json.loads((directory / "gh.json").read_text())["open"], sleeps


def test_the_report_step_writes_the_message_whole_between_delimiters(tmp_path):
    output = tmp_path / "github_output"
    output.write_text("")
    message = "The harvest is late.\n\nbody<<EOF\nEOF\nWhat to check."
    (tmp_path / "harvest.json").write_text(json.dumps({"status": "late", "title": WATCH_TITLE, "message": message}))
    result = run_watch_step(tmp_path, "Read the report", {}, {"GITHUB_OUTPUT": str(output)})
    assert result.returncode == 0, result.stderr
    assert step_outputs(output) == {"open": "true", "title": WATCH_TITLE, "body": message}


NEAR = {"title": WATCH_TITLE + " again", "url": "https://example.invalid/issues/5"}
OPEN = {"title": WATCH_TITLE, "url": "https://example.invalid/issues/7"}
LIST = ["issue", "list", "--state", "open", "--limit", "500", "--json", "title,url"]


@pytest.mark.parametrize("status", ["late", "missing"])
def test_the_watch_files_one_issue_for_a_late_harvest_and_comments_on_it_afterwards(tmp_path, status):
    body = f"The harvest is {status}.\n\nWhat to check.\n\nRun: {WATCH_RUN}"
    result, commands, calls, left, sleeps = watch_issues(tmp_path, status, [NEAR])
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "create", "--title", WATCH_TITLE, "--body", body]] and sleeps == []
    assert left == [NEAR, {"title": WATCH_TITLE, "url": WATCH_URL}]
    assert result.stdout.splitlines()[-1] == f"::warning::{WATCH_TITLE}: {WATCH_URL}"
    (tmp_path / "calls.json").unlink()
    result, commands, calls, left, sleeps = watch_issues(tmp_path, status, left)
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "comment", WATCH_URL, "--body", body]], "the open issue gets a comment, and no second issue"
    assert len(left) == 2 and result.stdout.splitlines()[-1] == f"::warning::{WATCH_TITLE}: {WATCH_URL}"


def test_the_watch_closes_the_issue_once_the_harvest_is_fresh_and_does_nothing_when_none_is_open(tmp_path):
    result, commands, calls, left, sleeps = watch_issues(tmp_path, "fresh", [NEAR, OPEN])
    assert result.returncode == 0, result.stderr
    assert calls == [LIST, ["issue", "close", OPEN["url"], "--comment", f"The harvest is fresh.\n\nWhat to check.\n\nRun: {WATCH_RUN}"]]
    assert left == [NEAR] and result.stdout.splitlines()[-1] == f"::notice::closed {WATCH_TITLE}: {OPEN['url']}"
    (tmp_path / "calls.json").unlink()
    result, commands, calls, left, sleeps = watch_issues(tmp_path, "fresh", left)
    assert result.returncode == 0, result.stderr
    assert calls == [LIST] and left == [NEAR] and result.stdout == "", "an issue with another title is not this one"


@pytest.mark.parametrize("status, open_issues, fail, lost, code, commands, sleeps, left", [
    ("late", [], ["list", "list"], False, 0, ["list"] * 3 + ["create"], ["10", "20"], 1),
    ("late", [], ["list"] * 3, False, 1, ["list"] * 3, ["10", "20"], 0),
    ("fresh", [OPEN], ["list"] * 3, False, 1, ["list"] * 3, ["10", "20"], 1),
    # A create whose answer was lost opened the issue: the next lookup finds it, and no second one is filed.
    ("late", [], ["create"], True, 0, ["list", "create", "list"], ["10"], 1),
    ("late", [], ["create", "create"], False, 0, ["list", "create"] * 3, ["10", "20"], 1),
    # Even the last failed create may have opened the issue, so a fourth lookup follows it, and no fourth create.
    ("late", [], ["create"] * 3, False, 1, ["list", "create"] * 3 + ["list"], ["10", "20"], 0),
    ("late", [OPEN], ["comment", "comment"], False, 0, ["list"] + ["comment"] * 3, ["10", "20"], 1),
    ("late", [OPEN], ["comment"] * 3, False, 1, ["list"] + ["comment"] * 3, ["10", "20"], 1),
    ("fresh", [OPEN], ["close", "close"], False, 0, ["list"] + ["close"] * 3, ["10", "20"], 0),
    ("fresh", [OPEN], ["close"] * 3, False, 1, ["list"] + ["close"] * 3, ["10", "20"], 1),
    ("unknown", [OPEN], [], False, 1, [], [], 1),
], ids=["list-twice", "list-thrice", "fresh-list-thrice", "create-lost", "create-twice", "create-thrice", "comment-twice", "comment-thrice", "close-twice", "close-thrice", "unknown-status"])
def test_the_watch_retries_issue_calls_after_10_and_20_seconds_and_fails_when_it_cannot_look_up_or_file(tmp_path, status, open_issues, fail, lost, code, commands, sleeps, left):
    result, called, calls, still_open, waited = watch_issues(tmp_path, status, open_issues, fail, lost)
    assert (result.returncode, called, waited) == (code, commands, sleeps), result.stderr
    assert [issue["title"] for issue in still_open] == [WATCH_TITLE] * left, "never two open issues"
    assert ("::warning::" in result.stdout) == (code == 0 and status == "late")


@pytest.mark.parametrize("report", ["", "Traceback (most recent call last):\n", '{"status": "late"}\n', '{"status": "late", "title": "%s"}\n' % WATCH_TITLE], ids=["empty", "not-json", "no-title", "no-message"])
def test_the_watch_files_nothing_on_output_that_is_not_a_whole_report(tmp_path, report):
    """Python exits 1 on an error check-harvest does not catch, as check-harvest does for a late harvest, and then prints no report."""
    result, called, calls, still_open, waited = watch_issues(tmp_path, None, [], report=report)
    assert result.returncode != 0 and called == [] and still_open == [] and "::warning::" not in result.stdout


@pytest.mark.parametrize("exit_code, step_code", [(0, 0), (1, 0), (2, 2), (3, 3)])
def test_the_watch_fails_only_when_check_harvest_cannot_finish(tmp_path, exit_code, step_code):
    result = run_watch_step(tmp_path, "Check the stored harvest", {"python": f'[ "$*" = "-m local_laws check-harvest" ] || exit 64\necho \'{{"status": "any"}}\'\nexit {exit_code}'})
    assert result.returncode == step_code, result.stderr
    assert (tmp_path / "harvest.json").read_text() == '{"status": "any"}\n' == result.stdout


def test_the_harvest_watch_reads_the_dataset_and_writes_only_issues():
    text = (WORKFLOWS / "local-laws-harvest-watch.yml").read_text()
    workflow, pipeline = yaml.safe_load(text), yaml.safe_load((WORKFLOWS / "local-laws-pipeline.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))  # PyYAML reads the key `on` as True
    assert triggers == {"schedule": [{"cron": "30 15 * * *"}, {"cron": "30 21 * * *"}], "workflow_dispatch": None}
    assert workflow["permissions"] == {} and workflow["concurrency"] == {"group": "local-laws-harvest-watch", "cancel-in-progress": False}
    assert list(workflow["jobs"]) == ["watch"]
    job, sync = workflow["jobs"]["watch"], pipeline["jobs"]["sync"]
    assert job["permissions"] == {"contents": "read", "issues": "write"}, "no id-token: the watch publishes nothing"
    assert "secrets." not in text and "HF_TOKEN" not in text
    assert job["runs-on"] == sync["runs-on"] and 0 < job["timeout-minutes"] <= 30
    assert job["steps"][:3] == sync["steps"][:3], "the same pinned actions, Python and install as the pipeline"
    assert [step["uses"].split("@")[0] for step in job["steps"] if "uses" in step] == ["actions/checkout", "actions/setup-python", "./.github/actions/keep-one-issue"] and job["steps"][1]["with"]["python-version"] == "3.14" and job["steps"][2] == {"run": "pip install -q ."}
    assert all("${{" not in step["run"] for step in job["steps"] if "run" in step), "expressions reach the scripts through env only"
    assert [step.get("name") for step in job["steps"][3:]] == ["Check the stored harvest", "Read the report", "Keep one issue open while the harvest is late", "Summary"]
    check, report, issues, summary = job["steps"][3:]
    assert "set -euo pipefail" in check["run"] and "python -m local_laws check-harvest | tee harvest.json || status=$?" in check["run"] and 'if [ "$status" -gt 1 ]; then exit "$status"; fi' in check["run"]
    assert "if" not in check and "if" not in report and "if" not in issues and "env" not in check and "env" not in report
    assert report["id"] == "report" and "set -euo pipefail" in report["run"] and "title=$(jq -er '.title' harvest.json)" in report["run"]
    keep = yaml.safe_load(KEEP_ONE_ISSUE.read_text())["runs"]["steps"][0]
    assert keep["env"]["GH_TOKEN"] == "${{ github.token }}" and keep["env"]["RUN_URL"] == "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    assert "set -euo pipefail" in keep["run"] and "select(.title == $title)" in keep["run"]
    assert cli.HARVEST_ISSUE == WATCH_TITLE and "local-laws: the FEMA harvest" not in text, "the title is the one check-harvest prints, written once"
    assert summary["if"] == "${{ !cancelled() }}" and 'cat harvest.json; echo \'```\'; } >> "$GITHUB_STEP_SUMMARY"' in summary["run"]


def test_a_run_fema_refuses_builds_from_a_newer_harvest_and_freshness_counts_it(tmp_path, offline, monkeypatch, capsys, snapshot, flood):
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    nfip.save(harvested(), out / nfip.HARVEST)
    capsys.readouterr()
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot) == 0
    assert f"Building nfip_communities from {nfip.HARVEST}, FEMA's files as read on 2026-09-27T08:18:00Z." in capsys.readouterr().out
    manifest = json.loads((out / MANIFEST).read_text())
    assert (manifest["sources"]["nfip_communities"]["retrieved_at"], manifest["sources"]["nfip_communities"]["api"]["retrieved_at"]) == ("2026-09-27T08:18:00Z", "2026-09-27T08:23:00Z")
    assert nfip.load(out / nfip.SNAPSHOT) == harvested(), "the build stores the reading it built from"
    assert run("verify", "--local", str(out)) == 0, "the harvest file is allowed beside the manifest's files"
    capsys.readouterr()
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-28T08:00:00Z")
    assert run("check-freshness", "--local", str(out)) == 0
    report, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert (report["status"], report["verified_by"]) == ("current", {"path": nfip.HARVEST, "retrieved_at": "2026-09-27T08:18:00Z"})
    monkeypatch.setattr(nfip, "now", lambda: "2026-09-29T08:24:00Z")
    assert run("check-freshness", "--local", str(out)) == 1, "a harvest older than the limit verifies nothing"
    report, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert report["status"] == "stale" and "verified_by" not in report


def test_a_run_fema_refuses_keeps_the_stored_reading_over_an_older_harvest(tmp_path, offline, monkeypatch, capsys, snapshot, flood):
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    nfip.save(harvested(retrieved_at="2026-09-25T08:18:00Z", api_retrieved_at="2026-09-25T08:23:00Z"), out / nfip.HARVEST)
    capsys.readouterr()
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    assert run("run", "--local", str(out), "--ny-snapshot", later_new_york(tmp_path)) == 0
    assert f"Building nfip_communities from {nfip.SNAPSHOT}, FEMA's files as read on 2026-09-26T08:18:00Z." in capsys.readouterr().out


def test_a_harvest_that_is_not_a_snapshot_stops_a_refused_run(tmp_path, offline, monkeypatch, capsys, snapshot, flood):
    out = tmp_path / "out"
    assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
    (out / nfip.HARVEST).write_bytes(b"not a zip")
    published = (out / MANIFEST).read_text()
    capsys.readouterr()
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    assert run("run", "--local", str(out), "--ny-snapshot", later_new_york(tmp_path)) == cli.STOPPED
    assert f"SourceChanged: {nfip.HARVEST} cannot be read as a snapshot" in capsys.readouterr().err
    assert (out / MANIFEST).read_text() == published


@pytest.mark.parametrize("reading, changed, needed, status", [
    ("2026-09-27T08:18:00Z", True, True, "changed"),
    ("2026-09-27T08:18:00Z", False, False, "unchanged"),
    ("2026-09-26T08:18:00Z", True, False, "unavailable"),
])
def test_probe_compares_a_newer_harvest_when_fema_refuses(published, offline, monkeypatch, capsys, reading, changed, needed, status):
    store, _ = published
    snapshot = harvested(retrieved_at=reading, api_retrieved_at=reading)
    if changed:
        snapshot["csv"] += b"\n"
    nfip.save(snapshot, store.root / nfip.HARVEST)
    monkeypatch.setattr(cli, "nfip_head", lambda fetcher: (_ for _ in ()).throw(fema_403()))
    assert run("probe", "--local", str(store.root)) == 0
    report = output_json(capsys.readouterr().out)
    assert (report["needed"], report["sources"]["nfip"]["status"]) == (needed, status)
    assert (report["head"]["nfip"] or {}).get("via") == (nfip.HARVEST if status != "unavailable" else None)


@pytest.mark.parametrize("name", ["local-laws-pipeline.yml", "local-laws-test.yml", "local-laws-harvest-watch.yml"])
def test_workflows_use_the_folder_inside_the_shared_checkout(name):
    workflow = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows" / name).read_text())
    assert workflow["name"] == Path(name).stem
    assert workflow["defaults"] == {"run": {"working-directory": "local-laws"}}
    group = Path(name).stem + ("-${{ github.ref }}" if name.endswith("-test.yml") else "")
    assert workflow["concurrency"]["group"] == group
    for job in workflow["jobs"].values():
        if not job["steps"][0].get("uses", "").startswith("actions/checkout@"):
            # A job that checks nothing out has no folder to run in, so each of its run steps must say so.
            assert all(step.get("working-directory") == "." for step in job["steps"] if "run" in step)
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/setup-python@"):
                assert step["with"]["cache-dependency-path"] == "local-laws/pyproject.toml"


def test_the_test_workflow_runs_the_suite_and_cannot_publish():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/local-laws-test.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))  # PyYAML reads the key `on` as True
    paths = ["local-laws/**", ".github/workflows/local-laws-test.yml", ".github/workflows/local-laws-harvest-watch.yml", ".github/actions/**"]
    assert triggers == {"push": {"branches": ["main"], "paths": paths}, "pull_request": {"paths": paths}}
    assert workflow["concurrency"] == {"group": "local-laws-test-${{ github.ref }}", "cancel-in-progress": True}
    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values()), "no job widens the read-only token, and none asks for an OIDC token"
    runs = [step["run"] for job in workflow["jobs"].values() for step in job["steps"] if "run" in step]
    assert runs[-2:] == ['pip install -q ".[test]"', "python -m pytest -q"]
