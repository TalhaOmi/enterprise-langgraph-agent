output "alb_dns_name" {
  description = "Where the API answers (HTTPS). Point your DNS name at this."
  value       = aws_lb.this.dns_name
}

output "ecr_repository_url" {
  description = "Push the image here: docker tag ... <url>:<image_tag>"
  value       = aws_ecr_repository.api.repository_url
}

output "jwt_secret_arn" {
  description = "Set its value before starting tasks: aws secretsmanager put-secret-value --secret-id <arn> --secret-string <random 32+ chars>"
  value       = aws_secretsmanager_secret.jwt.arn
}

output "ecs_cluster_name" {
  description = "ECS cluster."
  value       = aws_ecs_cluster.this.name
}

output "ecs_service_name" {
  description = "ECS service. Scale with: aws ecs update-service --desired-count N"
  value       = aws_ecs_service.api.name
}

output "log_group" {
  description = "CloudWatch log group for the API."
  value       = aws_cloudwatch_log_group.api.name
}

output "task_role_arn" {
  description = "Role the application runs as. It can only invoke the configured Bedrock model."
  value       = aws_iam_role.task.arn
}
