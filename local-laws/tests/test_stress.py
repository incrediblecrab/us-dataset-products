"""The two faults that turned the scheduled workflow red from December 3, 2026, replayed and randomized: a day's FEMA harvest landing after the run that would build from it has started, and federalregister.gov answering a runner with something other than a pinned notice. Fake transports and a fake clock throughout; nothing here reads the network."""

import datetime
import gzip
import json
import logging
import random
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

import httpx
import pytest

from conftest import NFIP_API, NFIP_CSV, TRIBES_NOTICE, TRIBES_PREVIOUS, FakeFetcher, sha256
from local_laws import cli, nfip, tribes
from local_laws.build import VOLATILE
from local_laws.census import SourceChanged
from local_laws.http import Blocked, Fetcher, Unavailable
from local_laws.store import MANIFEST, LocalStore
from test_cli import FILES, fema_403, flood, offline, output_json, run, snapshot

LIMIT = nfip.MAX_UNVERIFIED_HOURS
FAILS = {"changed", "stale"}
# A run's steps in the order the workflow runs them: the probe and the build it asks for at the run's start, the freshness check about half an hour later.
CHECK_AFTER = datetime.timedelta(minutes=30)
TABLES = [path for path in FILES if path.startswith("data/")]


def moment(day, clock):
    """A UTC time in December 2026; day 0 is November 30."""
    hour, minute = (int(part) for part in clock.split(":"))
    return datetime.datetime(2026, 11, 30, hour, minute, tzinfo=datetime.UTC) + datetime.timedelta(days=day)


def stamp(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def hours(delta):
    return delta.total_seconds() / 3600


def report_at(version):
    """FEMA's report as it stood at version: the same communities in other bytes, since the parser skips records that hold only whitespace."""
    return NFIP_CSV + (b" " + b"," * 13 + b"\r\n") * version


class World:
    """A local dataset, the harvest file beside it and a clock, driven as the scheduled workflow drives the published one from a runner fema.gov refuses.
    It keeps its own record of which reading is published and which is harvested, as (when read, FEMA version), from what it was told to do, never from what the commands report, so the tests can say what each command must decide."""

    def __init__(self, root, ny, monkeypatch, capsys):
        self.root, self.ny, self.monkeypatch, self.capsys = Path(root), ny, monkeypatch, capsys
        self.published = self.harvested = None
        self.now = None
        monkeypatch.setattr(nfip, "now", lambda: stamp(self.now))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        self.refuse()

    def refuse(self):
        self.monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: fema_403()}))

    def harvest(self, when, version):
        """What `harvest-nfip --publish` stores from a machine fema.gov answers: FEMA's files at version, read at when."""
        nfip.save({"csv": report_at(version), "retrieved_at": stamp(when), "api": NFIP_API, "api_retrieved_at": stamp(when + datetime.timedelta(seconds=20))}, self.root / nfip.HARVEST)
        self.harvested = (when, version)

    def manifest(self):
        return json.loads((self.root / MANIFEST).read_text())

    def reading(self):
        """(when read, SHA-256) of the published FEMA report, from the manifest."""
        source = self.manifest()["sources"]["nfip_communities"]
        return source["retrieved_at"], source["sha256"]

    def build(self, when):
        self.now = when
        assert run("run", "--local", str(self.root), "--ny-snapshot", self.ny) == 0
        return output_json(self.capsys.readouterr().out)

    def probe(self, when):
        self.now = when
        assert run("probe", "--local", str(self.root)) == 0
        return output_json(self.capsys.readouterr().out)

    def sync(self, when):
        """The run's first steps: probe, then build if the probe asks. Checks that a harvest newer than the published reading with other bytes is asked for and built from, and that anything else writes nothing. True if it built."""
        awaited = self.harvested is not None and self.harvested[0] > self.published[0] and self.harvested[1] != self.published[1]
        before = LocalStore(self.root).file_sha256s(FILES)
        decision = self.probe(when)
        assert decision["needed"] is awaited, (stamp(when), decision["reasons"])
        if not awaited:
            assert LocalStore(self.root).file_sha256s(FILES) == before
            return False
        assert decision["reasons"] == ["FEMA Community Status Book changed"]
        assert self.build(when)["unchanged"] is False
        self.published = self.harvested
        assert self.reading() == (stamp(self.harvested[0]), sha256(report_at(self.harvested[1]))), "the run builds from the newer harvest"
        assert (self.root / nfip.SNAPSHOT).read_bytes() == (self.root / nfip.HARVEST).read_bytes(), "and stores the harvest as the reading it built from"
        return True

    def check(self, when, live=None):
        """check-freshness at when: (exit code, report, the ::warning:: and ::error:: lines). live is the version fema.gov serves if it answers this once."""
        self.now = when
        if live is not None:
            self.monkeypatch.setattr(cli, "Fetcher", lambda: FakeFetcher({nfip.CSV_URL: report_at(live)}))
        code = run("check-freshness", "--local", str(self.root))
        self.refuse()
        out = self.capsys.readouterr().out
        return code, json.JSONDecoder().raw_decode(out)[0], [line for line in out.splitlines() if line.startswith("::")]

    def expected(self, when, live=None):
        """(status, age in hours of the published reading, whether a reading young enough to count shows the published files are FEMA's) the check must report, from the world's own record."""
        age = hours(when - self.published[0])
        if live is not None:
            return ("current" if live == self.published[1] else "changed"), age, live == self.published[1]
        young = self.harvested is not None and hours(when - self.harvested[0]) < LIMIT
        if young and self.harvested[1] == self.published[1]:
            return "current", age, True
        if young and self.harvested[0] > self.published[0]:
            return ("pending" if age < LIMIT else "stale"), age, False
        if young:
            return "changed", age, False
        return ("unverified" if age < LIMIT else "stale"), age, False


