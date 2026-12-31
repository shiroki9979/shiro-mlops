"""Format checks: does a response parse as its source's format? Fields are never inspected."""

import csv
import io
import json
from collections.abc import Callable

# WHY-NOT(ElementTree): the standard-library parser does not refuse entity-expansion bombs the
# way defusedxml does, but this package ships without third-party dependencies. The worst a
# hostile document can do here is exhaust the run's memory; the run then fails and Lambda
# resends it. Nothing is parsed for its content, so no data can leak through an entity.
from xml.etree import ElementTree

from shiro_mlops.raw_responses.sources import Format


def matches_format(expected: Format, body: bytes) -> bool:
    """Whether ``body`` parses as ``expected``; a body the parser gives up on does not."""
    # WHY-NOT(Exception): a parser can also stop at a limit, such as json.loads raising
    # RecursionError on deep nesting; letting that escape would end the run without saving the
    # 200 or retrying it, so any failure to parse is a mismatch.
    try:
        return _CHECKS[expected](body)
    except Exception:
        return False


def _is_json(body: bytes) -> bool:
    try:
        json.loads(body)
    except ValueError:
        return False
    return True


def _is_csv(body: bytes) -> bool:
    """UTF-8 (BOM allowed), two or more rows, every row with the same two-plus columns.

    Blank lines are skipped. Merely being readable by ``csv.reader`` is not enough: nearly any
    text is, an HTML maintenance page included.
    """
    try:
        text = body.decode("utf-8-sig")
        rows = [row for row in csv.reader(io.StringIO(text, newline="")) if row]
    except (UnicodeDecodeError, csv.Error):
        return False
    widths = {len(row) for row in rows}
    return len(rows) >= 2 and len(widths) == 1 and widths.pop() >= 2


def _is_xml(body: bytes) -> bool:
    try:
        ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return False
    return True


_CHECKS: dict[Format, Callable[[bytes], bool]] = {
    Format.JSON: _is_json,
    Format.CSV: _is_csv,
    Format.XML: _is_xml,
}
