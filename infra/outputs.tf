output "ecr_repository_url" {
  description = "ECR repository URL for the monitor container image."
  value       = aws_ecr_repository.monitor.repository_url
}

output "s3_bucket_name" {
  description = "S3 bucket storing baselines/*.json and run_health.json."
  value       = aws_s3_bucket.state.bucket
}

output "lambda_function_name" {
  description = "Deployed Lambda function name."
  value       = aws_lambda_function.monitor.function_name
}

output "scheduler_name" {
  description = "EventBridge Scheduler schedule name."
  value       = aws_scheduler_schedule.monitor.name
}

output "scheduler_state" {
  description = "Whether the EventBridge Scheduler schedule is ENABLED or DISABLED."
  value       = aws_scheduler_schedule.monitor.state
}

output "cloudwatch_log_group" {
  description = "CloudWatch Log Group for Lambda invocations."
  value       = aws_cloudwatch_log_group.lambda.name
}
