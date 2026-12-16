"""python -m scotus_products {run,card,verify,list,summarize} --dataset NAME: sync a collection, render its card, check it, print its listing counts, or count each partition's summary again from its rows. --dataset all runs every collection in turn. python -m scotus_products squash: squash the long history of the seven Hub datasets."""

import argparse
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

from functools import partial

from huggingface_hub.errors import HfHubHTTPError

from .card import render, render_category, status as collection_status
from .http import Fetcher
from .pipeline import CLEAN_STOPS, SUMMARY_COLUMNS, Context, summarize, sync
from .sources import COLLECTIONS, Listing
from .store import CARD, HUB_ATTEMPTS, RETRYABLE, TRANSIENT, failure, hub_read, partition_path, retry_delay

ALL = "all"
# Run counts that mean the dataset now holds something it did not.
CHANGES = ("added", "replaced", "updated", "delisted", "relisted")
log = logging.getLogger("scotus_products")
# The Hub's docs say a repo degrades after a few thousand commits. On December 16, 2026, 81 days after the first commits, us-scotus-case-documents and us-scotus-news-media held 1,087 commits each, us-scotus-opinions 1,056 and us-scotus-cases 982, and no scotus dataset had ever been squashed.
SQUASH_AFTER_COMMITS = 1000
# What the Hub answers a job's super-squash although the same Trusted Publishing token lists the repo's commits and commits to it: 401 "Invalid username or password" on all 6 crs-summaries runs that reached the squash from December 12 to 16, 2026. The Trusted Publishers docs say only that the token has "write access to that one repo". The keychain token squashed the same dataset from the Mac on December 16.
SQUASH_REFUSED = (401, 403)
BUSY_STATUSES = (429, 500, 502, 503, 504)
ISSUE_TITLE = "scotus: squash the history of the Supreme Court datasets from the Mac"


class TokenExchangeUnavailable(HfHubHTTPError):
    """A repo's initial token exchange exhausted its retries on a retryable HTTP status."""


def open_store(args, collection, write=False):
    """--local DIR keeps each category's repo in DIR/us-scotus-{category}, with each collection in its own directory; otherwise the category's Hub dataset. Hub reads are anonymous (token=False) unless the command writes."""
    from .store import HubStore, LocalStore

    cards = {"card": render, "prefix": collection.prefix, "root_card": partial(render_category, collection.category)}
    if args.local:
        return LocalStore(Path(args.local) / collection.repo_id.split("/")[1], workdir=args.workdir, **cards)
    if write:
        trusted_publishing(collection.repo_id)
    return HubStore(collection.repo_id, workdir=args.workdir, token=None if write else False, **cards)


def trusted_publishing(repo_id):
    """On GitHub Actions, huggingface_hub trades the job's OIDC id token for a short-lived token scoped to one repo, and refreshes it before it expires; set per repo, because one run writes to several. The HfApi must be created with token=None, so every request asks for the token of the repo named here.

    The trade is made here, retrying a busy GitHub or Hub as a commit does, because huggingface_hub does not retry it and keeps only one repo's token, so a sync trades again at every change of repo: 7 times for the 24 collections in 6 repos, where crs, fed and local-laws trade once. The scheduled run of November 2, 2026 stopped when GitHub's id-token endpoint answered 503. Later requests reuse the token cached here until it nears expiry, when huggingface_hub trades again inside whichever request asks for the token; every Hub request here is a commit or goes through store.hub_read, so a failed trade there, an HfHubHTTPError in huggingface_hub 1.32.0, is retried with its request. A refusal such as an unregistered Trusted Publisher is raised at once."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    from huggingface_hub import get_token

    os.environ["HF_OIDC_RESOURCE"] = f"datasets/{repo_id}"
    for attempt in range(HUB_ATTEMPTS):
        try:
            get_token()
            return
        except (HfHubHTTPError, *TRANSIENT) as error:
            delay = retry_delay(error, attempt)
            if delay is None:
                status = failure(error)
                if isinstance(error, HfHubHTTPError) and status in RETRYABLE:
                    raise TokenExchangeUnavailable(f"token exchange for {repo_id}: HTTP {status} after {attempt + 1} attempts", response=error.response) from error
                raise
            log.warning("token for %s: attempt %d failed with %s; retrying", repo_id, attempt + 1, failure(error))
            time.sleep(delay)


def step_outputs(**values):
    """Values for later workflow steps and jobs, when run as a GitHub Actions step."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as handle:
            for key, value in values.items():
                handle.write(f"{key}={json.dumps(value) if not isinstance(value, str) else value}\n")


