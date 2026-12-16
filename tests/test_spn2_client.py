import urllib.parse

import pytest
import requests
from requests.adapters import HTTPAdapter

from wayback_machine_archiver.clients import BATCH_STATUS_CHUNK_SIZE, SPN2Client


@pytest.fixture
def session():
    session = requests.Session()
    session.mount("https://", HTTPAdapter())
    session.mount("http://", HTTPAdapter())
    return session


@pytest.mark.parametrize(
    "api_params",
    [
        (None),
        ({"capture_outlinks": "1", "js_behavior_timeout": 0}),
        ({"capture_screenshot": "1", "force_get": "1"}),
    ],
)
def test_spn2_client_submit_capture(requests_mock, session, api_params):
    """
    Verify that submit_capture sends a correct POST request, including optional
    API parameters, and returns the job_id.
    """
    access_key = "test-access"
    secret_key = "test-secret"
    url_to_archive = "https://example.com"
    expected_job_id = "c4b1-4f2a-ac04-1d1225e98695"

    requests_mock.post(SPN2Client.SAVE_URL, json={"job_id": expected_job_id}, status_code=200)

    client = SPN2Client(session=session, access_key=access_key, secret_key=secret_key)
    job_id = client.submit_capture(url_to_archive, rate_limit_wait=0, api_params=api_params)

    # Assertions
    assert job_id == expected_job_id
    history = requests_mock.request_history
    assert len(history) == 1
    request = history[0]
    assert request.method == "POST"
    assert request.url == SPN2Client.SAVE_URL
    assert f"LOW {access_key}:{secret_key}" == request.headers["Authorization"]

    expected_fields = {"url": [url_to_archive]}
    for name, value in (api_params or {}).items():
        expected_fields[name] = [str(value)]
    assert urllib.parse.parse_qs(request.text, keep_blank_values=True) == expected_fields


def test_check_status_batch_chunks_large_requests(requests_mock, session):
    """
    Verify that check_status_batch sends the job IDs in order, in chunks of at
    most BATCH_STATUS_CHUNK_SIZE, and returns every chunk's rows in order.
    """
    num_jobs = 2 * BATCH_STATUS_CHUNK_SIZE + 3
    job_ids = [f"job-{i}" for i in range(num_jobs)]

    def echo_rows(request, context):
        chunk = urllib.parse.parse_qs(request.text)["job_ids"][0].split(",")
        return [{"job_id": job_id, "status": "pending"} for job_id in chunk]

    status = requests_mock.post(SPN2Client.STATUS_URL, json=echo_rows)

    client = SPN2Client(session=session, access_key="test-access", secret_key="test-secret")
    results = client.check_status_batch(job_ids)

    chunks = [
        urllib.parse.parse_qs(request.text)["job_ids"][0].split(",")
        for request in status.request_history
    ]
    assert all(len(chunk) <= BATCH_STATUS_CHUNK_SIZE for chunk in chunks)
    assert [job_id for chunk in chunks for job_id in chunk] == job_ids
    assert [row["job_id"] for row in results] == job_ids
