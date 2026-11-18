# Property-testing findings

Discovery started from `main` at `d8fe1e7`. The workflow, sitemap, and
CLI suites each had a GPT-6 Luna worker at `xhigh`. All HTTP tests used
local doubles.

## Confirmed findings

Each fix branch starts at `d8fe1e7`. Its regression failed against the
original implementation and passed with the fix. Each branch passed
`just check`.

| Lead | Reproduction and observed behavior | Branch and commit |
| --- | --- | --- |
| L1 | A stale job receives an empty status batch or an envelope with no job ID. It stays pending indefinitely. | `fix/missing-status-timeout` · `f97f1f8` |
| L2 | An error row has `message: null` or a numeric message. Polling raises `TypeError`. A message array containing `"RecursionError"` also incorrectly triggers a retry. | `fix/malformed-status-fields` · `1130808` |
| L3 | A success row has no timestamp. The callback reports success with `/web/None/` in the archive URL. The fix reports `invalid_capture_timestamp` for missing or malformed timestamps. | `fix/missing-capture-timestamp` · `4a13381` |
| L5 | An XML `<loc>` contains a padded URL. The extracted URL retains the padding. Whitespace-only locations also enter the result. | `fix/sitemap-loc-whitespace` · `186e4d0` |
| L6 | A sitemap index references itself and is fetched six times. In the shrunk acyclic case, index A references B and C, B also references C, and C is fetched twice. | `fix/duplicate-sitemap-fetches` · `a8946d6` |
| L2 audit | A status batch contains a non-object row or a row with a list-valued job ID. The poll raises before processing an otherwise valid row in the same batch. | `fix/malformed-status-rows` · `ec7c881` |
| L2 audit | An error row has a non-null, non-string `status_ext`. Arrays and objects raise `TypeError`. Numbers and booleans escape into the callback where the result contract permits only string and null. | `fix/non-string-status-codes` · `459da82` |
| W1 backoff | With a one-job cap and two URLs, the first job stays pending across two polls. The second URL cannot be submitted, yet the workflow polls with only the 0.2-second pause instead of adding the 5- and 7-second backoff waits. | `fix/back-off-at-pending-cap` · `cf3a052` |

## Confirmed, no fix branch yet

| Finding | Reproduction and observed behavior | Candidate fix |
| --- | --- | --- |
| Poll give-up counter | After five consecutive poll failures fail every pending job, `consecutive_poll_failures` stays at five. Until a poll succeeds, each job submitted afterward is failed on its first poll failure instead of its fifth. Found by `test_poll_give_up_reports_every_url_once`: four URLs, every poll fails; the first give-up follows five failed polls, the next follows one. | Reset `consecutive_poll_failures = 0` after `pending_jobs.clear()`. With that change and the seven accepted fixes, the round-based suite passes. |

## Contract decisions

- **L4, reused job IDs.** Two accepted submissions with the same job ID
  overwrite the first pending entry. The intended behavior depends on
  whether SPN2 guarantees a unique in-flight ID per capture and which
  URL a shared ID represents.
- **L7, null error codes.** An explicit `"status_ext": null` produces a
  failed result with `error_code=None`. An absent field produces
  `error:unknown`. Decide whether those wire representations should
  produce the same result.
- **Empty API option values.** The parser accepts an explicit empty
  string for `--if-not-archived-within`, `--capture-cookie`, and
  `--user-agent`. The API parameter builder omits all three. Decide
  whether to reject, omit, or forward the value.

## Workflow suite

A single job omitted from each status response exhausted the step budget
on poll 101 at 5,740 seconds of simulated time. A single error response
with a null message raised `TypeError`, and a single success response
without a timestamp produced `/web/None/`. The saturated-queue case
reproduced with two URLs and one pending slot. Reused job IDs and null
error codes are tracked as expected failures pending a contract decision.

The suite compares callback results and submission counts with a
per-URL reference. It also exercises a real client over mocked HTTP
with 51 jobs pending and confirms the 50-job batch split. Its scripted
post-capture connection error now consumes one action before raising,
so it models a single failure.

With the fixes applied in a scratch checkout, the workflow suite
reported 14 passes and two contract xfails under the long profile. The
reference property reached 20,000 examples and recorded each generated
submission failure, post-capture failure, pending-poll count, transient
response count, and final status.

