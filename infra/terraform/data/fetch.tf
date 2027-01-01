# The cloud fetcher (ADR-0021 §2.2): one Lambda runs shiro_mlops.raw_responses for one source per
# scheduled event and writes what it received into the raw-responses bucket.
locals {
  src_dir         = "${path.module}/../../../src"
  fetcher_package = "shiro_mlops/raw_responses"

  # SYNC(infra/terraform/bootstrap/main.tf): data-layer IAM names start with shiro-mlops-data-,
  # and its Lambda log groups with /aws/lambda/shiro-mlops-data-.
  fetch_name = "shiro-mlops-data-fetch"

  # The source list Python reads too (docs/reference/data-contracts.md §7): the schedules, the
  # retries and the timeout all come from it, never from a second copy here.
  raw_sources = {
    for s in jsondecode(file("${local.src_dir}/${local.fetcher_package}/sources.json")).sources :
    s.id => s
  }

  # The zip holds the top-level __init__.py and the subpackage's own modules and source list:
  # the fetcher imports only the standard library and the runtime's boto3 (ADR-0021 §2.8).
  fetcher_files = setunion(
    ["shiro_mlops/__init__.py"],
    [for f in fileset("${local.src_dir}/${local.fetcher_package}", "*.{py,json}") : "${local.fetcher_package}/${f}"],
  )

  # The slowest source's worst case: the waits before each retry, plus every attempt at its time
  # limit, a forecast's attempt being the file API request and then the download. The 30-second
  # margin covers what the per-socket-operation timeouts do not bound, the S3 write, sending the
  # success metric and the cold start.
  fetch_worst_case_seconds = max([
    for s in values(local.raw_sources) :
    sum(concat([0], s.retry_wait_seconds))
    + (length(s.retry_wait_seconds) + 1) * (s.request_timeout_seconds + coalesce(s.download_timeout_seconds, 0))
  ]...)
  fetch_timeout_seconds = local.fetch_worst_case_seconds + 30

  # SYNC(infra/terraform/bootstrap/main.tf): the CI roles may not read values under this path.
  # Written by a person (docs/how-to/deploy-aws-infrastructure.md §9); Terraform only names it,
  # so its value never enters the state.
  cwa_api_key_parameter = "/shiro-mlops/data/cwa-api-key"
}

# Reproducible: every entry gets mode 0644 and the provider's fixed timestamp, and anything under
# src/ outside fetcher_files (bytecode included) is excluded, so the same commit gives the same
# hash under any umask or cache state. The release PR's no-changes plan depends on it.
data "archive_file" "fetch" {
  type             = "zip"
  source_dir       = local.src_dir
  excludes         = setsubtract(fileset(local.src_dir, "**"), local.fetcher_files)
  output_file_mode = "0644"
  output_path      = "${path.module}/build/fetch.zip"
}

