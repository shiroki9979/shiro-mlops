variable "github_repo" {
  type = string
  # SYNC(infra/terraform/variables.tf): the plan and apply roles here and the site deploy role
  # there must trust the same repository.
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