def names(args):
    return list(COLLECTIONS) if args.dataset == ALL else [args.dataset]


def source_health(manifest, run):
    if manifest is None:
        return {"status": "unverified"}
    coverage = collection_status(manifest)
    gaps = {"missing_files": len(coverage["missing"]), "retained_files_with_failed_refreshes": len(coverage["stale"]), "held_pages": len(coverage["held_pages"])}
    status = "degraded" if any(gaps.values()) else "complete" if coverage["whole"] else "incomplete"
    if run["stopped"] not in CLEAN_STOPS:
        status = "unverified"
    return {"status": status, **gaps}


def cmd_run(args):
    for tool in ("pdftotext", "pdfinfo", "pdfimages"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} is missing: install poppler (brew install poppler, or apt-get install poppler-utils)")
    only = frozenset(key.strip() for key in args.partitions.split(",") if key.strip()) if args.partitions else None
    status, more, changed, counts = 0, [], [], {"commits": 0, "fetched": 0}
    unavailable_repos = {}
    todo = names(args)
    end = time.monotonic() + args.total_budget_minutes * 60 if args.total_budget_minutes else None
    fetcher = Fetcher()
    try:
        for index, name in enumerate(todo):
            collection = COLLECTIONS[name]
            repo = collection.repo_id
            store = None
            if repo not in unavailable_repos:
                try:
                    store = open_store(args, collection, write=True)
                except TokenExchangeUnavailable as error:
                    unavailable_repos[repo] = str(error)
            if store is None:
                reason = unavailable_repos[repo]
                run = {"collection": name, "finished": False, "stopped": reason}
                run["source_health"] = source_health(None, run)
                print(json.dumps(run, indent=1), flush=True)
                print(f"warning: {name} skipped: {reason}", file=sys.stderr)
                status = 1
                continue
            started = time.monotonic()
            deadline = started + args.budget_minutes * 60
            if end is not None:
                # Each collection still to come keeps reserve_minutes of the total, so a long backfill cannot starve the updates after it.
                deadline = min(deadline, end - (len(todo) - index - 1) * args.reserve_minutes * 60)
            ctx = Context(store=store, collection=collection, fetcher=fetcher, deadline=deadline, only=only, max_units=args.max_units,
                          refetch=args.refetch, revalidate_all=args.revalidate_all, workers=args.workers, workdir=args.workdir, checkpoint_seconds=args.checkpoint_minutes * 60,
                          min_free_bytes=int(args.min_free_gb * 2**30))
            try:
                run = sync(ctx, Listing(collection, fetcher))
                run["source_health"] = source_health(store.read_manifest(), run)
            finally:
                store.close()
            run.update(collection=name, minutes=round((time.monotonic() - started) / 60, 1), peak_scratch_bytes=store.peak_bytes)
            print(json.dumps(run, indent=1), flush=True)
            for message in run.get("held") or ():
                # A workflow command: GitHub shows it on the run's page, and the run still succeeds.
                print(f"::warning::{name}: {message}", flush=True)
            health = run["source_health"]
            if health.get("missing_files") or health.get("retained_files_with_failed_refreshes"):
                print(f"::warning::{name}: unstored files: {health['missing_files']}; stored files with failed refreshes: {health['retained_files_with_failed_refreshes']}. These are unresolved manifest entries, not just this run's failures. See {collection.prefix}manifest.json and the dataset card for URLs and errors; successful execution does not establish complete source coverage.", flush=True)
            elif "missing_files" not in health:
                print(f"::warning::{name}: no manifest is available to establish source coverage.", flush=True)
            for key in counts:
                counts[key] += run.get(key) or 0
            if run["stopped"] == "budget":
                more.append(name)
            if any(run.get(key) for key in CHANGES):
                changed.append(name)
            if run["stopped"] not in CLEAN_STOPS + ("deferred",):
                print(f"warning: {name} stopped: {run['stopped']}", file=sys.stderr)
                status = 1
    finally:
        fetcher.close()
        step_outputs(more="true" if more else "false", more_collections=",".join(more), changed_collections=",".join(changed), **counts)
    return status