resource "aws_iam_role" "fetch" {
  name = local.fetch_name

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

# Only what one run does: put new objects (never list, read or delete them), read the CWA key
# parameter, report a success to the cloud fetch's own metric namespace, and write to the log
# group Terraform created. No KMS statement: the parameter uses the AWS managed aws/ssm key, whose
# policy cannot be changed; the first apply's acceptance confirms the decrypting read works.
resource "aws_iam_role_policy" "fetch" {
  name = local.fetch_name
  role = aws_iam_role.fetch.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteRawResponses"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.raw_responses.arn}/*"
      },
      {
        Sid      = "ReadCwaApiKey"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter${local.cwa_api_key_parameter}"
      },
      {
        Sid    = "ReportFetchSuccess"
        Effect = "Allow"
        Action = "cloudwatch:PutMetricData"
        # PutMetricData takes no resource; the namespace condition is what limits it.
        Resource = "*"
        Condition = {
          StringEquals = {
            "cloudwatch:namespace" = local.fetch_metric_namespace
          }
        }
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.fetch.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "fetch" {
  function_name = local.fetch_name
  role          = aws_iam_role.fetch.arn
  # SYNC(src/shiro_mlops/raw_responses/lambda_handler.py): the handler's module and name, the
  # environment variable names below and the schedules' event field; checked against the Python
  # constants by tests/unit/test_terraform_data_layer.py.
  handler       = "shiro_mlops.raw_responses.lambda_handler.handler"
  runtime       = "python3.13"
  architectures = ["arm64"]
  memory_size   = 256
  timeout       = local.fetch_timeout_seconds

  filename         = data.archive_file.fetch.output_path
  source_code_hash = data.archive_file.fetch.output_base64sha256

  # Names and the version only, no secret values: the handler reads the key from SSM.
  environment {
    variables = {
      RAW_RESPONSES_BUCKET  = aws_s3_bucket.raw_responses.bucket
      CWA_API_KEY_PARAMETER = local.cwa_api_key_parameter
      CODE_VERSION          = data.archive_file.fetch.output_sha256
    }
  }

  lifecycle {
    precondition {
      condition     = local.fetch_timeout_seconds <= 900
      error_message = "The slowest source's worst case plus 30 seconds exceeds Lambda's 900-second limit; shorten its retries or timeouts in sources.json."
    }
  }

  # Terraform creates the log group with its retention (the role cannot create one), and the
  # role can write before the first scheduled run.
  depends_on = [aws_cloudwatch_log_group.fetch, aws_iam_role_policy.fetch]
}

# A run that raises (every attempt failed, or the write failed) is resent 1 minute later and again
# 2 minutes after that; an event older than 10 minutes is dropped instead.
# SYNC(src/shiro_mlops/raw_responses/sources.json): a CWA run that uses up its retries waits
# 30 + 60 + 120 = 210 seconds, so its second resend would start no earlier than 600 seconds after
# the event and never runs: one resend, 8 attempts in all. A Taipower run waits 10 + 20 + 40 = 70
# seconds and gets both resends, as does a run of any source that fails at once. After that the
# next schedule fetches the source again: Taipower every 10 minutes, CWA hourly.
resource "aws_lambda_function_event_invoke_config" "fetch" {
  function_name                = aws_lambda_function.fetch.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 600
}

resource "aws_cloudwatch_log_group" "fetch" {
  # Lambda writes to /aws/lambda/<function name>; the CI roles may not read its events.
  name              = "/aws/lambda/${local.fetch_name}"
  retention_in_days = 30
}

# EventBridge Scheduler invokes the function through this role; Scheduler needs no resource-based
# permission on the function.
resource "aws_iam_role" "fetch_scheduler" {
  name = "${local.fetch_name}-scheduler"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "scheduler.amazonaws.com"
        }
        Action = "sts:AssumeRole"
        # Only schedules of this account may assume it (confused-deputy guard).
        Condition = {
          StringEquals = {
            "aws:SourceAccount" = data.aws_caller_identity.current.account_id
          }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "fetch_scheduler" {
  name = "${local.fetch_name}-scheduler"
  role = aws_iam_role.fetch_scheduler.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeFetch"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.fetch.arn
      },
    ]
  })
}

# One schedule per listed source: adding or removing a source in sources.json adds or removes
# its schedule with no HCL change. cron_minute is an hourly minute field, so UTC and Taiwan time
# give the same runs. Scheduler retries an invocation it could not deliver (throttling, the
# function unavailable) for up to 10 minutes and 3 times; a run that fails inside the function
# is retried by the asynchronous invoke config above.
resource "aws_scheduler_schedule" "fetch" {
  for_each = local.raw_sources

  name                         = "${local.fetch_name}-${each.key}"
  schedule_expression          = "cron(${each.value.cron_minute} * * * ? *)"
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.fetch.arn
    role_arn = aws_iam_role.fetch_scheduler.arn
    # The event shape src/shiro_mlops/raw_responses/lambda_handler.py reads (SYNC note above).
    input = jsonencode({ source = each.key })

    retry_policy {
      maximum_event_age_in_seconds = 600
      maximum_retry_attempts       = 3
    }
  }
}
