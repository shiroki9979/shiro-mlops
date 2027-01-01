# Plans the data layer against a mocked AWS provider: no AWS credentials or state backend.
# override_during = plan gives the mocked computed attributes (ARNs) known values at plan time,
# so the policies can be decoded and compared. The archive provider is real: the plan builds the
# fetcher's zip from src/. What the layer may contain beyond these assertions (its resource
# inventory, prevent_destroy, no data source reading the key parameter) is checked by
# tests/unit/test_terraform_data_layer.py, since a Terraform test cannot list a configuration's
# resources or read lifecycle settings. infra/terraform/data/tests/notifications.tftest.hcl covers
# infra/terraform/data/notifications.tf and infra/terraform/data/onprem_notifications.tf.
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

  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "shiro-mlops-data-raw-responses-111122223333"
      arn = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333"
    }
  }

  mock_resource "aws_lambda_function" {
    defaults = {
      arn = "arn:aws:lambda:ap-northeast-1:111122223333:function:shiro-mlops-data-fetch"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:ap-northeast-1:111122223333:log-group:/aws/lambda/shiro-mlops-data-fetch"
    }
  }
}

# The mocked aws_s3_bucket above is the raw-responses bucket; the backup bucket gets its own ARN.
override_resource {
  target          = aws_s3_bucket.backups
  override_during = plan
  values = {
    id  = "shiro-mlops-data-backups-111122223333"
    arn = "arn:aws:s3:::shiro-mlops-data-backups-111122223333"
  }
}

# The two roles are both aws_iam_role, so each gets its own ARN.
override_resource {
  target          = aws_iam_role.fetch
  override_during = plan
  values = {
    arn = "arn:aws:iam::111122223333:role/shiro-mlops-data-fetch"
  }
}

override_resource {
  target          = aws_iam_role.fetch_scheduler
  override_during = plan
  values = {
    arn = "arn:aws:iam::111122223333:role/shiro-mlops-data-fetch-scheduler"
  }
}

run "data_layer_user_is_named_for_the_data_layer_deny_rules" {
  command = plan

  assert {
    condition     = aws_iam_user.onprem.name == "shiro-mlops-data-onprem"
    error_message = "The data-layer user must be named shiro-mlops-data-onprem."
  }

  assert {
    condition     = startswith(aws_iam_user.onprem.name, "shiro-mlops-data-")
    error_message = "Data-layer IAM identities must be named shiro-mlops-data-*, the prefix the bootstrap layer denies the apply role."
  }

  assert {
    condition     = output.onprem_user_name == "shiro-mlops-data-onprem"
    error_message = "The layer must output the data-layer user's name."
  }
}

run "raw_responses_bucket_is_private_versioned_encrypted_and_never_expires" {
  command = plan

  assert {
    condition     = aws_s3_bucket.raw_responses.bucket == "shiro-mlops-data-raw-responses-111122223333"
    error_message = "The raw-responses bucket must be shiro-mlops-data-raw-responses-<account id>, the account id read from the caller's identity."
  }

  assert {
    condition     = !startswith(aws_s3_bucket.raw_responses.bucket, "shiro-mlops-data-backup")
    error_message = "The bootstrap layer treats shiro-mlops-data-backup* as backups, whose objects the plan role may not read."
  }

  assert {
    condition     = aws_s3_bucket.raw_responses.force_destroy != true
    error_message = "Destroying the bucket must never delete its objects."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.raw_responses.bucket == aws_s3_bucket.raw_responses.id
      && aws_s3_bucket_public_access_block.raw_responses.block_public_acls
      && aws_s3_bucket_public_access_block.raw_responses.block_public_policy
      && aws_s3_bucket_public_access_block.raw_responses.ignore_public_acls
      && aws_s3_bucket_public_access_block.raw_responses.restrict_public_buckets
    )
    error_message = "All four public access block settings must be on for the raw-responses bucket."
  }

  assert {
    condition = (
      aws_s3_bucket_versioning.raw_responses.bucket == aws_s3_bucket.raw_responses.id
      && aws_s3_bucket_versioning.raw_responses.versioning_configuration[0].status == "Enabled"
    )
    error_message = "The raw-responses bucket must be versioned."
  }

  assert {
    condition = (
      aws_s3_bucket_server_side_encryption_configuration.raw_responses.bucket == aws_s3_bucket.raw_responses.id
      && [
        for rule in aws_s3_bucket_server_side_encryption_configuration.raw_responses.rule :
        rule.apply_server_side_encryption_by_default[0].sse_algorithm
      ] == ["AES256"]
    )
    error_message = "The raw-responses bucket must encrypt objects by default with SSE-S3."
  }
}

