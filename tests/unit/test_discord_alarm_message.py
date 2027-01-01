"""Turning a CloudWatch alarm notification into the text Discord shows."""

import json
from typing import Any

import pytest

from shiro_mlops.discord.alarm_message import UNRECOGNISED_MESSAGE, discord_text
from tests.discord_alarm_fixtures import ACCOUNT_ID, GUIDE_URL, alarm_message


def test_a_silent_source_is_reported_with_its_guide_and_the_taiwan_time() -> None:
    assert discord_text(json.dumps(alarm_message())) == (
        "【異常】外部資料的雲端抓取：cwa_observation\n"
        f"處理方式：{GUIDE_URL}\n"
        "狀態改變時刻：2026-12-29 00:05:30（台灣時間，UTC+08:00）"
    )


def test_a_recovery_is_reported_as_one() -> None:
    message = alarm_message(
        NewStateValue="OK", OldStateValue="ALARM", StateChangeTime="2026-12-28T03:14:15.926+0000"
    )

    assert discord_text(json.dumps(message)) == (
        "【恢復】外部資料的雲端抓取：cwa_observation\n"
        f"處理方式：{GUIDE_URL}\n"
        "狀態改變時刻：2026-12-28 11:14:15（台灣時間，UTC+08:00）"
    )


@pytest.mark.parametrize("state", ["ALARM", "OK"])
def test_account_details_and_the_reason_stay_out_of_the_text(state: str) -> None:
    text = discord_text(json.dumps(alarm_message(NewStateValue=state)))

    for kept_out in (ACCOUNT_ID, "arn:", "Tokyo", "ap-northeast-1", "Threshold Crossed"):
        assert kept_out not in text


@pytest.mark.parametrize(
    "message",
    [
        "Hello from SNS! account 111122223333",
        "",
        "[" * 100_000,
        json.dumps(["111122223333"]),
        json.dumps({"Event": "Budget exceeded", "Account": ACCOUNT_ID}),
        *(
            json.dumps(alarm_message(**changes))
            for changes in (
                {"AlarmDescription": None},
                {"AlarmDescription": ""},
                {"AlarmDescription": 111122223333},
                {"NewStateValue": None},
                {"NewStateValue": "INSUFFICIENT_DATA"},
                {"NewStateValue": ["ALARM"]},
                {"StateChangeTime": None},
                {"StateChangeTime": "yesterday"},
                {"StateChangeTime": "2026-12-28T16:05:30"},
                {"StateChangeTime": "9999-12-31T23:59:59+0000"},
                {"StateChangeTime": 1798473930},
            )
        ),
    ],
)
def test_anything_but_a_complete_alarm_change_becomes_a_fixed_text(message: Any) -> None:
    assert discord_text(message) == UNRECOGNISED_MESSAGE == ("收到無法辨識的通知，請查看 email。")
