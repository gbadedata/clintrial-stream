# =============================================================================
# infra/terraform/modules/dynamodb-table/main.tf
# =============================================================================
# The single-table state store (ADR-002): generic PK/SK keys, every item type
# in one table, so each access pattern is one Query.
#
# What this module creates:
#   1. The DynamoDB table (on-demand billing, encryption at rest, point-in-time
#      recovery)
#   2. A CloudWatch alarm on throttled requests

resource "aws_dynamodb_table" "this" {
  name                        = var.table_name
  billing_mode                = var.billing_mode
  hash_key                    = "PK"
  range_key                   = "SK"
  deletion_protection_enabled = var.deletion_protection

  attribute {
    name = "PK"
    type = "S"
  }

  attribute {
    name = "SK"
    type = "S"
  }

  # Continuous backups for the last 35 days; restores to any second.
  point_in_time_recovery {
    enabled = true
  }

  # Encryption at rest with the AWS-managed DynamoDB key.
  server_side_encryption {
    enabled = true
  }

  tags = merge(var.tags, {
    Name      = var.table_name
    Component = "state"
  })
}

# -----------------------------------------------------------------------------
# CloudWatch alarm: throttled requests
# -----------------------------------------------------------------------------
# On-demand tables rarely throttle, but a sudden burst above the previous peak
# can. Throttled writes surface as consumer retries, so alarm early.
resource "aws_cloudwatch_metric_alarm" "throttled_requests" {
  alarm_name          = "${var.table_name}-throttled-requests"
  alarm_description   = "Requests to ${var.table_name} are being throttled"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ThrottledRequests"
  namespace           = "AWS/DynamoDB"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"

  dimensions = {
    TableName = aws_dynamodb_table.this.name
  }

  alarm_actions = var.alarm_sns_topic_arn != null ? [var.alarm_sns_topic_arn] : []
  ok_actions    = var.alarm_sns_topic_arn != null ? [var.alarm_sns_topic_arn] : []

  tags = merge(var.tags, {
    Component = "observability"
  })
}
