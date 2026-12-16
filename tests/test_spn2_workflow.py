import copy
import logging
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from unittest import mock

import pytest
import requests

from wayback_machine_archiver import workflow
from wayback_machine_archiver.workflow import (
    MAX_CONSECUTIVE_POLL_FAILURES,
    MAX_PENDING_JOBS,
    PERMANENT_ERROR_MESSAGES,
    TRANSIENT_ERROR_MESSAGES,
    ArchiveResult,
    StatusPollError,
    _poll_pending_jobs,
    _settle,
    _submit_next_url,
    _Totals,
    run_archive_workflow,
)


@pytest.fixture(autouse=True)
def _no_stale_status_checks(monkeypatch):
    """These tests use fixed 2025 capture timestamps and poll in the same
    instant they submit. Disable the stale-status rules here; the
    test_stale_* tests cover them with realistic times."""
    monkeypatch.setattr(workflow, "STALE_STATUS_WINDOW_SEC", 0)
    monkeypatch.setattr(workflow, "CLOCK_SKEW_TOLERANCE_SEC", float("inf"))


def _poll(
    client,
    pending_jobs,
    transient_error_retries,
    max_transient_retries,
    job_timeout_sec,
    *,
    on_result=None,
):
    """Poll once and settle the outcomes as run_archive_workflow does.

    Returns (successful URLs, failed URLs, requeued URLs).
    """
    results = []
    requeued = []

    def record(result):
        results.append(result)
        if on_result is not None:
            on_result(result)

    outcomes = _poll_pending_jobs(
        client, pending_jobs, transient_error_retries, max_transient_retries, job_timeout_sec
    )
    _settle(outcomes, pending_jobs, requeued, record, _Totals())
    successful = [r.url for r in results if r.status == "success"]
    failed = [r.url for r in results if r.status == "failed"]
    return successful, failed, requeued


def _success(job_id, url):
    return ArchiveResult(
        url=url,
        status="success",
        archive_url=f"https://web.archive.org/web/20250101000000/{url}",
        error_code=None,
        job_id=job_id,
    )


# --- Tests for _submit_next_url ---


def test_submit_next_url_success():
    """
    Verify that a successful submission adds the job_id to the pending_jobs
    dictionary, consumes the URL, and clears the attempts tracker for that URL.
    """
    mock_client = mock.Mock()
    mock_client.submit_capture.return_value = "job-123"

    urls_to_process = ["http://example.com"]
    pending_jobs = {}
    # Simulate a previous failure to ensure the tracker is cleared on success
    submission_attempts = {"http://example.com": 1}

    _submit_next_url(
        urls_to_process,
        mock_client,
        pending_jobs,
        5,
        submission_attempts,
        api_params={},
    )

    # Assertions
    mock_client.submit_capture.assert_called_once_with(
        "http://example.com", rate_limit_wait=5, api_params={}
    )
    # --- Check the new data structure ---
    assert "job-123" in pending_jobs
    assert pending_jobs["job-123"]["url"] == "http://example.com"
    assert "submitted_at" in pending_jobs["job-123"]
    assert not urls_to_process, "URL should have been consumed from the list"
    assert "http://example.com" not in submission_attempts, (
        "Attempts tracker should be cleared on success"
    )


def test_submit_next_url_failure_requeues_and_tracks_attempt():
    """
    Verify that a failed submission re-queues the URL at the end of the list
    and increments its attempt count.
    """
    mock_client = mock.Mock()
    mock_client.submit_capture.side_effect = requests.exceptions.ConnectionError("API Error")

    urls_to_process = ["http://a.com", "http://b.com"]
    pending_jobs = {}
    submission_attempts = {}

    _submit_next_url(
        urls_to_process,
        mock_client,
        pending_jobs,
        5,
        submission_attempts,
        api_params={},
    )

    # Assertions
    assert not pending_jobs, "No job should have been added on failure"
    assert urls_to_process == [
        "http://b.com",
        "http://a.com",
    ], "Failed URL should be at the end of the list"
    assert submission_attempts == {"http://a.com": 1}, "Attempt count should be incremented"


def test_submit_next_url_no_job_id_requeues_with_penalty():
    """
    Verify that when submit_capture returns None (no job_id), the URL
    is re-queued and the attempt counts against the retry limit so the
    loop cannot spin forever.
    """
    mock_client = mock.Mock()
    mock_client.submit_capture.return_value = None

    urls_to_process = ["http://example.com"]
    pending_jobs = {}
    submission_attempts = {}

    _submit_next_url(
        urls_to_process,
        mock_client,
        pending_jobs,
        5,
        submission_attempts,
        api_params={},
    )

    assert not pending_jobs
    assert urls_to_process == ["http://example.com"]
    assert submission_attempts["http://example.com"] == 1


def test_submit_next_url_gives_up_after_max_retries():
    """
    Verify that if a URL has reached its max retry count, it is not
    re-queued and the submission is not attempted.
    """
    mock_client = mock.Mock()

    urls_to_process = ["http://will-fail.com"]
    pending_jobs = {}
    # Simulate that the URL has already failed 3 times
    submission_attempts = {"http://will-fail.com": 3}

    _submit_next_url(
        urls_to_process,
        mock_client,
        pending_jobs,
        5,
        submission_attempts,
        api_params={},
        max_retries=3,
    )

    # Assertions
    mock_client.submit_capture.assert_not_called()
    assert not pending_jobs
    assert not urls_to_process, "URL should be consumed but not re-queued"
    assert submission_attempts == {"http://will-fail.com": 4}, "Attempt count is still updated"


def test_submit_next_url_passes_api_params_to_client():
    """
    Verify that the api_params dictionary is correctly passed to the client's
    submit_capture method.
    """
    mock_client = mock.Mock()
    mock_client.submit_capture.return_value = "job-123"
    urls_to_process = ["http://example.com"]
    pending_jobs = {}
    submission_attempts = {}
    api_params = {"capture_screenshot": "1", "force_get": "1"}

    _submit_next_url(
        urls_to_process,
        mock_client,
        pending_jobs,
        0,
        submission_attempts,
        api_params,
    )

    mock_client.submit_capture.assert_called_once_with(
        "http://example.com", rate_limit_wait=0, api_params=api_params
    )


