output "ecr_repository_url" {
  description = "Where to push the image (null when the module did not create the repository)."
  value       = one(aws_ecr_repository.this[*].repository_url)
}

output "ecs_cluster_name" {
  description = "Cluster name, for `aws ecs update-service`."
  value       = aws_ecs_cluster.this.name
}

output "ecs_service_name" {
  description = "Service name, for `aws ecs update-service`."
  value       = aws_ecs_service.this.name
}

output "secret_arns" {
  description = "Secret name to ARN, for the secrets whose values the operator must set."
  value = merge(
    { for k, s in aws_secretsmanager_secret.app : k => s.arn },
    var.enable_cloudflare_tunnel ? { "cloudflare-tunnel-token" = aws_secretsmanager_secret.tunnel_token[0].arn } : {},
  )
}

output "database_url_secret_arn" {
  description = "Secret holding the database URL. Terraform writes its value."
  value       = aws_secretsmanager_secret.database_url.arn
}

output "db_address" {
  description = "Database host name. It resolves to a private address."
  value       = aws_db_instance.this.address
}

output "task_role_arn" {
  description = "Task role. Name it in the key policy of each signing key if the key policy does not delegate to IAM."
  value       = aws_iam_role.task.arn
}

output "execution_role_arn" {
  description = "Execution role."
  value       = aws_iam_role.execution.arn
}

output "log_group_name" {
  description = "CloudWatch log group of the task."
  value       = aws_cloudwatch_log_group.this.name
}

output "vpc_id" {
  description = "VPC in use."
  value       = local.vpc_id
}

output "task_security_group_id" {
  description = "Security group of the task."
  value       = aws_security_group.task.id
}

output "db_security_group_id" {
  description = "Security group of the database."
  value       = aws_security_group.db.id
}
