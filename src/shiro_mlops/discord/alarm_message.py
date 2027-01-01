"""The Discord text for a CloudWatch alarm's state change, as SNS delivers it.

Only the alarm's description, its new state and the time of the change are used: the rest of the
notification names the account, the region and ARNs, and Discord is outside the account. The
description carries the item's name and the link to its how-to section, so a new alarm needs no
change here.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any

UNRECOGNISED_MESSAGE = "收到無法辨識的通知，請查看 email。"
_STATES = {"ALARM": "異常", "OK": "恢復"}
# WHY-NOT(_TAIWAN): a fixed offset, since the Lambda runtime may lack a time zone database; Taiwan
# has no daylight saving.
_TAIWAN = timezone(timedelta(hours=8))


def discord_text(sns_message: str) -> str:
    """The text for ``sns_message``; ``UNRECOGNISED_MESSAGE`` unless it is a full alarm change."""
    alarm = _json_object(sns_message)
    description = alarm.get("AlarmDescription")
    state = _state(alarm.get("NewStateValue"))
    changed_at = _taiwan_time(alarm.get("StateChangeTime"))
    if not isinstance(description, str) or not description or not state or not changed_at:
        return UNRECOGNISED_MESSAGE
    return f"【{state}】{description}\n狀態改變時刻：{changed_at}（台灣時間，UTC+08:00）"


def _json_object(text: str) -> dict[str, Any]:
    """An empty object for anything else; nesting too deep to parse raises RecursionError."""
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return document if isinstance(document, dict) else {}


def _state(value: Any) -> str | None:
    return _STATES.get(value) if isinstance(value, str) else None


def _taiwan_time(value: Any) -> str | None:
    """``value``, an ISO 8601 time with an offset, in Taiwan time to the second."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return None
        return moment.astimezone(_TAIWAN).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError):
        return None
