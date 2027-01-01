# Notifications (ADR-0021 §2.9): each fetched source has an alarm that fires when no fetch has
# succeeded for too long. Every alarm of this layer publishes to one topic, which reaches people by
# email and, through a Lambda that runs shiro_mlops.discord, in Discord.
locals {
  # SYNC(infra/terraform/bootstrap/main.tf): data-layer names start with shiro-mlops-data-, and
  # its Lambda log groups with /aws/lambda/shiro-mlops-data-.
  notifications_topic_name = "shiro-mlops-data-notifications"
  notify_discord_name      = "shiro-mlops-data-notify-discord"

  # SYNC(infra/terraform/bootstrap/main.tf): the CI roles may not read values under this path.
  # Written by a person (docs/how-to/deploy-aws-infrastructure.md §9); Terraform only names it,
  # so its value never enters the state.
  discord_webhook_parameter = "/shiro-mlops/data/discord-webhook-url"

  # SYNC(src/shiro_mlops/raw_responses/metrics.py): what a successful cloud fetch sends. A
  # mismatch would leave every alarm firing for good; checked against the Python constants by
  # tests/unit/test_terraform_data_layer.py. The namespace belongs to the cloud fetch alone, so
  # an on-prem key cannot fake its signals.
  fetch_metric_namespace = "ShiroMlops/CloudFetch"
  fetch_metric_name      = "FetchSucceeded"
  fetch_metric_dimension = "Source"

  # SYNC(docs/how-to/handle-notifications.md): each alarm's description links to the section for
  # its kind of notification, as released on main.
  notifications_guide_url = "https://github.com/shiroki9979/shiro-mlops/blob/main/docs/how-to/handle-notifications.md"

  # SYNC(src/shiro_mlops/raw_responses/sources.py): NOTIFY_STEP_MINUTES, which every
  # notify_after_minutes is a multiple of; checked by tests/unit/test_terraform_data_layer.py. A
  # wall clock window supports only some periods, 5 minutes among them.
  fetch_alarm_period_seconds = 300

  # The forwarder imports only the standard library and the runtime's boto3 (ADR-0021 §4).
  notify_discord_package = "shiro_mlops/discord"
  notify_discord_files = setunion(
    ["shiro_mlops/__init__.py"],
    [for f in fileset("${local.src_dir}/${local.notify_discord_package}", "*.py") : "${local.notify_discord_package}/${f}"],
  )
}

# WHY-NOT(aws_sns_topic): not encrypted. CloudWatch can publish to an encrypted topic only with a
# customer managed KMS key that grants it use, a monthly charge to protect messages that hold no
# secret.
resource "aws_sns_topic" "notifications" {
  name = local.notifications_topic_name
}

# Replaces the default policy. Identities of this account still publish and subscribe through
# their own IAM policies; no other account or service can.
resource "aws_sns_topic_policy" "notifications" {
  arn = aws_sns_topic.notifications.arn

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AllowAlarmsOfThisAccountToPublish"
        Effect = "Allow"
        Principal = {
          Service = "cloudwatch.amazonaws.com"
        }
        Action   = "SNS:Publish"
        Resource = aws_sns_topic.notifications.arn
        Condition = {
          ArnLike = {
            "aws:SourceArn" = "arn:aws:cloudwatch:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:alarm:*"
          }
          StringEquals = {
            "aws:SourceAccount" = data.aws_caller_identity.current.account_id
          }
        }
      },
    ]
  })
}

