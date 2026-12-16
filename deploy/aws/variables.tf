# ---------------------------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------------------------

variable "name" {
  description = "Prefix for the name of every resource the module creates."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,23}$", var.name))
    error_message = "name must be 2 to 24 characters: lower-case letters, digits and hyphens, starting with a letter."
  }
}

variable "tags" {
  description = "Tags added to every resource that takes tags. Provider default_tags also work."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------------------------------------
# Image and task
# ---------------------------------------------------------------------------------------------

variable "image" {
  description = "Full image URI of the service, including a tag or digest. The repository is tag-immutable when the module creates it, so use a new tag for every build."
  type        = string
}

variable "create_ecr_repository" {
  description = "Create an ECR repository named after var.name. Set to false when the image lives elsewhere."
  type        = bool
  default     = true
}

variable "ecr_repository_arn" {
  description = "ARN of an existing private ECR repository holding the image. Only read when create_ecr_repository is false. Leave null for a public image."
  type        = string
  default     = null
}

variable "task_cpu" {
  description = "Fargate CPU units for the whole task (256 is 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "task_memory" {
  description = "Fargate memory for the whole task, in MiB."
  type        = number
  default     = 512
}

variable "cpu_architecture" {
  description = "ARM64 or X86_64. It must match the platform the image was built for."
  type        = string
  default     = "ARM64"

  validation {
    condition     = contains(["ARM64", "X86_64"], var.cpu_architecture)
    error_message = "cpu_architecture must be ARM64 or X86_64."
  }
}

variable "container_port" {
  description = "Port the service listens on inside the task. It is passed to the container as PORT."
  type        = number
  default     = 8000
}

variable "desired_count" {
  description = "1 to run the service, 0 to stop it (first apply before the secrets have values, or maintenance). Never more than 1: the service uses per-process locks and in-process timers for settlement and data retention, so two tasks would double-send."
  type        = number
  default     = 1

  validation {
    condition     = contains([0, 1], var.desired_count)
    error_message = "desired_count must be 0 or 1. The service must never run as more than one task."
  }
}

variable "environment" {
  description = "Plain (non-secret) environment variables for the service container. These are stored in the task definition and in state in clear text."
  type        = map(string)
  default     = {}
}

variable "secrets" {
  description = "Map of secret name to the environment variable the service reads it from, for example { \"market-token-key\" = \"VW_MARKET_TOKEN_KEY\" }. The module creates one empty Secrets Manager secret named <name>/<secret name> per entry. The operator puts the values in outside Terraform."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k, v in var.secrets : can(regex("^[A-Za-z0-9_.-]+$", k)) && can(regex("^[A-Za-z_][A-Za-z0-9_]*$", v))])
    error_message = "Secret names may hold letters, digits, underscore, dot and hyphen. Environment variable names must be valid shell names."
  }

  validation {
    condition     = length(distinct(values(var.secrets))) == length(var.secrets) && !contains(values(var.secrets), "DATABASE_URL") && !contains(keys(var.secrets), "database-url") && !contains(keys(var.secrets), "cloudflare-tunnel-token")
    error_message = "Each environment variable may be named once. DATABASE_URL and the secret names database-url and cloudflare-tunnel-token belong to the module."
  }
}

variable "secret_recovery_window_days" {
  description = "Days Secrets Manager keeps a deleted secret before removing it for good (7 to 30, or 0 to delete at once)."
  type        = number
  default     = 7
}

variable "kms_signing_key_arns" {
  description = "ARNs of the asymmetric KMS keys (ECC_SECG_P256K1) the service signs with. The keys are created outside this module. The task role gets kms:Sign and kms:GetPublicKey on exactly these ARNs."
  type        = list(string)

  validation {
    condition     = alltrue([for arn in var.kms_signing_key_arns : can(regex("^arn:[a-z0-9-]+:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", arn))])
    error_message = "Each entry must be a full KMS key ARN (arn:...:key/...). Aliases and wildcards are not accepted."
  }
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the task's log group, in days."
  type        = number
  default     = 30
}

# ---------------------------------------------------------------------------------------------
# Ingress: Cloudflare Tunnel sidecar
# ---------------------------------------------------------------------------------------------

variable "enable_cloudflare_tunnel" {
  description = "Run a cloudflared sidecar in the task. It is the only way in: the task has no inbound rule. With false the service has no ingress at all."
  type        = bool
  default     = true
}

variable "cloudflared_image" {
  description = "Image of the cloudflared sidecar. Pin a version and raise it deliberately."
  type        = string
  default     = "cloudflare/cloudflared:2026.12.0"
}

# ---------------------------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------------------------

variable "create_vpc" {
  description = "Create a small VPC (two public subnets for the task, two private subnets for the database, no NAT gateway). Set to false to use vpc_id, task_subnet_ids and db_subnet_ids."
  type        = bool
  default     = true
}

variable "vpc_cidr" {
  description = "CIDR block of the VPC the module creates. Four subnets of this block's prefix length plus 4 are cut from it."
  type        = string
  default     = "10.0.0.0/16"
}

variable "vpc_id" {
  description = "Existing VPC. Required when create_vpc is false."
  type        = string
  default     = null
}

variable "task_subnet_ids" {
  description = "Existing subnets for the task. Required when create_vpc is false. They need a route to the internet: public subnets with assign_public_ip = true, or private subnets behind a NAT with assign_public_ip = false."
  type        = list(string)
  default     = []
}

variable "db_subnet_ids" {
  description = "Existing subnets for the database, in at least two availability zones. Required when create_vpc is false. Use subnets without a route to an internet gateway."
  type        = list(string)
  default     = []
}

variable "assign_public_ip" {
  description = "Give the task a public IPv4 address for outbound traffic. The task's security group has no inbound rule either way. Set to false only when the task subnets route through a NAT."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------------------------

variable "db_instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_engine_version" {
  description = "PostgreSQL version. A major version alone lets RDS choose and upgrade the minor version."
  type        = string
  default     = "17"
}

variable "db_allocated_storage" {
  description = "Database storage in GiB (gp3)."
  type        = number
  default     = 20
}

variable "db_name" {
  description = "Name of the database created in the instance."
  type        = string
  default     = "vw"
}

variable "db_username" {
  description = "Master user name."
  type        = string
  default     = "vw"
}

variable "db_backup_retention_days" {
  description = "Days of automated backups kept."
  type        = number
  default     = 7

  validation {
    condition     = var.db_backup_retention_days >= 1 && var.db_backup_retention_days <= 35
    error_message = "db_backup_retention_days must be between 1 and 35. Zero would turn automated backups off."
  }
}

variable "db_multi_az" {
  description = "Run a standby in a second availability zone. This doubles the instance and storage price."
  type        = bool
  default     = false
}

variable "db_deletion_protection" {
  description = "Refuse to delete the database. To destroy the module, first apply with false."
  type        = bool
  default     = true
}

variable "db_kms_key_arn" {
  description = "Customer-managed symmetric KMS key for database storage. Null uses the account's AWS-managed RDS key. Storage is encrypted either way. Never pass a signing key here."
  type        = string
  default     = null
}
