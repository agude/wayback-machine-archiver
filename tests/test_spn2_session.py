"""The SPN2 session's real HTTP adapters, exercised against a loopback server.

A mock that replaces the adapter cannot see urllib3 retrying underneath the
workflow, so these tests send real requests through the configured session.
"""

import json
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from wayback_machine_archiver.archiver import _create_spn2_session, main
from wayback_machine_archiver.clients import SPN2Client

# The workflow's default number of submission attempts per URL.
SUBMISSION_ATTEMPTS = 3

# Each handler returns (status code, headers, JSON body) for one request.
Responder = Callable[[int], tuple[int, dict[str, str], object]]


class LoopbackSPN2:
    """A minimal SPN2 stand-in that scripts responses per endpoint and call."""

    def __init__(self, save: Responder, status: Responder) -> None:
        self.responders = {"/save": save, "/save/status": status}
        self.request_counts = {"/save": 0, "/save/status": 0}

    def handle(self, path: str) -> tuple[int, dict[str, str], object]:
        self.request_counts[path] += 1
        return self.responders[path](self.request_counts[path])


@pytest.fixture
def no_sleep(monkeypatch) -> None:
    """Skip workflow pauses and urllib3 backoff; they share time.sleep."""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


@pytest.fixture
def serve(monkeypatch) -> Iterator[Callable[[Responder, Responder], LoopbackSPN2]]:
    servers: list[ThreadingHTTPServer] = []

    def start(save: Responder, status: Responder) -> LoopbackSPN2:
        backend = LoopbackSPN2(save, status)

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


def test_rate_limited_submissions_are_sent_once_per_attempt(serve, no_sleep, monkeypatch):
    """urllib3 retries a 429 with Retry-After; that multiplied POST /save before."""

    def save(_call: int) -> tuple[int, dict[str, str], object]:
        return 429, {"Retry-After": "1"}, {"message": "Too many requests"}

    backend = serve(save, lambda _call: (200, {}, []))
    monkeypatch.setenv("INTERNET_ARCHIVE_ACCESS_KEY", "a")
    monkeypatch.setenv("INTERNET_ARCHIVE_SECRET_KEY", "s")
    monkeypatch.setattr(sys, "argv", ["archiver", "--rate-limit-wait", "0", "https://example.com/"])

    with pytest.raises(SystemExit):
        main()

    assert backend.request_counts["/save"] == SUBMISSION_ATTEMPTS


def test_one_status_call_survives_a_503(serve, no_sleep):
    """Status polls keep the adapter's retries despite the no-retry /save mount."""
    row = {"job_id": "spn2-loopback", "status": "success"}

    def status(call: int) -> tuple[int, dict[str, str], object]:
        if call == 1:
            return 503, {}, {"message": "Service Unavailable"}
        return 200, {}, [row]

    backend = serve(lambda _call: (200, {}, {"job_id": "spn2-loopback"}), status)
    client = SPN2Client(session=_create_spn2_session(), access_key="a", secret_key="s")

    assert client.check_status_batch(["spn2-loopback"]) == [row]
    assert backend.request_counts["/save/status"] == 2
