# AGENTS.md

## Project Overview

Wayback Machine Archiver is a CLI tool that submits web pages to the Internet
Archive's Wayback Machine using the authenticated SPN2 API. It requires
Internet Archive S3-style API keys, supplied via a `.env` file or environment
variables. Published to PyPI as `wayback-machine-archiver`.

## Operations

All work goes through `just` (see the project-standards skill for the verb
contract). Every check has one definition here; the pre-commit hook and CI
call these same recipes rather than restating commands.

```bash
just sync         # install dependencies
just lint         # ruff check + ruff format --check (read-only)
just format       # ruff format + ruff check --fix (mutating)
just type-check   # mypy strict over the package
just test         # pytest with the 90% coverage gate (property tests at the ci profile)
just proptest     # property tests only, 20,000 examples each (slow, not in CI)
just check        # everything CI runs: lint + type-check + test
just hooks-install  # install bin/pre-commit.sh into this clone
just help         # archiver --help
```

## Architecture

Layered, in `src/wayback_machine_archiver/`:

- **archiver.py** — entry point (`main()`). Loads credentials, gathers URLs
  from CLI args, sitemaps, and files, then drives the workflow.
- **cli.py** — argument parser; every flag including the SPN2 options.
- **clients.py** — `SPN2Client` handles HTTP with the SPN2 API (submit
  captures, check status, batch status).
- **workflow.py** — `run_archive_workflow()` runs the main loop: submit,
  poll, retry transient errors, count successes and failures.
- **sitemaps.py** — sitemap parsing for both remote URLs and local files
  (prefixed `file://`).

### Input and output

The tool writes no files of its own. It reads URLs from positional
arguments, `--file` (one URL per line), and sitemaps (local sitemaps need the
`file://` prefix), and reads credentials from `.env` or the environment.
All human-readable output goes through `logging` to stderr; the package has
no `print()` calls. Stdout carries only the `--json` JSONL records, so
anything else written to stdout corrupts that stream. The shell owns
redirection: `> results.jsonl` creates a results file and `>> results.jsonl`
appends across runs.

### Workflow pattern

Interleaved submit-and-poll:

1. Submit a URL, receive a `job_id`.
2. Poll pending jobs in batches.
3. Re-queue transient errors, subject to retry limits.
4. Mark permanent errors as failed.

The classifications live in `workflow.py` as `REQUEUE_ERRORS` and
`PERMANENT_ERROR_MESSAGES`.

## Versioning

`src/wayback_machine_archiver/__init__.py` holds `__version__` and is the
single source of it: hatchling reads it at build time and the CLI prints it
for `--version`. Nothing else stores the version.

`release.yml` runs only when a GitHub release is published. Pushing a tag or
saving a draft release does not trigger it. The workflow runs CI, verifies
that the tag matches `__version__`, then publishes to PyPI through trusted
publishing. A tag that disagrees fails the release job by design.

To release:

1. Bump `__version__` and commit.
2. Push `main` and wait for CI to pass.
3. Tag `vX.Y.Z` and push the tag.
4. Publish the release: `gh release create vX.Y.Z --verify-tag`, with notes
   the maintainer has approved.

Release notes use the title `vX.Y.Z: <summary>`. The body opens with a
one-paragraph summary, then uses only the sections the release needs, such as
`## Breaking Changes`, `## Security Fixes`, `## Fixes`, and
`## Other Changes`. Write concise bullets and put library names in backticks.

## Testing notes

`requests-mock` for HTTP, `unittest.mock` for environment and IO. Test files
mirror the module structure (`test_cli.py`, `test_spn2_client.py`, …).

`tests/properties/` holds Hypothesis property tests. The main one,
`test_workflow_rounds_props.py`, drives `run_archive_workflow` against a fake
SPN2 client and compares every URL's outcome and call counts with a small
reference model. The fake mirrors real SPN2 behavior: job IDs are
`"spn2-" + sha1(url)`, so a resubmitted URL reuses its ID, and the status
endpoint briefly replays the previous job's result. A virtual clock
(`conftest.py`) replaces `time.time` and `time.sleep`. Select the profile with
`HYPOTHESIS_PROFILE` (`ci`, the default, or `long`).

The property tests run without live SPN2 requests. They assert the following
properties, beyond each URL's final outcome:

- **Progress and timing.** The workflow model asserts progress, timeouts, and
  polling cadence on the virtual clock. Assertions on outcomes alone missed
  unbounded waiting on jobs omitted from a status batch and a saturated queue
  that polled every 0.2 seconds.
- **Retry boundaries.** Generated histories must cross the retry limits:
  submission exhaustion, alternating pending and missing statuses, and
  consecutive poll failures. A generator that drew at most two failures
  against a limit of three never reached submission exhaustion.
- **Fetch counts.** Sitemap graphs include padded `<loc>` values, cycles, and
  children shared between indexes. Assert one fetch per distinct reachable
  sitemap separately from the URL results: deduplicated results hid repeated
  index downloads.
- **Malformed responses.** Cover status rows that are not objects, non-string
  fields, null and absent `status_ext`, and successes without a 14-digit
  timestamp.

Add a standalone regression test for each bug a property finds.

The stale-status thresholds `STALE_STATUS_WINDOW_SEC` and
`CLOCK_SKEW_TOLERANCE_SEC` are read at call time. Older workflow tests that use
fixed 2025 timestamps, or poll in the same instant they submit, disable them
with an autouse fixture; the `test_stale_*` tests and the round-based property
cover them at production values.

**Known gap:** `type-check` covers the package only. Running mypy over
`tests/` surfaces 26 real errors — mostly test fixtures building plain dicts
where a `PendingJob` TypedDict is expected, plus unannotated empty
collections. Worth fixing, as its own change.
