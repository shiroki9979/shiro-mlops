"""Fetch one source: retry until a response passes its format check, saving every HTTP 200.

Logs and exceptions name the source, the attempt and an outcome (an HTTP status or an
exception type) only: never the key, a URL carrying it, a redirect target or response content.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from shiro_mlops.raw_responses.destinations import Destination
from shiro_mlops.raw_responses.formats import matches_format
from shiro_mlops.raw_responses.http import Response, Transport
from shiro_mlops.raw_responses.objects import FormatCheck, Origin, build_object
from shiro_mlops.raw_responses.sources import Source

CWA_API_KEY_PARAM = "Authorization"
logger = logging.getLogger(__name__)


class FetchFailedError(Exception):
    """No attempt got a response that passed the format check."""


@dataclass(frozen=True)
class FetchResult:
    """The objects one run wrote, in order; the last passed the format check."""

    source: str
    keys: tuple[str, ...]


@dataclass(frozen=True)
class _Received:
    body: bytes
    fetched_at: datetime


def utc_now() -> datetime:
    """The current time in UTC, to the microsecond."""
    return datetime.now(UTC)


def fetch_source(
    source: Source,
    *,
    destination: Destination,
    origin: Origin,
    code_version: str,
    transport: Transport,
    api_key: str | None,
    clock: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> FetchResult:
    """Fetch ``source`` up to ``source.max_attempts`` times, waiting the listed seconds between.

    Every HTTP 200 is written to ``destination``, mismatched ones included; the run ends at the
    first response that passes the format check. Raises ``FetchFailedError`` when none does,
    and lets a write failure (``ObjectExistsError`` among them) end the run.
    """
    if source.requires_cwa_api_key and not api_key:
        raise ValueError(f"{source.id} needs the CWA API key, and none was given")
    keys: list[str] = []
    outcome = "not attempted"
    for attempt in range(1, source.max_attempts + 1):
        if attempt > 1:
            sleep(source.retry_wait_seconds[attempt - 2])
        received = _attempt(source, transport, api_key, clock)
        progress = f"{source.id} attempt {attempt}/{source.max_attempts}"
        if isinstance(received, str):
            outcome = received
            logger.warning("%s failed: %s", progress, outcome)
            continue
        check = (
            FormatCheck.MATCH
            if matches_format(source.format, received.body)
            else FormatCheck.MISMATCH
        )
        obj = build_object(source, received.fetched_at, received.body, check, origin, code_version)
        destination.put(obj)
        keys.append(obj.key)
        logger.info("%s saved %s (format check: %s)", progress, obj.key, check.value)
        if check is FormatCheck.MATCH:
            return FetchResult(source=source.id, keys=tuple(keys))
        outcome = f"HTTP 200 that is not {source.format.value}"
    raise FetchFailedError(
        f"{source.id}: no response passed the {source.format.value} check in "
        f"{source.max_attempts} attempts; last outcome: {outcome}"
    )


def _attempt(
    source: Source,
    transport: Transport,
    api_key: str | None,
    clock: Callable[[], datetime],
) -> _Received | str:
    """One attempt: the received 200 response, or a loggable reason it failed."""
    params = {CWA_API_KEY_PARAM: api_key} if source.requires_cwa_api_key and api_key else {}
    try:
        response = transport.get(source.url, params=params, timeout=source.request_timeout_seconds)
        if source.redirect_host is not None:
            if response.status != 302:
                return f"HTTP {response.status} from the file API, expected 302"
            location = _approved_download(response, source.redirect_host)
            if location is None:
                return "file API redirect is not to the approved HTTPS storage host"
            assert source.download_timeout_seconds is not None, (
                "load_sources pairs it with redirect_host"
            )
            response = transport.get(location, params={}, timeout=source.download_timeout_seconds)
    # WHY-NOT(Exception): every failure of one attempt is retried rather than raised, and only
    # its type is reported, because exception messages can carry the URL with the key in it.
    except Exception as error:
        return type(error).__name__
    fetched_at = clock()
    if response.status != 200:
        return f"HTTP {response.status}"
    return _Received(body=response.body, fetched_at=fetched_at)


def _approved_download(redirect: Response, host: str) -> str | None:
    """The redirect target if it is plain HTTPS on ``host``; the key is never sent there."""
    location = redirect.headers.get("location")
    if location is None:
        return None
    target = urlsplit(location)
    try:
        port = target.port
    except ValueError:
        return None
    if (
        target.scheme != "https"
        or target.hostname != host
        or port not in (None, 443)
        or "@" in target.netloc
        or target.query
        or target.fragment
    ):
        return None
    return location
