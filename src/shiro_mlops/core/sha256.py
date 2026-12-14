"""The one shape of a SHA-256 digest: 64 lowercase hex characters.

Models, data freezes and hand-offs are all addressed by digest, and a digest is compared as
text, so every record and schema accepts the same spelling.
"""

import re

SHA256_PATTERN = r"^[0-9a-f]{64}$"
"""For Pydantic ``Field(pattern=...)``; ``require_sha256`` enforces the same shape."""

_SHA256 = re.compile(r"[0-9a-f]{64}")


def require_sha256(name: str, value: str) -> None:
    """Raise ``ValueError`` naming the field ``name`` unless ``value`` is a SHA-256 digest."""
    # WHY-NOT(fullmatch): ``$`` in SHA256_PATTERN also matches before a trailing newline.
    if not _SHA256.fullmatch(value):
        raise ValueError(f"{name} must be 64 lowercase hex characters, got {value!r}")