@pytest.fixture
def world(tmp_path, offline, monkeypatch, capsys, snapshot):
    """A dataset first built from the harvest read on November 30 at 13:00 UTC, FEMA's files at version 0."""
    world = World(tmp_path / "hub", snapshot, monkeypatch, capsys)
    (world.root / "sources").mkdir(parents=True)
    world.harvest(moment(0, "13:00"), 0)
    assert world.build(moment(0, "15:16"))["unchanged"] is False
    world.published = world.harvested
    return world


def test_the_december_1_to_5_sequence_fails_only_while_the_published_reading_is_two_days_old(world):
    """The Mac stores a harvest on December 1 at 13:00 UTC, stores none on December 2, 3 and 4, and stores FEMA's changed files on December 5 at 13:00. Runs start at 12:40, 15:16 and 21:07 each day; a run that starts at 12:40 checks freshness at 13:10, after that day's harvest."""
    harvests = {1: 1, 5: 2, 6: 3}
    # For each run: (day, start) -> (whether it builds, the status its freshness check reports, the published reading's age then in hours, to one decimal).
    expect = {
        (1, "12:40"): (False, "pending", "24.2"), (1, "15:16"): (True, "current", "2.8"), (1, "21:07"): (False, "current", "8.6"),
        (2, "12:40"): (False, "current", "24.2"), (2, "15:16"): (False, "current", "26.8"), (2, "21:07"): (False, "current", "32.6"),
        (3, "12:40"): (False, "stale", "48.2"), (3, "15:16"): (False, "stale", "50.8"), (3, "21:07"): (False, "stale", "56.6"),
        (4, "12:40"): (False, "stale", "72.2"), (4, "15:16"): (False, "stale", "74.8"), (4, "21:07"): (False, "stale", "80.6"),
        (5, "12:40"): (False, "stale", "96.2"), (5, "15:16"): (True, "current", "2.8"), (5, "21:07"): (False, "current", "8.6"),
        (6, "12:40"): (False, "pending", "24.2"), (6, "15:16"): (True, "current", "2.8"), (6, "21:07"): (False, "current", "8.6"),
    }
    said = {}
    for day in range(1, 7):
        for start in ("12:40", "15:16", "21:07"):
            began = moment(day, start)
            built = world.sync(began)
            if start == "12:40" and day in harvests:
                world.harvest(moment(day, "13:00"), harvests[day])
            checked = began + CHECK_AFTER
            code, report, lines = world.check(checked)
            status, age, _ = world.expected(checked)
            assert (built, report["status"], f"{report['age_hours']:.1f}") == expect[(day, start)], (day, start)
            assert (status, f"{age:.1f}") == expect[(day, start)][1:], "the world's own record agrees with the table"
            assert code == (1 if status in FAILS else 0)
            assert (code == 1) == (report["age_hours"] >= LIMIT), "the check fails exactly while the published reading is 48 hours old or older"
            said[(day, start)] = lines
    assert said[(1, "12:40")] == [f"::warning::FEMA refresh pending: {nfip.HARVEST}, FEMA's files as read on 2026-12-01T13:00:00Z, differs from the published files and the next run builds from it; the oldest published source reading is 24.2 hours old, below the 48-hour alert limit."]
    assert said[(2, "12:40")] == [] and said[(1, "15:16")] == []
    assert said[(3, "12:40")] == ["::error::FEMA freshness is unverified and the oldest published source reading is 48.2 hours old (limit 48 hours). New York updates are independent; restore supported FEMA access to refresh this source."]
    assert said[(5, "12:40")] == ["::error::The published FEMA reading is 96.2 hours old (limit 48 hours) and a newer harvest from 2026-12-05T13:00:00Z has not been built yet. New York updates are independent; the FEMA table refreshes when a run builds from the harvest."]
    assert said[(6, "12:40")] == [f"::warning::FEMA refresh pending: {nfip.HARVEST}, FEMA's files as read on 2026-12-06T13:00:00Z, differs from the published files and the next run builds from it; the oldest published source reading is 24.2 hours old, below the 48-hour alert limit."]
    assert world.reading() == ("2026-12-06T13:00:00Z", sha256(report_at(3)))


