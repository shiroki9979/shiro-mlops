"""Offline stand-ins for the raw-response fetcher's transport, clock and sleep.

Kept free of the platform's dependencies so the subpackage tests also run without them.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from shiro_mlops.raw_responses.http import Response


class FakeClock:
    """A clock that moves only when a fake request takes time."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Call:
    """One request the fake transport received."""

    url: str
    params: Mapping[str, str]
    timeout: float


@dataclass
class FakeTransport:
    """Answers each request with the next scripted reply, advancing the clock by its delay."""

    clock: FakeClock
    replies: list[Response | Exception]
    delay: timedelta = timedelta(seconds=0)
    calls: list[Call] = field(default_factory=list)

    def get(self, url: str, *, params: Mapping[str, str], timeout: float) -> Response:
        self.calls.append(Call(url, dict(params), timeout))
        self.clock.now += self.delay
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@dataclass
class Sleeps:
    """Records each wait instead of waiting."""

    waits: list[float] = field(default_factory=list)

    def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def ok(body: bytes) -> Response:
    return Response(status=200, headers={}, body=body)


def status(code: int, body: bytes = b"") -> Response:
    return Response(status=code, headers={}, body=body)


def redirect(location: str) -> Response:
    return Response(status=302, headers={"location": location}, body=b"")
