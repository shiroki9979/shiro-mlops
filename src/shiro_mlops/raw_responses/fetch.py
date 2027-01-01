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
from shiro_mlops.raw_responses.objects import FormatCheck, Provenance, build_object
from shiro_mlops.raw_responses.sources import Source

CWA_API_KEY_PARAM = "Authorization"
logger = logging.getLogger(__name__)


class FetchFailedError(Exception):
    """No attempt got a response that passed the format check."""


class MissingApiKeyError(ValueError):
    """A source that needs the CWA API key was given none; nothing was requested."""


def utc_now() -> datetime:
    """The current time in UTC, to the microsecond."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class FetchRuntime:
    """How a run reaches the source and passes time: the transport, the clock and the sleep."""

    transport: Transport
    clock: Callable[[], datetime] = utc_now
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class FetchResult:
    """The objects one run wrote, in order; the last passed the format check.

    ``fetched_at`` is when that last response had fully arrived.
    """

    source: str
    keys: tuple[str, ...]
    fetched_at: datetime


@dataclass(frozen=True)
class _Received:
    body: bytes
    fetched_at: datetime


@dataclass(frozen=True)
class _Failed:
    """An attempt that got no HTTP 200; ``reason`` is safe to log."""

    reason: str


def fetch_source(
    source: Source,
    *,
    destination: Destination,
    provenance: Provenance,
    runtime: FetchRuntime,
    api_key: str | None,
) -> FetchResult:
    """Fetch ``source`` up to ``source.max_attempts`` times, waiting the listed seconds between.

    Every HTTP 200 is written to ``destination``, mismatched ones included; the run ends at the
    first response that passes the format check. Raises ``MissingApiKeyError`` before any request
    when the source needs the CWA key and ``api_key`` is empty, ``FetchFailedError`` when no
    response passes, and lets a write failure (``ObjectExistsError`` among them) end the run.
    ``api_key`` is sent only to sources that need it.
    """
    params = _key_params(source, api_key)
    keys: list[str] = []
    outcome = "not attempted"
    for attempt in range(1, source.max_attempts + 1):
        if attempt > 1:
            runtime.sleep(source.retry_wait_seconds[attempt - 2])
        received = _attempt(source, params, runtime)
        progress = f"{source.id} attempt {attempt}/{source.max_attempts}"
        if isinstance(received, _Failed):
            outcome = received.reason
            logger.warning("%s failed: %s", progress, outcome)
            continue
        check = (
            FormatCheck.MATCH
            if matches_format(source.format, received.body)
            else FormatCheck.MISMATCH
        )
        obj = build_object(source, received.fetched_at, received.body, check, provenance)
        destination.put(obj)
        keys.append(obj.key)
        logger.info("%s saved %s (format check: %s)", progress, obj.key, check.value)
        if check is FormatCheck.MATCH:
            return FetchResult(source=source.id, keys=tuple(keys), fetched_at=received.fetched_at)
        outcome = f"HTTP 200 that is not {source.format.value}"
    raise FetchFailedError(
        f"{source.id}: no response passed the {source.format.value} check in "
        f"{source.max_attempts} attempts; last outcome: {outcome}"
    )


def _key_params(source: Source, api_key: str | None) -> dict[str, str]:
    """The query parameters carrying the key: none unless the source needs it."""
    if not source.requires_cwa_api_key:
        return {}
    if not api_key:
        raise MissingApiKeyError(f"{source.id} needs the CWA API key, and none was given")
    return {CWA_API_KEY_PARAM: api_key}


def _attempt(source: Source, params: dict[str, str], runtime: FetchRuntime) -> _Received | _Failed:
    """One attempt: the received 200 response, or why there was none."""
    try:
        response = runtime.transport.get(
            source.url, params=params, timeout=source.request_timeout_seconds
        )
        if source.redirect_host is not None:
            if response.status != 302:
                return _Failed(f"HTTP {response.status} from the file API, expected 302")
            location = _approved_download(response, source.redirect_host)
            if location is None:
                return _Failed("file API redirect is not to the approved HTTPS storage host")
            assert source.download_timeout_seconds is not None, (
                "load_sources pairs it with redirect_host"
            )
            response = runtime.transport.get(
                location, params={}, timeout=source.download_timeout_seconds
            )
    # WHY-NOT(Exception): every failure of one attempt is retried rather than raised, and only
    # its type is reported, because exception messages can carry the URL with the key in it.
    except Exception as error:
        return _Failed(type(error).__name__)
    fetched_at = runtime.clock()
    if response.status != 200:
        return _Failed(f"HTTP {response.status}")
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
