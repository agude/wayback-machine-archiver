import copy
import itertools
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
    MAX_TRANSIENT_RETRIES,
    PERMANENT_ERROR_MESSAGES,
    REQUEUE,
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


# --- Status classification: _poll_pending_jobs returns outcomes ---


def _poll_once(rows, pending_jobs, transient_error_retries=None, *, job_timeout_sec=7200):
    """Poll once against a client that answers with rows; return the outcomes."""
    client = mock.Mock()
    client.check_status_batch.return_value = rows
    retries = {} if transient_error_retries is None else transient_error_retries
    return _poll_pending_jobs(
        client, pending_jobs, retries, MAX_TRANSIENT_RETRIES, job_timeout_sec, poll_interval_sec=0
    )


def _pending(url, *, age=0.0):
    return {"url": url, "submitted_at": time.time() - age}


def _failed(url, job_id, error_code):
    return ArchiveResult(url, "failed", None, error_code, job_id)


def _succeeded(url, job_id, timestamp="20250101000000"):
    return ArchiveResult(
        url, "success", f"https://web.archive.org/web/{timestamp}/{url}", None, job_id
    )


def test_poll_classifies_every_row_from_one_batch_request():
    client = mock.Mock()
    client.check_status_batch.return_value = [
        {"status": "success", "job_id": "job-success", "timestamp": "20250101000000"},
        {"status": "error", "job_id": "job-error", "message": "Too many redirects."},
        {"status": "pending", "job_id": "job-pending"},
    ]
    pending_jobs = {
        "job-success": _pending("http://a.com"),
        "job-error": _pending("http://b.com"),
        "job-pending": _pending("http://c.com"),
    }
    before = copy.deepcopy(pending_jobs)

    outcomes = _poll_pending_jobs(client, pending_jobs, {}, 3, 7200, poll_interval_sec=0)

    client.check_status_batch.assert_called_once_with(["job-success", "job-error", "job-pending"])
    assert outcomes == {
        "job-success": _succeeded("http://a.com", "job-success"),
        "job-error": _failed("http://b.com", "job-error", "error:unknown"),
    }
    assert pending_jobs == before, "Polling decides; _settle removes finished jobs"


@pytest.mark.parametrize(
    "status_ext, api_message, expected_outcome, expected_log_level, expected_log_snippet",
    [
        (
            "error:service-unavailable",
            "Service is down",
            REQUEUE,
            logging.WARNING,
            TRANSIENT_ERROR_MESSAGES["error:service-unavailable"],
        ),
        (
            "error:not-found",
            "Page not found",
            _failed("http://example.com", "job-1", "error:not-found"),
            logging.ERROR,
            PERMANENT_ERROR_MESSAGES["error:not-found"],
        ),
        (
            "error:some-new-unseen-error",
            "A new error",
            _failed("http://example.com", "job-1", "error:some-new-unseen-error"),
            logging.ERROR,
            "An unrecoverable error occurred.",
        ),
        # A generic failure whose message names RecursionError is transient.
        (
            "error:job-failed",
            "encoding with 'idna' codec failed (RecursionError: maximum recursion depth exceeded)",
            REQUEUE,
            logging.WARNING,
            TRANSIENT_ERROR_MESSAGES["error:recursion-error"],
        ),
    ],
)
def test_poll_classifies_errors_and_explains_them(
    caplog, status_ext, api_message, expected_outcome, expected_log_level, expected_log_snippet
):
    row = {"status": "error", "job_id": "job-1", "status_ext": status_ext, "message": api_message}

    with caplog.at_level(logging.WARNING):
        outcomes = _poll_once([row], {"job-1": _pending("http://example.com")})

    assert outcomes == {"job-1": expected_outcome}
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == expected_log_level
    assert expected_log_snippet in caplog.records[0].message


def test_poll_fails_a_transient_error_once_retries_are_spent(caplog):
    row = {"status": "error", "job_id": "job-1", "status_ext": "error:service-unavailable"}
    url = "http://example.com"
    retries = {url: MAX_TRANSIENT_RETRIES}

    with caplog.at_level(logging.ERROR):
        outcomes = _poll_once([row], {"job-1": _pending(url)}, retries)

    assert outcomes == {"job-1": _failed(url, "job-1", "error:service-unavailable")}
    assert "Marking as a permanent failure" in caplog.text
    # Three retries plus the failed final attempt make four failures.
    assert f"transient error {MAX_TRANSIENT_RETRIES + 1} times" in caplog.text


