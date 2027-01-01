"""The source list: which URLs are fetched, how their responses are checked, and when.

Terraform reads ``sources.json`` with ``jsondecode(file())`` too, so the file stays a flat list
of objects whose fields all exist on every source.
"""

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

SOURCE_LIST_PATH = Path(__file__).with_name("sources.json")
CWA_API_HOST = "opendata.cwa.gov.tw"
MAX_RETRIES = 3
# SYNC(infra/terraform/data/notifications.tf): the fetch alarms' period, fetch_alarm_period_seconds;
# tests/unit/test_terraform_data_layer.py checks they agree.
NOTIFY_STEP_MINUTES = 5
MAX_NOTIFY_AFTER_MINUTES = 24 * 60

_FIELDS = frozenset(
    {
        "id",
        "url",
        "format",
        "cron_minute",
        "retry_wait_seconds",
        "request_timeout_seconds",
        "download_timeout_seconds",
        "has_slot",
        "requires_cwa_api_key",
        "redirect_host",
        "notify_after_minutes",
    }
)
_ID_PATTERN = re.compile(r"[a-z0-9_]+")
_EVERY_N_MINUTES = re.compile(r"\*/([1-9][0-9]?)")
_AT_MINUTE = re.compile(r"[0-9]|[1-5][0-9]")


class SourceListError(ValueError):
    """The source list is malformed; nothing may be fetched from it."""


class Format(StrEnum):
    """The format a response must parse as to count as a success."""

    JSON = "json"
    CSV = "csv"
    XML = "xml"


@dataclass(frozen=True)
class Source:
    """One external URL fetched on its own schedule.

    ``cron_minute`` is the minute field of a cron expression that fires every hour (``*/10`` or
    ``10``); every other field is ``*``. Taiwan has a whole-hour UTC offset and no daylight
    saving, so the same minute field means the same instants in UTC and in Asia/Taipei.

    ``notify_after_minutes`` is how long the cloud may go without a response that passes the
    format check before a notification; Terraform turns it into the source's CloudWatch alarm.
    """

    id: str
    url: str
    format: Format
    cron_minute: str
    retry_wait_seconds: tuple[int, ...]
    request_timeout_seconds: int
    download_timeout_seconds: int | None
    has_slot: bool
    requires_cwa_api_key: bool
    redirect_host: str | None
    notify_after_minutes: int

    @property
    def max_attempts(self) -> int:
        """The first attempt plus one per retry wait."""
        return len(self.retry_wait_seconds) + 1


