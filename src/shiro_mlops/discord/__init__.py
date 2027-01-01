"""Send messages through a Discord webhook, and forward CloudWatch alarm notifications with it.

``webhook`` is the reusable sender and knows nothing of alarms; ``alarm_message`` turns an alarm
notification into text, and ``lambda_handler`` connects the two (ADR-0021 §2.9). Every module in
this package imports only the standard library, boto3/botocore and this package (plus the
top-level ``shiro_mlops`` for its version), so the forwarding Lambda ships without the platform's
dependencies and never reads ``Settings``.
"""
