# Plans the data layer's notifications (infra/terraform/data/notifications.tf,
# infra/terraform/data/onprem_notifications.tf) against a mocked AWS provider, as
# infra/terraform/data/tests/data.tftest.hcl does for the rest of the layer. That the metric names, the
# environment variable and the timeout agree with the Python code, that the how-to sections the
# alarms link to exist, and that nothing subscribes an email or takes a secret variable is checked
# by tests/unit/test_terraform_data_layer.py.
mock_provider "aws" {
  override_during = plan

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111122223333"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "ap-northeast-1"
    }
  }

  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"
    }
  }
}

override_resource {
  target          = aws_lambda_function.notify_discord
  override_during = plan
  values = {
    arn = "arn:aws:lambda:ap-northeast-1:111122223333:function:shiro-mlops-data-notify-discord"
  }
}

override_resource {
  target          = aws_iam_role.notify_discord
  override_during = plan
  values = {
    arn = "arn:aws:iam::111122223333:role/shiro-mlops-data-notify-discord"
  }
}

override_resource {
  target          = aws_cloudwatch_log_group.notify_discord
  override_during = plan
  values = {
    arn = "arn:aws:logs:ap-northeast-1:111122223333:log-group:/aws/lambda/shiro-mlops-data-notify-discord"
  }
}

run "one_alarm_per_listed_source_watches_its_own_metric_series" {
  command = plan

  assert {
    condition = toset(keys(aws_cloudwatch_metric_alarm.fetch)) == toset([
      for s in jsondecode(file("../../../src/shiro_mlops/raw_responses/sources.json")).sources : s.id
    ])
    error_message = "There must be exactly one alarm per source in sources.json."
  }

  assert {
    condition = alltrue([
      for id, alarm in aws_cloudwatch_metric_alarm.fetch :
      alarm.alarm_name == "shiro-mlops-data-fetch-${id}"
      && alarm.namespace == "ShiroMlops/CloudFetch"
      && alarm.metric_name == "FetchSucceeded"
      && alarm.dimensions == tomap({ Source = id })
    ])
    error_message = "Each alarm must be named shiro-mlops-data-fetch-<source> and watch the source's own series of the cloud fetch's success metric."
  }

  # The free tier covers 10 custom metrics and 10 alarms a month. The on-prem import and backup
  # take one of each, beside one metric series and one alarm per source here.
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.fetch) + 2 <= 10
    error_message = "The sources' alarms and metric series plus the on-prem import's and backup's must stay within the 10 of each that are free."
  }
}

run "an_alarm_fires_when_every_period_of_the_threshold_had_no_success" {
  command = plan

  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.fetch) :
      alarm.period == 300
      && alarm.statistic == "Sum"
      && alarm.comparison_operator == "LessThanThreshold"
      && alarm.threshold == 1
      && alarm.treat_missing_data == "breaching"
    ])
    error_message = "A 5-minute period with a sum below 1, or with no data, must count as breaching."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(file("../../../src/shiro_mlops/raw_responses/sources.json")).sources :
      aws_cloudwatch_metric_alarm.fetch[s.id].evaluation_periods == s.notify_after_minutes / 5
      && aws_cloudwatch_metric_alarm.fetch[s.id].datapoints_to_alarm == s.notify_after_minutes / 5
    ])
    error_message = "Both the evaluation periods and the datapoints to alarm must be the source's notify_after_minutes divided by 5."
  }

  # Today's thresholds: 60 minutes for Taipower and 180 for CWA.
  assert {
    condition = {
      for id, alarm in aws_cloudwatch_metric_alarm.fetch : id => alarm.evaluation_periods
      } == {
      taipower_supply_demand          = 12
      taipower_regional_supply_demand = 12
      taipower_unit_generation        = 12
      cwa_observation                 = 36
      cwa_forecast_f_d0047_089        = 36
      cwa_forecast_f_d0047_091        = 36
    }
    error_message = "Taipower's alarms must look at 12 periods and CWA's at 36."
  }

  # A sliding window, the default, reads older periods too and would notify later.
  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.fetch) :
      alarm.evaluation_window[0].wall_clock_window[0].timezone == "UTC"
    ])
    error_message = "Every alarm must use a wall clock evaluation window in UTC."
  }
}

