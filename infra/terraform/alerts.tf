# Alerts (T32): one email topic, a daily watchdog, and alarms if a function keeps failing.

resource "aws_sns_topic" "alerts" {
  name = "job-radar-alerts"
}

# You get an email from AWS asking you to confirm this subscription; click the link once.
resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# --- The watchdog: same container image as the API, no public URL ---------------------

resource "aws_iam_role" "watchdog" {
  name = "job-radar-watchdog-lambda"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "watchdog_logs" {
  role       = aws_iam_role.watchdog.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Read the run logs and its own secrets; email the alerts topic. Nothing else.
resource "aws_iam_role_policy" "watchdog" {
  name = "read-run-logs-and-alert"
  role = aws_iam_role.watchdog.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.raw.arn
        Condition = { StringLike = { "s3:prefix" = ["prod/ops/*"] } }
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.raw.arn}/prod/ops/*"
      },
      {
        Effect = "Allow"
        Action = "ssm:GetParametersByPath"
        Resource = [
          "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${trimsuffix(local.ssm_prefix, "/")}",
          "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${local.ssm_prefix}*",
        ]
      },
      {
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" } }
      },
      {
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.alerts.arn
      },
      {
        # "Just posted" (stream/cloud.py): remember the tier A boards between rounds, one
        # DynamoDB item per company (the S3 file is the fallback without a table).
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = aws_dynamodb_table.stream_state.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.raw.arn}/prod/ops/stream/*"
      },
      {
        # ...and email new jobs that fit to the same topic as the daily triage digest.
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.digest.arn
      },
      {
        # The GitHub token that starts the daily workflow (kick.py). Its own path, outside
        # /job-radar/prod/, so the public API function can never read it.
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${local.kick_token_param}"
      },
    ]
  })
}

locals {
  kick_token_param = "/job-radar/ops/github-dispatch-token"
}

resource "aws_cloudwatch_log_group" "watchdog" {
  name              = "/aws/lambda/job-radar-watchdog"
  retention_in_days = 14
}

resource "aws_lambda_function" "watchdog" {
  function_name = "job-radar-watchdog"
  role          = aws_iam_role.watchdog.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
  architectures = ["arm64"]
  memory_size   = 512
  timeout       = 120

  environment {
    variables = {
      JOBRADAR_WATCHDOG              = "1"
      AWS_LWA_PASS_THROUGH_PATH      = "/events"
      JOBRADAR_SSM_PREFIX            = local.ssm_prefix
      JOBRADAR_API_ENV               = "prod"
      JOBRADAR_S3_BUCKET             = aws_s3_bucket.raw.bucket
      JOBRADAR_S3_PREFIX             = "prod"
      JOBRADAR_ALERT_TOPIC_ARN       = aws_sns_topic.alerts.arn
      JOBRADAR_KICK_TOKEN_PARAM      = local.kick_token_param
      JOBRADAR_GITHUB_REPO           = "ajinkyadesai-git/job-radar"
      JOBRADAR_JUST_POSTED_TOPIC_ARN = aws_sns_topic.digest.arn
      JOBRADAR_STREAM_TABLE          = aws_dynamodb_table.stream_state.name
    }
  }

  depends_on = [aws_cloudwatch_log_group.watchdog, aws_iam_role_policy_attachment.watchdog_logs]

  lifecycle {
    ignore_changes = [image_uri] # GitHub deploys keep it on the same image as the API
  }
}

# Every day at 03:47 UTC (7:47 pm PST / 8:47 pm PDT), late enough to catch a daily run GitHub started hours late.
resource "aws_cloudwatch_event_rule" "watchdog_daily" {
  name                = "job-radar-watchdog-daily"
  schedule_expression = "cron(47 3 * * ? *)" # 03:47 UTC: after GitHub's late-starting daily runs (seen up to 23:25 UTC); checks the previous UTC day
}

resource "aws_cloudwatch_event_target" "watchdog_daily" {
  rule = aws_cloudwatch_event_rule.watchdog_daily.name
  arn  = aws_lambda_function.watchdog.arn
}

resource "aws_lambda_permission" "watchdog_schedule" {
  statement_id  = "AllowDailySchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.watchdog.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.watchdog_daily.arn
}

# Every day at 14:17 UTC (6:17 am PST / 7:17 am PDT): start the daily GitHub workflow on
# time. GitHub's own cron started it 7-8 hours late most days and skipped Dec 7 entirely; it
# stays as a fallback, and both sides skip if a run already succeeded today.
resource "aws_cloudwatch_event_rule" "daily_kick" {
  name                = "job-radar-daily-kick"
  # 14:17 UTC (6:17 am PST), then retries at 15:17 and 16:17: each does nothing once a run
  # has done the work today (kick.py), so a missed or blocked start fixes itself.
  schedule_expression = "cron(17 14-16 * * ? *)"
}

resource "aws_cloudwatch_event_target" "daily_kick" {
  rule  = aws_cloudwatch_event_rule.daily_kick.name
  arn   = aws_lambda_function.watchdog.arn
  input = jsonencode({ action = "kick" })
}

resource "aws_lambda_permission" "daily_kick" {
  statement_id  = "AllowDailyKick"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.watchdog.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.daily_kick.arn
}

# Every 15 minutes: check the tier A boards and email jobs that fit as soon as they're posted
# (stream/cloud.py). Turn it off with: terraform apply -var just_posted_enabled=false
resource "aws_cloudwatch_event_rule" "just_posted" {
  name                = "job-radar-just-posted"
  schedule_expression = "rate(15 minutes)"
  state               = var.just_posted_enabled ? "ENABLED" : "DISABLED"
}

resource "aws_cloudwatch_event_target" "just_posted" {
  rule  = aws_cloudwatch_event_rule.just_posted.name
  arn   = aws_lambda_function.watchdog.arn
  input = jsonencode({ action = "poll" })
}

resource "aws_lambda_permission" "just_posted" {
  statement_id  = "AllowJustPosted"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.watchdog.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.just_posted.arn
}

# --- Alarms: email if a function errors (the watchdog failing silently would be worst) --

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each = {
    watchdog = { function = aws_lambda_function.watchdog.function_name, threshold = 1 }
    api      = { function = aws_lambda_function.api.function_name, threshold = 5 }
  }

  alarm_name          = "job-radar-${each.key}-errors"
  alarm_description   = "${each.value.function} returned errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value.function }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = each.value.threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
