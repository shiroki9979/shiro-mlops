"""The SNS event CloudWatch's alarm notifications reach a Lambda in, with made-up identifiers.

The message fields follow "Schema when a metric alarm changes state" in the CloudWatch User Guide
(Notify_Users_Alarm_Changes) and the event follows "Sample SNS event shape" in the Lambda
Developer Guide (with-sns).
"""

import json
from typing import Any

ACCOUNT_ID = "111122223333"
TOPIC_ARN = f"arn:aws:sns:ap-northeast-1:{ACCOUNT_ID}:shiro-mlops-data-notifications"
ALARM_ARN = (
    f"arn:aws:cloudwatch:ap-northeast-1:{ACCOUNT_ID}:alarm:shiro-mlops-data-fetch-cwa_observation"
)
GUIDE_URL = "https://github.com/shiroki9979/shiro-mlops/blob/main/docs/how-to/handle-notifications.md#%E6%8A%93"


def alarm_message(**changes: Any) -> dict[str, Any]:
    """The alarm notification for a fetch that went silent; ``None`` removes a field."""
    message = {
        "AlarmName": "shiro-mlops-data-fetch-cwa_observation",
        "AlarmDescription": f"外部資料的雲端抓取：cwa_observation\n處理方式：{GUIDE_URL}",
        "AWSAccountId": ACCOUNT_ID,
        "AlarmConfigurationUpdatedTimestamp": "2026-12-28T10:00:00.000+0000",
        "NewStateValue": "ALARM",
        "NewStateReason": (
            "Threshold Crossed: no datapoints were received for 36 periods and 36 missing "
            "datapoints were treated as [Breaching]."
        ),
        "StateChangeTime": "2026-12-28T16:05:30.123+0000",
        "Region": "Asia Pacific (Tokyo)",
        "AlarmArn": ALARM_ARN,
        "OldStateValue": "OK",
        "OKActions": [TOPIC_ARN],
        "AlarmActions": [TOPIC_ARN],
        "InsufficientDataActions": [],
        "Trigger": {
            "MetricName": "FetchSucceeded",
            "Namespace": "ShiroMlops/CloudFetch",
            "StatisticType": "Statistic",
            "Statistic": "SUM",
            "Unit": None,
            "Dimensions": [{"value": "cwa_observation", "name": "Source"}],
            "Period": 300,
            "EvaluationPeriods": 36,
            "DatapointsToAlarm": 36,
            "ComparisonOperator": "LessThanThreshold",
            "Threshold": 1.0,
            "TreatMissingData": "breaching",
            "EvaluateLowSampleCountPercentile": "",
        },
    }
    message.update(changes)
    return {name: value for name, value in message.items() if value is not None}


def sns_event(message: Any) -> dict[str, Any]:
    """The event SNS invokes a Lambda with; a dict is sent as JSON, as CloudWatch sends it."""
    text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    return {
        "Records": [
            {
                "EventSource": "aws:sns",
                "EventVersion": "1.0",
                "EventSubscriptionArn": f"{TOPIC_ARN}:21be56ed-a058-49f5-8c98-aedd2564c486",
                "Sns": {
                    "Type": "Notification",
                    "MessageId": "95df01b4-ee98-5cb9-9903-4c221d41eb5e",
                    "TopicArn": TOPIC_ARN,
                    "Subject": 'ALARM: "shiro-mlops-data-fetch-cwa_observation" in Asia Pacific',
                    "Message": text,
                    "Timestamp": "2026-12-28T16:05:30.200Z",
                    "MessageAttributes": {},
                },
            }
        ]
    }
