"""Fetch time (抓取時刻): the instant a source's response was received, in Taiwan-local time.

Not an ``as_of``: it dates one response, so every retry in a run has its own.
"""

from datetime import datetime
from typing import Protocol, TypeVar

from shiro_mlops.core.datetime_utils import taiwan_now

PayloadT = TypeVar("PayloadT", covariant=True)


class PayloadSource(Protocol[PayloadT]):
    """A Taipower source port: fetches one raw payload and leaves parsing to its module."""

    def fetch_payload(self) -> PayloadT:
        """Return the payload exactly as the source published it."""
        ...


def fetch_with_receipt_time(source: PayloadSource[PayloadT]) -> tuple[PayloadT, datetime]:
    """Fetch one payload and the instant its response had been received."""
    payload = source.fetch_payload()
    return payload, taiwan_now()
