# =============================================================================
# infra/terraform/modules/lambda-consumer/outputs.tf
# =============================================================================

output "function_name" {
  description = "Name of the consumer Lambda"
  value       = aws_lambda_function.this.function_name
}

output "function_arn" {
  description = "ARN of the consumer Lambda"
  value       = aws_lambda_function.this.arn
}

output "role_arn" {
  description = "ARN of the Lambda execution role"
  value       = aws_iam_role.this.arn
}

output "dlq_url" {
  description = "URL of the dead-letter queue"
  value       = aws_sqs_queue.dlq.url
}

output "quarantine_bucket" {
  description = "Bucket holding quarantined records"
  value       = aws_s3_bucket.quarantine.bucket
}
