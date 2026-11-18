# Property-testing run: wayback-machine-archiver

Method: https://recursion.wtf/posts/agents-and-property-tests/ adapted to
Python + Hypothesis. Read AGENTS.md first. All checks go through `just`.

## Roles

- **Sol (orchestrator)**: owns `proptest/discovery`, this plan, the
  findings ledger (`tests/properties/FINDINGS.md`), triage, and every
  `fix/*` branch. Does not write property suites.
- **Luna W1/W2/W3 (workers)**: one worktree each, branched from
  `proptest/discovery`. Write one suite each, pass the mutation gate, report
  shrunk failures to Sol. Never touch `src/` except a temporary, reverted
  mutation. Never open fix branches.

## 0. Setup (Sol, before spawning workers; needs network)

1. `git switch -c proptest/discovery` from `main`.
2. Add `hypothesis` to `[dependency-groups].dev`; `just sync`.
3. Create `tests/properties/conftest.py`:
   - Hypothesis profiles `ci` (max_examples=100) and `long`
     (max_examples=20000, deadline=None), selected by
     `HYPOTHESIS_PROFILE`.
   - A `virtual_clock` fixture patching `time.sleep` and `time.time` in
     `wayback_machine_archiver.workflow` and `.clients` together; `sleep(n)`
     advances `time()` by `n`.
4. Add recipe: `proptest *args: HYPOTHESIS_PROFILE=long uv run pytest tests/properties --no-cov {{ args }}`.
   Exclude `tests/properties` from `just test` (`--ignore` in addopts or
   testpaths).
5. Commit this file as `tests/properties/PLAN.md`. Create worktrees
   `../wma-w1`, `../wma-w2`, `../wma-w3` on branches `proptest/w1..w3`.

## 1. Leads (from code reading, unconfirmed)

| # | Lead | Location |
|---|------|----------|
| L1 | Job absent from batch status response never times out (age check only runs for present, non-terminal entries); non-list error dict without `job_id` does the same → non-termination | `_poll_pending_jobs` |
| L2 | `"message": null` → `"RecursionError" in None` → uncaught `TypeError` | `_poll_pending_jobs` |
| L3 | success without `timestamp` → `.../web/None/...` | `_poll_pending_jobs` |
| L4 | same `job_id` for two URLs overwrites `pending_jobs`; first URL never reported | `_submit_next_url` |
| L5 | `<loc>` text not stripped; whitespace survives `_is_valid_url` and is submitted | `extract_urls_from_sitemap` |
| L6 | no visited set in sitemap-index recursion; cycles refetch up to depth 5, exponential fan-out | `process_sitemaps` |
| L7 | `status_ext: null` → failed result with `error_code=None` (contract question) | `_poll_pending_jobs` |

## 2. Workstreams

### W1: workflow state machine → `tests/properties/test_workflow_props.py`

Reference model: pure function from per-URL outcome scripts (submit raises
/ no job_id / job_id; poll success / transient / permanent / pending /
missing-from-batch / poll raises) to expected terminal status, error_code,
attempt counts. No shared mutable dicts.

SUT: `run_archive_workflow` with a fake `SPN2Client` driven by the same
scripts. Second variant: real `SPN2Client` over `requests-mock`, including
>50 pending jobs to exercise chunking.

Properties:
1. Terminates within a step budget (L1).
2. Exactly one `on_result` per input URL.
3. `success + failure == len(input)` and matches callback tallies.
4. Submit calls per URL ≤ `(MAX_TRANSIENT_RETRIES + 1) * max_retries`;
   transient requeues ≤ `MAX_TRANSIENT_RETRIES`.
5. Per-URL outcome equals the reference model.
6. Success `archive_url` matches `^https://web.archive.org/web/\d{14}/<url>$` (L3).
7. In-flight jobs ≤ `MAX_PENDING_JOBS`.
8. Backoff within `[INITIAL_POLLING_WAIT, MAX_POLLING_WAIT]`, resets after submit.
9. Null / wrong-typed status fields raise nothing undocumented (L2).

Generators: URL pool 3–6, small job-ID pool (forces L4 collisions). Embed
patterns inside longer histories: no-job_id ×2 → success; transient →
submit-fail → transient; pending to the timeout boundary; 4 poll failures
→ recovery → poll failure. Tag branches with `hypothesis.event()` and
confirm every branch is hit in `--hypothesis-show-statistics`.

### W2: sitemaps → `tests/properties/test_sitemap_props.py`

1. Round-trip generated URL sets through `urlset` / `sitemapindex` XML,
   with and without namespace, with foreign-namespace siblings
   (`image:loc`, `xhtml:link`); output equals input, correct bucket.
2. Whitespace / CDATA `<loc>` variants yield stripped URLs (L5).
3. Random sitemap graphs (DAG and cyclic) behind a fake fetcher: each
   sitemap fetched ≤ 1 time (L6); result equals a BFS reference with a
   visited set and depth cap 5; a failing node (bad XML / OSError) removes
   only its own contribution.
4. `load_local_sitemap("file://" + p) == load_local_sitemap(p)`.

### W3: URL gathering and CLI → `tests/properties/test_gather_props.py`

1. `_filter_valid_urls` idempotent, subset, every output has http(s)
   scheme and non-empty netloc.
2. `_gather_urls` equals set-expression reference (CLI ∪ sitemaps ∪
   stripped non-empty file lines ∪ remote sitemaps if `--archive-sitemap`).
3. `_build_api_params` key present iff flag set; fuzz falsy edges
   (`js_behavior_timeout=0`, `if_not_archived_within=""`).
4. `_enforce_rate_limit`: ≥ 9, identity at ≥ 9, idempotent.
5. JSON output: one parseable line per result, `status ∈ {success, failed}`.

## 3. Mutation gate (each Luna, before reporting "done")

Apply each mutation to `src/`, run the suite, confirm failure, revert.
Record the result in the worker's report. A surviving mutation means the
generators or assertions get fixed first.

| Mutation | Must be caught by |
|----------|-------------------|
| Re-queue on "no job_id" without counting the attempt (the v4.1.0 infinite-retry bug) | W1 P1, P4 |
| Drop `submission_attempts.pop(url, None)` after a successful submit | W1 P5 |
| `retry_count > max_transient_retries` → `>=` | W1 P4/P5 |
| Skip `del pending_jobs[job_id]` on permanent error | W1 P2, P3 |
| `_is_sitemap_index` ignores namespace | W2 P1 |
| Remove the depth check | W2 P3 |

## 4. Triage (Sol)

Each shrunk failure goes to exactly one of three outcomes:
- **Contract violation** (crash, lost URL, wrong count, non-termination)
  → `fix/<slug>` from `main`.
- **Ambiguous contract** (L7; L4 if SPN2 never reuses job IDs) → ledger
  entry for Alex. No fix.
- **Bad test assumption** → fix model/generator on discovery.

Expand from each confirmed finding (L2 confirmed → audit every
`status_data.get(...)` for null/wrong type; L1 confirmed → audit every
path where a pending job can stop receiving updates).

## 5. Fix branches

- Branch from `main`, never from discovery.
- One plain pytest regression test transcribed from the shrunk case (no
  Hypothesis, no reference model) + the minimal fix.
- Verify: test fails before the fix, passes after; `just check` passes.
- Commit format per AGENTS.md / user style: imperative headline; body
  states the triggering sequence and the violated contract.
- Do not push or open PRs. Alex reviews locally.

## 6. Out of scope

- Live SPN2 calls.
- mypy errors in `tests/` (separate change).
- Merging `proptest/discovery`.
