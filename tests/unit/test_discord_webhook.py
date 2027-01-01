"""Sending a message through a Discord webhook: the request, the retries and what never leaks."""

import json
import logging
import re
import threading
import traceback
from collections.abc import Iterator
from http.client import InvalidURL
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError

import pytest

from shiro_mlops import __version__
from shiro_mlops.discord.webhook import (
    MAX_ATTEMPTS,
    MAX_TOTAL_WAIT_SECONDS,
    DiscordSendError,
    Reply,
    UrllibTransport,
    send_message,
)
from tests.discord_fakes import SECRET_PARTS, WEBHOOK_URL, FakeTransport, Sleeps, reply

CONNECTION_ERRORS = [
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
    URLError("name resolution failed"),
]


def _send(replies: list[Reply | Exception], content: str = "訊息") -> tuple[FakeTransport, Sleeps]:
    transport, sleeps = FakeTransport(replies), Sleeps()
    send_message(WEBHOOK_URL, content, transport=transport, sleep=sleeps)
    return transport, sleeps


def _fail(
    replies: list[Reply | Exception],
) -> tuple[pytest.ExceptionInfo[DiscordSendError], FakeTransport, Sleeps]:
    transport, sleeps = FakeTransport(replies), Sleeps()
    with pytest.raises(DiscordSendError) as caught:
        send_message(WEBHOOK_URL, "訊息", transport=transport, sleep=sleeps)
    return caught, transport, sleeps


def test_a_message_is_posted_once_and_waits_for_discord_to_store_it() -> None:
    transport, sleeps = _send([reply(200)], "抓取中斷")

    (post,) = transport.posts
    assert post.url == f"{WEBHOOK_URL}?wait=true"
    assert post.headers["Content-Type"] == "application/json"
    assert json.loads(post.body)["content"] == "抓取中斷"
    assert sleeps.waits == []


def test_a_query_already_on_the_webhook_url_is_kept() -> None:
    transport = FakeTransport([reply(200)])

    send_message(f"{WEBHOOK_URL}?thread_id=42&wait=false", "訊息", transport=transport)

    assert transport.posts[0].url == f"{WEBHOOK_URL}?thread_id=42&wait=true"


def test_every_request_identifies_the_client_and_mentions_nobody() -> None:
    transport, _ = _send([reply(503), reply(429, retry_after="1"), reply(200)], "@everyone <@1>")

    assert len(transport.posts) == 3
    for post in transport.posts:
        assert re.fullmatch(r"DiscordBot \(https://\S+, \S+\)", post.headers["User-Agent"])
        assert json.loads(post.body)["allowed_mentions"] == {"parse": []}
    assert transport.posts[0].headers["User-Agent"] == (
        f"DiscordBot (https://github.com/shiroki9979/shiro-mlops, {__version__})"
    )


@pytest.mark.parametrize(("length", "sent"), [(2000, 2000), (2001, 2000), (5000, 2000)])
def test_content_over_discords_limit_is_cut(length: int, sent: int) -> None:
    transport, _ = _send([reply(200)], "長" * length)

    content = json.loads(transport.posts[0].body)["content"]
    assert len(content) == sent
    assert content.endswith("…") == (length > 2000)


def test_a_rate_limited_message_is_resent_after_the_wait_discord_names() -> None:
    transport, sleeps = _send([reply(429, retry_after="2.5"), reply(200)])

    assert len(transport.posts) == 2
    assert sleeps.waits == [2.5]


@pytest.mark.parametrize("value", [None, "soon", "nan", "-1"])
def test_a_rate_limit_without_a_usable_wait_still_waits_before_resending(value: str | None) -> None:
    headers = {} if value is None else {"retry_after": value}

    transport, sleeps = _send([reply(429, **headers), reply(200)])

    assert len(transport.posts) == 2
    assert len(sleeps.waits) == 1
    assert sleeps.waits[0] > 0


def test_rate_limits_that_never_clear_end_in_an_error() -> None:
    _, transport, sleeps = _fail([reply(429, retry_after="1")] * (MAX_ATTEMPTS + 1))

    assert len(transport.posts) == MAX_ATTEMPTS
    assert sleeps.waits == [1.0] * (MAX_ATTEMPTS - 1)


@pytest.mark.parametrize("value", ["65", "inf", "1337"])
def test_a_wait_over_the_limit_ends_in_an_error_without_waiting(value: str) -> None:
    _, transport, sleeps = _fail([reply(429, retry_after=value), reply(200)])

    assert len(transport.posts) == 1
    assert sleeps.waits == []


