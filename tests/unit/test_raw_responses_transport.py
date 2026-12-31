"""The standard-library transport against a loopback server: no redirect is ever followed."""

import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shiro_mlops.raw_responses.http import UrllibTransport

PROXY_VARIABLES = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)


class _Handler(BaseHTTPRequestHandler):
    requests: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - the name BaseHTTPRequestHandler dispatches to
        type(self).requests.append(self.path)
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/target")
            self.end_headers()
        elif self.path.startswith("/missing"):
            body = b"not here"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b"\xef\xbb\xbfraw,bytes\n1,2\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, message_format: str, *args: object) -> None:
        return None


def _without_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """urllib reads proxy variables, and a proxy would answer for the loopback server."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def server_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    _without_proxies(monkeypatch)
    _Handler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_200_returns_the_raw_body_and_sends_params_as_the_query(server_url: str) -> None:
    response = UrllibTransport().get(
        f"{server_url}/data", params={"Authorization": "k y"}, timeout=5
    )

    assert response.status == 200
    assert response.body == b"\xef\xbb\xbfraw,bytes\n1,2\n"
    assert _Handler.requests == ["/data?Authorization=k+y"]


def test_a_redirect_is_returned_with_its_location_and_not_followed(server_url: str) -> None:
    response = UrllibTransport().get(f"{server_url}/redirect", params={}, timeout=5)

    assert response.status == 302
    assert response.headers["location"] == "/target"
    assert _Handler.requests == ["/redirect"]


def test_an_error_status_is_returned_not_raised(server_url: str) -> None:
    response = UrllibTransport().get(f"{server_url}/missing", params={}, timeout=5)

    assert (response.status, response.body) == (404, b"")


def test_a_refused_connection_raises_an_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_proxies(monkeypatch)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with pytest.raises(OSError):
        UrllibTransport().get(f"http://127.0.0.1:{port}/", params={}, timeout=5)
