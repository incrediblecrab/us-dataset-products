"""python -m fed_products {run,probe,card,verify,squash}: sync the Beige Book dataset, decide whether a sync is needed, render the card, check the Hub, squash history."""

import argparse
import json
import logging
import os
import sys
import time

import httpx
from huggingface_hub.errors import HfHubHTTPError

from .beige_book import REPO_ID, BeigeBookSource
from .http import Fetcher, QuotaExhausted, Unavailable
from .pipeline import CLEAN_STOPS, PROBE_KEY, PROBE_STATE_VERSION, Context, decide, probe_state, sync, utcnow, writer_identity
from .store import CARD, SQUASH_AFTER_COMMITS, failure, hub_read

# What the Hub answers a Trusted Publishing exchange for a repo that has no publisher registered (measured September 23, 2026 in the CRS pipeline's workflow run 35935093031).
NO_PUBLISHER = "No trusted publisher configured"
# What the Hub answers a job's super-squash although the same Trusted Publishing token lists the repo's commits and commits to it: 401 "Invalid username or password" on all 6 runs of the CRS bill summaries workflow that reached the squash from December 12 to 16, 2026. No squash commit had ever been made on any of the datasets. The Trusted Publishers docs say only that the token has "write access to that one repo".
SQUASH_REFUSED = (401, 403)


def open_store(args, write=False):
    """Reads are anonymous (token=False): the dataset is public, and a read-only command then never asks for a Trusted Publishing token."""
    from .card import render
    from .store import HubStore, LocalStore

    if args.local:
        return LocalStore(args.local, workdir=args.workdir, card=render)
    return HubStore(args.repo, workdir=args.workdir, token=None if write else False, card=render)


def github_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as handle:
            for key, value in values.items():
                handle.write(f"{key}={value}\n")


def warn(message, level="warning"):
    print(f"::{level}::{message}" if os.environ.get("GITHUB_ACTIONS") == "true" else f"{level}: {message}")


def transient(error):
    """Outages that say nothing about the data: the next scheduled probe tries again."""
    if isinstance(error, (Unavailable, QuotaExhausted, httpx.TransportError)):
        return True
    status = getattr(getattr(error, "response", None), "status_code", None)
    return isinstance(error, HfHubHTTPError) and status is not None and (status >= 500 or status in (408, 429))


def cmd_run(args):
    try:
        store = open_store(args, write=True)
    except HfHubHTTPError as error:
        if NO_PUBLISHER in str(error):
            # A failed run is one GitHub can email the owner about; a warning would let the dataset stop updating unnoticed.
            warn(f"{NO_PUBLISHER} for {args.repo}, so nothing was written. Register the workflow under the dataset's Settings > Trusted Publishers.", level="error")
            github_output(commits=0, more="false")
            return 1
        raise
    fetcher = Fetcher()
    started = time.monotonic()
    only = frozenset(key.strip() for key in args.partitions.split(",") if key.strip()) if args.partitions else None
    ctx = Context(store=store, deadline=started + args.budget_minutes * 60, only=only, max_units=args.max_units, refetch=args.refetch)
    try:
        run = sync(ctx, BeigeBookSource(fetcher))
    finally:
        store.close()
        fetcher.close()
    run.update(minutes=round((time.monotonic() - started) / 60, 1), peak_scratch_bytes=store.peak_bytes, requests=dict(sorted(fetcher.requests.items())))
    print(json.dumps(run, indent=1))
    # more: the budget ran out while the run was still making progress, so another run should start without waiting for the schedule.
    github_output(commits=run["commits"], more="true" if run["stopped"] == "budget" and run["fetched"] > 0 else "false")
    if run["stopped"] in CLEAN_STOPS + ("deferred", "superseded"):
        return 0
    warn(f"run stopped: {run['stopped']}")
    return 1


def read_probe_state(store):
    """probe_state() as the card carries it, which costs no file download; from the manifest when the card has none of this version. Returns (state, where it came from)."""
    state = store.read_card_data().get(PROBE_KEY)
    if isinstance(state, dict) and state.get("version") == PROBE_STATE_VERSION:
        return state, "card"
    return probe_state(store.read_manifest()), "manifest"


def cmd_probe(args):
    """One request to the Board's landing page and one read of the repo's metadata: prints the decision, and writes needed=true|false to $GITHUB_OUTPUT."""
    fetcher = Fetcher()
    try:
        store = open_store(args)
        try:
            state, origin = read_probe_state(store)
        finally:
            store.close()
        head = BeigeBookSource(fetcher).head()
    except Exception as error:  # noqa: BLE001 - transient outages are a skipped probe, not a failed job
        if not transient(error):
            raise
        warn(f"probe skipped: {type(error).__name__}: {error}")
        github_output(needed="false")
        return 0
    finally:
        fetcher.close()
    needed, reason = decide(state, head, writer_identity())
    print(json.dumps({"needed": needed, "reason": reason, "head": head, "state_from": origin, "at": utcnow()}))
    github_output(needed="true" if needed else "false")
    return 0