run "an_alarm_publishes_firing_and_recovery_to_the_topic" {
  command = plan

  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.fetch) :
      alarm.alarm_actions == toset(["arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"])
      && alarm.ok_actions == toset(["arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"])
      && length(coalesce(alarm.insufficient_data_actions, [])) == 0
      && coalesce(alarm.actions_enabled, true)
    ])
    error_message = "Entering ALARM and returning to OK must both publish to the topic, and INSUFFICIENT_DATA must do nothing."
  }
}

run "an_alarm_description_names_the_source_and_links_to_the_guide" {
  command = plan

  assert {
    condition = alltrue([
      for id, alarm in aws_cloudwatch_metric_alarm.fetch :
      alarm.alarm_description == join("\n", [
        "外部資料的雲端抓取：${id}",
        "處理方式：https://github.com/shiroki9979/shiro-mlops/blob/main/docs/how-to/handle-notifications.md#%E6%8A%93%E5%8F%96%E4%B8%AD%E6%96%B7",
      ])
    ])
    error_message = "Each description must be the source's name and the link to the how-to section for interrupted fetches."
  }

  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.fetch) :
      !can(regex("arn:|[0-9]{12}", alarm.alarm_description))
    ])
    error_message = "A description is shown outside the account and must hold no account ID or ARN."
  }
}

run "the_topic_is_unencrypted_and_only_this_accounts_alarms_may_publish" {
  command = plan

  assert {
    condition = (
      aws_sns_topic.notifications.name == "shiro-mlops-data-notifications"
      && aws_sns_topic.notifications.kms_master_key_id == null
    )
    error_message = "The topic must be shiro-mlops-data-notifications, unencrypted: CloudWatch could not publish to it without a customer managed key."
  }

  assert {
    condition = (
      aws_sns_topic_policy.notifications.arn == aws_sns_topic.notifications.arn
      && jsondecode(aws_sns_topic_policy.notifications.policy).Statement == [
        {
          Sid    = "AllowAlarmsOfThisAccountToPublish"
          Effect = "Allow"
          Principal = {
            Service = "cloudwatch.amazonaws.com"
          }
          Action   = "SNS:Publish"
          Resource = "arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"
          Condition = {
            ArnLike = {
              "aws:SourceArn" = "arn:aws:cloudwatch:ap-northeast-1:111122223333:alarm:*"
            }
            StringEquals = {
              "aws:SourceAccount" = "111122223333"
            }
          }
        },
      ]
    )
    error_message = "The topic policy must let only CloudWatch, for an alarm of this account, publish, and let nobody else publish or subscribe."
  }
}

run "the_topic_invokes_the_forwarder_and_nothing_else_does" {
  command = plan

  assert {
    condition = (
      aws_sns_topic_subscription.notify_discord.topic_arn == aws_sns_topic.notifications.arn
      && aws_sns_topic_subscription.notify_discord.protocol == "lambda"
      && aws_sns_topic_subscription.notify_discord.endpoint == "arn:aws:lambda:ap-northeast-1:111122223333:function:shiro-mlops-data-notify-discord"
      && aws_sns_topic_subscription.notify_discord.redrive_policy == null
    )
    error_message = "The forwarding function must be subscribed to the topic, with no dead-letter queue."
  }

  assert {
    condition = (
      aws_lambda_permission.notify_discord.function_name == "shiro-mlops-data-notify-discord"
      && aws_lambda_permission.notify_discord.action == "lambda:InvokeFunction"
      && aws_lambda_permission.notify_discord.principal == "sns.amazonaws.com"
      && aws_lambda_permission.notify_discord.source_arn == "arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"
    )
    error_message = "Only SNS, for this topic, may invoke the forwarding function."
  }

  assert {
    condition = (
      aws_lambda_function_event_invoke_config.notify_discord.function_name == "shiro-mlops-data-notify-discord"
      && aws_lambda_function_event_invoke_config.notify_discord.maximum_retry_attempts == 2
      && length(aws_lambda_function_event_invoke_config.notify_discord.destination_config) == 0
      && length(aws_lambda_function.notify_discord.dead_letter_config) == 0
    )
    error_message = "A failed run must be resent at most twice, with no failure destination or dead-letter queue."
  }
}