def test_poll_times_out_a_job_pending_past_the_timeout(caplog):
    url = "http://stuck.com"
    pending_jobs = {"job-stuck": _pending(url, age=3600 + 60)}

    with caplog.at_level(logging.ERROR):
        outcomes = _poll_once(
            [{"status": "pending", "job_id": "job-stuck"}], pending_jobs, job_timeout_sec=3600
        )

    assert outcomes == {"job-stuck": _failed(url, "job-stuck", "timeout")}
    assert "timed out after being pending" in caplog.text


@pytest.mark.parametrize(
    "rows",
    [
        [{"status": "success", "job_id": "unknown-1", "timestamp": "20250115000000"}],
        [{"status": "error", "job_id": "unknown-2", "message": "Not found"}],
        [{"status": "success", "timestamp": "20250115000000"}],
        [None],
        [[]],
        ["pending"],
        [{"job_id": ["job"]}],
    ],
    ids=["unknown-success", "unknown-error", "missing-job-id", "null", "list", "string", "list-id"],
)
def test_poll_ignores_rows_that_name_no_pending_job(caplog, rows):
    good_row = {"status": "success", "job_id": "job", "timestamp": "20250101000000"}
    pending_jobs = {"job": _pending("http://a.com"), "other": _pending("http://b.com")}

    with caplog.at_level(logging.DEBUG):
        outcomes = _poll_once([*rows, good_row], pending_jobs)

    assert outcomes == {"job": _succeeded("http://a.com", "job")}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_poll_reports_a_failed_status_request_as_status_poll_error():
    client = mock.Mock()
    client.check_status_batch.side_effect = requests.exceptions.ConnectionError("network down")
    pending_jobs = {"job-1": _pending("http://a.com")}

    with pytest.raises(StatusPollError):
        _poll_pending_jobs(client, pending_jobs, {}, 3, 7200, poll_interval_sec=0)


# --- Orchestration: run_archive_workflow with a fake client ---


def test_settle_finishes_results_requeues_the_rest_and_keeps_pending_jobs():
    pending_jobs = {
        "job-a": _pending("http://a.com"),
        "job-b": _pending("http://b.com"),
        "job-c": _pending("http://c.com"),
    }
    outcomes = {
        "job-a": _succeeded("http://a.com", "job-a"),
        "job-b": REQUEUE,
    }
    urls_to_process = []
    results = []
    totals = _Totals()

    _settle(outcomes, pending_jobs, urls_to_process, results.append, totals)

    assert results == [_succeeded("http://a.com", "job-a")]
    assert urls_to_process == ["http://b.com"]
    assert list(pending_jobs) == ["job-c"]
    assert (totals.successes, totals.failures) == (1, 0)


def test_workflow_polling_delay_grows_and_stays_bounded(virtual_clock):
    polls_until_done = 12
    poll_times = []

    def check_status_batch(job_ids):
        poll_times.append(virtual_clock.now)
        status = "success" if len(poll_times) > polls_until_done else "pending"
        return [{"job_id": job_ids[0], "status": status, "timestamp": "20250101000000"}]

    client = mock.Mock()
    client.submit_capture.return_value = "job"
    client.check_status_batch.side_effect = check_status_batch

    assert run_archive_workflow(client, ["http://a.com"], 0, {}) == (1, 0)

    gaps = [round(later - earlier, 6) for earlier, later in itertools.pairwise(poll_times)]
    assert gaps == sorted(gaps), "Polling delays must not shrink while the job is pending"
    assert gaps[0] < gaps[-1]
    assert max(gaps) <= workflow.MAX_POLLING_WAIT + 1
    assert gaps[-1] >= workflow.MAX_POLLING_WAIT


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            {"status": "success", "timestamp": "20250101000000"},
            _succeeded("http://a.com", "job"),
        ),
        (
            {"status": "error", "status_ext": "error:not-found", "message": "404"},
            _failed("http://a.com", "job", "error:not-found"),
        ),
        (
            {"status": "error", "status_ext": "error:service-unavailable", "message": "Down"},
            _failed("http://a.com", "job", "error:service-unavailable"),
        ),
        ({"status": "pending"}, _failed("http://a.com", "job", "timeout")),
    ],
    ids=["success", "permanent-error", "transient-exhaustion", "timeout"],
)
def test_workflow_emits_one_result_per_url(virtual_clock, row, expected):
    client = mock.Mock()
    client.submit_capture.return_value = "job"
    client.check_status_batch.return_value = [{"job_id": "job", **row}]
    results = []

    totals = run_archive_workflow(client, ["http://a.com"], 0, {}, on_result=results.append)

    assert results == [expected]
    assert totals == ((1, 0) if expected.status == "success" else (0, 1))


