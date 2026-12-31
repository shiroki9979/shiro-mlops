# Plans the data layer against a mocked AWS provider: no AWS credentials or state backend.
# What the layer may contain beyond these assertions (no policy or access key for the data-layer
# user yet) is checked by tests/unit/test_terraform_data_layer.py, since a Terraform test cannot
# list a configuration's resources.
mock_provider "aws" {}

run "data_layer_user_is_named_for_the_data_layer_deny_rules" {
  command = plan

  assert {
    condition     = aws_iam_user.onprem.name == "shiro-mlops-data-onprem"
    error_message = "The data-layer user must be named shiro-mlops-data-onprem."
  }

  assert {
    condition     = startswith(aws_iam_user.onprem.name, "shiro-mlops-data-")
    error_message = "Data-layer IAM identities must be named shiro-mlops-data-*, the prefix the bootstrap layer denies the apply role."
  }

  assert {
    condition     = output.onprem_user_name == "shiro-mlops-data-onprem"
    error_message = "The layer must output the data-layer user's name."
  }
}