run "the_forwarder_runs_the_discord_handler_from_a_source_only_zip" {
  command = plan

  # Unset, the mocked plan leaves reserved_concurrent_executions null; AWS's default is -1.
  assert {
    condition = (
      aws_lambda_function.notify_discord.function_name == "shiro-mlops-data-notify-discord"
      && aws_lambda_function.notify_discord.handler == "shiro_mlops.discord.lambda_handler.handler"
      && aws_lambda_function.notify_discord.role == "arn:aws:iam::111122223333:role/shiro-mlops-data-notify-discord"
      && aws_lambda_function.notify_discord.runtime == "python3.13"
      && aws_lambda_function.notify_discord.architectures == tolist(["arm64"])
      && aws_lambda_function.notify_discord.memory_size == 128
      && length(aws_lambda_function.notify_discord.vpc_config) == 0
      && coalesce(aws_lambda_function.notify_discord.reserved_concurrent_executions, -1) == -1
    )
    error_message = "The forwarder must run the discord handler as its own role on python3.13 and arm64 with 128 MB, outside any VPC and without reserved concurrency."
  }

  assert {
    condition = aws_lambda_function.notify_discord.environment[0].variables == tomap({
      DISCORD_WEBHOOK_URL_PARAMETER = "/shiro-mlops/data/discord-webhook-url"
    })
    error_message = "The forwarder's environment must hold only the name of the webhook URL's parameter."
  }

  assert {
    condition = (
      aws_lambda_function.notify_discord.filename == data.archive_file.notify_discord.output_path
      && aws_lambda_function.notify_discord.source_code_hash == data.archive_file.notify_discord.output_base64sha256
      && data.archive_file.notify_discord.output_path != data.archive_file.fetch.output_path
      && data.archive_file.notify_discord.output_file_mode == "0644"
    )
    error_message = "The forwarder must deploy its own zip, built by the plan with every entry at mode 0644, and track its hash."
  }

  assert {
    condition = (
      contains(setsubtract(fileset(data.archive_file.notify_discord.source_dir, "**"), data.archive_file.notify_discord.excludes), "shiro_mlops/__init__.py")
      && contains(setsubtract(fileset(data.archive_file.notify_discord.source_dir, "**"), data.archive_file.notify_discord.excludes), "shiro_mlops/discord/lambda_handler.py")
      && alltrue([
        for f in setsubtract(fileset(data.archive_file.notify_discord.source_dir, "**"), data.archive_file.notify_discord.excludes) :
        f == "shiro_mlops/__init__.py" || can(regex("^shiro_mlops/discord/[^/]+\\.py$", f))
      ])
    )
    error_message = "The forwarder's zip must hold only shiro_mlops/__init__.py and the discord modules."
  }
}

run "the_forwarders_role_only_reads_the_webhook_parameter_and_writes_its_logs" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.notify_discord.assume_role_policy).Statement == [
      {
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      },
    ]
    error_message = "Only Lambda may assume the forwarder's role."
  }

  assert {
    condition = (
      aws_iam_role_policy.notify_discord.role == aws_iam_role.notify_discord.name
      && jsondecode(aws_iam_role_policy.notify_discord.policy).Statement == [
        {
          Sid      = "ReadDiscordWebhookUrl"
          Effect   = "Allow"
          Action   = "ssm:GetParameter"
          Resource = "arn:aws:ssm:ap-northeast-1:111122223333:parameter/shiro-mlops/data/discord-webhook-url"
        },
        {
          Sid      = "WriteOwnLogs"
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "arn:aws:logs:ap-northeast-1:111122223333:log-group:/aws/lambda/shiro-mlops-data-notify-discord:*"
        },
      ]
    )
    error_message = "The forwarder's role may only get the webhook URL's parameter and write streams of its own log group."
  }

  assert {
    condition = (
      aws_cloudwatch_log_group.notify_discord.name == "/aws/lambda/${aws_lambda_function.notify_discord.function_name}"
      && aws_cloudwatch_log_group.notify_discord.retention_in_days == 30
    )
    error_message = "The forwarder's log group must be /aws/lambda/<function name> and keep 30 days."
  }
}