All four workflow mutations failed focused tests. Removing the
no-job-ID attempt penalty exceeded the submit step budget. Removing the
attempt reset or exhausting transient retries one response early
prevented the fourth capture after three retries. Leaving a failed job
in the pending set exceeded the poll step budget after duplicate
terminal callbacks.

## Sitemap suite

On the discovery baseline the long profile reproduced L5 and both
forms of L6. With the two sitemap fixes applied to a scratch checkout,
all eight sitemap tests passed under the long profile.

Both mutations failed focused tests that passed on the discovery
baseline. Comparing the raw root tag with `sitemapindex` failed the
namespaced round-trip test. Disabling the depth guard fetched a node at
depth six and failed the depth-cap test.

## URL gathering and CLI suite

The filter, source union, API flags, rate limit, and JSONL properties each
passed 20,000 examples. The three empty-option cases are expected
failures pending a contract decision. The source-union reference now
includes sitemap results only when there are sitemap inputs to process.

Five representative mutations failed focused tests. The tests caught
returning invalid URLs, ignoring the URL file, dropping a zero JavaScript
timeout, reducing the rate limit below nine seconds, and emitting a
`pending` JSON status.

## Verification

The combined CI-profile property suite reported 20 passes, seven
reproduced baseline failures, and five contract xfails. With all
eight fixes applied together in a scratch checkout, the combined
CI-profile suite reported 27 passes and five contract xfails.

## Generator revision (round-based workflow property)

`test_workflow_rounds_props.py` replaces the original generated workflow
property, which never reached three submit failures, allowed at most one
post-capture failure, fixed the order of responses, and sampled only one
transient and one permanent code.

The new script gives each URL 1-5 capture rounds. Each round has 0-4
submit failures (so `submit_failed` is reachable), 0-3 pending or missing
responses, and a terminal: success, any transient code, any permanent code
or an undocumented code, a `RecursionError` message with any code, or a
timeout through repeated pending or missing responses. Each example also
draws poll-failure runs shorter than the give-up limit and a pending cap of
1-10. A second property drives every poll into failure and checks that
each give-up follows exactly five consecutive failed polls.

On unfixed discovery source, generation alone rediscovered the
pending-cap backoff bug: two URLs, cap 1, first job pending forever,
polled every 0.2 seconds until the step budget ran out.

Mutation results with the seven accepted fixes and the candidate counter
reset applied:

| Mutation | Caught by |
| --- | --- |
| No-job-ID attempt reset (v4.1.0 bug) | round property |
| Attempt counter not reset on accept | round property |
| Submit limit off by one | round property |
| Transient limit off by one | round property |
| Transient error not requeued | both properties |
| RecursionError rule removed | round property |
| Timeout never fires | round property |
| Poll failure counter not reset on success | round property |
| Poll give-up off by one | give-up property |
| Transient code dropped from `REQUEUE_ERRORS` | table consistency test only |
| Permanent code added to `REQUEUE_ERRORS` | table consistency test only |

The behavioral reference reads `REQUEUE_ERRORS`, so a code moved
consistently between both tables would pass. Which codes are transient is
an SPN2 contract fact; checking it needs the API documentation.

## SPN2 contract evidence (no credentials)

Sources: the official SPN2 API doc (Google Doc
`1Nsv52MvSjbLb2PCpHlat0gkzw0EvtSgpKHu4mk0MnrA`, updated 2026-07-22), the
CDX API, `spn.sh` (overcast07), and this repo's issue #28. The status
endpoints, including `/save/status/system`, return HTTP 401 with
`{"message": "You need to be logged in to use Save Page Now."}` when
called without credentials, so unknown-job behavior could not be probed.