def load_sources(path: Path = SOURCE_LIST_PATH) -> dict[str, Source]:
    """Load and validate the source list; any malformed entry fails the whole list."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SourceListError(f"cannot read the source list {path.name}: {error}") from error
    if not isinstance(document, dict) or set(document) != {"sources"}:
        raise SourceListError("the source list must be an object with only a 'sources' list")
    entries = document["sources"]
    if not isinstance(entries, list) or not entries:
        raise SourceListError("'sources' must be a non-empty list")
    sources: dict[str, Source] = {}
    for index, entry in enumerate(entries):
        source = _parse_source(entry, index)
        if source.id in sources:
            raise SourceListError(f"duplicate source id {source.id!r}")
        sources[source.id] = source
    return sources


def _parse_source(entry: Any, index: int) -> Source:
    if not isinstance(entry, dict):
        raise SourceListError(f"source #{index} must be an object")
    missing = sorted(_FIELDS - set(entry))
    if missing:
        raise SourceListError(f"source #{index} is missing {', '.join(missing)}")
    unexpected = sorted(set(entry) - _FIELDS)
    if unexpected:
        raise SourceListError(f"source #{index} has unexpected fields {', '.join(unexpected)}")
    source_id = entry["id"]
    if not isinstance(source_id, str) or not _ID_PATTERN.fullmatch(source_id):
        raise SourceListError(f"source #{index} 'id' must be lowercase letters, digits and _")
    source = Source(
        id=source_id,
        url=_https_url(entry["url"], source_id),
        format=_format(entry["format"], source_id),
        cron_minute=_cron_minute(entry["cron_minute"], source_id),
        retry_wait_seconds=_retry_waits(entry["retry_wait_seconds"], source_id),
        request_timeout_seconds=_positive_int(
            entry["request_timeout_seconds"], "request_timeout_seconds", source_id
        ),
        download_timeout_seconds=_download_timeout(entry, source_id),
        has_slot=_bool(entry["has_slot"], "has_slot", source_id),
        requires_cwa_api_key=_bool(
            entry["requires_cwa_api_key"], "requires_cwa_api_key", source_id
        ),
        redirect_host=_redirect_host(entry["redirect_host"], source_id),
        notify_after_minutes=_notify_after(entry["notify_after_minutes"], source_id),
    )
    _check_credential_scope(source)
    return source


def _https_url(value: Any, source_id: str) -> str:
    if not isinstance(value, str):
        raise SourceListError(f"{source_id}: 'url' must be a string")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or "@" in parts.netloc
        or parts.fragment
        or not _has_valid_port(parts)
    ):
        raise SourceListError(f"{source_id}: 'url' must be an https URL without credentials")
    return value


def _has_valid_port(parts: SplitResult) -> bool:
    """``SplitResult.port`` raises on a malformed port rather than returning it."""
    try:
        return parts.port is None or parts.port > 0
    except ValueError:
        return False


def _format(value: Any, source_id: str) -> Format:
    try:
        return Format(value)
    except ValueError:
        raise SourceListError(
            f"{source_id}: 'format' must be one of {', '.join(f.value for f in Format)}"
        ) from None


def _cron_minute(value: Any, source_id: str) -> str:
    if isinstance(value, str):
        every = _EVERY_N_MINUTES.fullmatch(value)
        if (every and 60 % int(every.group(1)) == 0) or _AT_MINUTE.fullmatch(value):
            return value
    raise SourceListError(
        f"{source_id}: 'cron_minute' must be '*/N' with N dividing 60, or a minute 0-59"
    )


def _retry_waits(value: Any, source_id: str) -> tuple[int, ...]:
    if (
        isinstance(value, list)
        and 1 <= len(value) <= MAX_RETRIES
        and all(_is_positive_int(wait) for wait in value)
    ):
        return tuple(value)
    raise SourceListError(
        f"{source_id}: 'retry_wait_seconds' must list 1-{MAX_RETRIES} positive whole seconds"
    )


def _positive_int(value: Any, field: str, source_id: str) -> int:
    if not _is_positive_int(value):
        raise SourceListError(f"{source_id}: '{field}' must be a positive whole number")
    result: int = value
    return result


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _download_timeout(entry: dict[str, Any], source_id: str) -> int | None:
    """Set exactly when the source redirects: the download of the file the redirect names."""
    value = entry["download_timeout_seconds"]
    if entry["redirect_host"] is None:
        if value is not None:
            raise SourceListError(
                f"{source_id}: 'download_timeout_seconds' is only for a source with redirect_host"
            )
        return None
    return _positive_int(value, "download_timeout_seconds", source_id)


def _bool(value: Any, field: str, source_id: str) -> bool:
    if not isinstance(value, bool):
        raise SourceListError(f"{source_id}: '{field}' must be true or false")
    return value


def _redirect_host(value: Any, source_id: str) -> str | None:
    if value is None or (isinstance(value, str) and value):
        return value
    raise SourceListError(f"{source_id}: 'redirect_host' must be a host name or null")


def _notify_after(value: Any, source_id: str) -> int:
    """Whole 5-minute alarm periods, at most a day: CloudWatch's limit for periods under an hour."""
    if (
        not _is_positive_int(value)
        or value % NOTIFY_STEP_MINUTES
        or value > MAX_NOTIFY_AFTER_MINUTES
    ):
        raise SourceListError(
            f"{source_id}: 'notify_after_minutes' must be a multiple of {NOTIFY_STEP_MINUTES}, "
            f"at most {MAX_NOTIFY_AFTER_MINUTES}"
        )
    result: int = value
    return result


def _check_credential_scope(source: Source) -> None:
    """The CWA key may only travel to the CWA API host, and only CWA's file API redirects."""
    parts = urlsplit(source.url)
    if source.requires_cwa_api_key and (
        parts.hostname != CWA_API_HOST or parts.port not in (None, 443) or parts.query
    ):
        raise SourceListError(
            f"{source.id}: a source sending the CWA key must be on https://{CWA_API_HOST}/ "
            "with no query string"
        )
    if source.redirect_host is not None and not source.requires_cwa_api_key:
        raise SourceListError(f"{source.id}: 'redirect_host' is only for the CWA file API")
