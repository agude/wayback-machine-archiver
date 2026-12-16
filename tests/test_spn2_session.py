"""The SPN2 session's real HTTP adapters, exercised against a loopback server.

A mock that replaces the adapter cannot see urllib3 retrying underneath the
workflow, so these tests send real requests through the configured session.
"""

import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import urllib3.util.retry

from wayback_machine_archiver import __version__, workflow
from wayback_machine_archiver.archiver import USER_AGENT, _create_spn2_session
from wayback_machine_archiver.clients import SPN2Client
from wayback_machine_archiver.workflow import RATE_LIMITED_COOLDOWN_SEC, run_archive_workflow

JOB_ID = "spn2-loopback"
CAPTURE_TIMESTAMP = "20261215000000"

# Each handler returns (status code, headers, JSON body) for one request.
Responder = Callable[[int], tuple[int, dict[str, str], object]]


class LoopbackSPN2:
    """A minimal SPN2 stand-in that scripts responses per endpoint and call."""

    def __init__(self, save: Responder, status: Responder, clock) -> None:
        self.responders = {"/save": save, "/save/status": status}
        self.clock = clock
        self.requests: dict[str, list[float]] = {"/save": [], "/save/status": []}

    def handle(self, path: str) -> tuple[int, dict[str, str], object]:
        self.requests[path].append(self.clock.now)
        return self.responders[path](len(self.requests[path]))


@pytest.fixture
def no_stale_window(monkeypatch):
    """The loopback status reply arrives in the instant of the submit."""
    monkeypatch.setattr(workflow, "STALE_STATUS_WINDOW_SEC", 0)
    monkeypatch.setattr(workflow, "CLOCK_SKEW_TOLERANCE_SEC", float("inf"))


@pytest.fixture
def http_retry_sleeps(monkeypatch, virtual_clock) -> list[float]:
    """Advance the virtual clock for urllib3 backoff instead of sleeping."""
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        virtual_clock.now += seconds

    monkeypatch.setattr(urllib3.util.retry.time, "sleep", sleep)
    return sleeps


@pytest.fixture
def serve(monkeypatch, virtual_clock) -> Iterator[Callable[..., LoopbackSPN2]]:
    servers: list[ThreadingHTTPServer] = []

    def start(save: Responder, status: Responder) -> LoopbackSPN2:
        backend = LoopbackSPN2(save, status, virtual_clock)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                code, headers, body = backend.handle(self.path)
                payload = json.dumps(body).encode()
                self.send_response(code)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(SPN2Client, "SAVE_URL", f"{base}/save")
        monkeypatch.setattr(SPN2Client, "STATUS_URL", f"{base}/save/status")
        return backend

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _success_rows(_call: int) -> tuple[int, dict[str, str], object]:
    row = {"job_id": JOB_ID, "status": "success", "timestamp": CAPTURE_TIMESTAMP}
    return 200, {}, [row]


def _run(urls: list[str]) -> tuple[int, int]:
    client = SPN2Client(session=_create_spn2_session(), access_key="a", secret_key="s")
    return run_archive_workflow(client, urls, 0, {})


def test_session_identifies_itself():
    """A python-requests User-Agent got the host flagged as a bot."""
    session = _create_spn2_session()

    assert session.headers["User-Agent"] == USER_AGENT
    assert USER_AGENT.startswith(f"wayback-machine-archiver/{__version__} ")


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [
        (None, RATE_LIMITED_COOLDOWN_SEC),
        (str(2 * RATE_LIMITED_COOLDOWN_SEC), 2 * RATE_LIMITED_COOLDOWN_SEC),
    ],
    ids=["no-header", "longer-retry-after"],
)
def test_rate_limited_submission_is_sent_once_then_retried_by_the_workflow(
    retry_after, expected_delay, serve, virtual_clock, http_retry_sleeps, no_stale_window
):
    def save(call: int) -> tuple[int, dict[str, str], object]:
        if call == 1:
            headers = {"Retry-After": retry_after} if retry_after else {}
            return 429, headers, {"message": "Too many requests"}
        return 200, {}, {"job_id": JOB_ID}

    backend = serve(save, _success_rows)

    assert _run(["https://example.com/"]) == (1, 0)

    first_save, second_save = backend.requests["/save"]
    assert http_retry_sleeps == []
    assert second_save - first_save == expected_delay


def test_one_status_call_survives_a_503(serve, http_retry_sleeps):
    """The adapter retries the poll; the workflow's own poll retry is not involved."""

    def status(call: int) -> tuple[int, dict[str, str], object]:
        if call == 1:
            return 503, {}, {"message": "Service Unavailable"}
        return _success_rows(call)

    backend = serve(lambda _call: (200, {}, {"job_id": JOB_ID}), status)
    client = SPN2Client(session=_create_spn2_session(), access_key="a", secret_key="s")

    assert client.check_status_batch([JOB_ID]) == _success_rows(2)[2]
    assert len(backend.requests["/save/status"]) == 2
