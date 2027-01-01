variable "aws_region" {
  type        = string
  default     = "ap-northeast-1"
  description = "AWS region for deployments"
}

variable "environment" {
  type        = string
  default     = "dev"
  description = "Deployment environment (dev, staging, prod)"
}

variable "s3_bucket_name" {
  type        = string
  default     = "shiro-mlops-forecast-view"
  description = "Name of the S3 bucket for the Forecast View release artefacts"
}

variable "github_repo" {
  type = string
  # SYNC(infra/terraform/bootstrap/variables.tf): the site deploy role here and the plan and
  # apply roles there must trust the same repository.
  #
  # This repository's tokens carry both IDs in sub, and the roles compare sub as a whole string:
  # shortened to owner/repo, the value would make AWS refuse every AssumeRoleWithWebIdentity call.
  default     = "shiroki9979@92085403/shiro-mlops@1343924879"
  description = <<-EOT
    The part of the GitHub OIDC token's sub claim after "repo:" and before the event or ref, here
    <owner>@<owner ID>/<repo>@<repo ID>. To look it up, run
    `gh api repos/<owner>/<repo>/actions/oidc/customization/sub` and drop the leading "repo:" from
    sub_claim_prefix. Change this default rather than overriding it: CI passes no value.
  EOT
}

variable "budget_alert_email" {
  type        = string
  description = "Email address that receives the AWS Budgets cost alerts"
  # Keeps the personal address out of plan output and workflow logs.
  sensitive = true

  validation {
    condition     = can(regex("^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$", var.budget_alert_email))
    error_message = "budget_alert_email must be a valid email address."
  }
}