def test_a_harvest_that_lands_after_each_day_s_run_has_started_never_fails_the_run(world):
    """Two weeks of the race alone: FEMA's files change every day, the harvest lands at 13:00 UTC, and the only run starts at 12:40, builds from the harvest of the day before and checks freshness at 13:10."""
    for day in range(1, 15):
        began = moment(day, "12:40")
        assert world.sync(began) is (day > 1), "each run builds from the harvest of the day before"
        world.harvest(moment(day, "13:00"), day)
        code, report, lines = world.check(began + CHECK_AFTER)
        assert (code, report["status"], report["problems"]) == (0, "pending", [])
        assert report["compared_with"] == {"path": nfip.HARVEST, "retrieved_at": stamp(moment(day, "13:00"))} and "verified_by" not in report
        assert len(lines) == 1 and lines[0].startswith("::warning::FEMA refresh pending: ")
        assert f"{report['age_hours']:.1f}" == "24.2"


@pytest.mark.parametrize("seed", [20261203, 20261204, 20261205])
def test_over_forty_random_days_freshness_fails_only_for_a_reading_two_days_old_or_a_live_difference(world, seed):
    """Forty days from a seed: each day FEMA's files change or not; the harvest lands at some time from 11:00 to 23:00 UTC or, for up to three days in a row, not at all; up to three runs start at random times or are dropped; and now and then fema.gov answers the freshness check itself."""
    rng = random.Random(seed)
    days = 40
    events, version, missing = [], 0, 0
    for day in range(1, days + 1):
        if rng.random() < 0.6:
            version += 1
        if missing == 0 and rng.random() < 0.25:
            missing = rng.randint(1, 3)
        runs = [(moment(day, "00:00") + datetime.timedelta(minutes=start + rng.randrange(5)), rng.randint(10, 39)) for start in rng.sample(range(0, 23 * 60, 45), rng.choice([0, 1, 1, 2, 3]))]
        if missing:
            missing -= 1
        else:
            landed = moment(day, "11:00") + datetime.timedelta(seconds=rng.randrange(12 * 3600))
            events.append((landed, "harvest", version))
            if rng.random() < 0.5:
                # The scheduled case: a run that starts shortly before the day's harvest lands and checks freshness shortly after.
                runs.append((landed - datetime.timedelta(minutes=rng.randint(1, 25)), rng.randint(26, 39)))
        for began, minutes in runs:
            events.append((began, "sync", None))
            # fema.gov answers one check in ten, serving the version of the moment or, half the time, the one the dataset holds.
            events.append((began + datetime.timedelta(minutes=minutes), "check", (version, rng.random() < 0.5) if rng.random() < 0.1 else None))
    events.sort(key=lambda event: event[0])
    seen, built = Counter(), 0
    for when, kind, detail in events:
        if kind == "harvest":
            world.harvest(when, detail)
        elif kind == "sync":
            built += world.sync(when)
        else:
            live = None if detail is None else world.published[1] if detail[1] else detail[0]
            status, age, shown = world.expected(when, live)
            code, report, lines = world.check(when, live)
            assert report["status"] == status, (seed, stamp(when), report)
            assert report["age_hours"] == pytest.approx(age, abs=0.006)
            failed = code == 1
            assert failed == (status in FAILS) == bool(report["problems"]) == any(line.startswith("::error::") for line in lines)
            differs = live is not None and live != world.published[1]
            assert failed == (differs or (live is None and age >= LIMIT and not shown)), "fails if and only if fema.gov itself serves other files, or the published reading is 48 hours old with no young harvest of the same files"
            if failed and live is None:
                assert report["age_hours"] >= LIMIT
            if status == "pending":
                assert lines == [f"::warning::FEMA refresh pending: {nfip.HARVEST}, FEMA's files as read on {stamp(world.harvested[0])}, differs from the published files and the next run builds from it; the oldest published source reading is {report['age_hours']:.1f} hours old, below the 48-hour alert limit."]
            if status == "stale":
                awaited = world.harvested[0] > world.published[0] and hours(when - world.harvested[0]) < LIMIT
                assert len(lines) == 1 and lines[0].startswith("::error::The published FEMA reading is " if awaited else "::error::FEMA freshness is unverified and the oldest published source reading is "), lines
                status = "stale, harvest not built" if awaited else "stale, no young harvest"
            seen[status if live is None else f"live {status}"] += 1
    assert sum(seen.values()) >= 40 and built >= 10, (seed, seen, built)
    assert {"current", "pending", "stale, no young harvest", "live current", "live changed"} <= set(seen), (seed, seen)
    print(f"seed {seed}: {len(events)} events, {built} builds, checks {dict(sorted(seen.items()))}")