def test_workflow_leaves_the_callers_url_list_unchanged(virtual_clock):
    client = mock.Mock()
    client.submit_capture.side_effect = ["job-a", "job-b"]
    client.check_status_batch.return_value = [
        {"job_id": "job-a", "status": "success", "timestamp": "20250101000000"},
        {"job_id": "job-b", "status": "success", "timestamp": "20250101000000"},
    ]
    urls = ["http://a.com", "http://b.com"]

    assert run_archive_workflow(client, urls, 0, {}) == (2, 0)
    assert urls == ["http://a.com", "http://b.com"]


def test_workflow_survives_a_transient_poll_failure(virtual_clock, caplog):
    client = mock.Mock()
    client.submit_capture.return_value = "job"
    client.check_status_batch.side_effect = [
        requests.exceptions.ConnectionError("blip"),
        [{"job_id": "job", "status": "success", "timestamp": "20250101000000"}],
    ]
    results = []

    with caplog.at_level(logging.WARNING):
        run_archive_workflow(client, ["http://a.com"], 0, {}, on_result=results.append)

    assert results == [_succeeded("http://a.com", "job")]
    assert "Poll request failed (1/" in caplog.text


def test_workflow_fails_pending_jobs_after_consecutive_poll_failures(virtual_clock, caplog):
    client = mock.Mock()
    client.submit_capture.return_value = "job"
    client.check_status_batch.side_effect = requests.exceptions.ConnectionError("down")
    results = []

    with caplog.at_level(logging.ERROR):
        totals = run_archive_workflow(client, ["http://a.com"], 0, {}, on_result=results.append)

    assert results == [_failed("http://a.com", "job", "poll_failure")]
    assert totals == (0, 1)
    assert client.check_status_batch.call_count == MAX_CONSECUTIVE_POLL_FAILURES
    assert f"Polling failed {MAX_CONSECUTIVE_POLL_FAILURES} consecutive times" in caplog.text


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

    results = []

    run_archive_workflow(mock_client, ["http://retry-me.com"], 0, {}, on_result=results.append)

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
def test_poll_times_out_job_omitted_from_batch(batch_statuses):
    url = "https://example.com"

    outcomes = _poll_once(batch_statuses, {"job": _pending(url, age=60)}, job_timeout_sec=30)

    assert outcomes == {"job": _failed(url, "job", "timeout")}


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            {"status": "success", "timestamp": "20250101000000"},
            _succeeded("https://example.com", "job"),
        ),
        ({"status": "error", "status_ext": "error:job-failed"}, REQUEUE),
    ],
    ids=["success", "transient-error"],
)
def test_status_in_the_batch_wins_over_the_timeout(row, expected):
    pending_jobs = {"job": _pending("https://example.com", age=60)}

    outcomes = _poll_once([{"job_id": "job", **row}], pending_jobs, job_timeout_sec=30)

    assert outcomes == {"job": expected}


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
def test_non_string_error_message_preserves_error_code(message):
    row = {"job_id": "job", "status": "error", "status_ext": "error:not-found", "message": message}
    url = "https://example.com"

    outcomes = _poll_once([row], {"job": _pending(url)})

    assert outcomes == {"job": _failed(url, "job", "error:not-found")}


