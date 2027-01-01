# Data layer: the AWS resources that fetch external data in the cloud, back up on-prem data and
# notify when either, or the on-prem import, stops succeeding (ADR-0021 §2.8, §2.9). Only a person
# with administrator credentials applies it; the release PR's plan fails while it has unapplied
# changes. The bootstrap layer denies the CI roles these resources by name, so names follow the
# contract in docs/reference/terraform-state-and-deployment.md.
terraform {
  # S3 native locking (use_lockfile) is GA from 1.11.
  required_version = ">= 1.11.0"

  # Partial configuration, as in the other two layers: the bucket name comes from
  # -backend-config (the untracked infra/terraform/state.s3.tfbackend locally).
  backend "s3" {
    # SYNC(infra/terraform/bootstrap/main.tf): the plan role reads this key.
    key          = "data/terraform.tfstate"
    region       = "ap-northeast-1"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.73"
    }
    # Builds the Lambdas' zips from src/ at plan time (infra/terraform/data/fetch.tf,
    # infra/terraform/data/notifications.tf); only this layer uses it.
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
  }
}

provider "aws" {
  # SYNC(infra/terraform/bootstrap/main.tf): the backend block cannot read variables, so it
  # names the state bucket's region literally, as the other two layers do.
  region = "ap-northeast-1"

  default_tags {
    tags = {
      Project   = "shiro-mlops"
      ManagedBy = "Terraform"
      Layer     = "data"
    }
  }
}

# The on-prem host's identity for this layer (ADR-0021 §2.8): each ticket that needs it adds its
# own policy here. A person creates its access key with the AWS CLI, never Terraform, so the key
# stays out of state (docs/how-to/deploy-aws-infrastructure.md).
resource "aws_iam_user" "onprem" {
  name = "shiro-mlops-data-onprem"
}

# The account id makes the bucket names globally unique without being written into the repo.
data "aws_caller_identity" "current" {}

data "aws_region" "current" {}
