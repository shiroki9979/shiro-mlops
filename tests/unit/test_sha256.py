"""A SHA-256 digest is 64 lowercase hex characters wherever the platform stores one."""

import re

import pytest

from shiro_mlops.core.sha256 import SHA256_PATTERN, require_sha256

VALID = "0123456789abcdef" * 4


def test_valid_digest_is_accepted() -> None:
    require_sha256("model_sha256", VALID)


@pytest.mark.parametrize(
    "value",
    [
        "",
        VALID[:-1],
        VALID + "0",
        VALID.upper(),
        "g" * 64,
        VALID + "\n",
    ],
)
def test_malformed_digest_is_rejected_naming_the_field(value: str) -> None:
    with pytest.raises(ValueError) as error:
        require_sha256("freeze_sha256", value)

    assert str(error.value) == f"freeze_sha256 must be 64 lowercase hex characters, got {value!r}"


def test_pattern_accepts_exactly_what_the_validator_accepts() -> None:
    assert re.search(SHA256_PATTERN, VALID)
    assert not re.search(SHA256_PATTERN, VALID.upper())
    assert not re.search(SHA256_PATTERN, VALID + "0")
