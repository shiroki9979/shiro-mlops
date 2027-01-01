output "onprem_user_name" {
  value       = aws_iam_user.onprem.name
  description = "IAM user the on-prem host uses for the data layer; its access key is created by hand"
}

output "raw_responses_bucket_name" {
  value       = aws_s3_bucket.raw_responses.bucket
  description = "Write-once bucket the cloud fetcher writes raw responses into"
}

output "fetch_function_name" {
  value       = aws_lambda_function.fetch.function_name
  description = "Lambda function that fetches one source per scheduled event"
}

output "fetch_log_group_name" {
  value       = aws_cloudwatch_log_group.fetch.name
  description = "CloudWatch log group of the fetch function (30-day retention)"
}

output "backups_bucket_name" {
  value       = aws_s3_bucket.backups.bucket
  description = "Bucket the on-prem host backs up to; BACKUP_S3_BUCKET in its .env"
}

output "notifications_topic_arn" {
  value       = aws_sns_topic.notifications.arn
  description = "SNS topic every data-layer alarm publishes to; people subscribe their email to it with the AWS CLI"
}

output "notify_discord_log_group_name" {
  value       = aws_cloudwatch_log_group.notify_discord.name
  description = "CloudWatch log group of the function that forwards notifications to Discord (30-day retention)"
}
