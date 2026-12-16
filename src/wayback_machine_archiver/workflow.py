import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal, TypedDict, TypeGuard

import requests

from .clients import SPN2Client


@dataclass(frozen=True, slots=True)
class ArchiveResult:
    url: str
    status: Literal["success", "failed"]
    archive_url: str | None
    error_code: str | None
    job_id: str | None


ResultCallback = Callable[[ArchiveResult], None]


def _NOOP_CALLBACK(_result: ArchiveResult) -> None: ...


# Transient error codes, which suggest a retry might succeed, mapped to
# user-friendly explanations. Membership decides whether a job is requeued.
TRANSIENT_ERROR_MESSAGES = {
    "error:bad-gateway": "The server reported a temporary upstream issue (Bad Gateway).",
    "error:bandwidth-limit-exceeded": "The target server has exceeded its bandwidth limit.",
    "error:browsing-timeout": "The headless browser timed out, possibly due to high server load.",
    "error:cannot-fetch": "The Internet Archive's systems are temporarily overloaded.",
    "error:capture-location-error": "An internal Internet Archive system error occurred.",
    "error:celery": "An error occurred in the Internet Archive's internal job queue.",
    "error:gateway-timeout": "The server reported a temporary upstream timeout (Gateway Timeout).",
    "error:internal-server-error": "The Internet Archive's server reported a temporary internal error.",
    "error:invalid-server-response": "The target server sent a malformed response, possibly due to a network glitch.",
    "error:job-failed": "The capture failed due to a generic Internet Archive system error.",
    "error:no-browsers-available": "The Internet Archive's capture browsers are temporarily at capacity.",
    "error:protocol-error": "The HTTP connection was broken, likely due to a network issue.",
    "error:proxy-error": "An internal Internet Archive proxy error occurred.",
    "error:read-timeout": "The connection timed out while reading data from the server.",
    "error:recursion-error": "The server encountered a temporary processing error (RecursionError).",
    "error:service-unavailable": "The Internet Archive's service is temporarily unavailable.",
    "error:soft-time-limit-exceeded": "The capture took too long and was terminated; a retry may succeed.",
    "error:too-many-requests": "The target server is rate-limiting requests.",
    "error:user-session-limit": "Your Internet Archive account has reached its concurrent job limit.",
}

# A map of permanent error codes to user-friendly, explanatory messages.
PERMANENT_ERROR_MESSAGES = {
    "error:bad-request": "The API reported a bad request. This may be a bug in the archiver script.",
    "error:blocked": "The target site is actively blocking the Internet Archive's requests. To save the block page, use the --capture-all flag.",
    "error:blocked-client-ip": "Your IP address is on a blocklist (e.g., Spamhaus), and the Internet Archive is refusing the request.",
    "error:blocked-url": "This URL is on a blocklist (e.g., a tracking domain) and cannot be archived.",
    "error:filesize-limit": "The file at this URL is larger than the 2GB limit and cannot be archived.",
    "error:ftp-access-denied": "Access to the FTP resource was denied due to a permissions issue.",
    "error:http-version-not-supported": "The target server uses an unsupported HTTP version.",
    "error:invalid-host-resolution": "The domain name could not be found. Check for typos in the URL.",
    "error:invalid-url-syntax": "The URL is malformed. Please check its structure.",
    "error:method-not-allowed": "The server forbids the HTTP method used for archiving. To save this error page, use the --capture-all flag.",
    "error:network-authentication-required": "A captive portal or proxy is requiring authentication. To save the login page, use the --capture-all flag.",
    "error:no-access": "The page is forbidden (403 Forbidden). To save this error page, use the --capture-all flag.",
    "error:not-found": "The page could not be found (404 Not Found). To save this error page, use the --capture-all flag.",
    "error:not-implemented": "The server does not support the functionality required to archive the page.",
    "error:too-many-daily-captures": "This URL has already been captured the maximum number of times today.",
    "error:too-many-redirects": "The URL has too many redirects, likely indicating a redirect loop.",
    "error:unauthorized": "The page requires a login (401 Unauthorized). To save the login/error page, use the --capture-all flag.",
    "error:max-daily-bandwidth": "Your account has reached its daily capture bandwidth limit (5 GB).",
    "error:max-daily-bandwidth-from-ip": "This IP address has reached its daily anonymous capture bandwidth limit (2 GB).",
    "error:max-daily-bandwidth-host": "The Internet Archive has reached its daily capture bandwidth limit for this host (100 GB).",
}