run "raw_responses_bucket_policy_only_denies_unconditional_writes_and_deletes" {
  command = plan

  assert {
    condition     = aws_s3_bucket_policy.raw_responses.bucket == aws_s3_bucket.raw_responses.id
    error_message = "The write-once policy must be attached to the raw-responses bucket."
  }

  # No s3:ObjectCreationOperation exception: an UploadPart carries no If-None-Match, so
  # multipart uploads are denied too and every write is a single conditional PutObject.
  assert {
    condition = jsondecode(aws_s3_bucket_policy.raw_responses.policy).Statement == [
      {
        Sid       = "DenyWritesWithoutIfNoneMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333/*"
        Condition = {
          Null = {
            "s3:if-none-match" = "true"
          }
        }
      },
      {
        Sid       = "DenyObjectDeletion"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333/*"
      },
    ]
    error_message = "The bucket policy must deny, to every principal, object writes without If-None-Match (with no multipart exception) and deleting objects or object versions."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_s3_bucket_policy.raw_responses.policy).Statement : s.Effect == "Deny"
    ])
    error_message = "The raw-responses bucket policy must hold no Allow: access comes from the identities' own policies."
  }
}

run "fetch_function_runs_the_raw_responses_handler_from_a_source_only_zip" {
  command = plan

  assert {
    condition = (
      aws_lambda_function.fetch.function_name == "shiro-mlops-data-fetch"
      && aws_lambda_function.fetch.handler == "shiro_mlops.raw_responses.lambda_handler.handler"
      && aws_lambda_function.fetch.role == "arn:aws:iam::111122223333:role/shiro-mlops-data-fetch"
    )
    error_message = "The function must be shiro-mlops-data-fetch, run the raw_responses Lambda handler and use its own role."
  }

  # Unset, the mocked plan leaves reserved_concurrent_executions null; AWS's default is -1.
  assert {
    condition = (
      aws_lambda_function.fetch.runtime == "python3.13"
      && aws_lambda_function.fetch.architectures == tolist(["arm64"])
      && aws_lambda_function.fetch.memory_size == 256
      && length(aws_lambda_function.fetch.vpc_config) == 0
      && coalesce(aws_lambda_function.fetch.reserved_concurrent_executions, -1) == -1
    )
    error_message = "The function must be python3.13 on arm64 with 256 MB, outside any VPC and without reserved concurrency."
  }

  # Names and the version only: the key itself is read from SSM at run time.
  assert {
    condition = aws_lambda_function.fetch.environment[0].variables == tomap({
      RAW_RESPONSES_BUCKET  = "shiro-mlops-data-raw-responses-111122223333"
      CWA_API_KEY_PARAMETER = "/shiro-mlops/data/cwa-api-key"
      CODE_VERSION          = data.archive_file.fetch.output_sha256
    })
    error_message = "The function's environment must hold only the bucket name, the key parameter's name and the zip's SHA-256 as the code version."
  }

  assert {
    condition = (
      aws_lambda_function.fetch.filename == data.archive_file.fetch.output_path
      && aws_lambda_function.fetch.source_code_hash == data.archive_file.fetch.output_base64sha256
      && can(regex("^[0-9a-f]{64}$", data.archive_file.fetch.output_sha256))
    )
    error_message = "The function must deploy the zip the plan built and track its hash."
  }

  # The zip holds exactly the files that are not excluded from src/: the top-level __init__.py
  # and the raw_responses subpackage's own modules and source list, with no bytecode, tests or
  # other subpackages. Every entry gets mode 0644 whatever the checkout's umask.
  assert {
    condition = (
      data.archive_file.fetch.type == "zip"
      && data.archive_file.fetch.output_file_mode == "0644"
      && contains(setsubtract(fileset(data.archive_file.fetch.source_dir, "**"), data.archive_file.fetch.excludes), "shiro_mlops/__init__.py")
      && contains(setsubtract(fileset(data.archive_file.fetch.source_dir, "**"), data.archive_file.fetch.excludes), "shiro_mlops/raw_responses/lambda_handler.py")
      && contains(setsubtract(fileset(data.archive_file.fetch.source_dir, "**"), data.archive_file.fetch.excludes), "shiro_mlops/raw_responses/sources.json")
      && alltrue([
        for f in setsubtract(fileset(data.archive_file.fetch.source_dir, "**"), data.archive_file.fetch.excludes) :
        f == "shiro_mlops/__init__.py" || can(regex("^shiro_mlops/raw_responses/[^/]+\\.py$", f)) || f == "shiro_mlops/raw_responses/sources.json"
      ])
    )
    error_message = "The zip must hold only shiro_mlops/__init__.py and the raw_responses modules and sources.json, each with mode 0644."
  }

  assert {
    condition = (
      aws_lambda_function_event_invoke_config.fetch.function_name == aws_lambda_function.fetch.function_name
      && aws_lambda_function_event_invoke_config.fetch.maximum_retry_attempts == 2
      && aws_lambda_function_event_invoke_config.fetch.maximum_event_age_in_seconds == 600
      && length(aws_lambda_function_event_invoke_config.fetch.destination_config) == 0
    )
    error_message = "Asynchronous invocations must retry at most twice and keep an event at most 10 minutes, with no failure destination."
  }
}

run "fetch_timeout_covers_the_slowest_source_plus_30_seconds" {
  command = plan

  # Per source: the waits before each retry, plus every attempt at its time limit; a forecast's
  # attempt is the file API request and then the download (docs/reference/data-contracts.md §7).
  assert {
    condition = aws_lambda_function.fetch.timeout >= 30 + max([
      for s in jsondecode(file("../../../src/shiro_mlops/raw_responses/sources.json")).sources :
      sum(concat([0], s.retry_wait_seconds))
      + (length(s.retry_wait_seconds) + 1) * (s.request_timeout_seconds + (s.download_timeout_seconds == null ? 0 : s.download_timeout_seconds))
    ]...)
    error_message = "The timeout must cover the slowest source's worst case plus 30 seconds."
  }

  assert {
    condition     = aws_lambda_function.fetch.timeout <= 900
    error_message = "The timeout must not exceed Lambda's 900-second limit."
  }
}

run "fetch_log_group_keeps_30_days_under_the_denied_prefix" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_log_group.fetch.name == "/aws/lambda/${aws_lambda_function.fetch.function_name}"
      && startswith(aws_cloudwatch_log_group.fetch.name, "/aws/lambda/shiro-mlops-data-")
      && aws_cloudwatch_log_group.fetch.retention_in_days == 30
    )
    error_message = "The function's log group must be /aws/lambda/<function name>, under the prefix the bootstrap layer denies the CI roles, and keep 30 days."
  }
}

run "fetch_role_only_writes_objects_reads_the_key_reports_successes_and_writes_its_logs" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.fetch.assume_role_policy).Statement == [
      {
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      },
    ]
    error_message = "Only Lambda may assume the fetch role."
  }

  assert {
    condition = (
      aws_iam_role_policy.fetch.role == aws_iam_role.fetch.name
      && startswith(aws_iam_role_policy.fetch.name, "shiro-mlops-data-")
    )
    error_message = "The fetch policy must be attached to the fetch role and named shiro-mlops-data-*."
  }

  # No s3:ListBucket, GetObject or DeleteObject, and no KMS statement: the AWS managed aws/ssm
  # key's policy cannot be changed (the first apply's acceptance confirms the decrypting read).
  assert {
    condition = jsondecode(aws_iam_role_policy.fetch.policy).Statement == [
      {
        Sid      = "WriteRawResponses"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333/*"
      },
      {
        Sid      = "ReadCwaApiKey"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:ap-northeast-1:111122223333:parameter/shiro-mlops/data/cwa-api-key"
      },
      {
        Sid      = "ReportFetchSuccess"
        Effect   = "Allow"
        Action   = "cloudwatch:PutMetricData"
        Resource = "*"
        Condition = {
          StringEquals = {
            "cloudwatch:namespace" = "ShiroMlops/CloudFetch"
          }
        }
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:ap-northeast-1:111122223333:log-group:/aws/lambda/shiro-mlops-data-fetch:*"
      },
    ]
    error_message = "The fetch role may only put raw-response objects, get the CWA key parameter, send metrics to the cloud fetch's namespace and write streams of its own log group."
  }
}

run "one_schedule_per_listed_source_invokes_the_function_with_its_id" {
  command = plan

  assert {
    condition = toset(keys(aws_scheduler_schedule.fetch)) == toset([
      for s in jsondecode(file("../../../src/shiro_mlops/raw_responses/sources.json")).sources : s.id
    ])
    error_message = "There must be exactly one schedule per source in sources.json."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(file("../../../src/shiro_mlops/raw_responses/sources.json")).sources :
      aws_scheduler_schedule.fetch[s.id].schedule_expression == "cron(${s.cron_minute} * * * ? *)"
    ])
    error_message = "Each schedule must run at its source's cron_minute every hour."
  }

  # Today's list, from the brief: Taipower every 10 minutes, the observation at :10, the
  # forecasts at :40.
  assert {
    condition = {
      for id, schedule in aws_scheduler_schedule.fetch : id => schedule.schedule_expression
      } == {
      taipower_supply_demand          = "cron(*/10 * * * ? *)"
      taipower_regional_supply_demand = "cron(*/10 * * * ? *)"
      taipower_unit_generation        = "cron(*/10 * * * ? *)"
      cwa_observation                 = "cron(10 * * * ? *)"
      cwa_forecast_f_d0047_089        = "cron(40 * * * ? *)"
      cwa_forecast_f_d0047_091        = "cron(40 * * * ? *)"
    }
    error_message = "The schedules must be Taipower every 10 minutes, the observation at :10 and the two forecasts at :40."
  }

  assert {
    condition = alltrue([
      for id, schedule in aws_scheduler_schedule.fetch :
      startswith(schedule.name, "shiro-mlops-data-")
      && schedule.schedule_expression_timezone == "UTC"
      && schedule.flexible_time_window[0].mode == "OFF"
    ])
    error_message = "Every schedule must be named shiro-mlops-data-*, expressed in UTC and have no flexible time window."
  }

  assert {
    condition = alltrue([
      for id, schedule in aws_scheduler_schedule.fetch :
      schedule.target[0].arn == "arn:aws:lambda:ap-northeast-1:111122223333:function:shiro-mlops-data-fetch"
      && schedule.target[0].role_arn == "arn:aws:iam::111122223333:role/shiro-mlops-data-fetch-scheduler"
      && jsondecode(schedule.target[0].input) == { source = id }
    ])
    error_message = "Every schedule must invoke the fetch function as the scheduler role with the event {\"source\": <id>}."
  }

  assert {
    condition = alltrue([
      for id, schedule in aws_scheduler_schedule.fetch :
      schedule.target[0].retry_policy[0].maximum_event_age_in_seconds == 600
      && schedule.target[0].retry_policy[0].maximum_retry_attempts == 3
      && length(schedule.target[0].dead_letter_config) == 0
    ])
    error_message = "The Scheduler must keep an event at most 10 minutes and retry it at most 3 times, with no dead-letter queue."
  }
}

