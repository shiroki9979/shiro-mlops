"""Send one message through a Discord webhook, and raise unless Discord stored it.

A webhook URL is a credential: anyone holding it can post. Logs and exceptions name the attempt
and an outcome (an HTTP status or an exception type) only, never the URL or any part of it.
"""

import json
import logging
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.client import HTTPMessage
from typing import IO, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit

from shiro_mlops import __version__

PROJECT_URL = "https://github.com/shiroki9979/shiro-mlops"
USER_AGENT = f"DiscordBot ({PROJECT_URL}, {__version__})"
CONTENT_LIMIT = 2000
# SYNC(infra/terraform/data/notifications.tf, docs/reference/cloud-fetch.md): the forwarding
# Lambda's timeout must cover these three. Both files (§8 of the document) write out their values
# and the totals they add up to with the time to read the parameter, 68 and 248 seconds;
# tests/unit/test_terraform_data_layer.py checks the timeout, not those figures.
MAX_ATTEMPTS = 3
MAX_TOTAL_WAIT_SECONDS = 30.0
REQUEST_TIMEOUT_SECONDS = 10.0
logger = logging.getLogger(__name__)


class DiscordSendError(Exception):
    """Discord did not confirm the message; the text is safe to log."""


@dataclass(frozen=True)
class Reply:
    """What the sender reads of a response; ``headers`` keys are lowercase."""

    status: int
    headers: Mapping[str, str]


class Transport(Protocol):
    """Sends one POST, never following redirects.

    Connection failures and timeouts raise; HTTP error statuses are returned, not raised.
    """

    def post(self, url: str, *, body: bytes, headers: Mapping[str, str], timeout: float) -> Reply:
        """POST ``body`` to ``url``."""
        ...


# SYNC(src/shiro_mlops/raw_responses/http.py): the same class and the same _lowercase, and
# UrllibTransport there also returns a 3xx, 4xx or 5xx instead of raising. Each Lambda's zip holds
# only its own package, so neither can import the other's.
class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


class UrllibTransport:
    """The standard-library transport; ``timeout`` bounds each blocking socket operation."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirects)

    def post(self, url: str, *, body: bytes, headers: Mapping[str, str], timeout: float) -> Reply:
        """POST ``body``; a 3xx, 4xx or 5xx comes back as a ``Reply`` too."""
        request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return Reply(response.status, _lowercase(response.headers.items()))
        except urllib.error.HTTPError as error:
            with error:
                return Reply(error.code, _lowercase(error.headers.items()))


@dataclass(frozen=True)
class _Rejected:
    """An attempt Discord did not confirm; ``retry_wait`` is None when resending is pointless."""

    reason: str
    retry_wait: float | None


def send_message(
    webhook_url: str,
    content: str,
    *,
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Post ``content`` and return once Discord has stored it; raise ``DiscordSendError`` if not.

    Nobody is mentioned whatever ``content`` holds, and content over Discord's 2000 characters is
    cut. A rate limit is waited out as its ``Retry-After`` says; server and connection errors are
    retried after 1 and 2 seconds. Every other answer fails at once: Discord asks clients not to
    keep calling a webhook that answers 404. At most ``MAX_ATTEMPTS`` requests are sent and
    ``MAX_TOTAL_WAIT_SECONDS`` waited in all.
    """
    url = _confirming_url(webhook_url)
    body = _message_body(content)
    transport = transport or UrllibTransport()
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        rejected = _attempt(transport, url, body, attempt)
        if rejected is None:
            return
        logger.warning(
            "Discord message attempt %d/%d failed: %s", attempt, MAX_ATTEMPTS, rejected.reason
        )
        if rejected.retry_wait is None:
            raise DiscordSendError(f"Discord refused the message: {rejected.reason}")
        if attempt == MAX_ATTEMPTS:
            raise DiscordSendError(
                f"Discord message not sent in {MAX_ATTEMPTS} attempts; "
                f"last outcome: {rejected.reason}"
            )
        if waited + rejected.retry_wait > MAX_TOTAL_WAIT_SECONDS:
            raise DiscordSendError(
                f"Discord message not sent: {rejected.reason}, and the next attempt would wait "
                f"past {MAX_TOTAL_WAIT_SECONDS:g} seconds in all"
            )
        sleep(rejected.retry_wait)
        waited += rejected.retry_wait


def _confirming_url(webhook_url: str) -> str:
    """The URL with ``wait=true``: without it Discord reports no error for an unsaved message."""
    url = _with_wait(webhook_url)
    if url is None:
        raise DiscordSendError("the webhook URL is not a valid https URL")
    return url


def _with_wait(webhook_url: str) -> str | None:
    """None for a URL that is not plain https; the caller raises, so no parser error is chained.

    ``parts.port`` raises on a malformed port rather than returning it.
    """
    if not webhook_url.isascii() or not webhook_url.isprintable() or " " in webhook_url:
        return None
    try:
        parts = urlsplit(webhook_url)
        usable = parts.scheme == "https" and bool(parts.hostname) and parts.port != 0
    except ValueError:
        return None
    query = [(name, value) for name, value in parse_qsl(parts.query) if name != "wait"]
    return parts._replace(query=urlencode([*query, ("wait", "true")])).geturl() if usable else None


def _message_body(content: str) -> bytes:
    if len(content) > CONTENT_LIMIT:
        content = f"{content[: CONTENT_LIMIT - 1]}…"
    return json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode("ascii")


def _attempt(transport: Transport, url: str, body: bytes, attempt: int) -> _Rejected | None:
    """One request: None once Discord confirms the message, otherwise why it did not."""
    backoff = float(2 ** (attempt - 1))
    try:
        reply = transport.post(
            url,
            body=body,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    # WHY-NOT(Exception): only the type is reported, because an exception's message can carry the
    # webhook URL, and the caller raises outside this handler so that it is not chained either.
    except Exception as error:
        return _Rejected(type(error).__name__, backoff)
    if reply.status == 200:
        return None
    if reply.status == 429:
        return _Rejected("HTTP 429", _retry_after(reply.headers, default=backoff))
    return _Rejected(f"HTTP {reply.status}", backoff if reply.status >= 500 else None)


def _retry_after(headers: Mapping[str, str], *, default: float) -> float:
    try:
        seconds = float(headers.get("retry-after", ""))
    except ValueError:
        return default
    return default if math.isnan(seconds) or seconds < 0 else seconds


def _lowercase(items: Iterable[tuple[str, str]]) -> dict[str, str]:
    return {name.lower(): value for name, value in items}