def cmd_card(args):
    """Re-renders the card from the manifest, for a card change that should not wait for the next sync."""
    from .card import render

    store = open_store(args, write=True)
    try:
        text = render(store.read_manifest())
        if store.read_text(CARD) == text:
            print("card unchanged")
        else:
            store.put_text(CARD, text, "Update dataset card")
            print("card updated")
    finally:
        store.close()
    return 0


def cmd_verify(args):
    from .verify import verify

    store = open_store(args)
    fetcher = Fetcher() if args.live else None
    try:
        report = verify(store, BeigeBookSource(fetcher) if fetcher else None)
    finally:
        store.close()
        if fetcher:
            fetcher.close()
    print(json.dumps(report, indent=1))
    return 1 if report["problems"] else 0


def cmd_squash(args):
    """Replaces the repo's history with one commit once it is longer than --min-commits: every sync commits, and a rewritten partition's old chunks stay referenced by history until it is squashed. Writes history=short|squashed|deferred|refused, with history_title and history_message, to $GITHUB_OUTPUT, so the workflow keeps one issue open while the Hub refuses the job's squash."""
    from huggingface_hub import HfApi

    api = HfApi()
    commits = None
    title = f"fed: squash the history of {args.repo} from the Mac"
    try:
        commits = len(hub_read(api.list_repo_commits, args.repo, repo_type="dataset"))
        if commits <= args.min_commits:
            print(f"{commits} commits; not squashed (threshold {args.min_commits})")
            github_output(history="short", history_title=title, history_message=f"{args.repo} has {commits} commits, at most the threshold of {args.min_commits}.")
            return 0
        try:
            # Retried like a read: a squash whose answer was lost and is made again leaves the same one commit.
            hub_read(api.super_squash_history, args.repo, repo_type="dataset", commit_message=f"Squash history of {commits} commits ({utcnow()})")
        except HfHubHTTPError as error:
            # Listing the commits above already traded the job's OIDC token and used it, so a refusal here is the Hub refusing that token the squash, not a broken publisher. Only a job is excused: run from the Mac, a refusal fails.
            if failure(error) not in SQUASH_REFUSED or os.environ.get("GITHUB_ACTIONS") != "true":
                raise
            message = (f"{args.repo} has {commits} commits, over the threshold of {args.min_commits}, and the Hub refused this job's Trusted Publishing token the squash (HTTP {failure(error)}). "
                       f"Squash it from the Mac: `cd fed && keychain-env run -- .venv/bin/python -m fed_products squash --repo {args.repo} --min-commits {args.min_commits}`.")
            warn(message)
            github_output(history="refused", history_title=title, history_message=message)
            return 0
    except (HfHubHTTPError, httpx.TransportError) as error:
        # Past twice the threshold a deferral is no longer harmless, whatever the failure: fail so the growth is seen.
        if (isinstance(error, HfHubHTTPError) and failure(error) not in (429, 500, 502, 503, 504)) or (commits is not None and commits > 2 * args.min_commits):
            raise
        print(f"::warning::could not confirm history maintenance for {args.repo}: {type(error).__name__}: {error}", file=sys.stderr)
        github_output(history="deferred")
        return 0
    print(f"squashed {commits} commits in {args.repo}")
    github_output(history="squashed", history_title=title, history_message=f"Squashed {commits} commits of {args.repo} into one.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fed_products", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, handler, help_text):
        # No abbreviated options: the workflow must spell every option out, so adding an option cannot change what an old abbreviation meant.
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        target = sub.add_mutually_exclusive_group()
        target.add_argument("--repo", default=REPO_ID, help=f"Hugging Face dataset repo (default {REPO_ID})")
        target.add_argument("--local", help="use a local directory instead of the Hub (tests and dry runs)")
        sub.add_argument("--workdir", help="parent directory for scratch files (default: system temp)")
        sub.set_defaults(handler=handler)
        return sub

    run = add("run", cmd_run, "sync within a time budget")
    run.add_argument("--budget-minutes", type=float, default=150.0)
    run.add_argument("--partitions", help="comma-separated years to sync, for example 1971,2026; others are skipped (smoke tests)")
    run.add_argument("--max-units", type=int, help="fetch at most this many units per year (smoke tests)")
    run.add_argument("--refetch", action="store_true", help="fetch every unit of the years reached again, as after a parser change")
    add("probe", cmd_probe, "decide from one request to the Board's landing page whether a sync is needed")
    add("card", cmd_card, "re-render README.md on the Hub from the manifest")
    add("verify", cmd_verify, "check the files against the manifest; --live also against every list").add_argument("--live", action="store_true")
    add("squash", cmd_squash, "squash the Hub repo's history into one commit").add_argument(
        "--min-commits", type=int, default=SQUASH_AFTER_COMMITS, help=f"squash only a longer history (default {SQUASH_AFTER_COMMITS})")

    args = parser.parse_args(argv)
    if args.command == "squash" and args.local:
        parser.error("squash works on the Hub only")
    if not args.local and os.environ.get("GITHUB_ACTIONS") == "true":
        # Trusted Publishing: huggingface_hub trades the job's OIDC id token for a short-lived token scoped to this repo.
        os.environ.setdefault("HF_OIDC_RESOURCE", f"datasets/{args.repo}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    from huggingface_hub.utils import disable_progress_bars

    disable_progress_bars()
    return args.handler(args)
