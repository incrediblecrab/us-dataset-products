# fed

This folder builds and updates [us-federal-reserve-beige-book](https://huggingface.co/datasets/incrediblecrab/us-federal-reserve-beige-book), a public Hugging Face dataset of every edition of the Federal Reserve's Beige Book from May 1970 on. Each edition has one row for the national summary and one for each of the twelve districts, with text. The dataset card shows how much it holds and which sections no source serves.

**Objective:** keep the dataset equal to the Board's lists of editions with no person, personal device or local copy. GitHub Actions is scheduled to check the Board's landing page daily at 12:37 UTC. If nothing changes, a full read of every list is due after 24 hours. GitHub starts scheduled runs late and sometimes drops them. From November 9 to 22, 2026 it started this repository's daily runs 5.8 to 10.1 hours after 12:37 UTC. The workflow writes through Hugging Face Trusted Publishing, so no token is stored. GitHub disables schedules after 60 days without repository activity, such as a commit.

**Inputs:** the Board's [Beige Book pages](https://www.federalreserve.gov/monetarypolicy/publications/beige-book-default.htm) and FOMC historical pages, with HTML from October 30, 1996 on, and the Minneapolis Fed's [Beige Book archive](https://www.minneapolisfed.org/region-and-community/regional-economic-indicators/beige-book-archive) for earlier editions. No key is needed.

**Outages:** If the Hub keeps answering HTTP 408, the probe leaves the sync decision to the next run. After `verify --live` succeeds, `squash` warns on stderr and defers if retries end in a transport error or if Hub HTTP 429, 500, 502, 503 or 504 prevents it from counting commits. If the squash itself exhausts retries on one of those statuses, it warns and defers only when the count is at most twice the threshold (`--min-commits`, default 1000); above that it fails the step. A squash the Hub refuses the job's Trusted Publishing token (401 or 403) warns and keeps one GitHub issue open with the command to squash from the Mac; other history errors still fail the run.

**Files:**

- [`fed_products/`](fed_products/README.md): the pipeline package
- [`tests/`](tests/README.md): offline tests
- [`WORKFLOWS.md`](WORKFLOWS.md): the schedule
- [`pyproject.toml`](pyproject.toml): pinned dependencies

**Try it:** `pip install .`, then `python -m fed_products run --local /tmp/out --partitions 2026 --max-units 1`.

## License

MIT. See [`LICENSE`](LICENSE).