run "scheduler_role_only_invokes_the_fetch_function" {
  command = plan

  assert {
    condition = (
      aws_iam_role.fetch_scheduler.name == "shiro-mlops-data-fetch-scheduler"
      && jsondecode(aws_iam_role.fetch_scheduler.assume_role_policy).Statement == [
        {
          Effect = "Allow"
          Principal = {
            Service = "scheduler.amazonaws.com"
          }
          Action = "sts:AssumeRole"
          Condition = {
            StringEquals = {
              "aws:SourceAccount" = "111122223333"
            }
          }
        },
      ]
    )
    error_message = "Only EventBridge Scheduler, acting for this account, may assume shiro-mlops-data-fetch-scheduler."
  }

  assert {
    condition = (
      aws_iam_role_policy.fetch_scheduler.role == aws_iam_role.fetch_scheduler.name
      && startswith(aws_iam_role_policy.fetch_scheduler.name, "shiro-mlops-data-")
      && jsondecode(aws_iam_role_policy.fetch_scheduler.policy).Statement == [
        {
          Sid      = "InvokeFetch"
          Effect   = "Allow"
          Action   = "lambda:InvokeFunction"
          Resource = "arn:aws:lambda:ap-northeast-1:111122223333:function:shiro-mlops-data-fetch"
        },
      ]
    )
    error_message = "The scheduler role may only invoke the fetch function."
  }
}

