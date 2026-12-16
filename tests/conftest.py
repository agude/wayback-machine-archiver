import sys
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from wayback_machine_archiver import clients, workflow


@dataclass
class VirtualClock:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def virtual_clock(monkeypatch: pytest.MonkeyPatch) -> VirtualClock:
    """Replace time.time and time.sleep in the workflow and client modules."""
    clock = VirtualClock()
    virtual_time = SimpleNamespace(time=clock.time, sleep=clock.sleep)
    monkeypatch.setattr(workflow, "time", virtual_time)
    monkeypatch.setattr(clients, "time", virtual_time)
    return clock


DUMMY_CREDENTIALS = "dummy_key"
CREDENTIAL_ENV_VARS = ("INTERNET_ARCHIVE_ACCESS_KEY", "INTERNET_ARCHIVE_SECRET_KEY")


@pytest.fixture
def cli_args(monkeypatch):
    """Set sys.argv for a main() call."""

    def _set(args):
        monkeypatch.setattr(sys, "argv", args)

    return _set


@pytest.fixture
def mock_credentials(monkeypatch) -> str:
    """Supply dummy Internet Archive keys; returns the value used for both."""
    monkeypatch.setattr(
        "wayback_machine_archiver.archiver.os.getenv",
        lambda key, default=None: DUMMY_CREDENTIALS if key in CREDENTIAL_ENV_VARS else default,
    )
    return DUMMY_CREDENTIALS


@pytest.fixture
def mock_no_credentials(monkeypatch):
    """Report both Internet Archive keys as missing."""
    monkeypatch.setattr(
        "wayback_machine_archiver.archiver.os.getenv",
        lambda key, default=None: default,
    )