PAGE = "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>{title}</title>\n</head>\n<body>\n<h1>{title}</h1>\n<p>Due to aggressive automated scraping of FederalRegister.gov and eCFR.gov, programmatic access to these sites is limited to access to our extensive developer APIs.</p>\n<p>Request {token} &middot; {when}</p>\n<script>window.t = \"{token}\";</script>\n</body>\n</html>\n"


def is_notice_xml(body):
    """Whether body is well-formed XML whose root is NOTICE, decided here apart from the package: anything the parser will not take is not."""
    try:
        return ElementTree.fromstring(body).tag == "NOTICE"
    except Exception:
        return False


def answers(rng, pinned):
    """One random answer to a request for a notice: (kind, a handler for httpx.MockTransport, the body it gives with HTTP 200 or None when it gives none)."""
    token = "".join(rng.choice("0123456789abcdef") for _ in range(rng.randint(8, 40)))

    def body(kind, data):
        return kind, (lambda request: httpx.Response(200, content=data)), data

    def status(code, headers=None, content=b""):
        return f"HTTP {code}", (lambda request: httpx.Response(code, headers=headers or {}, content=content)), None

    def refuse(error):
        def handler(request):
            raise error(f"{error.__name__} {token}", request=request)
        return error.__name__, handler, None

    def flipped():
        at = rng.randrange(len(pinned))
        return pinned[:at] + bytes([pinned[at] ^ rng.randint(1, 255)]) + pinned[at + 1:]

    def another_notice():
        root = ElementTree.Element("NOTICE")
        ElementTree.SubElement(ElementTree.SubElement(root, "PREAMB"), "SUBJECT").text = f"Notice {token}"
        for _ in range(rng.randint(0, 6)):
            ElementTree.SubElement(root, "FP").text = f"Tribe {rng.randrange(10 ** 6)}"
        return ElementTree.tostring(root, encoding=rng.choice(["utf-8", "us-ascii", "utf-16"]))

    def recovers():
        left = [rng.choice([429, 500, 502, 503, 504]) for _ in range(rng.randint(1, 4))]
        return "served after retries", (lambda request: httpx.Response(left.pop(), headers={"Retry-After": "1"}) if left else httpx.Response(200, content=pinned)), pinned

    page = PAGE.format(title=rng.choice(["Request Access", "Unblock request", "Access denied", "Just a moment..."]), token=token, when=rng.randrange(10 ** 9)).encode()
    kinds = [
        lambda: body("pinned", pinned),
        recovers,
        lambda: body("unblock page", page),
        lambda: body("unblock page, well-formed", f"<html xmlns=\"http://www.w3.org/1999/xhtml\"><head><title>Request Access</title></head><body><p>{token}</p></body></html>".encode()),
        lambda: body("empty", b""),
        lambda: body("truncated", pinned[:rng.randrange(len(pinned))]),
        lambda: body("one byte flipped", flipped()),
        lambda: body("another notice", another_notice()),
        lambda: body("the notice edited", pinned.replace(b"Tribe", f"Tribe {token}".encode(), 1)),
        lambda: body("the notice with a byte order mark", b"\xef\xbb\xbf" + pinned),
        lambda: body("the notice and trailing space", pinned + rng.choice([b" ", b"\n", b"\r\n\t"])),
        lambda: body("the notice and trailing text", pinned + token.encode()),
        lambda: body("other XML", f"<?xml version=\"1.0\"?><{rng.choice(['RULE', 'PRORULE', 'notice', 'error', 'NOTICES'])}><code>{token}</code></{{}}>".replace("{}", "x").encode()),
        lambda: body("the notice under another root", b"<RULE>" + pinned[pinned.index(b"<NOTICE>") + 8:pinned.rindex(b"</NOTICE>")] + b"</RULE>"),
        lambda: body("gzip", gzip.compress(rng.choice([pinned, rng.randbytes(rng.randint(1, 4000))]))),
        lambda: body("random bytes", rng.randbytes(rng.randint(1, 4000))),
        lambda: body("JSON", json.dumps({"errors": {"request": [f"blocked {token}"]}, "status": rng.choice([403, 429, 503])}).encode()),
        lambda: status(403, content=page),
        lambda: status(403, headers={"cf-mitigated": "challenge"}),
        lambda: status(403, content=b"<html><title>Just a moment...</title></html>"),
        lambda: status(rng.choice([400, 401, 404, 410, 451])),
        lambda: status(429, headers=rng.choice([{}, {"Retry-After": str(rng.randint(1, 900))}])),
        lambda: status(rng.choice([500, 502, 503, 504]), content=page),
        lambda: refuse(rng.choice([httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError])),
        lambda: refuse(httpx.TooManyRedirects),
    ]
    return rng.choice(kinds)()


