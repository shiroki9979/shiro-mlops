# The backup bucket: the daily database dumps and the model files of the on-prem host
# (ADR-0021 §2.7, docs/reference/data-contracts.md §8). Its objects are the only copy off the
# host, but not the originals, so unlike the raw responses the dumps expire.
resource "aws_s3_bucket" "backups" {
  # SYNC(infra/terraform/bootstrap/main.tf): the bootstrap layer denies the CI roles the objects of
  # shiro-mlops-data-backup* buckets and changes to shiro-mlops-data-* ones.
  bucket = "shiro-mlops-data-backups-${data.aws_caller_identity.current.account_id}"

  # Removing the bucket takes a person editing this block first
  # (docs/how-to/deploy-aws-infrastructure.md §10).
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket = aws_s3_bucket.backups.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "backups" {
  bucket = aws_s3_bucket.backups.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Only the dumps expire. Models, hand-off packages and data freezes (files/) have no expiry: the
# serving model may be older than any limit, and expiring by upload time would delete it.
# SYNC(src/shiro_mlops/backup.py): the dump prefixes, compared by
# tests/unit/test_terraform_data_layer.py.
resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    id     = "expire-daily-dumps"
    status = "Enabled"

    filter {
      prefix = "dumps/daily/"
    }

    expiration {
      days = 35
    }

    # In a versioned bucket an expiry only adds a delete marker; this frees the space.
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  rule {
    id     = "expire-monthly-dumps"
    status = "Enabled"

    filter {
      prefix = "dumps/monthly/"
    }

    expiration {
      days = 365
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  # Its own rule: S3 takes days or expired_object_delete_marker in one rule, not both.
  rule {
    id     = "remove-expired-dump-delete-markers"
    status = "Enabled"

    filter {
      prefix = "dumps/"
    }

    expiration {
      expired_object_delete_marker = true
    }
  }

  # The host's key cannot abort a multipart upload, so parts of a failed one would stay.
  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    # Empty filter: the whole bucket. The provider requires a filter or prefix on every rule.
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # AWS requires versioning to be enabled before noncurrent-version rules apply.
  depends_on = [aws_s3_bucket_versioning.backups]
}

# An object is created only while its key is free, by anyone, so a leaked host key cannot replace
# a backup. s3:ObjectCreationOperation is false for CreateMultipartUpload and UploadPart, which
# take no If-None-Match; completing the upload creates the object and must carry it. Only a Deny:
# access comes from each identity's own policy.
resource "aws_s3_bucket_policy" "backups" {
  bucket = aws_s3_bucket.backups.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyObjectCreationWithoutIfNoneMatch"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.backups.arn}/*"
        Condition = {
          Null = {
            "s3:if-none-match" = "true"
          }
          Bool = {
            "s3:ObjectCreationOperation" = "true"
          }
        }
      },
    ]
  })

  # S3 rejects concurrent changes to one bucket's configuration, so the public access block is
  # applied first.
  depends_on = [aws_s3_bucket_public_access_block.backups]
}

# The on-prem host backs up (ADR-0021 §2.8): it lists the bucket and creates objects. No read or
# delete, so its key can neither download the database nor remove a backup; a restore uses an
# administrator's short-lived credentials (docs/how-to/restore-on-prem-backup.md).
resource "aws_iam_user_policy" "onprem_write_backups" {
  name = "shiro-mlops-data-onprem-write-backups"
  user = aws_iam_user.onprem.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ListBackups"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.backups.arn
      },
      {
        Sid      = "UploadBackups"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.backups.arn}/*"
      },
    ]
  })
}