# --- Tests for _poll_pending_jobs ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_uses_batch_and_removes_completed_jobs(mock_sleep):
    """
    Verify that jobs with 'success' or 'error' status are removed from the
    pending list via the batch endpoint, while 'pending' jobs remain.
    """
    mock_client = mock.Mock()
    # Define the return value for the single batch request
    mock_client.check_status_batch.return_value = [
        {"status": "success", "job_id": "job-success", "timestamp": "20250101000000"},
        {"status": "error", "job_id": "job-error", "message": "Too many redirects."},
        {"status": "pending", "job_id": "job-pending"},
    ]

    # --- Use the new data structure for pending_jobs ---
    now = time.time()
    pending_jobs = {
        "job-success": {"url": "http://a.com", "submitted_at": now},
        "job-error": {"url": "http://b.com", "submitted_at": now},
        "job-pending": {"url": "http://c.com", "submitted_at": now},
    }

    # --- Provide the new required arguments ---
    successful, failed, requeued = _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={},
        max_transient_retries=3,
        job_timeout_sec=7200,
    )

    # Assertions
    mock_client.check_status_batch.assert_called_once_with(
        ["job-success", "job-error", "job-pending"]
    )
    # --- Check the new data structure in the assertion ---
    assert list(pending_jobs.keys()) == ["job-pending"]
    assert pending_jobs["job-pending"]["url"] == "http://c.com"
    assert successful == ["http://a.com"]
    assert failed == ["http://b.com"]
    assert requeued == []
    mock_sleep.assert_called_once()


@pytest.mark.parametrize(
    "status_ext, api_message, expected_outcome, expected_log_level, expected_log_snippet",
    [
        (
            "error:service-unavailable",
            "Service is down",
            "requeue",
            logging.WARNING,
            TRANSIENT_ERROR_MESSAGES["error:service-unavailable"],
        ),
        (
            "error:not-found",
            "Page not found",
            "fail",
            logging.ERROR,
            PERMANENT_ERROR_MESSAGES["error:not-found"],
        ),
        (
            "error:some-new-unseen-error",
            "A new error",
            "fail",
            logging.ERROR,
            "An unrecoverable error occurred.",
        ),
        # --- NEW TEST CASE ---
        # This simulates the bug: the status_ext is a generic failure, but the
        # message contains "RecursionError", which should trigger a requeue.
        (
            "error:job-failed",
            "encoding with 'idna' codec failed (RecursionError: maximum recursion depth exceeded)",
            "requeue",
            logging.WARNING,
            TRANSIENT_ERROR_MESSAGES["error:recursion-error"],
        ),
    ],
)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_pending_jobs_handles_errors_intelligently(
    mock_sleep,
    caplog,
    status_ext,
    api_message,
    expected_outcome,
    expected_log_level,
    expected_log_snippet,
):
    """
    Verify that _poll_pending_jobs correctly categorizes errors as either
    transient (re-queue) or permanent (fail) and logs helpful messages.
    """
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {
            "status": "error",
            "job_id": "job-1",
            "status_ext": status_ext,
            "message": api_message,
        }
    ]
    # --- Use the new data structure for pending_jobs ---
    pending_jobs = {"job-1": {"url": "http://example.com", "submitted_at": time.time()}}

    with caplog.at_level(logging.WARNING):
        # --- Provide the new required arguments ---
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=7200,
        )

    assert not successful
    if expected_outcome == "requeue":
        assert requeued == ["http://example.com"]
        assert not failed
    else:  # fail
        assert not requeued
        assert failed == ["http://example.com"]

    assert len(caplog.records) == 1
    log_record = caplog.records[0]
    assert log_record.levelno == expected_log_level
    assert expected_log_snippet in log_record.message


# --- Corrected test for run_archive_workflow dynamic polling ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
@mock.patch("wayback_machine_archiver.workflow._poll_pending_jobs")
@mock.patch("wayback_machine_archiver.workflow._submit_next_url")
def test_run_archive_workflow_dynamic_polling_is_fast_and_correct(
    mock_submit, mock_poll, mock_sleep
):
    """
    Verify that the polling wait time increases exponentially when jobs are pending
    and the submission queue is empty, and that the test runs quickly.
    """
    mock_client = mock.Mock()
    initial_urls = ["http://a.com"]
    # Use a mutable list for the test to simulate its modification by _submit_next_url
    urls_to_process_list = list(initial_urls)
    rate_limit_in_sec = 0
    api_params = {}

    # Configure mock_submit to simulate a successful submission
    # It needs to modify the urls_to_process_list and pending_jobs_dict passed to it
    def submit_side_effect(urls_proc, client_arg, pending_jobs_dict, *args, **kwargs):
        url = urls_proc.pop(0)  # Remove the URL from the list
        pending_jobs_dict[f"job-{url}"] = {"url": url, "submitted_at": time.time()}

    mock_submit.side_effect = submit_side_effect

    # Configure mock_poll to simulate jobs staying pending, then succeeding
    poll_calls = 0

    def poll_side_effect(client_arg, pending_jobs_dict, *args, **kwargs):
        nonlocal poll_calls
        poll_calls += 1
        if poll_calls <= 3:  # Simulate pending for 3 calls
            return {}
        # Simulate success on the 4th call
        return {job_id: _success(job_id, job["url"]) for job_id, job in pending_jobs_dict.items()}

    mock_poll.side_effect = poll_side_effect

    # Call the main workflow function
    run_archive_workflow(mock_client, urls_to_process_list, rate_limit_in_sec, api_params)

    # Assertions
    # Check the calls to time.sleep
    # We expect sleep to be called between polling cycles when the submission
    # queue is empty.
    # Cycle 1: Submits URL. Polls. Loop continues.
    # Cycle 2: No URLs to submit. Polls. Sleeps for 5s.
    # Cycle 3: No URLs to submit. Polls. Sleeps for 7s (5 * 1.5).
    # Cycle 4: No URLs to submit. Polls. Sleeps for 10s (7 * 1.5).
    # Cycle 5: No URLs to submit. Polls (job succeeds). Loop terminates.
    # We filter out the small 0.2s sleeps that happen inside _poll_pending_jobs.
    sleep_calls = [call[0][0] for call in mock_sleep.call_args_list if call[0][0] > 1]

    assert sleep_calls == [5, 7, 10]
    assert mock_submit.call_count == 1
    # The poll side effect now runs 4 times to get to the success case
    assert mock_poll.call_count == 4
    assert not urls_to_process_list  # Ensure the initial URL list is empty