def test_the_limit_covers_all_waits_together() -> None:
    wait = MAX_TOTAL_WAIT_SECONDS * 0.6

    _, transport, sleeps = _fail([reply(429, retry_after=str(wait))] * 2 + [reply(200)])

    assert len(transport.posts) == 2
    assert sleeps.waits == [wait]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 301, 204])
def test_any_other_answer_is_not_resent(status: int) -> None:
    """204 means Discord did not confirm the message was stored."""
    caught, transport, sleeps = _fail([reply(status), reply(200)])

    assert len(transport.posts) == 1
    assert sleeps.waits == []
    assert str(status) in str(caught.value)


@pytest.mark.parametrize("failure", [reply(500), reply(502), *CONNECTION_ERRORS], ids=repr)
def test_a_server_or_connection_error_is_resent_up_to_the_limit(
    failure: Reply | Exception,
) -> None:
    _, transport, sleeps = _fail([failure] * (MAX_ATTEMPTS + 1))

    assert len(transport.posts) == MAX_ATTEMPTS
    assert len(sleeps.waits) == MAX_ATTEMPTS - 1
    assert 0 < sum(sleeps.waits) <= MAX_TOTAL_WAIT_SECONDS


def test_a_message_gets_through_after_a_server_and_a_connection_error() -> None:
    transport, _ = _send([reply(502), ConnectionResetError(), reply(200)])

    assert len(transport.posts) == 3


@pytest.mark.parametrize(
    "replies",
    [
        [reply(404)],
        [reply(500)] * MAX_ATTEMPTS,
        [reply(429, retry_after="1")] * MAX_ATTEMPTS,
        [reply(429, retry_after="9999")],
        [URLError(f"cannot reach {WEBHOOK_URL}")] * MAX_ATTEMPTS,
        [InvalidURL(f"URL can't contain control characters. {WEBHOOK_URL!r}")] * MAX_ATTEMPTS,
        [HTTPError(WEBHOOK_URL, 500, "error", None, None)] * MAX_ATTEMPTS,  # type: ignore[arg-type]
    ],
    ids=["4xx", "5xx", "rate-limited", "long-wait", "connection", "invalid-url", "http-error"],
)
def test_no_failure_reveals_any_part_of_the_webhook_url(
    replies: list[Reply | Exception], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    caught, _, _ = _fail(replies)

    _assert_no_secret(caught.value, caplog)


@pytest.mark.parametrize(
    "url",
    [
        WEBHOOK_URL.replace("https://", "http://"),
        WEBHOOK_URL.replace("https://", ""),
        f"{WEBHOOK_URL}\n",
        WEBHOOK_URL.replace("discord.com/", "discord.com:"),
        "https://[" + WEBHOOK_URL,
        "",
    ],
    ids=["http", "no-scheme", "newline", "bad-port", "bad-host", "empty"],
)
def test_a_url_that_is_not_plain_https_is_refused_without_being_shown(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    transport = FakeTransport([reply(200)])

    with pytest.raises(DiscordSendError, match="https") as caught:
        send_message(url, "訊息", transport=transport)

    assert transport.posts == []
    _assert_no_secret(caught.value, caplog)


def _assert_no_secret(error: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    chain = []
    link: BaseException | None = error
    while link is not None:
        chain.append(f"{link!r} {vars(link)}")
        link = link.__cause__ or link.__context__
    shown = "\n".join([*traceback.format_exception(error), *chain, caplog.text])
    assert [part for part in SECRET_PARTS if part in shown] == []


class _Handler(BaseHTTPRequestHandler):
    received: list[tuple[str, str, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802 - the name BaseHTTPRequestHandler dispatches to
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.path, self.headers["User-Agent"], body))
        status = int(self.path.strip("/"))
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/200")
        self.send_header("Retry-After", "3")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST  # noqa: N815 - a followed redirect would arrive here

    def log_message(self, message_format: str, *args: object) -> None:
        return None


@pytest.fixture
def server_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """urllib reads proxy variables, and a proxy would answer for the loopback server."""
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    _Handler.received = []
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", [200, 302, 404, 429, 500])
def test_the_transport_posts_once_and_returns_any_status(server_url: str, status: int) -> None:
    """A followed redirect would resend the message as a GET, losing it behind a 200."""
    answer = UrllibTransport().post(
        f"{server_url}/{status}", body=b'{"a": 1}', headers={"User-Agent": "test"}, timeout=5
    )

    assert answer.status == status
    assert answer.headers["retry-after"] == "3"
    assert _Handler.received == [(f"/{status}", "test", b'{"a": 1}')]


def test_the_transport_raises_when_nothing_answers(server_url: str) -> None:
    with pytest.raises(OSError):
        UrllibTransport().post("http://127.0.0.1:1/", body=b"", headers={}, timeout=5)