# Workflow configuration constants
MAX_SUBMISSION_ATTEMPTS = 3
MAX_TRANSIENT_RETRIES = 3
JOB_TIMEOUT_SEC = 3600  # 1 hour
INITIAL_POLLING_WAIT = 5
MAX_POLLING_WAIT = 60
POLLING_BACKOFF_FACTOR = 1.5
MAX_CONSECUTIVE_POLL_FAILURES = 5
MAX_PENDING_JOBS = 10

# SPN2 job IDs are "spn2-" + SHA-1 of the submitted URL, so a resubmitted URL
# reuses its previous job ID, and the status endpoint keeps returning that
# earlier job's result for a short time. Production logs show these stale
# results within 2 seconds of the submit, and genuine results no earlier than
# 5 seconds. An error status that arrives sooner than this is treated as stale.
STALE_STATUS_WINDOW_SEC = 5
# Allowed difference between the local clock and the Internet Archive's when
# comparing a capture timestamp with the submit time.
CLOCK_SKEW_TOLERANCE_SEC = 60
# Minimum pause in submissions after SPN2 answers one with HTTP 429. A longer
# Retry-After from the server wins. Polling continues during the pause.
RATE_LIMITED_COOLDOWN_SEC = 60


def _capture_epoch(timestamp: str) -> float:
    """Seconds since the epoch for a 14-digit UTC capture timestamp."""
    return datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()


def _is_capture_timestamp(value: object) -> TypeGuard[str]:
    """True for a Wayback capture timestamp: a valid YYYYMMDDhhmmss date."""
    if not (isinstance(value, str) and len(value) == 14 and value.isascii() and value.isdigit()):
        return False
    try:
        _capture_epoch(value)
    except ValueError:
        return False
    return True


def _parse_retry_after(value: str | None) -> float | None:
    """Seconds requested by a Retry-After header, or None if absent or malformed.

    The header holds either a non-negative integer of seconds or an HTTP date.
    """
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        # parsedate_to_datetime returns a naive value for a "-0000" zone.
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(retry_at.timestamp() - time.time(), 0.0)


def _rate_limited_cooldown(response: requests.Response) -> float:
    """Seconds to pause after a 429 on submission."""
    requested = _parse_retry_after(response.headers.get("Retry-After"))
    if requested is None:
        return RATE_LIMITED_COOLDOWN_SEC
    return max(requested, RATE_LIMITED_COOLDOWN_SEC)


@dataclass
class SubmissionCooldown:
    """The earliest time the next submission may be sent.

    Only submissions wait for it; status polling keeps its own schedule.
    """

    until: float = 0.0

    def remaining(self) -> float:
        return max(self.until - time.time(), 0.0)

    def is_active(self) -> bool:
        return self.remaining() > 0

    def extend(self, seconds: float) -> None:
        self.until = max(self.until, time.time() + seconds)


class StatusPollError(Exception):
    """The batch status request failed before any pending job changed."""


class _PendingJobRequired(TypedDict):
    url: str
    submitted_at: float


class PendingJob(_PendingJobRequired, total=False):
    """Type for pending job entries.

    earlier_archive_url records a stale success: a capture that predates this
    submission. It is reported if the job times out without a fresh result.
    """

    earlier_archive_url: str