def test_poll_gives_up_after_max_transient_retries(caplog):
    """
    Verify that if a URL fails with a transient error more times than allowed,
    it is marked as a permanent failure and not re-queued.
    """
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {
            "status": "error",
            "job_id": "job-1",
            "status_ext": "error:service-unavailable",  # A transient error
            "message": "API message",
        }
    ]

    url = "http://example.com"
    max_retries = 3

    # Simulate that this URL has already failed 3 times with a transient error
    transient_error_retries = {url: 3}
    pending_jobs = {"job-1": {"url": url, "submitted_at": time.time()}}

    with caplog.at_level(logging.INFO):
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries,
            max_transient_retries=max_retries,
            job_timeout_sec=7200,
        )

    # Assertions
    assert not successful
    assert not requeued, "URL should not have been re-queued"
    assert failed == [url], "URL should have been marked as failed"
    assert "Marking as a permanent failure" in caplog.text
    # Three retries plus the failed final attempt make four failures.
    assert f"transient error {max_retries + 1} times" in caplog.text


def test_poll_fails_job_after_timeout(caplog):
    """
    Verify that a job that remains in a 'pending' state for longer than the
    timeout period is marked as a failure.
    """
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [{"status": "pending", "job_id": "job-stuck"}]

    url = "http://stuck.com"
    timeout_sec = 3600  # 1 hour

    # Simulate a job that was submitted long ago, well before the timeout
    stale_timestamp = time.time() - (timeout_sec + 60)
    pending_jobs = {"job-stuck": {"url": url, "submitted_at": stale_timestamp}}

    with caplog.at_level(logging.INFO):
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=timeout_sec,
        )

    # Assertions
    assert not successful
    assert not requeued
    assert failed == [url], "Stuck job should have been marked as failed"
    assert "timed out after being pending" in caplog.text


# --- Tests for unknown job_id handling in batch responses ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_skips_unknown_job_ids_from_batch_response(mock_sleep, caplog):
    """Verify that unknown job_ids in batch responses are silently skipped."""
    mock_client = mock.Mock()

    # API returns 3 jobs: one unknown, one success, one still pending
    mock_client.check_status_batch.return_value = [
        {
            "status": "success",
            "job_id": "unknown-job-not-in-pending",
            "timestamp": "20250115000000",
        },
        {"status": "success", "job_id": "known-job-1", "timestamp": "20250115000000"},
        {"status": "pending", "job_id": "known-job-2"},
    ]

    now = time.time()
    pending_jobs = {
        "known-job-1": {"url": "http://a.com", "submitted_at": now},
        "known-job-2": {"url": "http://b.com", "submitted_at": now},
    }

    with caplog.at_level(logging.DEBUG):
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=7200,
        )

    # The unknown job should be ignored - only known-job-1 is marked successful
    assert successful == ["http://a.com"]
    assert failed == []
    assert requeued == []

    # known-job-1 should be removed, known-job-2 should remain pending
    assert "known-job-1" not in pending_jobs
    assert "known-job-2" in pending_jobs
    assert pending_jobs["known-job-2"]["url"] == "http://b.com"

    # Verify the unknown job was silently skipped (no ERROR logged for it)
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    for record in error_records:
        assert "unknown-job-not-in-pending" not in record.message


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_handles_missing_job_id_field_in_response(mock_sleep, caplog):
    """
    Verify that if the batch API returns a status object without a job_id
    field, it is silently skipped.
    """
    mock_client = mock.Mock()

    # API returns one object with no job_id field
    mock_client.check_status_batch.return_value = [
        {"status": "success", "timestamp": "20250115000000"},  # Missing job_id
        {"status": "success", "job_id": "valid-job", "timestamp": "20250115000000"},
    ]

    now = time.time()
    pending_jobs = {
        "valid-job": {"url": "http://valid.com", "submitted_at": now},
    }

    with caplog.at_level(logging.DEBUG):
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=7200,
        )

    # Only the valid job should be processed
    assert successful == ["http://valid.com"]
    assert failed == []
    assert requeued == []
    assert not pending_jobs  # Should be empty now

    # Verify no ERROR was logged for the missing job_id
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(error_records) == 0


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_handles_all_unknown_job_ids(mock_sleep, caplog):
    """
    Verify that if the batch API returns only unknown job_ids,
    the pending_jobs dict remains unchanged and no errors occur.
    """
    mock_client = mock.Mock()

    # API returns only unknown job_ids
    mock_client.check_status_batch.return_value = [
        {"status": "success", "job_id": "unknown-1", "timestamp": "20250115000000"},
        {"status": "error", "job_id": "unknown-2", "message": "Not found"},
    ]

    now = time.time()
    original_pending = {
        "real-job-1": {"url": "http://real1.com", "submitted_at": now},
        "real-job-2": {"url": "http://real2.com", "submitted_at": now},
    }
    pending_jobs = copy.deepcopy(original_pending)

    with caplog.at_level(logging.DEBUG):
        successful, failed, requeued = _poll(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=7200,
        )

    # No jobs should be processed
    assert successful == []
    assert failed == []
    assert requeued == []

    # pending_jobs should be unchanged
    assert pending_jobs == original_pending

    # Verify no ERROR was logged for the unknown job_ids
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(error_records) == 0


