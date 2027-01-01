"""The HTTP transport the fetcher calls: one GET, no redirects followed, the whole body read."""

import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from http.client import HTTPMessage
from typing import IO, Protocol
from urllib.parse import urlencode


@dataclass(frozen=True)
class Response:
    """A complete response; ``headers`` keys are lowercase."""

    status: int
    headers: Mapping[str, str]
    body: bytes


class Transport(Protocol):
    """Sends one GET and returns once the whole response has arrived, never following redirects.

    Connection failures and timeouts raise; HTTP error statuses are returned, not raised.
    """

    def get(self, url: str, *, params: Mapping[str, str], timeout: float) -> Response:
        """GET ``url`` with ``params`` as its query string."""
        ...


# SYNC(src/shiro_mlops/discord/webhook.py): the same class and the same _lowercase, and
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

    def get(self, url: str, *, params: Mapping[str, str], timeout: float) -> Response:
        """GET ``url``; a 3xx, 4xx or 5xx comes back as a ``Response`` with an empty body."""
        target = f"{url}?{urlencode(params)}" if params else url
        try:
            with self._opener.open(target, timeout=timeout) as reply:
                return Response(
                    status=reply.status,
                    headers=_lowercase(reply.headers.items()),
                    body=reply.read(),
                )
        except urllib.error.HTTPError as error:
            with error:
                return Response(
                    status=error.code, headers=_lowercase(error.headers.items()), body=b""
                )


def _lowercase(items: Iterable[tuple[str, str]]) -> dict[str, str]:
    return {name.lower(): value for name, value in items}
