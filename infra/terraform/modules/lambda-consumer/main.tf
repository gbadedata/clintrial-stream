# =============================================================================
# infra/terraform/modules/lambda-consumer/main.tf
# =============================================================================
# The hot-path consumer: a Lambda function reading the Kinesis stream and
# writing trial state to DynamoDB (code: src/clintrial/consumer).
#
# What this module creates:
#   1. The Lambda function, its log group and a least-privilege execution role
#   2. The Kinesis event source mapping, with partial batch responses,
#      bisect-on-error, a retry limit and an SQS on-failure destination
#   3. An S3 bucket for quarantined records (invalid data that can never be
#      processed), private, encrypted and versioned
#   4. CloudWatch alarms: function errors, messages in the DLQ, and
#      quarantined records
#
# How failures flow:
#   - Invalid record      -> written to the quarantine bucket, batch continues
#   - Transient failure   -> reported in batchItemFailures, Lambda retries from
#                            that record (shard order preserved)
#   - Still failing after maximum_retry_attempts -> batch metadata sent to the
#                            DLQ, and the DLQ alarm fires

# -----------------------------------------------------------------------------
# Quarantine bucket
# -----------------------------------------------------------------------------
resource "aws_s3_bucket" "quarantine" {
  bucket        = var.quarantine_bucket_name
  force_destroy = var.force_destroy_quarantine

  tags = merge(var.tags, {
    Name      = var.quarantine_bucket_name
    Component = "quarantine"
  })
}

resource "aws_s3_bucket_public_access_block" "quarantine" {
  bucket = aws_s3_bucket.quarantine.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "quarantine" {
  bucket = aws_s3_bucket.quarantine.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "quarantine" {
  bucket = aws_s3_bucket.quarantine.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "quarantine" {
  bucket = aws_s3_bucket.quarantine.id

  rule {
    id     = "expire-quarantined-records"
    status = "Enabled"

    filter {
      prefix = "quarantine/"
    }

    expiration {
      days = var.quarantine_retention_days
    }

    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }
}

# -----------------------------------------------------------------------------
# Dead-letter queue (on-failure destination for the event source mapping)
# -----------------------------------------------------------------------------
resource "aws_sqs_queue" "dlq" {
  name                      = "${var.function_name}-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true

  tags = merge(var.tags, {
    Component = "dead-letter"
  })
}

# -----------------------------------------------------------------------------
# Logs
# -----------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "this" {
  name              = "/aws/lambda/${var.function_name}"
  retention_in_days = var.log_retention_days

  tags = merge(var.tags, {
    Component = "observability"
  })
}

# -----------------------------------------------------------------------------
# Execution role
# -----------------------------------------------------------------------------
data "aws_iam_policy_document" "assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "this" {
  name               = "${var.function_name}-role"
  assume_role_policy = data.aws_iam_policy_document.assume_role.json

  tags = merge(var.tags, {
    Component = "security"
  })
}

# Read access to the stream comes from the policy the kinesis-stream module
# already defines for consumers.
resource "aws_iam_role_policy_attachment" "stream_read" {
  role       = aws_iam_role.this.name
  policy_arn = var.stream_consumer_policy_arn
}

data "aws_iam_policy_document" "consumer" {
  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.this.arn}:*"]
  }

  statement {
    sid       = "ListStreamsForEventSourceMapping"
    actions   = ["kinesis:ListStreams"]
    resources = ["*"]
  }

  # TransactWriteItems is authorised per underlying action.
  statement {
    sid       = "WriteTrialState"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:ConditionCheckItem"]
    resources = [var.table_arn]
  }

  statement {
    sid       = "QuarantineInvalidRecords"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.quarantine.arn}/quarantine/*"]
  }

  statement {
    sid       = "SendFailedBatchesToDlq"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.dlq.arn]
  }
}

resource "aws_iam_role_policy" "consumer" {
  name   = "${var.function_name}-permissions"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.consumer.json
}

# -----------------------------------------------------------------------------
# The function
# -----------------------------------------------------------------------------
resource "aws_lambda_function" "this" {
  function_name    = var.function_name
  role             = aws_iam_role.this.arn
  runtime          = "python3.12"
  architectures    = ["x86_64"]
  handler          = "clintrial.consumer.handler.handler"
  filename         = var.package_path
  source_code_hash = filebase64sha256(var.package_path)
  memory_size      = var.memory_mb
  timeout          = var.timeout_seconds

  environment {
    variables = {
      APP_ENV             = var.app_env
      LOG_LEVEL           = var.log_level
      DYNAMODB_TABLE_NAME = var.table_name
      QUARANTINE_BUCKET   = aws_s3_bucket.quarantine.bucket
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.this,
    aws_iam_role_policy.consumer,
  ]

  tags = merge(var.tags, {
    Name      = var.function_name
    Component = "processing"
  })
}

# -----------------------------------------------------------------------------
# Kinesis -> Lambda
# -----------------------------------------------------------------------------
resource "aws_lambda_event_source_mapping" "stream" {
  event_source_arn                   = var.stream_arn
  function_name                      = aws_lambda_function.this.arn
  starting_position                  = "TRIM_HORIZON"
  batch_size                         = var.batch_size
  maximum_batching_window_in_seconds = var.batching_window_seconds
  parallelization_factor             = 1
  bisect_batch_on_function_error     = true
  maximum_retry_attempts             = var.maximum_retry_attempts
  maximum_record_age_in_seconds      = var.maximum_record_age_seconds
  function_response_types            = ["ReportBatchItemFailures"]

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.dlq.arn
    }
  }

  depends_on = [
    aws_iam_role_policy.consumer,
    aws_iam_role_policy_attachment.stream_read,
  ]
}

# -----------------------------------------------------------------------------
# Alarms
# -----------------------------------------------------------------------------
locals {
  alarm_actions = var.alarm_sns_topic_arn != null ? [var.alarm_sns_topic_arn] : []
}

resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name          = "${var.function_name}-errors"
  alarm_description   = "The consumer Lambda ${var.function_name} is failing invocations"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.this.function_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = merge(var.tags, {
    Component = "observability"
  })
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${var.function_name}-dlq-not-empty"
  alarm_description   = "Batches exhausted their retries and were sent to ${aws_sqs_queue.dlq.name}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  treat_missing_data  = "notBreaching"

  dimensions = {
    QueueName = aws_sqs_queue.dlq.name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = merge(var.tags, {
    Component = "observability"
  })
}

# Emitted by the function itself through the Embedded Metric Format.
resource "aws_cloudwatch_metric_alarm" "records_quarantined" {
  alarm_name          = "${var.function_name}-records-quarantined"
  alarm_description   = "Invalid records were quarantined to s3://${var.quarantine_bucket_name}/quarantine/"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "RecordsQuarantined"
  namespace           = "ClinTrialStream/Consumer"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"

  dimensions = {
    Environment = var.app_env
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = merge(var.tags, {
    Component = "observability"
  })
}