# --- Tests for poll failure resilience ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_exception_propagates_to_caller(mock_sleep):
    """
    Verify that _poll_pending_jobs reports a failed status request as
    StatusPollError instead of catching it and clearing all jobs.
    """
    mock_client = mock.Mock()
    mock_client.check_status_batch.side_effect = requests.exceptions.ConnectionError("network down")

    now = time.time()
    pending_jobs = {
        "job-1": {"url": "http://a.com", "submitted_at": now},
        "job-2": {"url": "http://b.com", "submitted_at": now},
    }

    with pytest.raises(StatusPollError):
        _poll_pending_jobs(
            mock_client,
            pending_jobs,
            transient_error_retries={},
            max_transient_retries=3,
            job_timeout_sec=7200,
        )

    assert len(pending_jobs) == 2, "Pending jobs must survive a poll failure"


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
@mock.patch("wayback_machine_archiver.workflow._poll_pending_jobs")
@mock.patch("wayback_machine_archiver.workflow._submit_next_url")
def test_workflow_survives_transient_poll_failures(mock_submit, mock_poll, mock_sleep, caplog):
    """
    Verify that a single poll failure does not fail all pending jobs,
    and that recovery on the next poll resets the failure counter.
    """
    mock_client = mock.Mock()

    def submit_side_effect(urls_proc, client_arg, pending_jobs_dict, *args, **kwargs):
        url = urls_proc.pop(0)
        pending_jobs_dict[f"job-{url}"] = {"url": url, "submitted_at": time.time()}
        return

    mock_submit.side_effect = submit_side_effect

    call_count = 0

    def poll_side_effect(client_arg, pending_jobs_dict, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise StatusPollError("blip")
        return {job_id: _success(job_id, job["url"]) for job_id, job in pending_jobs_dict.items()}

    mock_poll.side_effect = poll_side_effect

    with caplog.at_level(logging.WARNING):
        run_archive_workflow(mock_client, ["http://a.com"], 0, {})

    assert "Poll request failed (1/" in caplog.text
    error_records = [r for r in caplog.records if "Marking all" in r.message]
    assert not error_records, "Should not have failed all jobs after one poll error"


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
@mock.patch("wayback_machine_archiver.workflow._poll_pending_jobs")
@mock.patch("wayback_machine_archiver.workflow._submit_next_url")
def test_workflow_fails_all_after_max_consecutive_poll_failures(
    mock_submit, mock_poll, mock_sleep, caplog
):
    """
    Verify that after MAX_CONSECUTIVE_POLL_FAILURES consecutive poll
    failures, all pending jobs are marked as failed.
    """
    mock_client = mock.Mock()

    def submit_side_effect(urls_proc, client_arg, pending_jobs_dict, *args, **kwargs):
        url = urls_proc.pop(0)
        pending_jobs_dict[f"job-{url}"] = {"url": url, "submitted_at": time.time()}
        return

    mock_submit.side_effect = submit_side_effect

    mock_poll.side_effect = StatusPollError("persistent failure")

    with caplog.at_level(logging.ERROR):
        run_archive_workflow(mock_client, ["http://a.com"], 0, {})

    assert f"Polling failed {MAX_CONSECUTIVE_POLL_FAILURES} consecutive times" in caplog.text


# --- Tests for concurrency cap ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
@mock.patch("wayback_machine_archiver.workflow._poll_pending_jobs")
@mock.patch("wayback_machine_archiver.workflow._submit_next_url")
def test_workflow_caps_in_flight_jobs(mock_submit, mock_poll, mock_sleep):
    """
    Verify that the workflow stops submitting new URLs when the number
    of pending jobs reaches MAX_PENDING_JOBS.
    """
    mock_client = mock.Mock()
    num_urls = MAX_PENDING_JOBS + 5
    urls = [f"http://example.com/{i}" for i in range(num_urls)]

    max_concurrent_seen = 0

    def submit_side_effect(urls_proc, client_arg, pending_jobs_dict, *args, **kwargs):
        url = urls_proc.pop(0)
        pending_jobs_dict[f"job-{url}"] = {"url": url, "submitted_at": time.time()}
        return

    mock_submit.side_effect = submit_side_effect

    def poll_side_effect(client_arg, pending_jobs_dict, *args, **kwargs):
        nonlocal max_concurrent_seen
        max_concurrent_seen = max(max_concurrent_seen, len(pending_jobs_dict))
        first_key = next(iter(pending_jobs_dict))
        return {first_key: _success(first_key, pending_jobs_dict[first_key]["url"])}

    mock_poll.side_effect = poll_side_effect

    run_archive_workflow(mock_client, list(urls), 0, {})

    assert max_concurrent_seen <= MAX_PENDING_JOBS


# --- Tests for on_result callback ---


def _collect_result():
    """Helper: returns a (list, callback) pair for capturing on_result calls."""
    results: list[ArchiveResult] = []
    return results, results.append


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_fires_on_success(mock_sleep):
    """Verify on_result is called with status 'success' and the archive URL."""
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {"status": "success", "job_id": "job-1", "timestamp": "20250101000000"},
    ]

    now = time.time()
    pending_jobs = {"job-1": {"url": "http://a.com", "submitted_at": now}}
    results, callback = _collect_result()

    _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={},
        max_transient_retries=3,
        job_timeout_sec=7200,
        on_result=callback,
    )

    assert results == [
        ArchiveResult(
            url="http://a.com",
            status="success",
            archive_url="https://web.archive.org/web/20250101000000/http://a.com",
            error_code=None,
            job_id="job-1",
        )
    ]


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_fires_on_permanent_error(mock_sleep):
    """Verify on_result reports 'failed' with the API error code."""
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {
            "status": "error",
            "job_id": "job-1",
            "status_ext": "error:not-found",
            "message": "Page not found",
        },
    ]

    pending_jobs = {"job-1": {"url": "http://gone.com", "submitted_at": time.time()}}
    results, callback = _collect_result()

    _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={},
        max_transient_retries=3,
        job_timeout_sec=7200,
        on_result=callback,
    )

    assert results == [
        ArchiveResult(
            url="http://gone.com",
            status="failed",
            archive_url=None,
            error_code="error:not-found",
            job_id="job-1",
        )
    ]


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_fires_on_transient_exhaustion(mock_sleep):
    """Verify on_result fires 'failed' with the API error code when retries are exhausted."""
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {
            "status": "error",
            "job_id": "job-1",
            "status_ext": "error:service-unavailable",
            "message": "Down",
        },
    ]

    pending_jobs = {"job-1": {"url": "http://flaky.com", "submitted_at": time.time()}}
    results, callback = _collect_result()

    _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={"http://flaky.com": 3},
        max_transient_retries=3,
        job_timeout_sec=7200,
        on_result=callback,
    )

    assert results == [
        ArchiveResult(
            url="http://flaky.com",
            status="failed",
            archive_url=None,
            error_code="error:service-unavailable",
            job_id="job-1",
        )
    ]


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_does_not_fire_on_transient_requeue(mock_sleep):
    """Verify on_result does NOT fire when a transient error is re-queued."""
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {
            "status": "error",
            "job_id": "job-1",
            "status_ext": "error:service-unavailable",
            "message": "Down",
        },
    ]

    pending_jobs = {"job-1": {"url": "http://retry.com", "submitted_at": time.time()}}
    results, callback = _collect_result()

    _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={},
        max_transient_retries=3,
        job_timeout_sec=7200,
        on_result=callback,
    )

    assert results == []


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_fires_on_timeout(mock_sleep):
    """Verify on_result fires with status 'failed' and error_code 'timeout'."""
    mock_client = mock.Mock()
    mock_client.check_status_batch.return_value = [
        {"status": "pending", "job_id": "job-stuck"},
    ]

    stale = time.time() - 7200
    pending_jobs = {"job-stuck": {"url": "http://stuck.com", "submitted_at": stale}}
    results, callback = _collect_result()

    _poll(
        mock_client,
        pending_jobs,
        transient_error_retries={},
        max_transient_retries=3,
        job_timeout_sec=3600,
        on_result=callback,
    )

    assert results == [
        ArchiveResult(
            url="http://stuck.com",
            status="failed",
            archive_url=None,
            error_code="timeout",
            job_id="job-stuck",
        )
    ]


