"""Acceptance tests for interrupted source readings and ambiguous publication results."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from conftest import NY_SAMPLE, FakeFetcher, FakeNYApi, nfip_snapshot, rezipped
from local_laws import cli, nfip, nylaws, store
from local_laws.census import SourceChanged
from local_laws.schema import TABLES
from test_cli import fema_403, harvested, later_new_york, offline
from test_store import FakeApi


def filings(year, count):
    sample = next(item for item in NY_SAMPLE["items"] if item["fields"]["dateFiled"][0][:4] == year)
    return [dict(sample, id=f"{year}-{i:04d}", filename=f"{year}-{i:04d}.pdf") for i in range(count)]


def paging_passes(api, year):
    """Count passes that advanced beyond offset zero, excluding count-only requests."""
    offsets = [int(q["offset"]) for q in api.queries if f"dateFiled:[{year}-" in q["query"]]
    return sum(previous == 0 and current > 0 for previous, current in zip(offsets, offsets[1:]))


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: retrying a New York partition whose count changed mid-harvest. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
def test_stable_L3():
    """Reread only the moving partition, once from zero with a fresh count, retaining just its settled rows."""
    earlier = filings("1995", nylaws.PAGE + 1)
    original = filings("1997", nylaws.PAGE + 3)
    settled = original[2:]
    moved = False

    def withdraw(api, params):
        nonlocal moved
        if "dateFiled:[1997-" not in params["query"]:
            return
        if params["offset"] != "0" and not moved:
            api.items = earlier + original[1:]
            moved = True
        elif moved and params["offset"] == "0":
            # By the start of the retry even the count on the failed page is out of date.
            api.items = earlier + settled

    api = FakeNYApi(earlier + original, before_answer=withdraw)
    snapshot = nylaws.harvest(FakeFetcher(ny=api))

    assert snapshot["items"] == earlier + settled
    assert snapshot["years"]["1997"] == len(settled)
    assert snapshot["total"] == len(earlier) + len(settled)
    assert (paging_passes(api, "1995"), paging_passes(api, "1997")) == (1, 2)


def test_floor_L3_second_count_change():
    """A second mid-pass withdrawal raises SourceChanged rather than allowing a third, now-stable pass."""
    original = filings("1997", nylaws.PAGE + 3)

    def withdraw(api, params):
        if params["offset"] != "0" and len(api.items) > len(original) - 2:
            api.items.pop(0)

    api = FakeNYApi(original, before_answer=withdraw)
    with pytest.raises(SourceChanged):
        nylaws.harvest(FakeFetcher(ny=api))
    assert 1 <= paging_passes(api, "1997") <= 2


@pytest.fixture
def refused_runner(offline, monkeypatch):
    monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: falling back to the stored FEMA snapshot when the Mac harvest is corrupt. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
def test_stable_L4(published, refused_runner, tmp_path, capsys):
    """A ::warning:: line names nfip_harvest.zip; the run keeps both stored FEMA reading dates and publishes the NY update."""
    local, before = published
    flood_files = [nfip.SNAPSHOT, TABLES["nfip_communities"]["file"]]
    flood_hashes = local.file_sha256s(flood_files)
    (local.root / nfip.HARVEST).write_bytes(b"not a zip")
    ny_path = later_new_york(tmp_path)
    ny = nylaws.load(ny_path)
    amended = ny["items"][0]
    amended["size_in_bytes"] += 1
    nylaws.save(ny, ny_path)

    assert cli.main(["run", "--local", str(local.root), "--ny-snapshot", ny_path]) == 0
    out, err = capsys.readouterr()
    assert any("::warning::" in line and "nfip_harvest.zip" in line for line in (out + "\n" + err).splitlines())

    sources = json.loads(local.read_text(store.MANIFEST))["sources"]
    old, new = before["sources"]["nfip_communities"], sources["nfip_communities"]
    assert new["retrieved_at"] == old["retrieved_at"]
    assert new["api"]["retrieved_at"] == old["api"]["retrieved_at"]
    assert local.file_sha256s(flood_files) == flood_hashes
    assert sources["ny_local_laws"]["finished_at"] == ny["finished_at"]
    rows = local.read_table(TABLES["ny_local_laws"]["file"]).to_pylist()
    assert any(row["asset_id"] == amended["id"] and row["file_bytes"] == amended["size_in_bytes"] for row in rows)


@pytest.mark.parametrize("fallback", ["absent", "wrong-hash"])
def test_floor_L4_no_valid_stored_snapshot(published, refused_runner, tmp_path, fallback):
    """A corrupt harvest without a manifest-verified fallback stops the run and leaves every stored file untouched."""
    local, manifest = published
    snapshot = local.root / nfip.SNAPSHOT
    if fallback == "absent":
        snapshot.unlink()
        del manifest["files"][nfip.SNAPSHOT]
        (local.root / store.MANIFEST).write_text(json.dumps(manifest))
    else:
        # A readable copy of the right reading is still not the archive the manifest lists.
        snapshot.write_bytes(rezipped(nfip_snapshot()))
    (local.root / nfip.HARVEST).write_bytes(b"not a zip")
    before = local.file_sha256s(local.list_files())

    assert cli.main(["run", "--local", str(local.root), "--ny-snapshot", later_new_york(tmp_path)]) == cli.STOPPED
    assert local.file_sha256s(local.list_files()) == before


def test_floor_L4_stale_stored_reading(published, refused_runner, monkeypatch, capsys):
    """With FEMA refusing and even the newer Mac reading past the limit, check-freshness fails with status stale."""
    local, _ = published
    mac = harvested()
    nfip.save(mac, local.root / nfip.HARVEST)
    checked = datetime.fromisoformat(mac["api_retrieved_at"]) + timedelta(hours=nfip.MAX_UNVERIFIED_HOURS + 1)
    monkeypatch.setattr(nfip, "now", checked.isoformat)

    assert cli.main(["check-freshness", "--local", str(local.root)]) == 1
    report, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert report["status"] == "stale" and "verified_by" not in report


class LostReplyApi(FakeApi):
    """A one-file commit lands before its timeout; a peer can replace the file before the retry."""

    def __init__(self, replacement=None):
        super().__init__()
        self.failures = [(httpx.ReadTimeout("lost commit response"), True)]
        self.replacement = replacement

    def apply(self, operations):
        oid = super().apply(operations)
        if self.replacement is not None:
            self.other_writer(*self.replacement)
        return oid

    def at(self, revision):
        # The base fake normally serves file bytes and hashes from the tip even for old revisions.
        files = self.files if revision in (None, "main") else self.history[revision]
        return FakeApi(files, lfs=self.lfs)

    def get_paths_info(self, repo_id, paths, repo_type, revision):
        return self.at(revision).get_paths_info(repo_id, paths, repo_type, revision)

    def hf_hub_download(self, repo_id, path, repo_type, revision, local_dir):
        return self.at(revision).hf_hub_download(repo_id, path, repo_type, revision, local_dir)


@pytest.fixture(params=[nfip.HARVEST, store.CARD], ids=["harvest-lfs", "card-git-blob"])
def upload(request, tmp_path, monkeypatch):
    monkeypatch.setattr(store.time, "sleep", lambda seconds: None)
    repo_path = request.param
    path = tmp_path / Path(repo_path).name
    if repo_path == nfip.HARVEST:
        nfip.save(nfip_snapshot(), path)
        other = nfip.snapshot_bytes(harvested())
    else:
        path.write_bytes(b"our card\n")
        other = b"new card\n"
    return repo_path, path, other


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: treating identical bytes at head as landed after a lost reply and a 412. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
def test_stable_L6(upload):
    """After a timeout and retry 412, identical bytes at the new head count as landed without another commit."""
    repo_path, path, _ = upload
    api = LostReplyApi()
    hub = store.HubStore("x/y", api=api, tolerate=(nfip.HARVEST,))

    assert hub.commit({repo_path: str(path)}, "Publish file") == hub.revision == api.head
    assert api.calls.count("create_commit") == 2 and api.commits == 1
    assert api.files == {repo_path: path.read_bytes()}


def test_floor_L6_different_bytes_at_head(upload):
    """After a lost reply and retry 412, a peer's different bytes at the head must stand and the write raises Superseded."""
    repo_path, path, other = upload
    api = LostReplyApi(replacement=(repo_path, other))
    hub = store.HubStore("x/y", api=api, tolerate=(nfip.HARVEST,))

    with pytest.raises(store.Superseded):
        hub.commit({repo_path: str(path)}, "Publish file")
    assert api.calls.count("create_commit") == 2 and api.commits == 2
    assert api.files == {repo_path: other}