run "notification_resources_are_named_for_the_deny_rules_on_the_default_path" {
  command = plan

  assert {
    condition = alltrue([
      for name in concat(
        [
          aws_sns_topic.notifications.name,
          aws_lambda_function.notify_discord.function_name,
          aws_iam_role.notify_discord.name,
          aws_iam_role_policy.notify_discord.name,
        ],
        [for alarm in values(aws_cloudwatch_metric_alarm.fetch) : alarm.alarm_name],
      ) : startswith(name, "shiro-mlops-data-")
    ])
    error_message = "The topic, the alarms, the forwarder and its role and policy must be named shiro-mlops-data-*."
  }

  # The bootstrap layer's Deny matches role/ ARNs on the default path only.
  assert {
    condition     = coalesce(aws_iam_role.notify_discord.path, "/") == "/"
    error_message = "The forwarder's role must sit on the default path /."
  }
}

run "outputs_name_the_topic_and_the_forwarders_log_group" {
  command = plan

  assert {
    condition = (
      output.notifications_topic_arn == "arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"
      && output.notify_discord_log_group_name == "/aws/lambda/shiro-mlops-data-notify-discord"
    )
    error_message = "The layer must output the topic's ARN for the email subscription command and the forwarder's log group name."
  }
}

# The defaults of infra/terraform/data/variables.tf. The PR that turns an alarm on changes its
# default there and the expectation here (docs/how-to/deploy-aws-infrastructure.md §9).
run "neither_on_prem_alarm_exists_by_default" {
  command = plan

  assert {
    condition = (
      var.onprem_import_alarm_enabled == false
      && var.onprem_backup_alarm_enabled == false
      && length(aws_cloudwatch_metric_alarm.onprem) == 0
    )
    error_message = "With both variables at their defaults the layer must create no on-prem alarm."
  }
}

run "the_import_alarm_is_enabled_on_its_own_and_looks_at_24_hours" {
  command = plan

  variables {
    onprem_import_alarm_enabled = true
    onprem_backup_alarm_enabled = false
  }

  assert {
    condition     = keys(aws_cloudwatch_metric_alarm.onprem) == ["import"]
    error_message = "Enabling the import's alarm must create that alarm alone."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.onprem["import"].alarm_name == "shiro-mlops-data-onprem-import"
      && aws_cloudwatch_metric_alarm.onprem["import"].namespace == "ShiroMlops/OnPrem"
      && aws_cloudwatch_metric_alarm.onprem["import"].metric_name == "ImportSucceeded"
      && length(coalesce(aws_cloudwatch_metric_alarm.onprem["import"].dimensions, {})) == 0
    )
    error_message = "The import's alarm must be shiro-mlops-data-onprem-import and watch ImportSucceeded, which has no dimension."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.onprem["import"].period == 3600
      && aws_cloudwatch_metric_alarm.onprem["import"].evaluation_periods == 24
      && aws_cloudwatch_metric_alarm.onprem["import"].datapoints_to_alarm == 24
    )
    error_message = "The import's alarm must fire when all of the last 24 one-hour periods are breaching."
  }

  assert {
    condition = aws_cloudwatch_metric_alarm.onprem["import"].alarm_description == join("\n", [
      "地端匯入",
      "處理方式：https://github.com/shiroki9979/shiro-mlops/blob/main/docs/how-to/handle-notifications.md#%E5%9C%B0%E7%AB%AF%E5%8C%AF%E5%85%A5%E5%81%9C%E6%93%BA",
    ])
    error_message = "The description must be the item's name and the link to the how-to section for a stalled import."
  }
}