@pytest.mark.parametrize(
    "status_ext_field",
    [
        {},
        {"status_ext": None},
        {"status_ext": []},
        {"status_ext": {"detail": "x"}},
        {"status_ext": 42},
        {"status_ext": False},
    ],
    ids=["absent", "null", "list", "object", "int", "false"],
)
def test_error_without_a_usable_status_ext_reports_unknown_error(status_ext_field):
    """Absent, null and non-string codes all mean SPN2 gave no usable code."""
    row = {"job_id": "job", "status": "error", "message": "no code given", **status_ext_field}
    url = "https://example.com"

    outcomes = _poll_once([row], {"job": _pending(url)})

    assert outcomes == {"job": _failed(url, "job", "error:unknown")}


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
def test_daily_bandwidth_limits_fail_with_a_specific_message(caplog, status_ext):
    """The SPN2 doc lists these quota codes; retrying within a run cannot help."""
    row = {"job_id": "job", "status": "error", "status_ext": status_ext, "message": "limit"}

    with caplog.at_level(logging.ERROR):
        outcomes = _poll_once([row], {"job": _pending("http://a.com")})

    assert outcomes == {"job": _failed("http://a.com", "job", status_ext)}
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
def test_success_without_usable_timestamp_links_to_newest_capture(timestamp_field):
    """SPN2 reported success, so the URL is archived; only the capture time is unknown."""
    url = "https://example.com/page"

    outcomes = _poll_once(
        [{"job_id": "job", "status": "success", **timestamp_field}], {"job": _pending(url)}
    )

    assert outcomes == {
        "job": ArchiveResult(url, "success", f"https://web.archive.org/web/{url}", None, "job")
    }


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


def test_stale_success_with_an_earlier_capture_keeps_the_job_pending(stale_checks_on):
    """kaon, 2026-11-17: a 16:59 resubmit instantly reported the 14:27 capture."""
    submitted_at = time.time()
    earlier = _utc_stamp(submitted_at - 3 * 3600)
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": submitted_at}}

    outcomes = _poll_once(
        [{"job_id": "job", "status": "success", "timestamp": earlier}],
        pending_jobs,
        job_timeout_sec=3600,
    )

    assert outcomes == {}
    assert pending_jobs["job"]["earlier_archive_url"] == (
        f"https://web.archive.org/web/{earlier}/{url}"
    )


def test_stale_success_then_fresh_success_reports_the_fresh_capture(virtual_clock, stale_checks_on):
    virtual_clock.now = 1_800_000_000.0
    earlier = _utc_stamp(virtual_clock.now - 3 * 3600)
    fresh = _utc_stamp(virtual_clock.now + 20)
    client = mock.Mock()
    client.submit_capture.return_value = "job"
    client.check_status_batch.side_effect = [
        [{"job_id": "job", "status": "success", "timestamp": earlier}],
        [{"job_id": "job", "status": "pending"}],
        [{"job_id": "job", "status": "success", "timestamp": fresh}],
    ]
    url = "https://example.com/page"
    results = []

    run_archive_workflow(client, [url], 0, {}, on_result=results.append)

    assert results == [_succeeded(url, "job", fresh)]


def test_stale_success_that_never_refreshes_reports_the_earlier_capture_at_timeout(
    stale_checks_on,
):
    """The page is archived even if SPN2 never reports a new result."""
    submitted_at = time.time() - 4000
    earlier = _utc_stamp(submitted_at - 3 * 3600)
    url = "https://example.com/page"
    pending_jobs = {"job": {"url": url, "submitted_at": submitted_at}}

    outcomes = _poll_once(
        [{"job_id": "job", "status": "success", "timestamp": earlier}],
        pending_jobs,
        job_timeout_sec=3600,
    )

    assert outcomes == {"job": _succeeded(url, "job", earlier)}


def test_capture_within_clock_skew_of_the_submit_is_fresh(stale_checks_on):
    submitted_at = time.time()
    slightly_early = _utc_stamp(submitted_at - 30)
    url = "https://example.com"

    outcomes = _poll_once(
        [{"job_id": "job", "status": "success", "timestamp": slightly_early}],
        {"job": {"url": url, "submitted_at": submitted_at}},
        job_timeout_sec=3600,
    )

    assert outcomes == {"job": _succeeded(url, "job", slightly_early)}