@pytest.mark.parametrize("pinned_as, cases, seed", [("samples", 600, 1899), ("package", 200, 29005)])
def test_whatever_the_federal_register_answers_only_another_notice_stops_the_build(request, caplog, pinned_as, cases, seed):
    """Hundreds of seeded random answers through the real Fetcher over a fake transport. The pinned bytes are returned without a warning; well-formed XML with a NOTICE root and other bytes raises SourceChanged; every other answer gives the package's copy, byte for byte, with one warning.
    Run against the notice samples at the fixtures' pins, and against the copies the package ships at the real pins."""
    if pinned_as == "samples":
        request.getfixturevalue("pins")
    rng = random.Random(seed)
    outcomes, kinds, slept = Counter(), Counter(), []
    for case in range(cases):
        notice = rng.choice([tribes.NOTICE, tribes.PREVIOUS])
        path = tribes.VENDORED / f"{notice['document_number']}.xml"
        pinned = path.read_bytes()
        assert sha256(pinned) == notice["sha256"]
        kind, handler, body = answers(rng, pinned)
        expected = "copied" if body is None else "served" if body == pinned else "stopped" if is_notice_xml(body) else "copied"
        fetcher = Fetcher(transport=httpx.MockTransport(handler), sleep=slept.append)
        caplog.clear()
        try:
            with caplog.at_level(logging.WARNING, logger="local_laws"):
                if expected == "stopped":
                    with pytest.raises(SourceChanged, match=f"{notice['url']} has SHA-256 {sha256(body)}, not the pinned {notice['sha256']}"):
                        tribes.download(fetcher, notice)
                else:
                    assert tribes.download(fetcher, notice) == pinned, (case, kind)
        finally:
            fetcher.close()
        said = [record.getMessage() for record in caplog.records]
        if expected == "copied":
            assert len(said) == 1 and said[0].startswith(f"The Federal Register did not serve {notice['url']}: ") and said[0].endswith(f". Reading the notice from {path}, the same XML at the pinned SHA-256 {notice['sha256']}."), (case, kind, said)
            assert said[0].isascii() and said[0].isprintable() and len(said[0]) < 900, (case, kind, said)
            if body is not None:
                assert f"NotServed: {notice['url']} answered with {len(body):,} bytes with SHA-256 {sha256(body)}, beginning " in said[0], (case, kind, said)
        else:
            assert said == [], (case, kind, said)
        outcomes[expected] += 1
        kinds[kind, expected] += 1
    assert sum(outcomes.values()) == cases and min(outcomes[outcome] for outcome in ("served", "stopped", "copied")) >= cases // 20, outcomes
    assert {kind for kind, outcome in kinds if outcome == "stopped"} <= {"one byte flipped", "another notice", "the notice edited", "the notice with a byte order mark", "the notice and trailing space"}, kinds
    assert all(kinds[kind, "stopped"] for kind in ("one byte flipped", "another notice", "the notice edited", "the notice and trailing space")), kinds
    assert {outcome for kind, outcome in kinds if kind in ("pinned", "served after retries")} == {"served"}
    for kind in ("unblock page", "unblock page, well-formed", "empty", "truncated", "the notice and trailing text", "other XML", "the notice under another root", "gzip", "random bytes", "JSON", "HTTP 403", "HTTP 429", "HTTP 503", "ConnectError", "TooManyRedirects"):
        assert kinds[kind, "copied"] and not kinds[kind, "stopped"] and not kinds[kind, "served"], (kind, kinds)
    assert kinds["one byte flipped", "copied"], "a flipped byte that breaks the XML is a damaged answer, not another notice"
    print(f"{pinned_as}, seed {seed}: {cases} answers, {dict(outcomes)}, {len(slept)} waits between retries; by kind {dict(sorted((f'{kind}: {outcome}', count) for (kind, outcome), count in kinds.items()))}")


