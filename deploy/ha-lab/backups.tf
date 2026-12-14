# S3-backed PostgreSQL PITR storage for WAL-G.
#
# The bucket is separate from the deployment artifact bucket so backup
# retention, lifecycle, and IAM can be managed independently. The lab defaults
# to force_destroy=true so `terraform destroy` cannot leave paid objects
# behind; set backup_force_destroy=false for a long-lived environment.

resource "aws_s3_bucket" "backups" {
  bucket        = "${var.name}-pitr-${random_id.suffix.hex}"
  force_destroy = var.backup_force_destroy

  tags = merge(local.tags, {
    Name = "${var.name}-pitr"
  })
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket = aws_s3_bucket.backups.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "backups" {
  bucket = aws_s3_bucket.backups.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {
      prefix = ""
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  rule {
    id     = "expire-old-backups"
    status = "Enabled"

    filter {
      prefix = ""
    }

    expiration {
      days = var.backup_retention_days
    }

    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.backups]
}

data "aws_iam_policy_document" "backup_access" {
  statement {
    sid       = "ListBackupBucket"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [aws_s3_bucket.backups.arn]
  }

  statement {
    sid = "ReadWriteBackupObjects"
    actions = [
      "s3:PutObject",
      "s3:GetObject",
      "s3:DeleteObject",
      "s3:AbortMultipartUpload",
      "s3:ListMultipartUploadParts",
    ]
    resources = ["${aws_s3_bucket.backups.arn}/*"]
  }
}

resource "aws_iam_role_policy" "backups" {
  name   = "${var.name}-pitr-access"
  role   = aws_iam_role.instance.id
  policy = data.aws_iam_policy_document.backup_access.json
}

resource "aws_ssm_parameter" "walg_prefix" {
  name        = "/${var.name}/walg-s3-prefix"
  description = "WAL-G S3 prefix used by the Patroni backup timer"
  type        = "String"
  value       = "s3://${aws_s3_bucket.backups.bucket}/wal"

  tags = local.tags
}