run "data_layer_user_only_lists_and_downloads_raw_responses" {
  command = plan

  assert {
    condition = (
      aws_iam_user_policy.onprem_read_raw_responses.user == aws_iam_user.onprem.name
      && aws_iam_user_policy.onprem_read_raw_responses.name == "shiro-mlops-data-onprem-read-raw-responses"
      && jsondecode(aws_iam_user_policy.onprem_read_raw_responses.policy).Statement == [
        {
          Sid      = "ListRawResponses"
          Effect   = "Allow"
          Action   = "s3:ListBucket"
          Resource = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333"
        },
        {
          Sid      = "DownloadRawResponses"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = "arn:aws:s3:::shiro-mlops-data-raw-responses-111122223333/*"
        },
      ]
    )
    error_message = "The data-layer user's raw-responses policy may only list the bucket and get its objects."
  }
}

run "backup_bucket_is_named_for_the_deny_rules_private_versioned_and_encrypted" {
  command = plan

  assert {
    condition     = aws_s3_bucket.backups.bucket == "shiro-mlops-data-backups-111122223333"
    error_message = "The backup bucket must be shiro-mlops-data-backups-<account id>, the account id read from the caller's identity."
  }

  assert {
    condition     = startswith(aws_s3_bucket.backups.bucket, "shiro-mlops-data-backup")
    error_message = "The bootstrap layer denies the CI roles the objects of shiro-mlops-data-backup* buckets only."
  }

  assert {
    condition     = aws_s3_bucket.backups.force_destroy != true
    error_message = "Destroying the bucket must never delete its objects."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.backups.bucket == aws_s3_bucket.backups.id
      && aws_s3_bucket_public_access_block.backups.block_public_acls
      && aws_s3_bucket_public_access_block.backups.block_public_policy
      && aws_s3_bucket_public_access_block.backups.ignore_public_acls
      && aws_s3_bucket_public_access_block.backups.restrict_public_buckets
    )
    error_message = "All four public access block settings must be on for the backup bucket."
  }

  assert {
    condition = (
      aws_s3_bucket_versioning.backups.bucket == aws_s3_bucket.backups.id
      && aws_s3_bucket_versioning.backups.versioning_configuration[0].status == "Enabled"
    )
    error_message = "The backup bucket must be versioned."
  }

  assert {
    condition = (
      aws_s3_bucket_server_side_encryption_configuration.backups.bucket == aws_s3_bucket.backups.id
      && [
        for rule in aws_s3_bucket_server_side_encryption_configuration.backups.rule :
        rule.apply_server_side_encryption_by_default[0].sse_algorithm
      ] == ["AES256"]
    )
    error_message = "The backup bucket must encrypt objects by default with SSE-S3."
  }
}

