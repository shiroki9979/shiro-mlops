"""The one shape of a SHA-256 digest: 64 lowercase hex characters.

Models, data freezes and hand-offs are all addressed by digest, and a digest is compared as
text, so every record and schema accepts the same spelling.
"""

import re

_DIGEST = "[0-9a-f]{64}"

SHA256_PATTERN = f"^{_DIGEST}$"
"""For Pydantic ``Field(pattern=...)``; ``is_sha256`` accepts the same shape."""

_SHA256 = re.compile(_DIGEST)


def is_sha256(value: str) -> bool:
    """Whether ``value`` is spelled as a SHA-256 digest."""
    # WHY-NOT(fullmatch): ``$`` in SHA256_PATTERN also matches before a trailing newline.
    return _SHA256.fullmatch(value) is not None


def require_sha256(name: str, value: str) -> None:
    """Raise ``ValueError`` naming the field ``name`` unless ``value`` is a SHA-256 digest."""
    if not is_sha256(value):
        raise ValueError(f"{name} must be 64 lowercase hex characters, got {value!r}")
