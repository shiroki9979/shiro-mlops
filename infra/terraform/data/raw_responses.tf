# The raw-responses bucket: every response the cloud fetcher received, written once and never
# changed (ADR-0021 §2.2, docs/reference/data-contracts.md §7).
resource "aws_s3_bucket" "raw_responses" {
  # SYNC(infra/terraform/bootstrap/main.tf): the bootstrap layer denies the CI roles changes to
  # shiro-mlops-data-* buckets; the name must not start with shiro-mlops-data-backup.
  bucket = "shiro-mlops-data-raw-responses-${data.aws_caller_identity.current.account_id}"

  # The objects are the only copy of what the sources returned. Removing the bucket takes a
  # person editing this block first (docs/how-to/deploy-aws-infrastructure.md §10).
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "raw_responses" {
  bucket = aws_s3_bucket.raw_responses.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Versions keep what an administrator's cleanup removed recoverable. No lifecycle rule: objects
# and their versions never expire or change storage class.
resource "aws_s3_bucket_versioning" "raw_responses" {
  bucket = aws_s3_bucket.raw_responses.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "raw_responses" {
  bucket = aws_s3_bucket.raw_responses.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Write once, for everyone, administrators included: an object is created only by a conditional
# single PutObject (If-None-Match: *), so nothing overwrites an existing key. There is no
# s3:ObjectCreationOperation exception, so UploadPart, which carries no If-None-Match, and hence
# every multipart upload is denied too. Nothing deletes an object or a version. Only Deny
# statements: access comes from each identity's own policy. An administrator cleaning up a bad
# object edits this policy by hand first (docs/how-to/deploy-aws-infrastructure.md §9).
resource "aws_s3_bucket_policy" "raw_responses" {
  bucket = aws_s3_bucket.raw_responses.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyWritesWithoutIfNoneMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.raw_responses.arn}/*"
        Condition = {
          Null = {
            "s3:if-none-match" = "true"
          }
        }
      },
      {
        Sid       = "DenyObjectDeletion"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${aws_s3_bucket.raw_responses.arn}/*"
      },
    ]
  })

  # S3 rejects concurrent changes to one bucket's configuration, so the public access block is
  # applied first.
  depends_on = [aws_s3_bucket_public_access_block.raw_responses]
}

# The on-prem host imports raw responses (ADR-0021 §2.8): it lists the bucket and downloads
# objects, and writes nothing. Only this read; each other use of the user gets its own policy.
resource "aws_iam_user_policy" "onprem_read_raw_responses" {
  name = "shiro-mlops-data-onprem-read-raw-responses"
  user = aws_iam_user.onprem.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ListRawResponses"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.raw_responses.arn
      },
      {
        Sid      = "DownloadRawResponses"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.raw_responses.arn}/*"
      },
    ]
  })
}
