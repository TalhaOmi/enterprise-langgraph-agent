variable "aws_region" {
  description = "Region to deploy into. Bedrock model access must be enabled for the chosen model in this region."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "ent-agent"
}

variable "vpc_id" {
  description = "Existing VPC. This configuration does not create a network."
  type        = string
}

variable "task_subnet_ids" {
  description = "Private subnets for the ECS tasks, the database and Redis (at least two AZs). Tasks need a route to ECR, Secrets Manager, CloudWatch and Bedrock: a NAT gateway or VPC endpoints."
  type        = list(string)
}

variable "alb_subnet_ids" {
  description = "Subnets for the load balancer (at least two AZs). Private subnets when alb_internal is true."
  type        = list(string)
}

variable "alb_internal" {
  description = "true = the load balancer is reachable only from inside the VPC (VPN, bastion, peering). Safe default."
  type        = bool
  default     = true
}

variable "alb_ingress_cidrs" {
  description = "CIDR blocks allowed to reach the load balancer on 443. Empty means nobody can."
  type        = list(string)
  default     = []
}

variable "certificate_arn" {
  description = "ACM certificate for the HTTPS listener. There is deliberately no plain-HTTP listener."
  type        = string
}

variable "image_tag" {
  description = "Tag of the image you pushed to the ECR repository created here. Tags are immutable, so use a new tag for every release."
  type        = string
  default     = "v1"
}

variable "desired_count" {
  description = "Running copies of the API. 0 (default) creates everything but starts nothing, so nothing is billed for compute until you push an image and set the JWT secret. Above 1 the app requires Redis and Postgres, which this configuration provides."
  type        = number
  default     = 0

  validation {
    condition     = var.desired_count >= 0 && var.desired_count <= 10
    error_message = "desired_count must be between 0 and 10."
  }
}

variable "task_cpu" {
  description = "Fargate CPU units."
  type        = number
  default     = 512
}

variable "task_memory" {
  description = "Fargate memory in MiB."
  type        = number
  default     = 1024
}

variable "bedrock_model_id" {
  description = "Bedrock model id (or inference profile id) the agent calls."
  type        = string
  default     = "anthropic.claude-3-5-sonnet-20241022-v2:0"
}

variable "bedrock_resource_arns" {
  description = "ARNs the task role may invoke. Leave empty to allow only the foundation model above in any region (needed by cross-region profiles). Add an inference-profile ARN if you use a us./eu. profile id."
  type        = list(string)
  default     = []
}

variable "db_instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_allocated_storage" {
  description = "RDS storage in GiB."
  type        = number
  default     = 20
}

variable "db_multi_az" {
  description = "Standby database in a second AZ (roughly doubles the database cost)."
  type        = bool
  default     = false
}

variable "redis_node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.micro"
}

variable "deletion_protection" {
  description = "Protect the database and load balancer from accidental deletion. Turn off only to tear down."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 30
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}