def test_a_federal_register_that_serves_the_notice_every_other_run_never_changes_or_stops_a_build(tmp_path, offline, monkeypatch, capsys, caplog, snapshot, flood):
    """Ten consecutive builds while the notices' addresses alternate between the pinned XML and something else, a different something each time."""
    page = PAGE.format(title="Request Access", token="0f", when=1).encode()
    garbage = [page, Blocked("bot challenge at www.federalregister.gov/documents"), b"", Unavailable("HTTP 503 from www.federalregister.gov/documents"), TRIBES_NOTICE[:4096]]
    runs = []

    def fetcher():
        # Two runs for each build number: the build into its own directory is served on even numbers, the rerun over the first build on odd ones.
        runs.append(len(runs))
        number, rerun = divmod(runs[-1], 2)
        if (number + rerun) % 2 == 0:
            return FakeFetcher()
        return FakeFetcher({tribes.NOTICE["url"]: garbage[number % len(garbage)], tribes.PREVIOUS["url"]: garbage[(number + 1) % len(garbage)]})

    monkeypatch.setattr(cli, "Fetcher", fetcher)

    def stable(root):
        manifest = json.loads((root / MANIFEST).read_text())
        return {key: value for key, value in manifest.items() if key not in VOLATILE}

    first, warned = tmp_path / "build-0", []
    for number in range(10):
        out = tmp_path / f"build-{number}"
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="local_laws"):
            assert run("run", "--local", str(out), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0, number
        warned.append(len(caplog.records))
        assert output_json(capsys.readouterr().out)["unchanged"] is False
        assert LocalStore(out).file_sha256s(TABLES + [nfip.SNAPSHOT]) == LocalStore(first).file_sha256s(TABLES + [nfip.SNAPSHOT]), number
        assert stable(out) == stable(first), number
        # The same build again over the first one, as the next day's run would find it: nothing to commit.
        assert run("run", "--local", str(first), "--ny-snapshot", snapshot, "--nfip-snapshot", flood) == 0
        assert output_json(capsys.readouterr().out)["unchanged"] is True
    assert warned == [0, 2] * 5 and len(runs) == 20
