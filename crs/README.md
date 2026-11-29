# crs

This folder builds and updates three public Hugging Face datasets of work by the Congressional Research Service (CRS), the research service of the United States Congress. Each dataset card shows how much it holds.

- [us-crs-research-papers](https://huggingface.co/datasets/incrediblecrab/us-crs-research-papers): every CRS product the Congress.gov API lists, active and archived, with full text.
- [us-crs-bill-summaries](https://huggingface.co/datasets/incrediblecrab/us-crs-bill-summaries): every CRS summary of a bill or resolution of the US Congress that the API lists, from 1973 on.
- [us-crs-constitution](https://huggingface.co/datasets/incrediblecrab/us-crs-constitution): the printed editions and supplements of the Constitution Annotated, CRS's analysis of the US Constitution, on GovInfo, with text.

**Objective:** keep each dataset complete and current with no person, personal device or local copy. The workflows are scheduled daily at 12:37 UTC. GitHub starts scheduled runs late and sometimes drops them. From November 9 to 22, 2026 it started this repository's daily runs 5.8 to 10.1 hours after 12:37 UTC. The workflows write through Hugging Face Trusted Publishing, so no token is stored. GitHub disables schedules after 60 days without repository activity, such as a commit.

**Inputs:** the [Congress.gov API](https://api.congress.gov) and the [GovInfo API](https://api.govinfo.gov), both with a free [api.data.gov](https://api.data.gov/signup/) key in `DATA_GOV_API_KEY`, and product PDFs and HTML on www.congress.gov.

**Provenance:** New run records in `manifest.json` identify the pipeline commit (`code.commit`) and Actions run (`code.run_url`); either can be null. The last complete listing keeps its own copy, so its dataset card can still link to that run after it leaves the 20-run history. A complete sync with no changes republishes the listing and run record if either is more than 23 hours old. A products probe alone is not a complete sync: if the count and newest product are unchanged, its routine full-listing recheck remains daily.

**Files:**

- [`crs_products/`](crs_products/README.md): the pipeline package
- [`tests/`](tests/README.md): offline tests
- [`WORKFLOWS.md`](WORKFLOWS.md): the schedules
- [`pyproject.toml`](pyproject.toml): pinned dependencies; PDF text also needs poppler's `pdftotext`

**Try it:** `pip install .`, then `python -m crs_products run --local /tmp/out --partitions TE10 --max-units 3`, or `python -m crs_products run --dataset summaries --local /tmp/sum --partitions 119-sconres`.

**Incomplete API listings:** the products adapter makes bounded independent passes when pagination does not reconcile with the advertised count, page counts change, or the first page changes during the read. Passes are never unioned. If no pass reconciles, a products run waits 15 minutes and reads the listing again, up to six times (90 minutes, within its time budget), because the one on October 15, 2026 still failed at 18:16 UTC but reconciled at 19:45 UTC. Under the daily schedule then in effect, giving up at once left the dataset a day behind. A pass that serves exactly the advertised count, with stable counts and head, and repeats no more than 0.2% of its rows in place of other products is complete: Congress.gov returns products that share an updateDate in a different order on each page request, so no pass reconciled in 2.5 hours on November 9, 2026, and on November 10 two passes ten minutes apart each served the same 11 IDs twice and 11 stored products never. The sync confirms each stored product such a pass omits through the detail API and keeps it; a new product it hides is listed by a later run. A reconciled count and stable head are consistency checks, not a guarantee that the API supplied an atomic snapshot.

If no read reconciles, the sync records a degraded source check, retains all product rows and the last complete listing, and warns on Actions; it does not start a continuation run. The next scheduled probe follows the existing source-failure backoff. Live verification reports the comparison as unavailable rather than declaring stored rows "extra," and confirms apparently extra IDs through the detail endpoint before reporting removals. A 404, a non-JSON response (such as an HTTP 200 maintenance page), or a products page without a `pagination` object or `CRSReports` list is retried twice at the same offset. If none of the three attempts returns a listing page, or the source exhausts its quota, `verify --live` skips only the live comparison. Hash, row and manifest failures still fail verification. A skipped or incomplete comparison does not authorize a workflow squash.

**Empty summaries:** Congress.gov returned `{"pagination": {"count": 0}, "summaries": []}` for an empty window or slice on November 29, 2026. A listing page must have a nonnegative integer count and a `summaries` list, empty if the count is zero.

When a slice was read short, sync checks a missing stored version against the bill's own summaries. A 404 means the bill has no summaries. A 200 must contain an object with a `summaries` list: any matching `versionCode` keeps the row; non-objects and entries without a version code are ignored. No match confirms absence, except that an empty list with a positive `pagination.count` is invalid. Sync retries invalid responses rather than treating them as deletions. After three invalid responses for the same listing page or bill request, sync stops before merging the slice, retaining its rows and partition entry. This stop and an exhausted source quota keep the last complete listing and use the same 72-hour grace as a timeout.

## License

MIT. See [`LICENSE`](LICENSE).