def test_submit_exhaustion_returns_submit_failed_result():
    """Verify exhausted submissions produce 'failed' with error_code 'submit_failed'."""
    mock_client = mock.Mock()
    result = _submit_next_url(
        ["http://doomed.com"],
        mock_client,
        {},
        5,
        {"http://doomed.com": 3},
        api_params={},
        max_retries=3,
    )

    assert result == ArchiveResult(
        url="http://doomed.com",
        status="failed",
        archive_url=None,
        error_code="submit_failed",
        job_id=None,
    )


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
@mock.patch("wayback_machine_archiver.workflow._poll_pending_jobs")
@mock.patch("wayback_machine_archiver.workflow._submit_next_url")
def test_callback_fires_on_poll_failure_bailout(mock_submit, mock_poll, mock_sleep):
    """Verify on_result fires 'failed' with error_code 'poll_failure' for each pending job."""
    mock_client = mock.Mock()

    def submit_side_effect(urls_proc, client_arg, pending_jobs_dict, *args, **kwargs):
        url = urls_proc.pop(0)
        pending_jobs_dict[f"job-{url}"] = {"url": url, "submitted_at": time.time()}
        return

    mock_submit.side_effect = submit_side_effect
    mock_poll.side_effect = StatusPollError("persistent failure")

    results, callback = _collect_result()

    run_archive_workflow(
        mock_client,
        ["http://a.com"],
        0,
        {},
        on_result=callback,
    )

    assert results == [
        ArchiveResult(
            url="http://a.com",
            status="failed",
            archive_url=None,
            error_code="poll_failure",
            job_id="job-http://a.com",
        )
    ]


# --- Requeue-then-success test ---


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_callback_requeue_then_success_produces_one_record(mock_sleep):
    """A URL that gets requeued after a transient error and then succeeds
    should produce exactly one 'success' record, not a failure + success."""
    mock_client = mock.Mock()
    mock_client.submit_capture.side_effect = ["job-1", "job-2"]
    mock_client.check_status_batch.side_effect = [
        [
            {
                "status": "error",
                "job_id": "job-1",
                "status_ext": "error:service-unavailable",
                "message": "Down",
            }
        ],
        [{"status": "success", "job_id": "job-2", "timestamp": "20250101000000"}],
    ]

    results, callback = _collect_result()

    run_archive_workflow(
        mock_client,
        ["http://retry-me.com"],
        0,
        {},
        on_result=callback,
    )

    assert len(results) == 1
    assert results[0] == ArchiveResult(
        url="http://retry-me.com",
        status="success",
        archive_url="https://web.archive.org/web/20250101000000/http://retry-me.com",
        error_code=None,
        job_id="job-2",
    )


@mock.patch("wayback_machine_archiver.workflow.MAX_PENDING_JOBS", 1)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_workflow_backs_off_when_the_pending_limit_blocks_submission(mock_sleep):
    client = mock.Mock()
    client.submit_capture.side_effect = ["job-a", "job-b"]
    client.check_status_batch.side_effect = [
        [{"job_id": "job-a", "status": "pending"}],
        [{"job_id": "job-a", "status": "pending"}],
        [{"job_id": "job-a", "status": "success", "timestamp": "20260101000000"}],
        [{"job_id": "job-b", "status": "success", "timestamp": "20260101000000"}],
    ]
    urls = ["https://example.com/a", "https://example.com/b"]

    assert run_archive_workflow(client, urls, 0, {}) == (2, 0)
    assert mock_sleep.call_args_list == [
        mock.call(0.2),
        mock.call(5),
        mock.call(0.2),
        mock.call(7),
        mock.call(0.2),
        mock.call(0.2),
    ]


@pytest.mark.parametrize("batch_statuses", [[], [{"message": "No statuses found"}]])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_times_out_job_omitted_from_batch(mock_sleep, batch_statuses):
    client = mock.Mock()
    client.check_status_batch.return_value = batch_statuses
    url = "https://example.com"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time() - 60}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 30, on_result=results.append)

    assert outcome == ([], [url], [])
    assert results == [ArchiveResult(url, "failed", None, "timeout", "job")]
    assert pending_jobs == {}


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            {"status": "success", "timestamp": "20250101000000"},
            (["https://example.com"], [], []),
        ),
        (
            {"status": "error", "status_ext": "error:job-failed"},
            ([], [], ["https://example.com"]),
        ),
    ],
    ids=["success", "transient-error"],
)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_status_in_the_batch_wins_over_the_timeout(mock_sleep, row, expected):
    client = mock.Mock()
    client.check_status_batch.return_value = [{"job_id": "job", **row}]
    pending_jobs = {"job": {"url": "https://example.com", "submitted_at": time.time() - 60}}

    assert _poll(client, pending_jobs, {}, 3, 30) == expected
    assert pending_jobs == {}


@mock.patch("wayback_machine_archiver.workflow.MAX_PENDING_JOBS", 1)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_jobs_after_a_poll_give_up_get_the_full_failure_allowance(mock_sleep):
    """
    After a give-up fails every pending job, the next job must also survive
    MAX_CONSECUTIVE_POLL_FAILURES failed polls, not just one.
    """
    client = mock.Mock()
    client.submit_capture.side_effect = ["job-a", "job-b"]
    client.check_status_batch.side_effect = requests.exceptions.ConnectionError("down")
    results = []

    counts = run_archive_workflow(
        client, ["http://a.com", "http://b.com"], 0, {}, on_result=results.append
    )

    assert counts == (0, 2)
    assert [r.error_code for r in results] == ["poll_failure", "poll_failure"]
    assert client.check_status_batch.call_count == 2 * MAX_CONSECUTIVE_POLL_FAILURES


@pytest.mark.parametrize("message", [None, 0, {}, ["RecursionError"]])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_non_string_error_message_preserves_error_code(mock_sleep, message):
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {
            "job_id": "job",
            "status": "error",
            "status_ext": "error:not-found",
            "message": message,
        },
    ]
    url = "https://example.com"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time()}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 30, on_result=results.append)

    assert outcome == ([], [url], [])
    assert results == [ArchiveResult(url, "failed", None, "error:not-found", "job")]


@pytest.mark.parametrize("invalid_row", [None, [], "pending", {"job_id": ["job"]}])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_skips_malformed_status_rows(mock_sleep, invalid_row):
    client = mock.Mock()
    client.check_status_batch.return_value = [
        invalid_row,
        {"job_id": "job", "status": "success", "timestamp": "20260101000000"},
    ]
    url = "https://example.com"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time()}}

    assert _poll(client, pending_jobs, {}, 3, 30) == ([url], [], [])