def _submit_next_url(
    urls_to_process: list[str],
    client: SPN2Client,
    pending_jobs: dict[str, PendingJob],
    rate_limit_in_sec: float,
    submission_attempts: dict[str, int],
    api_params: dict[str, str | int],
    *,
    max_retries: int = MAX_SUBMISSION_ATTEMPTS,
    cooldown: SubmissionCooldown | None = None,
) -> ArchiveResult | None:
    """
    Pops the next URL, submits it, and adds its job_id to pending_jobs.
    Returns the URL's failed result when its last allowed submission fails,
    otherwise None. An HTTP 429 extends cooldown instead of sleeping, so
    polling can continue.
    """
    url = urls_to_process.pop(0)
    attempt_num = submission_attempts.get(url, 0) + 1
    submission_attempts[url] = attempt_num

    try:
        logging.info("Submitting %s (attempt %d/%d)...", url, attempt_num, max_retries)
        job_id = client.submit_capture(
            url, rate_limit_wait=rate_limit_in_sec, api_params=api_params
        )
    except requests.exceptions.RequestException as e:
        logging.warning("Failed to submit URL %s due to a connection or API error: %s.", url, e)
        response = getattr(e, "response", None)
        if response is not None and response.status_code == 429:
            pause = _rate_limited_cooldown(response)
            logging.warning(
                "SPN2 is rate limiting submissions (HTTP 429). Pausing submissions for %d seconds; polling continues.",
                pause,
            )
            if cooldown is not None:
                cooldown.extend(pause)
        return _retry_or_give_up(url, urls_to_process, submission_attempts, max_retries)

    if not job_id:
        logging.warning(
            "Submission for %s was accepted but no job_id was returned. This can happen under high load or due to rate limits.",
            url,
        )
        return _retry_or_give_up(url, urls_to_process, submission_attempts, max_retries)

    active_job = pending_jobs.get(job_id)
    if active_job is not None:
        # Overwriting would orphan the first URL: it would never get a result.
        logging.warning(
            "SPN2 returned job_id %s for %s, but it is still tracking %s.",
            job_id,
            url,
            active_job["url"],
        )
        return _retry_or_give_up(url, urls_to_process, submission_attempts, max_retries)

    pending_jobs[job_id] = {"url": url, "submitted_at": time.time()}
    submission_attempts.pop(url, None)

    return None


def _retry_or_give_up(
    url: str,
    urls_to_process: list[str],
    submission_attempts: dict[str, int],
    max_retries: int,
) -> ArchiveResult | None:
    """Re-queue a failed submission, or return its failed result if it was the last allowed."""
    if submission_attempts[url] < max_retries:
        logging.warning("Re-queuing %s for another submission attempt.", url)
        urls_to_process.append(url)
        return None

    logging.error("URL %s failed submission %d times, giving up.", url, max_retries)
    del submission_attempts[url]
    return ArchiveResult(
        url=url,
        status="failed",
        archive_url=None,
        error_code="submit_failed",
        job_id=None,
    )


# A pending job's outcome from one poll: a terminal result, or a requeue.
Outcome = ArchiveResult | Literal["requeue"]
REQUEUE: Literal["requeue"] = "requeue"


def _decide_success(
    job_id: str, job: PendingJob, status_data: dict[str, Any]
) -> ArchiveResult | None:
    """Result for a success row, or None while it reports an earlier capture."""
    url = job["url"]
    timestamp = status_data.get("timestamp")
    if _is_capture_timestamp(timestamp):
        archive_url = f"https://web.archive.org/web/{timestamp}/{url}"
        if _capture_epoch(timestamp) < job["submitted_at"] - CLOCK_SKEW_TOLERANCE_SEC:
            logging.debug(
                "Job %s reports an earlier capture (%s); waiting for this submission's result.",
                job_id,
                timestamp,
            )
            job["earlier_archive_url"] = archive_url
            return None
    else:
        # The capture exists, but SPN2 did not say when. A timestamp-free
        # Wayback URL resolves to the newest capture of the page.
        logging.warning(
            "Success for job %s has no usable capture timestamp (%r). Linking to the newest capture.",
            job_id,
            timestamp,
        )
        archive_url = f"https://web.archive.org/web/{url}"
    logging.info("Success for job %s: %s", job_id, archive_url)
    return ArchiveResult(
        url=url, status="success", archive_url=archive_url, error_code=None, job_id=job_id
    )


