"""Format checks look at the format only; a CSV must be a real table, not any text."""

import pytest

from shiro_mlops.raw_responses.formats import matches_format
from shiro_mlops.raw_responses.sources import Format


@pytest.mark.parametrize(
    "body",
    [
        "時間,北部\n1,2\n".encode(),
        "\ufeff時間,北部\r\n1,2\r\n".encode(),
        b'a,"b,c"\n1,"2,3"\n\n',
    ],
)
def test_a_utf8_table_of_two_plus_equal_columns_is_csv(body: bytes) -> None:
    assert matches_format(Format.CSV, body)


@pytest.mark.parametrize(
    "body",
    [
        b"a,b\n",
        b"a\nb\nc\n",
        b"a,b\n1,2,3\n",
        "時間,北部\n1,2\n".encode("big5"),
        b"",
    ],
    ids=["one-row", "one-column", "ragged", "not-utf8", "empty"],
)
def test_other_text_is_not_csv(body: bytes) -> None:
    assert not matches_format(Format.CSV, body)


def test_json_and_xml_need_only_parse() -> None:
    assert matches_format(Format.JSON, b'{"success": "false"}')
    assert not matches_format(Format.JSON, b"<html></html>")
    assert matches_format(Format.XML, b"<a><b/></a>")
    assert not matches_format(Format.XML, b"<a><b></a>")


@pytest.mark.parametrize(
    ("body_format", "body"),
    [
        (Format.JSON, b"[" * 200_000),
        (Format.JSON, b"[" * 200_000 + b"]" * 200_000),
        (Format.XML, b"<a>" * 200_000),
        (Format.CSV, b'"' + b"x" * 200_000 + b'",b\n1,2\n'),
    ],
    ids=["json-unclosed", "json-closed", "xml", "csv-oversized-field"],
)
def test_a_body_the_parser_cannot_finish_is_a_mismatch_not_an_error(
    body_format: Format, body: bytes
) -> None:
    """A recursion or size limit is the parser giving up on this body, so it does not match."""
    assert not matches_format(body_format, body)
