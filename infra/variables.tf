variable "aws_region" {
  description = "AWS region to deploy all resources into."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Base name prefix for AWS resources."
  type        = string
  default     = "tcg-stock-monitor"
}

variable "schedule_expression" {
  description = "EventBridge Scheduler expression (e.g. 'rate(1 hour)' or 'cron(0 * * * ? *)')."
  type        = string
  default     = "rate(1 hour)"
}

variable "schedule_timezone" {
  description = "IANA timezone used for cron schedules in EventBridge Scheduler."
  type        = string
  default     = "America/Los_Angeles"
}

variable "schedule_enabled" {
  description = "Whether the EventBridge hourly schedule is enabled (set false to pause AWS runs)."
  type        = bool
  default     = true
}

variable "enabled_sites" {
  description = "Optional comma-separated site filter for Lambda (leave empty to monitor all sites)."
  type        = string
  default     = ""
}

variable "enabled_targets" {
  description = "Optional comma-separated target ID filter for Lambda."
  type        = string
  default     = ""
}

variable "discord_webhook_url" {
  description = "Discord webhook URL for stock alerts (and errors/heartbeats if discord_ops_webhook_url is empty)."
  type        = string
  sensitive   = true
  default     = ""
}

variable "discord_ops_webhook_url" {
  description = "Optional separate Discord webhook URL for scraper errors, crashes, and hourly heartbeats (falls back to discord_webhook_url when empty)."
  type        = string
  sensitive   = true
  default     = ""
}

variable "discord_notify_on_no_change" {
  description = "Send an hourly Discord heartbeat when a run completes with no stock changes (set false for quiet boss-only stock alerts)."
  type        = bool
  default     = true
}

variable "discord_error_threshold" {
  description = "Consecutive failures per target before sending an error alert (2 = ignore single-run transient blips, alert on 2nd consecutive failure)."
  type        = number
  default     = 2
}

variable "discord_error_repeat_interval" {
  description = "Repeat reminder interval (in runs/hours) while a target continues failing."
  type        = number
  default     = 6
}

variable "image_tag" {
  description = "Container image tag in ECR to deploy to Lambda."
  type        = string
  default     = "latest"
}

variable "lambda_memory_mb" {
  description = "Lambda memory allocation in MB (2048 MB recommended for Chromium)."
  type        = number
  default     = 2048
}

variable "lambda_timeout_seconds" {
  description = "Lambda timeout in seconds (worst case: 5 targets x 2 attempts x ~40s + retry waits)."
  type        = number
  default     = 600
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention period in days."
  type        = number
  default     = 14
}

variable "monthly_budget_usd" {
  description = "Monthly AWS budget threshold in USD for cost alerts."
  type        = number
  default     = 5
}

variable "budget_alert_email" {
  description = "Optional email address to receive AWS Budget alerts (leave empty to disable)."
  type        = string
  default     = ""
}
