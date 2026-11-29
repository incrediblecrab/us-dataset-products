"""Offline acceptance tests for partial upstream failures and workflow continuation."""

import ast
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import httpx
import huggingface_hub
import pytest
import yaml
from huggingface_hub.errors import HfHubHTTPError

from conftest import BASE, FakeListing, FakeSite, Response
from scotus_products import cases, cli, http
from scotus_products.sources import COLLECTIONS, Listing, current_term, reread_url
from scotus_products.store import HUB_ATTEMPTS, MANIFEST, LocalStore
from test_cases import OLD, Site, pages, source_layout
from test_pipeline import rows, run

OPINIONS = COLLECTIONS["opinions-relating-to-orders"]
TODAY = date(2026, 11, 25)
CURRENT = current_term(TODAY)


@pytest.fixture(autouse=True)
def isolate_step_outputs(monkeypatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


def term_url(term):
    return OPINIONS.source_page + f"{term % 100:02d}"


def pdf_url(term):
    return BASE + f"opinions/{term % 100:02d}pdf/a.pdf"


def opinion_page(term, *, linked=True, dates=None):
    body = []
    for i, day in enumerate(dates if dates is not None else (f"11/01/{term}", f"11/02/{term}"), 1):
        title = f"Opinion {i}"
        if linked:
            title = f"<a href='{pdf_url(term)}#page={i}'>{title}</a>"
        body.append(f"<tr><td>{day}</td><td>{term % 100:02d}-{i}</td><td>{title}</td></tr>")
    return (f"<div id='pagemaindiv'><b>Term Year: {term}</b><table>"
            f"<tr><th>Date</th><th>Docket</th><th>Name</th></tr>{''.join(body)}</table></div>").encode()


class TermSite(FakeSite):
    def _response(self, url, body):
        if url.startswith(OPINIONS.source_page) and url not in self.files:
            return Response(302, headers={"Location": "/opinions/USReports.aspx"})
        return super()._response(url, body)


@pytest.fixture
def term_site(born_digital):
    return TermSite({pdf_url(term): born_digital for term in (2005, 2006, CURRENT - 1, CURRENT)})


def sync_opinions(root, site):
    record, store = run(root, Listing(OPINIONS, site, today=TODAY), site, collection=OPINIONS, today=TODAY)
    return record, store.read_manifest()


def populate(root, site, term):
    url = term_url(term)
    site.files[url] = opinion_page(term)
    record, manifest = sync_opinions(root, site)
    assert record["finished"] and manifest["listing"]["pages"][url]["entries"] == 2
    assert manifest["partitions"][f"OT{term}"]["listed"] == 1
    site.gets.clear()
    return manifest


def assert_stored(root, site, term):
    stored = rows(root, f"OT{term}").values()
    assert [(r["url"], r["listed"], r["file"]) for r in stored] == [(pdf_url(term), True, site.files[pdf_url(term)])]


def assert_historical_hold(root, site, term, before, record, after):
    assert record["finished"] and record["stopped"] is None
    assert any(term_url(term) in message for message in record.get("held", []))
    assert after["held"] == record["held"]
    assert after["listing"] == before["listing"] and after["seen"] == before["seen"]
    assert_stored(root, site, term)
    assert_stored(root, site, 2006)


def lose_links(site, term, bad_date):
    url = term_url(term)
    site.files[url] = site.files[reread_url(url)] = opinion_page(term, linked=False, dates=(f"11/01/{term}", bad_date))


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: holding an unlinked historical term page that has an out-of-term date. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
@pytest.mark.parametrize("term,bad_date", [(2005, "not a date"), (2005, "11/01/2006"), (CURRENT - 1, f"11/01/{CURRENT}")])
def test_stable_S1(tmp_path, term_site, term, bad_date):
    """Identify a populated linkless historical page by URL despite one bad date; keep its rows and listing while another term publishes."""
    before = populate(tmp_path, term_site, term)
    lose_links(term_site, term, bad_date)
    term_site.files[term_url(2006)] = opinion_page(2006)
    record, after = sync_opinions(tmp_path, term_site)
    assert term_site.gets.count(reread_url(term_url(term))) == 1
    assert_historical_hold(tmp_path, term_site, term, before, record, after)


@pytest.mark.parametrize("bad_date", ["not a date", f"11/01/{CURRENT + 1}"])
def test_floor_S1_current_term(tmp_path, term_site, bad_date):
    """The same loss of current-term links stops the collection with a 'ListingError', not a hold."""
    before = populate(tmp_path, term_site, CURRENT)
    lose_links(term_site, CURRENT, bad_date)
    term_site.files[term_url(2006)] = opinion_page(2006)
    record, after = sync_opinions(tmp_path, term_site)
    assert not record["finished"] and "ListingError" in (record["stopped"] or "")
    assert not record.get("held") and after["listing"] == before["listing"]
    assert pdf_url(2006) not in term_site.gets
    assert_stored(tmp_path, term_site, CURRENT)


def test_floor_S1_previously_empty(tmp_path, term_site):
    """Linkless rows on a historically empty page do not hold back a new complete listing."""
    url = term_url(2005)
    term_site.files[url] = term_site.files[reread_url(url)] = opinion_page(2005, dates=())
    record, before = sync_opinions(tmp_path, term_site)
    assert record["finished"] and before["listing"]["pages"][url]["entries"] == 0
    lose_links(term_site, 2005, "not a date")
    term_site.files[term_url(2006)] = opinion_page(2006)
    record, after = sync_opinions(tmp_path, term_site)
    assert record["finished"] and record["stopped"] is None and not record.get("held") and not after.get("held")
    assert after["listing"]["pages"][url]["entries"] == 0 and after["listing"]["pages"][term_url(2006)]["entries"] == 2


def broken_table(term):
    return opinion_page(term).replace(b"<th>Name</th>", b"<th>Name</th><th>Citation</th>").replace(b"a.pdf", b"wrong.pdf")


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: rereading and holding a structurally changed historical page. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
@pytest.mark.parametrize("term,recovers", [(CURRENT, True), (2005, True), (2005, False)], ids=["current-recovery", "past-recovery", "past-hold"])
def test_stable_S3(tmp_path, term_site, term, recovers):
    """A broken table gets one cache-bypassing reread: publish only recovered files, or hold a previously populated historical page by URL."""
    before = None if recovers else populate(tmp_path, term_site, term)
    url = term_url(term)
    term_site.files[url] = broken_table(term)
    term_site.files[reread_url(url)] = opinion_page(term) if recovers else term_site.files[url]
    term_site.files[term_url(2006)] = opinion_page(2006)
    record, after = sync_opinions(tmp_path, term_site)
    assert [u for u in term_site.gets if u in (url, reread_url(url))] == [url, reread_url(url)]
    assert not any(u.endswith("/wrong.pdf") for u in term_site.gets)
    if recovers:
        assert record["finished"] and record["stopped"] is None and not record.get("held")
        assert after["listing"]["pages"][url]["entries"] == 2
        assert_stored(tmp_path, term_site, term)
        assert_stored(tmp_path, term_site, 2006)
    else:
        assert_historical_hold(tmp_path, term_site, term, before, record, after)


def test_floor_S3_persistently_broken_current_term(tmp_path, term_site):
    """If neither copy of the current table is parseable, a 'ListingError' stops publication and protects the last listing."""
    before = populate(tmp_path, term_site, CURRENT)
    url = term_url(CURRENT)
    term_site.files[url] = term_site.files[reread_url(url)] = broken_table(CURRENT)
    term_site.files[term_url(2006)] = opinion_page(2006)
    record, after = sync_opinions(tmp_path, term_site)
    assert not record["finished"] and "ListingError" in (record["stopped"] or "")
    assert not record.get("held") and after["listing"] == before["listing"]
    assert pdf_url(2006) not in term_site.gets
    assert_stored(tmp_path, term_site, CURRENT)


def token_service(root, monkeypatch, failing_repo, status):
    scopes, sleeps = [], []

    def get_token():
        scope = os.environ["HF_OIDC_RESOURCE"]
        scopes.append(scope)
        if scope == f"datasets/{failing_repo}":
            request = httpx.Request("GET", "https://token.actions.example/idtoken")
            raise HfHubHTTPError(f"OIDC exchange: HTTP {status}", response=httpx.Response(status, request=request))
        return "fake-token"

    def local_hub(repo_id, *, token, **options):
        return LocalStore(root / repo_id, **options)

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(huggingface_hub, "get_token", get_token)
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    monkeypatch.setattr("scotus_products.store.HubStore", local_hub)
    monkeypatch.setattr(cli, "Fetcher", FakeSite)
    monkeypatch.setattr(cli, "Listing", lambda collection, fetcher: FakeListing([]))
    monkeypatch.setattr(cli.shutil, "which", lambda tool: tool)
    return scopes, sleeps


def reports(stdout):
    """Read the CLI's consecutive JSON reports, apart from Actions annotations."""
    text = "\n".join(line for line in stdout.splitlines() if not line.startswith("::")).strip()
    decoder = json.JSONDecoder()
    while text:
        report, end = decoder.raw_decode(text)
        yield report
        text = text[end:].lstrip()


def test_stable_S2(tmp_path, monkeypatch, capsys):
    """One repo's exhausted exchange records '503' for each skipped collection; every other repo syncs before a nonzero exit."""
    repo = COLLECTIONS["argument-transcripts"].repo_id
    scopes, _ = token_service(tmp_path, monkeypatch, repo, 503)
    status = cli.main(["run", "--dataset", "all", "--workdir", str(tmp_path)])
    assert status and scopes.count(f"datasets/{repo}") == HUB_ATTEMPTS
    by_name = {r["collection"]: r for r in reports(capsys.readouterr().out)}
    for name, collection in COLLECTIONS.items():
        path = tmp_path / collection.repo_id / name / MANIFEST
        if collection.repo_id == repo:
            assert not path.exists()
            assert "503" in json.dumps(by_name.get(name, {}))
        else:
            assert path.is_file() and json.loads(path.read_text())["runs"][-1]["finished"]


@pytest.mark.parametrize("refusal", [401, 403])
def test_floor_S2_token_refusal(tmp_path, monkeypatch, refusal):
    """An authorization refusal on the first repo stops all work without sleeping or attempting another exchange."""
    repo = next(iter(COLLECTIONS.values())).repo_id
    scopes, sleeps = token_service(tmp_path, monkeypatch, repo, refusal)
    try:
        status = cli.main(["run", "--dataset", "all", "--workdir", str(tmp_path)])
    except HfHubHTTPError as error:
        assert error.response.status_code == refusal
    except SystemExit as error:
        assert error.code
    else:
        assert status
    assert scopes == [f"datasets/{repo}"] and not sleeps and not list(tmp_path.rglob(MANIFEST))


def cases_outage(root, monkeypatch, capsys, status, attempts, hours_since_complete):
    sources = root / "sources"
    source_layout(sources)
    site = Site(pages())
    manifest_path = root / "us-scotus-cases" / MANIFEST
    checkpoint = manifest_path.parent / "data/OT2025.parquet"
    busy = OLD + "10-1.htm"
    committed = []
    now = datetime.now(timezone.utc).replace(microsecond=0)
    clock = now

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return clock.astimezone(tz)

    def respond(request):
        url = str(request.url)
        if url == busy and url in site.status:
            committed.append(checkpoint.is_file() and checkpoint.read_bytes() != previous)
        response = site.request(request.method, url, headers=request.headers)
        return httpx.Response(response.status_code, content=response.content, headers=response.headers)

    monkeypatch.setattr(cases, "datetime", Clock)
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(respond), trust_env=False))
    monkeypatch.setattr(http.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    argv = ["run", "--local", str(root), "--sources-local", str(sources), "--workdir", str(root), "--budget-minutes", "0"]
    last_complete = None
    if hours_since_complete is not None:
        # A complete check need not refetch the old dockets. Make their weekly recheck due during the outage, not during that check.
        clock = now - timedelta(days=8)
        assert cases.main([*argv, "--terms", "OT2010"]) == 0
        clock = now - timedelta(hours=hours_since_complete)
        assert cases.main(argv) == 0
        last_complete = json.loads(manifest_path.read_text())["last_complete_at"]
        assert datetime.fromisoformat(last_complete) == clock

    previous = checkpoint.read_bytes() if checkpoint.is_file() else None
    clock = now
    capsys.readouterr()
    site.calls.clear()
    site.status[busy] = status
    code = cases.main(argv)
    output = capsys.readouterr()
    report, = reports(output.out)
    assert str(status) in (report.get("stopped") or "")
    assert committed == [True] * attempts
    assert [url for url, _ in site.calls][-attempts:] == [busy] * attempts
    assert json.loads(manifest_path.read_text()).get("last_complete_at") == last_complete
    return code, output


@pytest.mark.xfail(strict=True, reason="Deferred on November 29, 2026: passing a cases build stopped by a Court outage within 72 hours. Two independent reviews found ways this relaxation could hide a persistent failure or mislabel data.")
@pytest.mark.parametrize("status,attempts", [(429, 3), (503, 6)])
def test_stable_S4(tmp_path, monkeypatch, capsys, status, attempts):
    """After a checkpoint and a complete run 71 hours ago, stop at exhausted retries, record '429' or '503', keep last_complete_at and exit zero with a '::warning::' line."""
    code, output = cases_outage(tmp_path, monkeypatch, capsys, status, attempts, 71)
    assert code == 0
    assert any(line.startswith("::warning::") for line in (output.out + "\n" + output.err).splitlines())


@pytest.mark.parametrize("hours", [73, None], ids=["stale", "absent"])
@pytest.mark.parametrize("status,attempts", [(429, 3), (503, 6)])
def test_floor_S4_no_recent_complete_run(tmp_path, monkeypatch, capsys, status, attempts, hours):
    """Even after a checkpoint, exhausted retries with a stale or absent last_complete_at record '429' or '503' and exit nonzero."""
    code, _ = cases_outage(tmp_path, monkeypatch, capsys, status, attempts, hours)
    assert code


def continue_condition():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/scotus-pipeline.yml"
    return yaml.safe_load(path.read_text())["jobs"]["continue"]["if"].strip().removeprefix("${{").removesuffix("}}").strip()


def dispatches(condition, sync, cases_result, sync_outputs, cases_outputs):
    """Evaluate the job's boolean guard for a run without extra arguments, without executing workflow code."""
    results = (sync, cases_result)
    checks = {"success()": results == ("success", "success"), "failure()": "failure" in results,
              "cancelled()": "cancelled" in results, "always()": True}
    if not any(check in condition for check in checks) and not checks["success()"]:
        return False  # Actions implicitly requires success() if no status function appears.
    values = {**checks, "inputs.args": "", "needs.*.result": results}
    for job, result, (more, fetched) in (("sync", sync, sync_outputs), ("cases", cases_result, cases_outputs)):
        values.update({f"needs.{job}.result": result, f"needs.{job}.outputs.more": more, f"needs.{job}.outputs.fetched": fetched})
    for key, value in values.items():
        condition = condition.replace(key, repr(value))
    expr = re.sub(r"!(?!=)", " not ", condition).replace("&&", " and ").replace("||", " or ")

    def value_of(node):
        match node:
            case ast.BoolOp(op=ast.And(), values=terms):
                return all(map(value_of, terms))
            case ast.BoolOp(op=ast.Or(), values=terms):
                return any(map(value_of, terms))
            case ast.UnaryOp(op=ast.Not(), operand=term):
                return not value_of(term)
            case ast.Compare(left=a, ops=[ast.Eq()], comparators=[b]):
                return value_of(a) == value_of(b)
            case ast.Compare(left=a, ops=[ast.NotEq()], comparators=[b]):
                return value_of(a) != value_of(b)
            case ast.Call(func=ast.Name(id="contains"), args=[items, item]):
                return value_of(item) in value_of(items)
        return ast.literal_eval(node)

    return value_of(ast.parse(expr.strip(), mode="eval").body)


def test_stable_W1():
    """Neither job's progress can dispatch after either failure, but sync progress can dispatch when cases was skipped."""
    condition = continue_condition()
    work, idle = ("true", "3"), ("false", "0")
    assert dispatches(condition, "success", "skipped", work, ("", ""))
    assert not dispatches(condition, "failure", "skipped", work, ("", ""))
    for sync, cases_result in (("failure", "success"), ("success", "failure"), ("failure", "failure")):
        for sync_outputs, cases_outputs in ((work, idle), (idle, work), (work, work)):
            assert not dispatches(condition, sync, cases_result, sync_outputs, cases_outputs)


@pytest.mark.parametrize("outputs,other,expected", [
    (("true", "3"), ("false", "0"), True),
    (("true", "0"), ("false", "0"), False),
    (("false", "3"), ("false", "0"), False),
    (("true", "0"), ("false", "3"), False),
])
def test_floor_W1_progress(outputs, other, expected):
    """At least one job must itself report both more == true and a nonzero fetch count to dispatch."""
    condition = continue_condition()
    for sync_outputs, cases_outputs in ((outputs, other), (other, outputs)):
        assert dispatches(condition, "success", "success", sync_outputs, cases_outputs) is expected