# One alarm per listed source: adding or removing a source in
# src/shiro_mlops/raw_responses/sources.json adds or removes its alarm with no HCL change. It fires
# when every 5-minute period of the source's notify_after_minutes had no success, and clears once a
# period has one.
resource "aws_cloudwatch_metric_alarm" "fetch" {
  for_each = local.raw_sources

  alarm_name = "${local.fetch_name}-${each.key}"
  # The email and the Discord message both show this text, the only part of an alarm that can
  # carry the link. The section name is percent-encoded so that mail clients link all of it.
  alarm_description = "外部資料的雲端抓取：${each.key}\n處理方式：${local.notifications_guide_url}#${urlencode("抓取中斷")}"

  namespace   = local.fetch_metric_namespace
  metric_name = local.fetch_metric_name
  dimensions = {
    (local.fetch_metric_dimension) = each.key
  }

  period              = local.fetch_alarm_period_seconds
  statistic           = "Sum"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  evaluation_periods  = each.value.notify_after_minutes * 60 / local.fetch_alarm_period_seconds
  datapoints_to_alarm = each.value.notify_after_minutes * 60 / local.fetch_alarm_period_seconds

  # The default sliding window also reads periods older than these when some are empty, and one
  # success among them keeps the alarm OK past the threshold. A wall clock window reads exactly
  # these periods. UTC is AWS's default, stated so that a plan compares it with what AWS returns.
  evaluation_window {
    wall_clock_window {
      timezone = "UTC"
    }
  }

  alarm_actions = [aws_sns_topic.notifications.arn]
  ok_actions    = [aws_sns_topic.notifications.arn]

  # A new alarm may fire within a minute; by then the topic must accept and forward it.
  depends_on = [
    aws_sns_topic_policy.notifications,
    aws_sns_topic_subscription.notify_discord,
  ]
}

# Reproducible the same way as the fetcher's zip (infra/terraform/data/fetch.tf).
data "archive_file" "notify_discord" {
  type             = "zip"
  source_dir       = local.src_dir
  excludes         = setsubtract(fileset(local.src_dir, "**"), local.notify_discord_files)
  output_file_mode = "0644"
  output_path      = "${path.module}/build/notify-discord.zip"
}

resource "aws_iam_role" "notify_discord" {
  name = local.notify_discord_name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      },
    ]
  })
}

# No KMS statement, as for the fetch role: the parameter uses the AWS managed aws/ssm key.
resource "aws_iam_role_policy" "notify_discord" {
  name = local.notify_discord_name
  role = aws_iam_role.notify_discord.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadDiscordWebhookUrl"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter${local.discord_webhook_parameter}"
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.notify_discord.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "notify_discord" {
  function_name = local.notify_discord_name
  role          = aws_iam_role.notify_discord.arn
  # SYNC(src/shiro_mlops/discord/lambda_handler.py, src/shiro_mlops/discord/webhook.py): the
  # handler's module and name, the environment variable name, and a timeout above the time limits
  # there. They add up to 68 seconds: 8 to read the parameter, 3 requests of 10 and 30 of waits.
  # A request tries Discord's addresses in turn, so each further one that does not answer adds 30:
  # 248 for seven. The rest is for what no time limit bounds: the cold start, resolving names and a
  # response that trickles in. Checked against the Python constants by
  # tests/unit/test_terraform_data_layer.py.
  handler       = "shiro_mlops.discord.lambda_handler.handler"
  runtime       = "python3.13"
  architectures = ["arm64"]
  memory_size   = 128
  timeout       = 300

  filename         = data.archive_file.notify_discord.output_path
  source_code_hash = data.archive_file.notify_discord.output_base64sha256

  # The parameter's name only, never the webhook URL: the handler reads it from SSM on every run.
  environment {
    variables = {
      DISCORD_WEBHOOK_URL_PARAMETER = local.discord_webhook_parameter
    }
  }

  depends_on = [aws_cloudwatch_log_group.notify_discord, aws_iam_role_policy.notify_discord]
}

# A message Discord did not take is resent 1 and then 2 minutes later. Nothing watches this
# function: an email without a Discord message is the sign that forwarding failed. The event age
# is AWS's default (6 hours), stated so that a plan compares it with what AWS returns.
resource "aws_lambda_function_event_invoke_config" "notify_discord" {
  function_name                = aws_lambda_function.notify_discord.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 21600
}

resource "aws_cloudwatch_log_group" "notify_discord" {
  # Lambda writes to /aws/lambda/<function name>; the CI roles may not read its events.
  name              = "/aws/lambda/${local.notify_discord_name}"
  retention_in_days = 30
}

resource "aws_lambda_permission" "notify_discord" {
  statement_id  = "AllowNotificationsTopic"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.notify_discord.function_name
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.notifications.arn
}

# WHY-NOT(aws_sns_topic_subscription): the only one here. People subscribe their email with the AWS
# CLI (docs/how-to/deploy-aws-infrastructure.md §9): an address in this layer would need a secret
# variable and would enter the state.
resource "aws_sns_topic_subscription" "notify_discord" {
  topic_arn = aws_sns_topic.notifications.arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.notify_discord.arn

  depends_on = [aws_lambda_permission.notify_discord]
}
