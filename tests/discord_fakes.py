"""Offline stand-ins for the Discord sender's transport and sleep, and a made-up webhook URL.

Kept free of the platform's dependencies so the subpackage tests also run without them.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from shiro_mlops.discord.webhook import Reply

WEBHOOK_ID = "900000000000000001"
WEBHOOK_TOKEN = "FaKe-ToKeN_part-two_ThReE"
WEBHOOK_URL = f"https://discord.com/api/webhooks/{WEBHOOK_ID}/{WEBHOOK_TOKEN}"
SECRET_PARTS = (WEBHOOK_URL, WEBHOOK_ID, WEBHOOK_TOKEN, "FaKe", "ToKeN", "part-two", "ThReE")


@dataclass
class Post:
    """One request the fake transport received."""

    url: str
    body: bytes
    headers: Mapping[str, str]


@dataclass
class FakeTransport:
    """Answers each request with the next scripted reply."""

    replies: list[Reply | Exception]
    posts: list[Post] = field(default_factory=list)

    def post(self, url: str, *, body: bytes, headers: Mapping[str, str], timeout: float) -> Reply:
        self.posts.append(Post(url, body, dict(headers)))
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


def reply(status: int, **headers: str) -> Reply:
    """``retry_after="2"`` becomes the lowercase header ``retry-after``."""
    return Reply(status, {name.replace("_", "-"): value for name, value in headers.items()})