@pytest.mark.parametrize("status_ext", ["error:job-failed", "error:not-found"])
def test_stale_error_right_after_submit_is_ignored(stale_checks_on, status_ext):
    """kaon, 2026-11-17: a 14:27:00 resubmit reported the 10:52 error in the same second."""
    row = {"job_id": "job", "status": "error", "status_ext": status_ext, "message": "old"}
    retries = {}

    outcomes = _poll_once([row], {"job": _pending("https://example.com")}, retries)

    assert outcomes == {}
    assert retries == {}


def test_error_after_the_stale_window_is_handled(stale_checks_on):
    row = {"job_id": "job", "status": "error", "status_ext": "error:job-failed", "message": "new"}

    outcomes = _poll_once([row], {"job": _pending("https://example.com", age=30)})

    assert outcomes == {"job": REQUEUE}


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


# --- Submission exhaustion ---


def _raising(make_error):
    def submit_capture(*args, **kwargs):
        raise make_error()

    return submit_capture


# Each value configures client.submit_capture to fail one way.
SUBMISSION_FAILURES = {
    "rate-limited": {"side_effect": _raising(lambda: _http_error(429, {"Retry-After": "7200"}))},
    "server-error": {"side_effect": _raising(lambda: _http_error(503))},
    "connection-error": {
        "side_effect": _raising(lambda: requests.exceptions.ConnectionError("down"))
    },
    "missing-job-id": {"return_value": None},
    "job-id-of-an-active-job": {"return_value": "job-active"},
}


@pytest.mark.parametrize("failure", SUBMISSION_FAILURES.values(), ids=SUBMISSION_FAILURES.keys())
def test_last_failed_submission_reports_submit_failed_at_once(virtual_clock, failure):
    client = mock.Mock()
    client.submit_capture.configure_mock(**failure)
    pending_jobs = {"job-active": {"url": "http://other.com", "submitted_at": 0.0}}
    urls = ["http://doomed.com"]
    attempts = {}
    cooldown = workflow.SubmissionCooldown()

    results = [
        _submit_next_url(urls, client, pending_jobs, 0, attempts, {}, cooldown=cooldown)
        for _ in range(workflow.MAX_SUBMISSION_ATTEMPTS)
    ]

    assert results[:-1] == [None] * (workflow.MAX_SUBMISSION_ATTEMPTS - 1)
    assert results[-1] == ArchiveResult("http://doomed.com", "failed", None, "submit_failed", None)
    assert client.submit_capture.call_count == workflow.MAX_SUBMISSION_ATTEMPTS
    assert urls == []
    assert attempts == {}
    assert list(pending_jobs) == ["job-active"]


def test_last_rate_limited_submission_still_pauses_other_urls(virtual_clock):
    client = mock.Mock()
    client.submit_capture.side_effect = _http_error(429, {"Retry-After": "7200"})
    cooldown = workflow.SubmissionCooldown()
    attempts = {"http://doomed.com": workflow.MAX_SUBMISSION_ATTEMPTS - 1}

    result = _submit_next_url(["http://doomed.com"], client, {}, 0, attempts, {}, cooldown=cooldown)

    assert result is not None and result.error_code == "submit_failed"
    assert cooldown.until == virtual_clock.now + 7200


def test_repeated_rate_limits_fail_the_url_at_its_last_submission(virtual_clock, busy_loop_guard):
    """Three 429s with Retry-After 7200: the failure comes at 4 h, not after a third pause."""
    client = mock.Mock()
    submitted_at = []

    def submit_capture(url, rate_limit_wait, api_params):
        submitted_at.append(virtual_clock.now)
        raise _http_error(429, {"Retry-After": "7200"})

    client.submit_capture.side_effect = submit_capture
    finished_at = []

    totals = run_archive_workflow(
        client,
        ["http://doomed.com"],
        0,
        {},
        on_result=lambda _: finished_at.append(virtual_clock.now),
    )

    assert totals == (0, 1)
    assert submitted_at == [0, 7200, 14400]
    assert finished_at == [14400]