@pytest.mark.parametrize("status_ext", [[], {"detail": "unknown"}, 42, False])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_poll_normalizes_malformed_error_codes(mock_sleep, status_ext):
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "error", "status_ext": status_ext},
    ]
    url = "https://example.com"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time()}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 30, on_result=results.append)

    assert outcome == ([], [url], [])
    assert results == [ArchiveResult(url, "failed", None, "error:unknown", "job")]
    assert pending_jobs == {}


@pytest.mark.parametrize("status_ext_field", [{}, {"status_ext": None}])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_error_without_status_ext_reports_unknown_error(mock_sleep, status_ext_field):
    """An absent and an explicit null status_ext produce the same result."""
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "error", "message": "no code given", **status_ext_field}
    ]
    url = "https://example.com"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time()}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 30, on_result=results.append)

    assert outcome == ([], [url], [])
    assert results == [ArchiveResult(url, "failed", None, "error:unknown", "job")]


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_workflow_passes_api_params_to_every_submission(mock_sleep):
    client = mock.Mock()
    client.submit_capture.side_effect = ["job-a", "job-b"]
    client.check_status_batch.return_value = [
        {"job_id": "job-a", "status": "success", "timestamp": "20250101000000"},
        {"job_id": "job-b", "status": "success", "timestamp": "20250101000000"},
    ]
    api_params = {"capture_all": "1", "js_behavior_timeout": 0}

    run_archive_workflow(client, ["http://a.com", "http://b.com"], 0, api_params)

    assert [c.kwargs["api_params"] for c in client.submit_capture.call_args_list] == [
        api_params,
        api_params,
    ]


@pytest.mark.parametrize(
    "status_ext",
    [
        "error:max-daily-bandwidth",
        "error:max-daily-bandwidth-from-ip",
        "error:max-daily-bandwidth-host",
    ],
)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_daily_bandwidth_limits_fail_with_a_specific_message(mock_sleep, caplog, status_ext):
    """The SPN2 doc lists these quota codes; retrying within a run cannot help."""
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "error", "status_ext": status_ext, "message": "limit"}
    ]
    pending_jobs = {"job": {"url": "http://a.com", "submitted_at": time.time()}}

    with caplog.at_level(logging.ERROR):
        outcome = _poll(client, pending_jobs, {}, 3, 7200)

    assert outcome == ([], ["http://a.com"], [])
    assert PERMANENT_ERROR_MESSAGES[status_ext] in caplog.text


@pytest.mark.parametrize(
    "timestamp_field",
    [
        {},
        {"timestamp": None},
        {"timestamp": "20250101"},
        {"timestamp": 20250101000000},
        {"timestamp": "20250100000000"},
    ],
)
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_success_without_usable_timestamp_links_to_newest_capture(mock_sleep, timestamp_field):
    """SPN2 reported success, so the URL is archived; only the capture time is unknown."""
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "success", **timestamp_field}
    ]
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": time.time()}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 30, on_result=results.append)

    assert outcome == ([url], [], [])
    assert results == [
        ArchiveResult(
            url, "success", "https://web.archive.org/web/https://example.com/page", None, "job"
        )
    ]


# --- Stale status after resubmission ---
# SPN2 job IDs are "spn2-" + SHA-1 of the URL, so a resubmitted URL reuses its
# job ID and the status endpoint briefly returns the previous job's result.
# These tests run with the production thresholds.


@pytest.fixture
def stale_checks_on(monkeypatch):
    monkeypatch.setattr(workflow, "STALE_STATUS_WINDOW_SEC", 5)
    monkeypatch.setattr(workflow, "CLOCK_SKEW_TOLERANCE_SEC", 60)


def _utc_stamp(epoch):
    return time.strftime("%Y%m%d%H%M%S", time.gmtime(epoch))


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_stale_success_with_an_earlier_capture_keeps_the_job_pending(mock_sleep, stale_checks_on):
    """kaon, 2026-11-17: a 16:59 resubmit instantly reported the 14:27 capture."""
    submitted_at = time.time()
    earlier = _utc_stamp(submitted_at - 3 * 3600)
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "success", "timestamp": earlier}
    ]
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": submitted_at}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 3600, on_result=results.append)

    assert outcome == ([], [], [])
    assert results == []
    assert pending_jobs["job"]["earlier_archive_url"] == (
        f"https://web.archive.org/web/{earlier}/{url}"
    )


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_stale_success_then_fresh_success_reports_the_fresh_capture(mock_sleep, stale_checks_on):
    submitted_at = time.time()
    earlier, fresh = _utc_stamp(submitted_at - 3 * 3600), _utc_stamp(submitted_at + 20)
    client = mock.Mock()
    client.check_status_batch.side_effect = [
        [{"job_id": "job", "status": "success", "timestamp": earlier}],
        [{"job_id": "job", "status": "pending"}],
        [{"job_id": "job", "status": "success", "timestamp": fresh}],
    ]
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": submitted_at}}
    results = []

    for _ in range(3):
        _poll(client, pending_jobs, {}, 3, 3600, on_result=results.append)

    assert results == [
        ArchiveResult(url, "success", f"https://web.archive.org/web/{fresh}/{url}", None, "job")
    ]
    assert pending_jobs == {}


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_stale_success_that_never_refreshes_reports_the_earlier_capture_at_timeout(
    mock_sleep, stale_checks_on
):
    """The page is archived even if SPN2 never reports a new result."""
    submitted_at = time.time() - 4000
    earlier = _utc_stamp(submitted_at - 3 * 3600)
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "success", "timestamp": earlier}
    ]
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": submitted_at}}
    results = []

    outcome = _poll(client, pending_jobs, {}, 3, 3600, on_result=results.append)

    assert outcome == ([url], [], [])
    assert results == [
        ArchiveResult(url, "success", f"https://web.archive.org/web/{earlier}/{url}", None, "job")
    ]


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_capture_within_clock_skew_of_the_submit_is_fresh(mock_sleep, stale_checks_on):
    submitted_at = time.time()
    slightly_early = _utc_stamp(submitted_at - 30)
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "success", "timestamp": slightly_early}
    ]
    pending_jobs = {"job": {"url": "https://example.com", "submitted_at": submitted_at}}

    outcome = _poll(client, pending_jobs, {}, 3, 3600)

    assert outcome == (["https://example.com"], [], [])