def _decide_error(
    job_id: str,
    job: PendingJob,
    status_data: dict[str, Any],
    transient_error_retries: dict[str, int],
    max_transient_retries: int,
) -> Outcome | None:
    """Outcome for an error row, or None if the error belongs to an earlier job."""
    url = job["url"]
    job_age = time.time() - job["submitted_at"]
    if job_age < STALE_STATUS_WINDOW_SEC:
        logging.debug(
            "Ignoring an error for job %s %.1fs after submission; it belongs to an earlier job with the same ID.",
            job_id,
            job_age,
        )
        return None
    # An explicit null, a non-string, or an absent field all mean
    # SPN2 gave no usable code; the API documentation shows only strings.
    raw_status_ext = status_data.get("status_ext")
    status_ext = raw_status_ext if isinstance(raw_status_ext, str) else "error:unknown"
    api_message = status_data.get("message", "Unknown error")

    if isinstance(api_message, str) and "RecursionError" in api_message:
        status_ext = "error:recursion-error"

    failed = ArchiveResult(
        url=url, status="failed", archive_url=None, error_code=status_ext, job_id=job_id
    )
    if status_ext not in TRANSIENT_ERROR_MESSAGES:
        helpful_message = PERMANENT_ERROR_MESSAGES.get(
            status_ext, "An unrecoverable error occurred."
        )
        # The API message can echo request fields such as the capture cookie.
        logging.error("Permanent error for %s: %s (API code: %s)", url, helpful_message, status_ext)
        return failed

    retry_count = transient_error_retries.get(url, 0) + 1
    transient_error_retries[url] = retry_count
    if retry_count > max_transient_retries:
        logging.error(
            "URL %s failed with a transient error %d times. Marking as a permanent failure. (API code: %s)",
            url,
            retry_count,
            status_ext,
        )
        return failed

    helpful_message = TRANSIENT_ERROR_MESSAGES[status_ext]
    logging.warning(
        "Transient error for %s: %s Re-queuing for another attempt (%d/%d). (API code: %s)",
        url,
        helpful_message,
        retry_count,
        max_transient_retries,
        status_ext,
    )
    return REQUEUE


def _decide_row(
    job_id: str,
    job: PendingJob,
    status_data: dict[str, Any],
    transient_error_retries: dict[str, int],
    max_transient_retries: int,
) -> Outcome | None:
    """Outcome for one status row, or None to leave the job pending.

    May record an earlier capture on the job and spend its transient retry budget.
    """
    status = status_data.get("status")
    if status == "success":
        return _decide_success(job_id, job, status_data)
    if status == "error":
        return _decide_error(
            job_id, job, status_data, transient_error_retries, max_transient_retries
        )
    return None


def _pending_job_id(status_data: object, pending_jobs: dict[str, PendingJob]) -> str | None:
    """The row's job ID if it names a pending job, otherwise None."""
    # Rows are described, never logged whole: SPN2 can echo request fields.
    if not isinstance(status_data, dict):
        logging.debug("Ignoring non-object status row (%s).", type(status_data).__name__)
        return None
    job_id = status_data.get("job_id")
    if not job_id:
        logging.debug("Ignoring status row without job_id (keys %s).", sorted(status_data))
        return None
    if not isinstance(job_id, str):
        logging.debug("Ignoring status row with a %s job_id.", type(job_id).__name__)
        return None
    if job_id not in pending_jobs:
        logging.debug("Received status for unknown job_id: %s", job_id)
        return None
    return job_id