# --- Interactions: rate limiting, retries, capacity and timeouts in one run ---


class _MixedClient:
    """Scripted SPN2 client on the virtual clock; each URL exercises one path.

    Every job is pending for its first 30 s, then:

    ok:       succeeds.
    flaky:    first job fails with a transient error; the resubmission succeeds.
    stuck:    stays pending until the workflow times it out.
    limited:  first submission gets HTTP 429 with Retry-After; then succeeds.
    gone:     fails with a permanent error.
    refused:  every submission gets HTTP 503.
    """

    RETRY_AFTER = 600

    def __init__(self, clock):
        self.clock = clock
        self.submissions = []  # (url, time)
        self.accepted_at = {}
        self.attempts = {}
        self.largest_batch = 0

    def submit_capture(self, url, rate_limit_wait, api_params):
        self.submissions.append((url, self.clock.now))
        name = url.removeprefix("https://").removesuffix(".com")
        if name == "refused":
            raise _http_error(503)
        if name == "limited" and len(self.submissions_of(url)) == 1:
            raise _http_error(429, {"Retry-After": str(self.RETRY_AFTER)})
        self.accepted_at[url] = self.clock.now
        self.attempts[url] = self.attempts.get(url, 0) + 1
        return f"job-{name}"

    def submissions_of(self, url):
        return [at for submitted, at in self.submissions if submitted == url]

    def check_status_batch(self, job_ids):
        self.largest_batch = max(self.largest_batch, len(job_ids))
        return [self._row(job_id) for job_id in job_ids]

    def _row(self, job_id):
        name = job_id.removeprefix("job-")
        url = f"https://{name}.com"
        age = self.clock.now - self.accepted_at[url]
        success = {"job_id": job_id, "status": "success", "timestamp": "20261215000000"}
        pending = {"job_id": job_id, "status": "pending"}
        if name == "stuck" or age < 30:
            return pending
        if name == "gone":
            return {"job_id": job_id, "status": "error", "status_ext": "error:not-found"}
        if name == "flaky" and self.attempts[url] == 1:
            return {"job_id": job_id, "status": "error", "status_ext": "error:service-unavailable"}
        return success


@mock.patch("wayback_machine_archiver.workflow.MAX_PENDING_JOBS", 3)
def test_mixed_run_reports_every_url_once_with_its_own_outcome(virtual_clock, busy_loop_guard):
    names = ["stuck", "ok", "limited", "flaky", "gone", "refused"]
    urls = [f"https://{name}.com" for name in names]
    client = _MixedClient(virtual_clock)
    finished_at = {}
    results = []

    def record(result):
        finished_at[result.url] = virtual_clock.now
        results.append(result)

    totals = run_archive_workflow(client, urls, 0, {}, on_result=record)

    outcomes = {r.url.removeprefix("https://").removesuffix(".com"): r.error_code for r in results}
    assert len(results) == len(urls)
    assert outcomes == {
        "stuck": "timeout",
        "limited": None,
        "ok": None,
        "flaky": None,
        "gone": "error:not-found",
        "refused": "submit_failed",
    }
    assert totals == (3, 3)

    # The pending-job limit holds while one slot is tied up by the stuck job.
    assert client.largest_batch == 3

    # No submission before Retry-After; a job already pending finished meanwhile.
    rate_limited_at, resubmitted_at = client.submissions_of("https://limited.com")
    cooldown_end = rate_limited_at + _MixedClient.RETRY_AFTER
    assert resubmitted_at >= cooldown_end
    assert not [at for _, at in client.submissions if rate_limited_at < at < cooldown_end]
    assert finished_at["https://ok.com"] < cooldown_end

    # The stuck job times out on its own clock, not on the run's.
    stuck_accepted_at = client.submissions_of("https://stuck.com")[0]
    assert finished_at["https://stuck.com"] >= stuck_accepted_at + workflow.JOB_TIMEOUT_SEC

    assert len(client.submissions_of("https://refused.com")) == workflow.MAX_SUBMISSION_ATTEMPTS
    assert len(client.submissions_of("https://flaky.com")) == 2