def cmd_card(args):
    for name in names(args):
        store = open_store(args, COLLECTIONS[name], write=args.write)
        try:
            manifest = store.read_manifest()
            if not manifest:
                raise SystemExit(f"{name}: no manifest.json")
            text = render(manifest)
            if args.write:
                store.stage_manifest(manifest)
                store.commit(f"{name}: card")
            else:
                print(text)
        finally:
            store.close()
    return 0


def cmd_summarize(args):
    """Counts each partition's summary again from its Parquet file, for summaries a run wrote before summarize() counted something new; saves the manifest and card only if a summary changed, and prints which keys did."""
    for name in names(args):
        store = open_store(args, COLLECTIONS[name], write=True)
        try:
            manifest = store.read_manifest()
            if not manifest:
                raise SystemExit(f"{name}: no manifest.json")
            changed = {}
            for key, entry in sorted(manifest["partitions"].items()):
                summary = summarize(store.read_table(entry.get("file") or partition_path(key), list(SUMMARY_COLUMNS)).to_pylist())
                keys = sorted(k for k, value in summary.items() if entry.get(k) != value)
                if keys:
                    changed[key] = keys
                    entry.update(summary)
            if changed:
                store.stage_manifest(manifest)
                store.commit(f"{name}: partition summaries counted again")
            print(json.dumps({"collection": name, "partitions": len(manifest["partitions"]), "changed": changed}, indent=1), flush=True)
        finally:
            store.close()
    return 0


def cmd_verify(args):
    from .verify import verify

    status = 0
    fetcher = Fetcher() if args.live or args.redownload else None
    try:
        for name in names(args):
            collection = COLLECTIONS[name]
            store = open_store(args, collection)
            try:
                listing = Listing(collection, fetcher) if args.live else None
                report = verify(store, listing=listing, deep=args.deep, redownload=args.redownload, fetcher=fetcher, workers=args.workers, workdir=args.workdir, seed=args.seed)
                text = store.read_text(CARD)
                if text is not None and text != render(store.read_manifest()):
                    report["problems"].append(f"{collection.prefix}README.md is not the card the manifest renders")
                if store.read_text(CARD, root=True) != render_category(collection.category, store.collection_manifests()):
                    report["problems"].append("README.md is not the category card the collections' manifests render")
            finally:
                store.close()
            report["collection"] = name
            print(json.dumps(report, indent=1, ensure_ascii=False), flush=True)
            for message in report.get("warnings", []):
                print(f"::warning::{name}: {message}", flush=True)
            status = status or (1 if report["problems"] else 0)
    finally:
        if fetcher:
            fetcher.close()
    return status


def cmd_list(args):
    """Reads the listing pages only and prints what they hold per partition: no file is fetched."""
    fetcher = Fetcher()
    try:
        for name in names(args):
            listing = Listing(COLLECTIONS[name], fetcher)
            head, units = listing.list_all()
            partitions = {}
            for unit in units.values():
                partitions[unit.partition] = partitions.get(unit.partition, 0) + 1
            print(json.dumps({"collection": name, **head, "partitions": dict(sorted(partitions.items()))}, indent=1), flush=True)
    finally:
        fetcher.close()
    return 0


def hub_repos():
    """Every Hub dataset this folder writes: each category's, then the cases dataset."""
    from .cases import REPO_ID as CASES

    return [*dict.fromkeys(collection.repo_id for collection in COLLECTIONS.values()), CASES]


def squash_one(repo, min_commits):
    """short, squashed, deferred or refused for one repo; raises what must fail the step. As in crs and fed: a busy Hub defers while the history is at most twice min_commits, and in a job a 401 or 403 from the squash itself is a refusal, since listing the commits just before used the same token."""
    from huggingface_hub import HfApi

    commits = None
    try:
        trusted_publishing(repo)
        api = HfApi()
        commits = len(hub_read(api.list_repo_commits, repo, repo_type="dataset"))
        if commits <= min_commits:
            print(f"{repo}: {commits} commits; not squashed (threshold {min_commits})", flush=True)
            return "short", commits
        try:
            # Retried like a read: a squash whose answer was lost and is made again leaves the same one commit.
            hub_read(api.super_squash_history, repo, repo_type="dataset", commit_message=f"Squash history of {commits} commits ({time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})")
        except HfHubHTTPError as error:
            if failure(error) not in SQUASH_REFUSED or os.environ.get("GITHUB_ACTIONS") != "true":
                raise
            print(f"::warning::{repo} has {commits} commits, over the threshold of {min_commits}, and the Hub refused this job's Trusted Publishing token the squash (HTTP {failure(error)})", flush=True)
            return "refused", commits
    except (HfHubHTTPError, *TRANSIENT) as error:
        if (isinstance(error, HfHubHTTPError) and failure(error) not in BUSY_STATUSES) or (commits is not None and commits > 2 * min_commits):
            raise
        print(f"::warning::history maintenance deferred for {repo}: {type(error).__name__}: {error}", flush=True)
        return "deferred", commits
    print(f"squashed {commits} commits in {repo}", flush=True)
    return "squashed", commits


