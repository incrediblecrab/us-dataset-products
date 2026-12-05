# tests

Offline tests: `PYTHONDONTWRITEBYTECODE=1 ~/.venvs/main/bin/python -m pytest -q`.

**Objective:** pin down the build, CLI, verification, publication fence, probe, OIDC and stale-pin behavior without network access or secrets.

**Inputs:** fixtures in [`fixtures/`](fixtures/README.md): real samples from Census, New York, the Local Geohistory index, Federal Register BIA notices and FEMA/OpenFEMA, plus synthetic LOCUS v1.1 sections written by `conftest.py` because LOCUS text is CC BY-NC. Their document IDs, names and GEOIDs exercise the crosswalk against the Census sample.

**Files:** `conftest.py` defines fake HTTP, New York API, LOCUS and local published builds. `test_census.py`, `test_locus.py`, `test_nylaws.py`, `test_nyindex.py`, `test_tribes.py`, `test_nfip.py`, `test_precision.py`, `test_store.py`, `test_card.py`, `test_verify.py`, `test_cli.py` and `test_http.py` cover the package by source and command. `test_cli.py` also runs the harvest watch's two shell steps under `bash`, with stand-ins for `python`, `gh` and `sleep` ahead of the real ones on `PATH`, so it needs `bash` and `jq`. `test_stress.py` replays the December 1 to 5, 2026 harvest and run times, runs seeded 40-day schedules of harvests and runs against the freshness check, and gives `tribes.download` hundreds of seeded Federal Register answers through a fake transport. `mutate.py` disables one check at a time in a copy and fails unless the suite catches every mutation.
