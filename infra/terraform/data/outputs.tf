output "onprem_user_name" {
  value       = aws_iam_user.onprem.name
  description = "IAM user the on-prem host uses for the data layer; its access key is created by hand"
}