run "backup_bucket_policy_denies_creating_an_object_without_if_none_match" {
  command = plan

  # s3:ObjectCreationOperation is false for the multipart steps that take no conditional header,
  # so only they are exempt; the request that creates the object is not.
  assert {
    condition = (
      aws_s3_bucket_policy.backups.bucket == aws_s3_bucket.backups.id
      && jsondecode(aws_s3_bucket_policy.backups.policy).Statement == [
        {
          Sid       = "DenyObjectCreationWithoutIfNoneMatch"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:PutObject"
          Resource  = "arn:aws:s3:::shiro-mlops-data-backups-111122223333/*"
          Condition = {
            Null = {
              "s3:if-none-match" = "true"
            }
            Bool = {
              "s3:ObjectCreationOperation" = "true"
            }
          }
        },
      ]
    )
    error_message = "The backup bucket policy must only deny, to every principal, creating an object without If-None-Match."
  }
}

run "only_backup_dumps_expire" {
  command = plan

  # files/ holds the models, hand-off packages and data freezes. A rule for the whole bucket
  # would reach them too, and its prefix is not one of these.
  assert {
    condition = [
      for rule in aws_s3_bucket_lifecycle_configuration.backups.rule : rule.filter[0].prefix
      if anytrue([
        length(rule.expiration) > 0,
        length(rule.noncurrent_version_expiration) > 0,
        length(rule.transition) > 0,
        length(rule.noncurrent_version_transition) > 0,
      ])
    ] == ["dumps/daily/", "dumps/monthly/", "dumps/"]
    error_message = "Only rules for the dumps may expire or move objects: no rule may reach the models, hand-off packages or data freezes."
  }

  assert {
    condition = {
      for rule in aws_s3_bucket_lifecycle_configuration.backups.rule :
      rule.filter[0].prefix => [rule.expiration[0].days, rule.noncurrent_version_expiration[0].noncurrent_days]
      if length(rule.noncurrent_version_expiration) > 0
      } == {
      "dumps/daily/"   = [35, 1]
      "dumps/monthly/" = [365, 1]
    }
    error_message = "Daily dumps must expire after 35 days and monthly ones after 365, their versions a day later."
  }

  assert {
    condition = [
      for rule in aws_s3_bucket_lifecycle_configuration.backups.rule :
      rule.expiration[0].expired_object_delete_marker
      if length(rule.expiration) > 0 && length(rule.noncurrent_version_expiration) == 0
    ] == [true]
    error_message = "The delete markers of expired dumps must be removed."
  }

  assert {
    condition = [
      for rule in aws_s3_bucket_lifecycle_configuration.backups.rule :
      rule.abort_incomplete_multipart_upload[0].days_after_initiation
      if length(rule.abort_incomplete_multipart_upload) > 0
    ] == [7]
    error_message = "Incomplete multipart uploads must be aborted after 7 days."
  }

  assert {
    condition = alltrue([
      for rule in aws_s3_bucket_lifecycle_configuration.backups.rule : rule.status == "Enabled"
    ])
    error_message = "Every lifecycle rule must be enabled."
  }
}

