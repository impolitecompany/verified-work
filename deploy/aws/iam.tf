# Two roles. The task role is what the service's own code can do in AWS. The execution role is
# what ECS uses to start the task: pull the image, write logs, read the secrets it injects.

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_region" "current" {}

locals {
  ecr_repository_arn = var.create_ecr_repository ? aws_ecr_repository.this[0].arn : var.ecr_repository_arn
  # Known at plan time, unlike the ARN of a repository that does not exist yet.
  pulls_from_ecr = var.create_ecr_repository || var.ecr_repository_arn != null

  injected_secret_arns = concat(
    [aws_secretsmanager_secret.database_url.arn],
    [for s in aws_secretsmanager_secret.app : s.arn],
    aws_secretsmanager_secret.tunnel_token[*].arn,
  )
}

# Only ECS tasks of this account and region may assume the roles.
data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:ecs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:*"]
    }
  }
}

# ---------------------------------------------------------------------------------------------
# Task role: kms:Sign and kms:GetPublicKey on the listed keys, and nothing else.
# ---------------------------------------------------------------------------------------------

resource "aws_iam_role" "task" {
  name               = "${var.name}-task"
  assume_role_policy = data.aws_iam_policy_document.assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "task" {
  count = length(var.kms_signing_key_arns) > 0 ? 1 : 0

  statement {
    sid       = "SignWithTheListedKeys"
    actions   = ["kms:Sign", "kms:GetPublicKey"]
    resources = var.kms_signing_key_arns
  }
}

# With an empty key list the role has no permission at all.
resource "aws_iam_role_policy" "task" {
  count = length(var.kms_signing_key_arns) > 0 ? 1 : 0

  name   = "kms-sign"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task[0].json
}

# ---------------------------------------------------------------------------------------------
# Execution role: pull the image, write logs, read the injected secrets.
# ---------------------------------------------------------------------------------------------

resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.assume.json
  tags               = var.tags
}

data "aws_iam_policy_document" "execution" {
  # ecr:GetAuthorizationToken does not take a resource, so "*" is the only form AWS accepts.
  dynamic "statement" {
    for_each = local.pulls_from_ecr ? [1] : []

    content {
      sid       = "EcrLogin"
      actions   = ["ecr:GetAuthorizationToken"]
      resources = ["*"]
    }
  }

  dynamic "statement" {
    for_each = local.pulls_from_ecr ? [1] : []

    content {
      sid       = "PullTheServiceImage"
      actions   = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]
      resources = [local.ecr_repository_arn]
    }
  }

  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.this.arn}:*"]
  }

  statement {
    sid       = "ReadInjectedSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.injected_secret_arns
  }
}

resource "aws_iam_role_policy" "execution" {
  name   = "start-task"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution.json
}
