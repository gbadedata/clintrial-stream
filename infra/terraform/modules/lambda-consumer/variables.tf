# =============================================================================
# infra/terraform/modules/lambda-consumer/variables.tf
# =============================================================================

# -----------------------------------------------------------------------------
# Required
# -----------------------------------------------------------------------------
variable "function_name" {
  description = "Name of the Lambda function"
  type        = string

  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,60}$", var.function_name))
    error_message = "function_name must be 1-60 chars, alphanumeric plus _- only."
  }
}

variable "package_path" {
  description = "Path to the deployment zip built by `make lambda-package`"
  type        = string
}

variable "stream_arn" {
  description = "ARN of the Kinesis stream to consume"
  type        = string
}

variable "stream_consumer_policy_arn" {
  description = "IAM policy granting read access to the stream (from the kinesis-stream module)"
  type        = string
}

variable "table_name" {
  description = "Name of the DynamoDB state table"
  type        = string
}

variable "table_arn" {
  description = "ARN of the DynamoDB state table"
  type        = string
}

variable "quarantine_bucket_name" {
  description = "Globally unique name for the quarantine bucket"
  type        = string
}

# -----------------------------------------------------------------------------
# Function configuration
# -----------------------------------------------------------------------------
variable "app_env" {
  description = "Value for APP_ENV (dev, staging or prod)"
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.app_env)
    error_message = "app_env must be dev, staging or prod."
  }
}

variable "log_level" {
  description = "Value for LOG_LEVEL"
  type        = string
  default     = "INFO"
}

variable "memory_mb" {
  description = "Lambda memory in MB (CPU scales with it)"
  type        = number
  default     = 256
}

variable "timeout_seconds" {
  description = "Lambda timeout in seconds"
  type        = number
  default     = 30
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the function"
  type        = number
  default     = 14
}

# -----------------------------------------------------------------------------
# Event source mapping
# -----------------------------------------------------------------------------
variable "batch_size" {
  description = "Maximum records per invocation"
  type        = number
  default     = 100

  validation {
    condition     = var.batch_size >= 1 && var.batch_size <= 10000
    error_message = "batch_size must be between 1 and 10000."
  }
}

variable "batching_window_seconds" {
  description = "How long Lambda waits to fill a batch"
  type        = number
  default     = 1
}

variable "maximum_retry_attempts" {
  description = "Retries for a failing batch before it goes to the DLQ"
  type        = number
  default     = 3
}

variable "maximum_record_age_seconds" {
  description = "Records older than this are sent to the DLQ instead of processed (-1 = no limit)"
  type        = number
  default     = 86400
}

# -----------------------------------------------------------------------------
# Quarantine and alarms
# -----------------------------------------------------------------------------
variable "quarantine_retention_days" {
  description = "Days to keep quarantined records"
  type        = number
  default     = 90
}

variable "force_destroy_quarantine" {
  description = "Allow terraform destroy to delete a non-empty quarantine bucket (dev only)"
  type        = bool
  default     = false
}

variable "alarm_sns_topic_arn" {
  description = "SNS topic for alarm notifications (null = no notifications)"
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags applied to every resource"
  type        = map(string)
  default     = {}
}
