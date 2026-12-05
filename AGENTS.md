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

The tool writes no files. It reads URLs from arguments, `--file`, and
sitemaps (local sitemaps need the `file://` prefix), and credentials from
`.env` or the environment. Logs go through `logging` to stderr. Stdout
carries only the `--json` records; write nothing else to it.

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

`release.yml` runs only when a GitHub release is published; a pushed tag or
a draft does not trigger it. It runs CI, fails if the tag disagrees with
`__version__`, then publishes to PyPI through trusted publishing.

To release, bump `__version__` and commit, push `main` and wait for CI, tag
`vX.Y.Z` and push the tag, then run `gh release create vX.Y.Z --verify-tag`
with notes the maintainer approved. Title the notes `vX.Y.Z: <summary>`. Open
with `## Release Notes:` and a one-paragraph summary, then use only the
sections needed, such as `## Breaking Changes`, `## Security Fixes`,
`## Fixes`, and `## Other Changes` (the v4.1.1 style).
Write concise bullets and put library names in backticks.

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

The property tests make no live SPN2 requests. Assertions on final outcomes
alone missed real bugs, so they also assert:

- Progress, timeouts, and polling cadence on the virtual clock (outcome
  checks missed unbounded waits on jobs omitted from a status batch and
  0.2-second polling with a saturated queue).
- Histories that cross every retry limit: submission exhaustion, alternating
  pending and missing statuses, and consecutive poll failures.
- One fetch per distinct reachable sitemap, separately from the URL results,
  over graphs with padded `<loc>` values, cycles, and shared children.
- Survival of malformed status rows: non-objects, non-string fields, null and
  absent `status_ext`, and successes without a 14-digit timestamp.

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
