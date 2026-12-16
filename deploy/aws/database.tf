# RDS PostgreSQL: private subnets, encrypted storage, automated backups, deletion protection.
# The service creates its own tables at start (CREATE TABLE IF NOT EXISTS), so there is no
# migration step.

resource "aws_db_subnet_group" "this" {
  name       = "${var.name}-db"
  subnet_ids = local.db_subnet_ids
  tags       = var.tags
}

# The password is generated here, so it is never a Terraform variable. It IS in the state file
# (this resource, the database instance and the secret version below), so the state must live in
# an encrypted backend that only the deploy role can read. Letters and digits only: the value
# goes into a URL without escaping.
resource "random_password" "db" {
  length  = 40
  special = false
}

resource "aws_db_instance" "this" {
  identifier = "${var.name}-db"

  engine         = "postgres"
  engine_version = var.db_engine_version
  instance_class = var.db_instance_class

  allocated_storage = var.db_allocated_storage
  storage_type      = "gp3"
  storage_encrypted = true
  kms_key_id        = var.db_kms_key_arn

  db_name  = var.db_name
  username = var.db_username
  password = random_password.db.result
  port     = 5432

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = var.db_multi_az

  backup_retention_period   = var.db_backup_retention_days
  copy_tags_to_snapshot     = true
  deletion_protection       = var.db_deletion_protection
  skip_final_snapshot       = false
  final_snapshot_identifier = "${var.name}-db-final"

  auto_minor_version_upgrade = true
  apply_immediately          = false

  tags = var.tags
}

# The full database URL, as the service wants it in DATABASE_URL. sslmode=require makes the
# client refuse an unencrypted connection.
resource "aws_secretsmanager_secret" "database_url" {
  name                    = "${var.name}/database-url"
  description             = "Postgres URL for the service (written by Terraform)"
  recovery_window_in_days = var.secret_recovery_window_days
  tags                    = var.tags
}

resource "aws_secretsmanager_secret_version" "database_url" {
  secret_id = aws_secretsmanager_secret.database_url.id
  secret_string = format(
    "postgresql://%s:%s@%s:%d/%s?sslmode=require",
    aws_db_instance.this.username,
    random_password.db.result,
    aws_db_instance.this.address,
    aws_db_instance.this.port,
    aws_db_instance.this.db_name,
  )
}