def cmd_squash(args):
    """Squashes each repo whose history is longer than --min-commits, and writes history=short|squashed|deferred|refused, with history_title and history_message, to $GITHUB_OUTPUT: refused if the Hub refused any squash, else deferred if any was deferred, so the workflow keeps one issue open while a squash is refused."""
    results = {repo: squash_one(repo, args.min_commits) for repo in (args.repo or hub_repos())}
    states = {state for state, _ in results.values()}
    history = next(state for state in ("refused", "deferred", "squashed", "short") if state in states)
    if history == "refused":
        refused = ", ".join(f"{repo} ({commits} commits)" for repo, (state, commits) in results.items() if state == "refused")
        message = (f"The Hub refused this job's Trusted Publishing token the squash of {refused}, each over the threshold of {args.min_commits}. "
                   f"Squash them from the Mac while no scotus-pipeline run is in progress: `cd scotus && keychain-env run -- .venv/bin/python -m scotus_products squash --min-commits {args.min_commits}`.")
    else:
        message = "; ".join(f"{repo}: {state}, {commits} commits" for repo, (state, commits) in results.items())
    step_outputs(history=history, history_title=ISSUE_TITLE, history_message=message)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scotus_products")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "card", "verify", "list", "summarize"):
        p = sub.add_parser(command)
        p.add_argument("--dataset", required=True, choices=[*COLLECTIONS, ALL])
        p.add_argument("--local", help="keep datasets in this directory (us-scotus-{category}/{collection}, as on the Hub) instead of on the Hub")
        p.add_argument("--workdir", help="scratch directory (default: the system's temporary directory)")
        p.add_argument("--workers", type=int, default=6, help="extraction threads")
        if command == "run":
            p.add_argument("--partitions", help="comma-separated partition keys to sync; others are left alone")
            p.add_argument("--max-units", type=int, help="fetch at most this many files per partition (smoke runs)")
            p.add_argument("--refetch", action="store_true", help="fetch every listed file again (after an extractor change)")
            p.add_argument("--revalidate-all", action="store_true", help="ask the server about every stored file, in any collection, and fetch again the ones that changed")
            p.add_argument("--budget-minutes", type=float, default=300.0, help="minutes each collection may sync")
            p.add_argument("--total-budget-minutes", type=float, help="minutes the whole run may take; each collection still to come keeps --reserve-minutes of it")
            p.add_argument("--reserve-minutes", type=float, default=10.0)
            p.add_argument("--checkpoint-minutes", type=float, default=10.0)
            p.add_argument("--min-free-gb", type=float, default=10.0, help="stop before a download when the scratch directory's disk has less free space than this")
        if command == "card":
            p.add_argument("--write", action="store_true", help="commit the rendered card instead of printing it")
        if command == "verify":
            p.add_argument("--live", action="store_true", help="also compare with the site's listing now")
            p.add_argument("--deep", action="store_true", help="also hash every stored file and extract its text again")
            p.add_argument("--redownload", type=int, default=0, metavar="N", help="also fetch N random listed files and compare them")
            p.add_argument("--seed", type=int, help="seed for the --redownload sample")
    squash = sub.add_parser("squash", help="squash the history of every Hub dataset (or --repo) longer than --min-commits")
    squash.add_argument("--repo", action="append", help="a Hub dataset to squash instead of all seven; may be repeated")
    squash.add_argument("--min-commits", type=int, default=SQUASH_AFTER_COMMITS, help=f"squash only a longer history (default {SQUASH_AFTER_COMMITS})")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return {"run": cmd_run, "card": cmd_card, "verify": cmd_verify, "list": cmd_list, "summarize": cmd_summarize, "squash": cmd_squash}[args.command](args)