def _expired_result(job_id: str, job: PendingJob, job_timeout_sec: float) -> ArchiveResult:
    """Result for a job that produced no fresh result before the timeout."""
    url = job["url"]
    earlier_archive_url = job.get("earlier_archive_url")
    if earlier_archive_url:
        # SPN2 never reported a result for this submission, but it did
        # report an earlier capture of the page. The page is archived.
        logging.warning(
            "Job for %s produced no new result in %d seconds. Reporting the earlier capture %s.",
            url,
            job_timeout_sec,
            earlier_archive_url,
        )
        return ArchiveResult(
            url=url,
            status="success",
            archive_url=earlier_archive_url,
            error_code=None,
            job_id=job_id,
        )

    logging.error(
        "Job for %s timed out after being pending for over %d seconds. Marking as failed.",
        url,
        job_timeout_sec,
    )
    return ArchiveResult(
        url=url, status="failed", archive_url=None, error_code="timeout", job_id=job_id
    )


def _poll_pending_jobs(
    client: SPN2Client,
    pending_jobs: dict[str, PendingJob],
    transient_error_retries: dict[str, int],
    max_transient_retries: int,
    job_timeout_sec: float,
    *,
    poll_interval_sec: float = 0.2,
) -> dict[str, Outcome]:
    """
    Checks the status of all pending jobs using a single batch request.
    Returns the outcome of each job that finished or must be requeued, keyed
    by job ID; jobs still pending are absent. pending_jobs keeps every entry.
    Raises StatusPollError if the request fails.
    """
    job_ids_to_check = list(pending_jobs.keys())
    if not job_ids_to_check:
        return {}

    try:
        batch_statuses: list[dict[str, Any]] = client.check_status_batch(job_ids_to_check)
    except (requests.RequestException, ValueError) as e:
        # Only transport and decoding failures count as poll failures, so an
        # error from a result callback is never mistaken for one.
        raise StatusPollError(str(e)) from e

    outcomes: dict[str, Outcome] = {}
    for status_data in batch_statuses:
        job_id = _pending_job_id(status_data, pending_jobs)
        if job_id is None or job_id in outcomes:
            continue
        outcome = _decide_row(
            job_id,
            pending_jobs[job_id],
            status_data,
            transient_error_retries,
            max_transient_retries,
        )
        if outcome is not None:
            outcomes[job_id] = outcome

    # A batch can omit pending jobs entirely. Apply the timeout after processing
    # available terminal statuses so those statuses retain precedence.
    now = time.time()
    for job_id in job_ids_to_check:
        if job_id in outcomes:
            continue
        job = pending_jobs[job_id]
        if now - job["submitted_at"] <= job_timeout_sec:
            logging.debug("Job %s (%s) is still pending...", job_id, job["url"])
            continue
        outcomes[job_id] = _expired_result(job_id, job, job_timeout_sec)

    # A short sleep after each batch poll to be nice to the API.
    time.sleep(poll_interval_sec)

    return outcomes


@dataclass
class _Totals:
    successes: int = 0
    failures: int = 0


def _finish(
    result: ArchiveResult,
    pending_jobs: dict[str, PendingJob],
    on_result: ResultCallback,
    totals: _Totals,
) -> None:
    """Remove the result's pending job, if it has one, then emit and count the result."""
    if result.job_id is not None:
        del pending_jobs[result.job_id]
    on_result(result)
    if result.status == "success":
        totals.successes += 1
    else:
        totals.failures += 1


def _settle(
    outcomes: dict[str, Outcome],
    pending_jobs: dict[str, PendingJob],
    urls_to_process: list[str],
    on_result: ResultCallback,
    totals: _Totals,
) -> None:
    """Apply one poll's outcomes: finish terminal jobs and requeue the rest."""
    requeued_count = 0
    for job_id, outcome in outcomes.items():
        if isinstance(outcome, ArchiveResult):
            _finish(outcome, pending_jobs, on_result, totals)
        else:
            urls_to_process.append(pending_jobs.pop(job_id)["url"])
            requeued_count += 1
    if requeued_count:
        logging.info("Re-queued %d URLs due to transient API errors.", requeued_count)