@pytest.mark.parametrize("status_ext", ["error:job-failed", "error:not-found"])
@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_stale_error_right_after_submit_is_ignored(mock_sleep, stale_checks_on, status_ext):
    """kaon, 2026-11-17: a 14:27:00 resubmit reported the 10:52 error in the same second."""
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "error", "status_ext": status_ext, "message": "old"}
    ]
    pending_jobs = {"job": {"url": "https://example.com", "submitted_at": time.time()}}
    retries = {}

    outcome = _poll(client, pending_jobs, retries, 3, 3600)

    assert outcome == ([], [], [])
    assert "job" in pending_jobs
    assert retries == {}


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_error_after_the_stale_window_is_handled(mock_sleep, stale_checks_on):
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"job_id": "job", "status": "error", "status_ext": "error:job-failed", "message": "new"}
    ]
    pending_jobs = {"job": {"url": "https://example.com", "submitted_at": time.time() - 30}}

    outcome = _poll(client, pending_jobs, {}, 3, 3600)

    assert outcome == ([], [], ["https://example.com"])


# --- Rate limiting ---


def _http_error(status_code, headers=None):
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    return requests.exceptions.HTTPError(f"{status_code} error", response=response)


def test_submit_rate_limited_requeues_and_starts_a_cooldown_without_sleeping(virtual_clock):
    client = mock.Mock()
    client.submit_capture.side_effect = _http_error(429)
    urls = ["http://a.com"]
    attempts = {}
    cooldown = workflow.SubmissionCooldown()

    status = _submit_next_url(urls, client, {}, 0, attempts, {}, cooldown=cooldown)

    assert status is None
    assert urls == ["http://a.com"]
    assert attempts == {"http://a.com": 1}
    assert cooldown.until == workflow.RATE_LIMITED_COOLDOWN_SEC
    assert virtual_clock.sleeps == []


COOLDOWN = workflow.RATE_LIMITED_COOLDOWN_SEC
NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    ("retry_after", "expected_pause"),
    [
        ("abc", COOLDOWN),
        ("-5", COOLDOWN),
        ("1.5", COOLDOWN),
        (str(COOLDOWN - 1), COOLDOWN),
        (str(COOLDOWN + 1), COOLDOWN + 1),
        (str(2 * workflow.JOB_TIMEOUT_SEC), 2 * workflow.JOB_TIMEOUT_SEC),
        (format_datetime(datetime.fromtimestamp(NOW + 300, timezone.utc), usegmt=True), 300),
        (format_datetime(datetime.fromtimestamp(NOW - 300, timezone.utc), usegmt=True), COOLDOWN),
        (
            format_datetime(datetime.fromtimestamp(NOW + 300, timezone.utc).replace(tzinfo=None)),
            300,
        ),
    ],
    ids=[
        "text",
        "negative",
        "fraction",
        "shorter",
        "longer",
        "beyond-job-timeout",
        "future-date",
        "past-date",
        "zoneless-date",
    ],
)
def test_submit_rate_limited_honors_retry_after(virtual_clock, retry_after, expected_pause):
    virtual_clock.now = NOW
    client = mock.Mock()
    client.submit_capture.side_effect = _http_error(429, {"Retry-After": retry_after})
    cooldown = workflow.SubmissionCooldown()

    _submit_next_url(["http://a.com"], client, {}, 0, {}, {}, cooldown=cooldown)

    assert cooldown.until == NOW + expected_pause


@mock.patch("wayback_machine_archiver.workflow.time.sleep")
def test_submit_server_error_requeues_without_cooldown(mock_sleep):
    client = mock.Mock()
    client.submit_capture.side_effect = _http_error(503)
    urls = ["http://a.com"]

    _submit_next_url(urls, client, {}, 0, {}, {})

    assert urls == ["http://a.com"]
    mock_sleep.assert_not_called()


# --- Malformed submission replies ---

GOOD_URL = "https://example.com/good"
BAD_URL = "https://example.com/bad"
GOOD_JOB_ID = "spn2-good"


@pytest.mark.parametrize(
    "bad_reply",
    [
        [],
        {"job_id": ["spn2-x"]},
        {"job_id": 5},
        {"job_id": None},
        {"job_id": ""},
        {"job_id": "  "},
        {},
    ],
    ids=["list", "list-id", "int-id", "null-id", "empty-id", "blank-id", "missing-id"],
)
def test_malformed_submit_reply_fails_only_its_url(requests_mock, virtual_clock, bad_reply):
    from urllib.parse import parse_qs

    from wayback_machine_archiver.clients import SPN2Client

    def save(request, context):
        url = parse_qs(request.text)["url"][0]
        return {"job_id": GOOD_JOB_ID} if url == GOOD_URL else bad_reply

    requests_mock.post(SPN2Client.SAVE_URL, json=save)
    status = requests_mock.post(
        SPN2Client.STATUS_URL,
        json=[{"job_id": GOOD_JOB_ID, "status": "success", "timestamp": "20261215000000"}],
    )
    client = SPN2Client(session=requests.Session(), access_key="a", secret_key="s")
    results = []

    totals = run_archive_workflow(client, [BAD_URL, GOOD_URL], 0, {}, on_result=results.append)

    bad_posts = [
        r for r in requests_mock.request_history if r.url == SPN2Client.SAVE_URL and "bad" in r.text
    ]
    assert len(bad_posts) == workflow.MAX_SUBMISSION_ATTEMPTS
    assert totals == (1, 1)
    assert {(r.url, r.status, r.error_code) for r in results} == {
        (BAD_URL, "failed", "submit_failed"),
        (GOOD_URL, "success", None),
    }
    polled_ids = {parse_qs(r.text)["job_ids"][0] for r in status.request_history}
    assert polled_ids == {GOOD_JOB_ID}


def test_job_id_shared_by_two_active_urls_keeps_the_first(virtual_clock):
    """A scripted client returns one ID for two URLs while the first is in flight."""
    client = mock.Mock()
    client.submit_capture.return_value = "spn2-shared"
    polls = iter([[{"job_id": "spn2-shared", "status": "pending"}]] * 2)
    client.check_status_batch.side_effect = lambda _ids: next(
        polls, [{"job_id": "spn2-shared", "status": "success", "timestamp": "20261215000000"}]
    )
    results = []

    totals = run_archive_workflow(
        client, ["https://a.com", "https://b.com"], 0, {}, on_result=results.append
    )

    assert [r.url for r in results] == ["https://a.com", "https://b.com"]
    assert totals == (2, 0)