run "the_backup_alarm_is_enabled_on_its_own_and_looks_at_48_hours" {
  command = plan

  variables {
    onprem_import_alarm_enabled = false
    onprem_backup_alarm_enabled = true
  }

  assert {
    condition     = keys(aws_cloudwatch_metric_alarm.onprem) == ["backup"]
    error_message = "Enabling the backup's alarm must create that alarm alone."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.onprem["backup"].alarm_name == "shiro-mlops-data-onprem-backup"
      && aws_cloudwatch_metric_alarm.onprem["backup"].namespace == "ShiroMlops/OnPrem"
      && aws_cloudwatch_metric_alarm.onprem["backup"].metric_name == "BackupSucceeded"
      && length(coalesce(aws_cloudwatch_metric_alarm.onprem["backup"].dimensions, {})) == 0
    )
    error_message = "The backup's alarm must be shiro-mlops-data-onprem-backup and watch BackupSucceeded, which has no dimension."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.onprem["backup"].period == 3600
      && aws_cloudwatch_metric_alarm.onprem["backup"].evaluation_periods == 48
      && aws_cloudwatch_metric_alarm.onprem["backup"].datapoints_to_alarm == 48
    )
    error_message = "The backup's alarm must fire when all of the last 48 one-hour periods are breaching."
  }

  assert {
    condition = aws_cloudwatch_metric_alarm.onprem["backup"].alarm_description == join("\n", [
      "地端備份",
      "處理方式：https://github.com/shiroki9979/shiro-mlops/blob/main/docs/how-to/handle-notifications.md#%E5%9C%B0%E7%AB%AF%E5%82%99%E4%BB%BD%E5%81%9C%E6%93%BA",
    ])
    error_message = "The description must be the item's name and the link to the how-to section for a stalled backup."
  }
}

run "the_on_prem_alarms_treat_silence_as_breaching_and_publish_to_the_topic" {
  command = plan

  variables {
    onprem_import_alarm_enabled = true
    onprem_backup_alarm_enabled = true
  }

  assert {
    condition = (
      length(aws_cloudwatch_metric_alarm.onprem) == 2
      && alltrue([
        for alarm in values(aws_cloudwatch_metric_alarm.onprem) :
        alarm.statistic == "Sum"
        && alarm.comparison_operator == "LessThanThreshold"
        && alarm.threshold == 1
        && alarm.treat_missing_data == "breaching"
        && alarm.evaluation_window[0].wall_clock_window[0].timezone == "UTC"
      ])
    )
    error_message = "An hour with a sum below 1, or with no data, must count as breaching, in clock-aligned hours."
  }

  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.onprem) :
      alarm.alarm_actions == toset(["arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"])
      && alarm.ok_actions == toset(["arn:aws:sns:ap-northeast-1:111122223333:shiro-mlops-data-notifications"])
      && length(coalesce(alarm.insufficient_data_actions, [])) == 0
      && coalesce(alarm.actions_enabled, true)
    ])
    error_message = "Entering ALARM and returning to OK must both publish to the topic, and INSUFFICIENT_DATA must do nothing."
  }

  assert {
    condition = alltrue([
      for alarm in values(aws_cloudwatch_metric_alarm.onprem) :
      !can(regex("arn:|[0-9]{12}", alarm.alarm_description))
    ])
    error_message = "A description is shown outside the account and must hold no account ID or ARN."
  }

  # The free tier covers 10 custom metrics and 10 alarms a month.
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.fetch) + length(aws_cloudwatch_metric_alarm.onprem) == 8
    error_message = "With both on-prem alarms enabled the layer must have 8 alarms, each on its own metric."
  }
}

run "the_on_prem_user_may_only_send_metrics_to_its_own_namespace" {
  command = plan

  assert {
    condition = (
      aws_iam_user_policy.onprem_send_success_signals.name == "shiro-mlops-data-onprem-send-success-signals"
      && aws_iam_user_policy.onprem_send_success_signals.user == "shiro-mlops-data-onprem"
      && jsondecode(aws_iam_user_policy.onprem_send_success_signals.policy).Statement == [
        {
          Sid      = "SendSuccessSignals"
          Effect   = "Allow"
          Action   = "cloudwatch:PutMetricData"
          Resource = "*"
          Condition = {
            StringEquals = {
              "cloudwatch:namespace" = "ShiroMlops/OnPrem"
            }
          }
        },
      ]
    )
    error_message = "The on-prem user's policy for signals may only put metric data, and only in the on-prem namespace."
  }

  assert {
    condition     = alltrue([for alarm in values(aws_cloudwatch_metric_alarm.fetch) : alarm.namespace != "ShiroMlops/OnPrem"])
    error_message = "The on-prem namespace must not be the cloud fetch's, or a leaked host key could fake its signals."
  }
}
