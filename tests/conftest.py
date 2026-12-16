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