def _fail_all_pending(
    pending_jobs: dict[str, PendingJob], on_result: ResultCallback, totals: _Totals
) -> None:
    """Finish every pending job as a poll failure."""
    logging.error(
        "Polling failed %d consecutive times. Marking all %d pending jobs as failed.",
        MAX_CONSECUTIVE_POLL_FAILURES,
        len(pending_jobs),
    )
    for job_id, job in list(pending_jobs.items()):
        result = ArchiveResult(
            url=job["url"],
            status="failed",
            archive_url=None,
            error_code="poll_failure",
            job_id=job_id,
        )
        _finish(result, pending_jobs, on_result, totals)


def run_archive_workflow(
    client: SPN2Client,
    urls: list[str],
    rate_limit_in_sec: float,
    api_params: dict[str, str | int],
    *,
    on_result: ResultCallback = _NOOP_CALLBACK,
) -> tuple[int, int]:
    """Manages the main loop for submitting and polling URLs.

    Emits exactly one result per URL and returns (successes, failures).
    The caller's list is not modified.
    """
    urls_to_process = list(urls)
    pending_jobs: dict[str, PendingJob] = {}
    submission_attempts: dict[str, int] = {}
    transient_error_retries: dict[str, int] = {}
    consecutive_poll_failures = 0
    totals = _Totals()
    cooldown = SubmissionCooldown()

    total_urls = len(urls_to_process)
    polling_wait_time = INITIAL_POLLING_WAIT

    logging.info(
        "Beginning interleaved submission and polling of %d URLs...",
        total_urls,
    )

    while urls_to_process or pending_jobs:
        if urls_to_process and len(pending_jobs) < MAX_PENDING_JOBS and not cooldown.is_active():
            exhausted = _submit_next_url(
                urls_to_process,
                client,
                pending_jobs,
                rate_limit_in_sec,
                submission_attempts,
                api_params,
                cooldown=cooldown,
            )
            if exhausted is not None:
                _finish(exhausted, pending_jobs, on_result, totals)
            polling_wait_time = INITIAL_POLLING_WAIT

        if pending_jobs:
            try:
                outcomes = _poll_pending_jobs(
                    client,
                    pending_jobs,
                    transient_error_retries,
                    MAX_TRANSIENT_RETRIES,
                    JOB_TIMEOUT_SEC,
                )
            except StatusPollError as e:
                consecutive_poll_failures += 1
                logging.warning(
                    "Poll request failed (%d/%d consecutive failures): %s",
                    consecutive_poll_failures,
                    MAX_CONSECUTIVE_POLL_FAILURES,
                    e,
                )
                if consecutive_poll_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    _fail_all_pending(pending_jobs, on_result, totals)
                    consecutive_poll_failures = 0
                else:
                    time.sleep(polling_wait_time)
                    polling_wait_time = min(
                        int(polling_wait_time * POLLING_BACKOFF_FACTOR),
                        MAX_POLLING_WAIT,
                    )
                continue

            consecutive_poll_failures = 0
            _settle(outcomes, pending_jobs, urls_to_process, on_result, totals)

        if not pending_jobs:
            if urls_to_process and cooldown.is_active():
                logging.info(
                    "No captures pending; next submission allowed in %d seconds.",
                    cooldown.remaining(),
                )
                time.sleep(cooldown.remaining())
            continue

        submission_blocked = not urls_to_process or len(pending_jobs) >= MAX_PENDING_JOBS
        if submission_blocked or cooldown.is_active():
            wait: float = polling_wait_time
            if not submission_blocked:
                # Only the cooldown holds back the next submission; wake for it.
                wait = min(wait, cooldown.remaining())
            logging.info(
                "%d captures remaining, starting next polling cycle in %d seconds...",
                len(pending_jobs),
                wait,
            )
            time.sleep(wait)
            # Increase wait time for the next cycle
            polling_wait_time = min(
                int(polling_wait_time * POLLING_BACKOFF_FACTOR), MAX_POLLING_WAIT
            )

    logging.info("--------------------------------------------------")
    logging.info("Archive workflow complete.")
    logging.info("Total URLs processed: %d", total_urls)
    logging.info("Successful captures: %d", totals.successes)
    logging.info("Failed captures: %d", totals.failures)
    logging.info("--------------------------------------------------")

    return totals.successes, totals.failures
