# Image repository, log group, cluster, task definition and the one-task service.

resource "aws_ecr_repository" "this" {
  count = var.create_ecr_repository ? 1 : 0

  name                 = var.name
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = var.tags
}

resource "aws_ecr_lifecycle_policy" "this" {
  count = var.create_ecr_repository ? 1 : 0

  repository = aws_ecr_repository.this[0].name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 20 newest images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 20 }
      action       = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "this" {
  name              = "/ecs/${var.name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_ecs_cluster" "this" {
  name = var.name
  tags = var.tags
}

locals {
  # Defaults the service needs behind the tunnel; the caller's map wins on a clash.
  # VW_TRUSTED_PROXY_HOPS = 1: Cloudflare's edge is the one proxy that appends to
  # X-Forwarded-For, and the task accepts no connection from anywhere else.
  environment = merge(
    { PORT = tostring(var.container_port) },
    var.enable_cloudflare_tunnel ? { VW_BEHIND_PROXY = "1", VW_TRUSTED_PROXY_HOPS = "1" } : {},
    var.environment,
  )

  log_configuration = {
    for stream in ["service", "cloudflared"] : stream => {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.this.name
        "awslogs-region"        = data.aws_region.current.region
        "awslogs-stream-prefix" = stream
      }
    }
  }

  service_container = {
    name      = "service"
    image     = var.image
    essential = true

    environment = [for k, v in local.environment : { name = k, value = v }]

    # ECS resolves these when the task starts. A new secret value reaches the service only
    # through a new deployment.
    secrets = concat(
      [{ name = "DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn }],
      [for k, env_name in var.secrets : { name = env_name, valueFrom = aws_secretsmanager_secret.app[k].arn }],
    )

    # ECS ignores the HEALTHCHECK line of the Dockerfile, so the same check is repeated here.
    # /healthz answers 200 while the database answers.
    healthCheck = {
      command     = ["CMD-SHELL", "python -c \"import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz', timeout=4)\""]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 30
    }

    logConfiguration = local.log_configuration["service"]
  }

  # Ingress. cloudflared opens outbound connections to Cloudflare and forwards requests to the
  # service over localhost (containers of one Fargate task share a network namespace). It starts
  # only once the service is healthy. If it exits, the task is replaced.
  cloudflared_container = {
    name      = "cloudflared"
    image     = var.cloudflared_image
    essential = true
    command   = ["tunnel", "--no-autoupdate", "run"]

    secrets = var.enable_cloudflare_tunnel ? [
      { name = "TUNNEL_TOKEN", valueFrom = aws_secretsmanager_secret.tunnel_token[0].arn },
    ] : []

    dependsOn        = [{ containerName = "service", condition = "HEALTHY" }]
    logConfiguration = local.log_configuration["cloudflared"]
  }
}

resource "aws_ecs_task_definition" "this" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.execution.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }

  container_definitions = jsonencode(concat(
    [local.service_container],
    var.enable_cloudflare_tunnel ? [local.cloudflared_container] : [],
  ))

  tags = var.tags

  lifecycle {
    precondition {
      condition     = length(setintersection(keys(var.environment), concat(values(var.secrets), ["DATABASE_URL"]))) == 0
      error_message = "A variable may come from environment or from secrets, not both. DATABASE_URL always comes from the module's secret."
    }
  }
}

# Exactly ONE task, ever.
#
# The service takes per-process locks and runs in-process background timers for settlement and
# for data retention. Two tasks running at the same time would each fire those timers and would
# double-send. Therefore:
#   - desired_count is 0 or 1 and there is no autoscaling;
#   - a deployment stops the old task BEFORE it starts the new one
#     (deployment_minimum_healthy_percent = 0, deployment_maximum_percent = 100), which means a
#     short outage on every deployment, by design;
#   - availability zone rebalancing is off, because it starts a task before stopping one.
# Do not raise these numbers and do not start a second copy by hand with `aws ecs run-task`.
resource "aws_ecs_service" "this" {
  name            = var.name
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.this.arn
  launch_type     = "FARGATE"

  desired_count                      = var.desired_count
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  availability_zone_rebalancing      = "DISABLED"

  # ECS Exec is off: it would need Systems Manager permissions on the task role, and the task
  # role is limited to the two KMS actions.
  enable_execute_command = false

  # A deployment whose task never becomes healthy is rolled back to the last one that did.
  # The rollback obeys the same stop-before-start limits.
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = local.task_subnet_ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = var.assign_public_ip
  }

  tags = var.tags

  depends_on = [
    aws_iam_role_policy.execution,
    aws_secretsmanager_secret_version.database_url,
  ]
}
