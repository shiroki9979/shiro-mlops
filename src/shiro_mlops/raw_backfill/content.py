"""The bytes of a rebuilt response, the same for the same rows whichever database holds them.

The database kept parsed JSON, the XML text and single CSV rows, not the bytes received, so these
are rebuilt content. A ``raw_payload`` arrives here as the JSON text of its column.
"""

import csv
import io
import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, NoReturn

from shiro_mlops.data.taipower_regional_supply_demand import REGIONAL_SUPPLY_DEMAND_REGIONS

_REQUIRED_COLUMNS = ("時間", "區域", "用電(萬瓩)")
_LEADING_COLUMNS = ("時間", "區域", "發電(萬瓩)", "用電(萬瓩)")


class UnusablePayloadError(ValueError):
    """A stored payload cannot give its response; the message quotes none of it."""


def json_content(stored: str | None) -> bytes:
    """A JSON response: keys sorted, no spaces, non-ASCII characters as they are, UTF-8."""
    payload = _decoded(stored)
    if not isinstance(payload, dict | list):
        raise UnusablePayloadError("raw_payload is not a JSON object or array")
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _utf8(text)


def xml_content(stored: str | None) -> bytes:
    """An XML response: the stored text, unchanged, in UTF-8."""
    payload = _decoded(stored)
    if not isinstance(payload, str):
        raise UnusablePayloadError("raw_payload is not text")
    return _utf8(payload)


def csv_content(stored_by_region: Mapping[str, str | None]) -> bytes:
    """The regional CSV from each region's own row: UTF-8 without BOM, lines ending in CRLF."""
    unknown = stored_by_region.keys() - set(REGIONAL_SUPPLY_DEMAND_REGIONS)
    if unknown:
        raise UnusablePayloadError("a row is of an unknown region")
    rows = [
        _source_fields(stored_by_region[region])
        for region in REGIONAL_SUPPLY_DEMAND_REGIONS
        if region in stored_by_region
    ]
    names = rows[0].keys()
    if any(row.keys() != names for row in rows):
        raise UnusablePayloadError("the regions' raw_payload fields differ")
    if not names >= set(_REQUIRED_COLUMNS):
        raise UnusablePayloadError("raw_payload lacks a column the CSV must have")
    columns = [name for name in _LEADING_COLUMNS if name in names]
    columns += sorted(names - set(_LEADING_COLUMNS))
    text = io.StringIO()
    writer = csv.DictWriter(text, columns, lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    return _utf8(text.getvalue())


def _source_fields(stored: str | None) -> dict[str, str]:
    payload = _decoded(stored)
    if not isinstance(payload, dict) or not all(
        isinstance(value, str) for value in payload.values()
    ):
        raise UnusablePayloadError("raw_payload is not an object of source fields")
    return payload


def _decoded(stored: str | None) -> Any:
    """The payload; SQL NULL and a JSON ``null`` are both empty."""
    if stored is None:
        raise UnusablePayloadError("raw_payload is empty")
    try:
        payload = json.loads(stored, parse_float=_number, parse_constant=_not_json)
    except ValueError:
        raise UnusablePayloadError("raw_payload is not valid JSON") from None
    if payload is None:
        raise UnusablePayloadError("raw_payload is empty")
    return payload


# WHY-NOT(_number): not plain float. SQLite keeps the number's text, where Python writes 1e+16 and
# -0.0, and JSONB keeps a numeric, which reads back as 10000000000000000 and 0.0; the two databases
# would give different bytes.
def _number(text: str) -> int | float:
    value = Decimal(text)
    if "e" in text.lower() and value == value.to_integral_value():
        return int(value)
    return float(text) + 0.0


def _not_json(constant: str) -> NoReturn:
    raise ValueError(f"{constant} is not JSON")


def _utf8(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise UnusablePayloadError("raw_payload holds text UTF-8 cannot encode") from None
