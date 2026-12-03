resource "aws_ecr_repository" "api" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/${var.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_cluster" "this" {
  name = var.name

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn

  # The image's root filesystem is read-only; /tmp is a scratch volume.
  volume {
    name = "tmp"
  }

  container_definitions = jsonencode([
    {
      name                   = "api"
      image                  = "${aws_ecr_repository.api.repository_url}:${var.image_tag}"
      essential              = true
      readonlyRootFilesystem = true
      portMappings           = [{ containerPort = 8000, protocol = "tcp" }]
      mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
      linuxParameters        = { capabilities = { drop = ["ALL"] } }

      environment = [
        { name = "AGENT_ENV", value = "prod" },
        { name = "AGENT_RUNTIME", value = "aws" },
        { name = "AGENT_LLM_MODEL", value = "bedrock:${var.bedrock_model_id}" },
        { name = "AGENT_AWS_REGION", value = var.aws_region },
        { name = "AGENT_AUDIT_BACKEND", value = "postgres" },
        { name = "AGENT_REPLICAS", value = tostring(local.replicas) },
      ]

      # Injected by ECS at start; the values never appear in the task definition or in Terraform state.
      secrets = [
        { name = "AGENT_JWT_SECRET", valueFrom = aws_secretsmanager_secret.jwt.arn },
        { name = "AGENT_CHECKPOINT_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AGENT_DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn },
        { name = "AGENT_REDIS_URL", valueFrom = aws_secretsmanager_secret.redis_url.arn },
      ]

      healthCheck = {
        command     = ["CMD-SHELL", "python -c \"import urllib.request as u; u.urlopen('http://localhost:8000/healthz')\""]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }

      logConfiguration = {
        logDriver = "awslogs"

        options = {
          awslogs-group         = aws_cloudwatch_log_group.api.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "api"
        }
      }
    }
  ])
}

resource "aws_ecs_service" "api" {
  name            = "${var.name}-api"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.api.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"

  # Slow start-up (model client, migrations) must not trip the load balancer.
  health_check_grace_period_seconds = 60
  enable_execute_command            = false

  network_configuration {
    subnets          = var.task_subnet_ids
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  depends_on = [aws_lb_listener.https]
}