| Assumption | Evidence | Status |
| --- | --- | --- |
| `timestamp` is 14 digits | The doc defines it as `YYYYMMDDHHMMSS` and every example has 14 digits. All CDX timestamps sampled have 14 digits. Only outlink timestamps can be `null`, and the archiver does not read outlinks. | Settled: 14 digits. |
| Error code tables | Every code in `REQUEUE_ERRORS` and `PERMANENT_ERROR_MESSAGES` appears in the doc, except our synthetic `error:recursion-error`. The doc lists three codes we lack: `error:max-daily-bandwidth`, `error:max-daily-bandwidth-from-ip`, `error:max-daily-bandwidth-host`. They fall through to "unknown" and are failed as permanent with a generic message. The doc does not classify codes as transient or permanent. | Settled except classification judgment. |
| `status_ext` null vs absent (L7) | The doc's error example always has a string `status_ext`; null is not mentioned. `spn.sh` matches strings only, so it treats null as absent. | Not stated; null is out of contract. |
| Batch omits jobs or returns a non-list | The doc gives the batch request format but no response example. Issue #28 reports that an expired or made-up job ID returns `{"status": "pending"}` with that `job_id`, not an omission or error. Status results expire about one hour after capture, which matches `JOB_TIMEOUT_SEC`. | Partly settled: unknown IDs read as pending, so the timeout path is the real handler. |
| Job IDs unique across URLs (L4) | Real job ID from issue #28: `spn2-821fda1ac277aef9973a7f9cc3468cbd784ba1e7`, which is `spn2-` plus 40 hex digits (SHA-1 length). The doc says nothing about uniqueness or about resubmitting a URL whose capture is in progress. | Not settled. A URL-derived hash would make two input strings that SPN2 normalizes to the same URL share an ID. |

## Production evidence from kaon (journal 2026-11-16 18:17 to 2026-11-17 20:55)

`kaon` runs the archiver from cron (`pi-cron-automation`) and shares a
public IP with the development machine.

- **L4 settled.** The job ID is `spn2-` + SHA-1 of the submitted URL
  string: `sha1("https://alexgude.com/books/close_to_critical/")` equals
  the logged `spn2-0a4ee317…`. Across 1,508 submissions, 838 distinct URLs
  got 838 distinct IDs, and no ID was shared by two URLs. Two different
  input strings cannot share a job ID except by a SHA-1 collision.
- **New bug: stale status after resubmission.** Because the ID depends only
  on the URL, a resubmitted URL reuses its previous job ID, and the status
  endpoint returns the previous attempt's result. 320 of 1,403 reported
  successes carried a capture timestamp older than the submission that
  reported them. 39 errors arrived within 2 seconds of the submit. Example,
  `https://alexgude.com/books/a_mote_in_shadow/`: an error at 10:52 was
  reported again in the same second as the 14:27:00 resubmit, which burned
  a retry. The 16:59:05 resubmit then immediately reported the 14:27:02
  capture as its own success. Statuses persisted at least 3.5 hours,
  longer than the documented "within 1 hour". Whether a resubmit with a
  stale status starts a new capture is not yet known, because CDX was
  lagging at the time of the check.
- **429 cause.** 927 submissions failed after exhausting the session's
  urllib3 retries on 429. Each failure is six `POST /save` requests (one
  plus five retries). The failures are continuous across the window. Runs
  overlap on one account: on 2026-11-17 from 12:23 to 17:45,
  `archive-alexgude.com`, `archive-alexgude.com-second`, and
  `archive-hfgudeart` ran at the same time. Their combined submit rate is
  above SPN2's 7 captures per minute per account. `archive-alexgude.com`
  took 17 hours for 399 URLs, so runs spill into the next day's schedule.
  The User-Agent is `python-requests/2.34.2`. The bot-traffic 429 seen from
  the development machine on the same IP is consistent with an IP flag
  earned by this traffic.

## Resolutions (on `proptest/fixes`)

| Item | Resolution | Commit |
| --- | --- | --- |
| SPN2 bandwidth codes | Added to `PERMANENT_ERROR_MESSAGES` with the documented descriptions. | `64ce9be` |
| L7, null `status_ext` | Any non-string `status_ext` reports `error:unknown`, the same as an absent one. | `9565190` |
| Empty API option values | The parser rejects empty and whitespace-only values. | `50a01c6` |
| Success without a usable timestamp | Reported as success, linking to `https://web.archive.org/web/<url>`. Replaces the held `fix/missing-capture-timestamp`. | `dd2e453` |
| Stale status after resubmission | A success whose capture predates the submit is ignored, and so is an error within 5 seconds of the submit. A remembered earlier capture is reported at timeout. | `7cbc508` |
| 429 amplification and User-Agent | 429 is removed from the urllib3 retry list. A 429 submission is re-queued with a 60-second pause. The User-Agent identifies the archiver. | `90c3db1` |
| L4 | Cannot happen. Job IDs are SHA-1 of the URL. The xfail is removed. | discovery |

The round-based property's fake client now derives job IDs as real SPN2
does, replays the previous result for 2 seconds after a resubmit, and can
start with a status left by an earlier run. Run against the source from
before `7cbc508`, it fails: a URL with an earlier run's success is
reported as success although its real outcome was a failure.
