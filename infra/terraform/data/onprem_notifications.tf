# Notifications about the on-prem host (ADR-0021 §2.9): the host sends one data point per
# successful import and per successful backup, and an alarm here fires when they stop, whatever
# the reason, including a host that is down. Topic, forwarding and guide are in
# infra/terraform/data/notifications.tf.
locals {
  # SYNC(src/shiro_mlops/core/success_signals.py): what the host sends. A mismatch would leave the
  # alarms firing for good; checked against the Python constants by
  # tests/unit/test_terraform_data_layer.py. The namespace is not the cloud fetch's, so a leaked
  # host key can fake no signal but the host's own.
  onprem_metric_namespace   = "ShiroMlops/OnPrem"
  onprem_import_metric_name = "ImportSucceeded"
  onprem_backup_metric_name = "BackupSucceeded"

  # Above 5 minutes a wall clock window supports 1 hour, then 1 day. AWS takes periods shorter than
  # 1 hour only up to one day in all, too little for the backup, and whole days would notify up to
  # a day late.
  onprem_alarm_period_seconds = 3600

  onprem_alarms = {
    import = {
      enabled           = var.onprem_import_alarm_enabled
      metric_name       = local.onprem_import_metric_name
      silent_hours      = 24
      alarm_description = "地端匯入\n處理方式：${local.notifications_guide_url}#${urlencode("地端匯入停擺")}"
    }
    # SYNC(src/shiro_mlops/pipelines/smoke_check.py): silent_hours is the smoke check's
    # BACKUP_MAX_AGE, so that whoever follows this notification to the smoke check finds it failing;
    # tests/unit/test_terraform_data_layer.py checks they agree.
    backup = {
      enabled           = var.onprem_backup_alarm_enabled
      metric_name       = local.onprem_backup_metric_name
      silent_hours      = 48
      alarm_description = "地端備份\n處理方式：${local.notifications_guide_url}#${urlencode("地端備份停擺")}"
    }
  }
}

# The on-prem host reports its successes (ADR-0021 §2.8). Only this; each other use of the user
# gets its own policy.
resource "aws_iam_user_policy" "onprem_send_success_signals" {
  # SYNC(infra/terraform/bootstrap/main.tf): data-layer IAM names start with shiro-mlops-data-. This
  # policy is inline, so what the bootstrap layer's Deny matches is the ARN of the user it is on.
  name = "shiro-mlops-data-onprem-send-success-signals"
  user = aws_iam_user.onprem.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "SendSuccessSignals"
        Effect = "Allow"
        Action = "cloudwatch:PutMetricData"
        # PutMetricData takes no resource; the namespace condition is what limits it.
        Resource = "*"
        Condition = {
          StringEquals = {
            "cloudwatch:namespace" = local.onprem_metric_namespace
          }
        }
      },
    ]
  })
}

# Fires when every one-hour period of silent_hours had no success, and clears once one has.
# Clock-aligned hours count only once they end, so it fires up to an hour past silent_hours; the
# backup's window is longer than a day, which AWS evaluates once an hour, so up to two.
resource "aws_cloudwatch_metric_alarm" "onprem" {
  for_each = { for name, alarm in local.onprem_alarms : name => alarm if alarm.enabled }

  alarm_name        = "shiro-mlops-data-onprem-${each.key}"
  alarm_description = each.value.alarm_description

  namespace   = local.onprem_metric_namespace
  metric_name = each.value.metric_name

  period              = local.onprem_alarm_period_seconds
  statistic           = "Sum"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  evaluation_periods  = each.value.silent_hours * 3600 / local.onprem_alarm_period_seconds
  datapoints_to_alarm = each.value.silent_hours * 3600 / local.onprem_alarm_period_seconds

  # As for the fetch alarms (infra/terraform/data/notifications.tf): a sliding window would read
  # older hours too and notify later still; the timezone is AWS's default, stated so that a plan
  # shows no difference.
  evaluation_window {
    wall_clock_window {
      timezone = "UTC"
    }
  }

  alarm_actions = [aws_sns_topic.notifications.arn]
  ok_actions    = [aws_sns_topic.notifications.arn]

  # A new alarm may change state within a minute; by then the topic must accept and forward it.
  depends_on = [
    aws_sns_topic_policy.notifications,
    aws_sns_topic_subscription.notify_discord,
  ]
}