run "data_layer_user_only_lists_and_uploads_backups" {
  command = plan

  assert {
    condition = (
      aws_iam_user_policy.onprem_write_backups.user == aws_iam_user.onprem.name
      && aws_iam_user_policy.onprem_write_backups.name == "shiro-mlops-data-onprem-write-backups"
      && jsondecode(aws_iam_user_policy.onprem_write_backups.policy).Statement == [
        {
          Sid      = "ListBackups"
          Effect   = "Allow"
          Action   = "s3:ListBucket"
          Resource = "arn:aws:s3:::shiro-mlops-data-backups-111122223333"
        },
        {
          Sid      = "UploadBackups"
          Effect   = "Allow"
          Action   = "s3:PutObject"
          Resource = "arn:aws:s3:::shiro-mlops-data-backups-111122223333/*"
        },
      ]
    )
    error_message = "The data-layer user's backup policy may only list the bucket and put objects: no read and no delete."
  }
}

run "data_layer_identities_are_named_for_the_deny_rules_on_the_default_path" {
  command = plan

  assert {
    condition = alltrue([
      for name in [
        aws_iam_role.fetch.name,
        aws_iam_role.fetch_scheduler.name,
        aws_iam_role_policy.fetch.name,
        aws_iam_role_policy.fetch_scheduler.name,
        aws_iam_user_policy.onprem_read_raw_responses.name,
        aws_iam_user_policy.onprem_write_backups.name,
        aws_lambda_function.fetch.function_name,
      ] : startswith(name, "shiro-mlops-data-")
    ])
    error_message = "Every data-layer IAM identity, policy and function must be named shiro-mlops-data-*."
  }

  # The bootstrap layer's Deny matches role/ and user/ ARNs on the default path only.
  assert {
    condition = alltrue([
      for path in [aws_iam_role.fetch.path, aws_iam_role.fetch_scheduler.path, aws_iam_user.onprem.path] :
      coalesce(path, "/") == "/"
    ])
    error_message = "Data-layer IAM identities must sit on the default path /."
  }
}

run "outputs_name_the_buckets_function_and_log_group" {
  command = plan

  assert {
    condition = (
      output.raw_responses_bucket_name == "shiro-mlops-data-raw-responses-111122223333"
      && output.backups_bucket_name == "shiro-mlops-data-backups-111122223333"
      && output.fetch_function_name == "shiro-mlops-data-fetch"
      && output.fetch_log_group_name == "/aws/lambda/shiro-mlops-data-fetch"
    )
    error_message = "The layer must output the raw-responses and backup buckets, the fetch function and its log group names."
  }
}