def test_job_id_reused_after_completion_is_accepted():
    client = mock.Mock()
    client.submit_capture.return_value = "spn2-shared"
    pending_jobs = {}
    urls = ["https://a.com"]

    _submit_next_url(urls, client, pending_jobs, 0, {}, {})

    assert pending_jobs["spn2-shared"]["url"] == "https://a.com"
    assert urls == []


# --- Output failures are not poll failures ---


def test_callback_error_propagates_without_repoll_or_duplicate_callback():
    client = mock.Mock()
    client.submit_capture.side_effect = ["job-a", "job-b"]
    both_succeeded = [
        {"job_id": job_id, "status": "success", "timestamp": "20261215000000"}
        for job_id in ("job-a", "job-b")
    ]
    # The first poll, after job-a's submit, reports nothing; the second, after
    # job-b's submit, reports both successes in one batch.
    client.check_status_batch.side_effect = [[], both_succeeded]
    delivered = []

    def on_result(result):
        delivered.append(result.url)
        if result.url == "https://b.com" and delivered.count("https://b.com") == 1:
            raise ValueError("output sink failed")

    with mock.patch.object(workflow.time, "sleep"), pytest.raises(ValueError, match="output sink"):
        run_archive_workflow(client, ["https://a.com", "https://b.com"], 0, {}, on_result=on_result)

    assert delivered == ["https://a.com", "https://b.com"]
    assert client.check_status_batch.call_count == 2


# --- Representative SPN2 error responses ---

RETRIED = workflow.MAX_TRANSIENT_RETRIES + 1


@pytest.mark.parametrize(
    ("status_ext", "message", "submissions"),
    [
        ("error:no-browsers-available", "No browsers available.", RETRIED),
        ("error:user-session-limit", "You have reached your session limit.", RETRIED),
        ("error:job-failed", "Job failed.", RETRIED),
        ("error:not-found", "Server returned 404 Not Found.", 1),
        ("error:blocked-url", "This URL is in the Save Page Now exclusion list.", 1),
        ("error:too-many-daily-captures", "This URL has been captured 5 times today.", 1),
    ],
)
def test_representative_error_responses_are_retried_or_failed(status_ext, message, submissions):
    """Real SPN2 codes, spelled as the service sends them, reach the right retry policy."""
    client = mock.Mock()
    client.submit_capture.return_value = "spn2-job"
    client.check_status_batch.return_value = [
        {"job_id": "spn2-job", "status": "error", "status_ext": status_ext, "message": message}
    ]
    results = []

    with mock.patch.object(workflow.time, "sleep"):
        totals = run_archive_workflow(
            client, ["https://example.com"], 0, {}, on_result=results.append
        )

    assert client.submit_capture.call_count == submissions
    assert totals == (0, 1)
    assert results == [ArchiveResult("https://example.com", "failed", None, status_ext, "spn2-job")]


# --- Submission cooldown runs alongside polling ---


class _CooldownClient:
    """Scripted SPN2 client on the virtual clock.

    The first submission of rate_limited_url gets HTTP 429 with Retry-After.
    Every other submission is accepted. A job reports success once the clock
    reaches its URL's ready time, and is pending before that.
    """

    def __init__(self, clock, rate_limited_url, retry_after, ready_at):
        self.clock = clock
        self.rate_limited_url = rate_limited_url
        self.retry_after = retry_after
        self.ready_at = ready_at
        self.submissions = []  # (url, time, sleeps so far)

    def submit_capture(self, url, rate_limit_wait, api_params):
        self.submissions.append((url, self.clock.now, len(self.clock.sleeps)))
        if url == self.rate_limited_url and len(self.submissions_of(url)) == 1:
            raise _http_error(429, {"Retry-After": str(self.retry_after)})
        return f"job-{url}"

    def submissions_of(self, url):
        return [entry for entry in self.submissions if entry[0] == url]

    def check_status_batch(self, job_ids):
        rows = []
        for job_id in job_ids:
            url = job_id.removeprefix("job-")
            if self.clock.now >= self.ready_at.get(url, 0):
                rows.append({"job_id": job_id, "status": "success", "timestamp": "20261215000000"})
            else:
                rows.append({"job_id": job_id, "status": "pending"})
        return rows


@pytest.mark.parametrize(
    "retry_after",
    [10 * workflow.RATE_LIMITED_COOLDOWN_SEC, 2 * workflow.JOB_TIMEOUT_SEC],
    ids=["within-job-timeout", "beyond-job-timeout"],
)
def test_pending_job_finishes_during_another_urls_submission_cooldown(virtual_clock, retry_after):
    client = _CooldownClient(
        virtual_clock, "https://b.com", retry_after, ready_at={"https://a.com": 100}
    )
    finished_at = {}

    def on_result(result):
        finished_at[result.url] = (result.status, virtual_clock.now)

    totals = run_archive_workflow(
        client, ["https://a.com", "https://b.com"], 0, {}, on_result=on_result
    )

    assert totals == (2, 0)
    status_a, time_a = finished_at["https://a.com"]
    assert status_a == "success"
    assert time_a < retry_after
    (_, first_b, _), (_, second_b, _) = client.submissions_of("https://b.com")
    assert second_b - first_b >= retry_after


@pytest.fixture
def busy_loop_guard(monkeypatch, virtual_clock):
    """Fail, instead of hanging, if the workflow spins without sleeping."""
    from types import SimpleNamespace

    reads_since_sleep = 0

    def read_clock():
        nonlocal reads_since_sleep
        reads_since_sleep += 1
        if reads_since_sleep > 1000:
            raise AssertionError("workflow read the clock 1000 times without sleeping")
        return virtual_clock.now

    def sleep(seconds):
        nonlocal reads_since_sleep
        reads_since_sleep = 0
        virtual_clock.sleep(seconds)

    monkeypatch.setattr(workflow, "time", SimpleNamespace(time=read_clock, sleep=sleep))


def test_cooldown_with_no_pending_jobs_sleeps_until_submission_is_allowed(
    virtual_clock, busy_loop_guard
):
    retry_after = 10 * workflow.RATE_LIMITED_COOLDOWN_SEC
    client = _CooldownClient(virtual_clock, "https://a.com", retry_after, ready_at={})

    assert run_archive_workflow(client, ["https://a.com"], 0, {}) == (1, 0)

    (_, first, sleeps_before_first), (_, second, sleeps_before_second) = client.submissions
    assert second - first == retry_after
    assert virtual_clock.sleeps[sleeps_before_first:sleeps_before_second] == [retry_after]
